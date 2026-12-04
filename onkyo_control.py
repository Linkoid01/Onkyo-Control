#!/usr/bin/env python3
"""
Onkyo TX-NR709 Control App
---------------------------
Controls Main and Zone 2 power/volume over the network using Onkyo's
eISCP protocol (TCP port 60128). Pure standard library - no pip installs
required. Works on Windows, macOS, and Linux (needs Python 3.7+ with tkinter).

On the receiver, enable: Setup -> Hardware -> Network -> Network Control
(otherwise it won't respond to commands while in standby).
"""

import json
import os
import socket
import struct
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

EISCP_PORT = 60128
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".onkyo_control.json")

# Full input source list documented for the TX-NR709 (SLI command, from the
# onkyo-eiscp project's protocol reference). Zone 2 uses the same codes via
# the SLZ command; not every source is guaranteed to be selectable on Zone 2
# specifically, and a handful of entries (Airplay/Bluetooth/DAB/Strm Box) are
# protocol placeholders that may not correspond to a real feature on this
# particular unit's hardware/firmware. The receiver will simply not switch
# if a code isn't actually supported.
INPUT_SOURCES = [
    ("10", "BD/DVD"),
    ("00", "VCR/DVR SPDIF"),
    ("01", "CBL/SAT"),
    ("02", "GAME"),
    ("05", "PC"),
    ("03", "AUX1"),
    ("23", "CD / TV-CD"),
    ("22", "PHONO"),
    ("06", "VIDEO7"),
    ("07", "Hidden1 / EXTRA1"),
    ("08", "Hidden2 / EXTRA2"),
    ("09", "Hidden3 / EXTRA3"),
    ("11", "STRM BOX"),
    ("12", "TV"),
    ("20", "TAPE(1) / TV-TAPE"),
    ("21", "TAPE2"),
    ("24", "FM"),
    ("25", "AM"),
    ("26", "TUNER"),
    ("27", "MUSIC SERVER / DLNA"),
    ("28", "INTERNET RADIO"),
    ("29", "USB (Front)"),
    ("2A", "USB (Rear)"),
    ("2B", "NETWORK"),
    ("2C", "USB (toggle)"),
    ("2D", "AirPlay"),
    ("2E", "Bluetooth"),
    ("30", "MULTI CH"),
    ("31", "XM"),
    ("32", "SIRIUS"),
    ("33", "DAB"),
    ("40", "Universal PORT"),
    ("55", "HDMI 5"),
    ("56", "HDMI 6"),
    ("57", "HDMI 7"),
]
SOURCE_LABEL_TO_CODE = {label: code for code, label in INPUT_SOURCES}
SOURCE_CODE_TO_LABEL = {code: label for code, label in INPUT_SOURCES}

# Tone control (bass/treble), Main zone only, via the TFR command.
# (Zone 2's ZTN command was tried and didn't work on this unit.)
# Values are -10..+10 dB, encoded as sign + one hex digit: "-A".."00".."+A".
# Onkyo receivers of this generation step tone in 2 dB increments; the app
# re-queries after every change, so the slider always shows what the
# receiver actually accepted. Change TONE_STEP to 1 if your unit allows it.
TONE_MIN, TONE_MAX, TONE_STEP = -10, 10, 2


def encode_tone(value: int) -> str:
    """-10..+10 -> '-A'..'00'..'+A'."""
    if value == 0:
        return "00"
    return f"{'+' if value > 0 else '-'}{abs(value):X}"


def decode_tone(token: str):
    """'-A'/'00'/'+4' -> int, or None if unparseable."""
    token = token.strip().upper()
    if token == "00":
        return 0
    if len(token) == 2 and token[0] in "+-":
        try:
            magnitude = int(token[1], 16)
        except ValueError:
            return None
        return magnitude if token[0] == "+" else -magnitude
    return None


def parse_tone_response(text: str, prefix: str):
    """Parse e.g. 'TFRB+4T-2' -> (4, -2). Either value may be None."""
    if not text.startswith(prefix):
        return None, None
    body = text[len(prefix):].upper()
    bass = treble = None
    b_idx, t_idx = body.find("B"), body.find("T")
    if b_idx != -1:
        bass = decode_tone(body[b_idx + 1:b_idx + 3])
    if t_idx != -1:
        treble = decode_tone(body[t_idx + 1:t_idx + 3])
    return bass, treble

# ---------------------------------------------------------------------------
# eISCP protocol helpers
# ---------------------------------------------------------------------------

def build_packet(command: str) -> bytes:
    """Wrap an ISCP command string (e.g. 'PWR01') in an eISCP TCP frame."""
    iscp_msg = f"!1{command}\r"
    data = iscp_msg.encode("ascii")
    header = struct.pack(
        "!4sIIcxxx",
        b"ISCP",
        16,          # header size
        len(data),   # data size
        b"\x01",     # version
    )
    return header + data


def parse_packet(raw: bytes) -> str:
    """Extract the ISCP command string from a single raw eISCP TCP frame."""
    if len(raw) < 16 or raw[:4] != b"ISCP":
        return ""
    header_size = struct.unpack("!I", raw[4:8])[0]
    data_size = struct.unpack("!I", raw[8:12])[0]
    data = raw[header_size:header_size + data_size]
    # data looks like: !1PWR01\x1a\r\n  (strip leading '!1' and trailing junk)
    text = data.decode("ascii", errors="ignore")
    if text[:2] in ("!1", "!x"):
        text = text[2:]
    text = text.strip("\x1a\r\n\x00 ")
    return text


def extract_frames(buffer: bytes):
    """Split a byte buffer into complete eISCP frames plus any leftover bytes."""
    frames = []
    while True:
        if len(buffer) < 16:
            break
        if buffer[:4] != b"ISCP":
            idx = buffer.find(b"ISCP", 1)
            if idx == -1:
                buffer = b""
                break
            buffer = buffer[idx:]
            continue
        header_size = struct.unpack("!I", buffer[4:8])[0]
        data_size = struct.unpack("!I", buffer[8:12])[0]
        total_size = header_size + data_size
        if total_size <= 0 or len(buffer) < total_size:
            break
        frames.append(buffer[:total_size])
        buffer = buffer[total_size:]
    return frames, buffer


# The receiver's network stack is small and slow: opening several TCP
# connections at once makes it drop or refuse some of them. All traffic is
# therefore serialized through this lock, with a short pause between uses.
_IO_LOCK = threading.Lock()
_IO_GAP = 0.15          # seconds between connections
_last_io_end = [0.0]


def _wait_for_gap():
    wait = _last_io_end[0] + _IO_GAP - time.time()
    if wait > 0:
        time.sleep(wait)


class ReceiverConnection:
    """Short-lived TCP connections to the receiver, one at a time."""

    def __init__(self, host: str, port: int = EISCP_PORT, timeout: float = 3.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    def query_batch(self, queries, gap: float = 0.1, settle: float = 2.5) -> dict:
        """Send several queries over ONE connection, spaced `gap` seconds
        apart, and collect replies. `queries` is a list of (command, prefix).
        Returns {prefix: reply_text} for every prefix that got an answer."""
        wanted = {prefix for _, prefix in queries}
        results = {}
        with _IO_LOCK:
            _wait_for_gap()
            try:
                with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                    buffer = b""

                    def drain(until):
                        nonlocal buffer
                        while time.time() < until and not wanted.issubset(results):
                            sock.settimeout(max(0.01, until - time.time()))
                            try:
                                chunk = sock.recv(4096)
                            except socket.timeout:
                                return True
                            if not chunk:
                                return False  # receiver closed the connection
                            buffer += chunk
                            frames, buffer = extract_frames(buffer)
                            for frame in frames:
                                text = parse_packet(frame)
                                for prefix in wanted:
                                    if prefix not in results and text.startswith(prefix):
                                        results[prefix] = text
                        return True

                    for command, _ in queries:
                        sock.sendall(build_packet(command))
                        if not drain(time.time() + gap):
                            break
                    else:
                        drain(time.time() + settle)
            except OSError:
                pass  # return whatever arrived before the failure
            finally:
                _last_io_end[0] = time.time()
        return results

    def send_command(self, command: str, read_response: bool = True, expect_prefix: str = None) -> str:
        with _IO_LOCK:
            _wait_for_gap()
            try:
                return self._send_command(command, read_response, expect_prefix)
            finally:
                _last_io_end[0] = time.time()

    def _send_command(self, command: str, read_response: bool = True, expect_prefix: str = None) -> str:
        """Send a command. If read_response is True, read messages from the
        receiver until one matching expect_prefix arrives (or, if
        expect_prefix is None, return the first message received). A
        receiver in network standby can send unrelated status messages
        interleaved with the actual reply, so we don't stop at the first one
        unless it's the one we asked for."""
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.sendall(build_packet(command))
            if not read_response:
                return ""

            buffer = b""
            fallback = ""
            deadline = time.time() + self.timeout
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buffer += chunk
                frames, buffer = extract_frames(buffer)
                for frame in frames:
                    text = parse_packet(frame)
                    if not text:
                        continue
                    if expect_prefix is None or text.startswith(expect_prefix):
                        return text
                    if not fallback:
                        fallback = text
            return fallback


def discover_receivers(timeout: float = 3.0):
    """Broadcast an eISCP discovery packet and collect responses."""
    msg = "!xECNQSTN"
    data = msg.encode("ascii")
    header = struct.pack("!4sIIcxxx", b"ISCP", 16, len(data), b"\x01")
    packet = header + data

    found = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(timeout)
    try:
        sock.sendto(packet, ("255.255.255.255", EISCP_PORT))
        start = time.time()
        while time.time() - start < timeout:
            try:
                raw, addr = sock.recvfrom(1024)
            except socket.timeout:
                break
            text = parse_packet(raw)
            # response looks like: ECNmodel_name/port/area/id
            if text.startswith("ECN"):
                parts = text[3:].split("/")
                model = parts[0] if parts else "Unknown"
                found[addr[0]] = model
    finally:
        sock.close()
    return found


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class OnkyoApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Onkyo TX-NR709 Control")
        self.resizable(False, False)
        self.host = None
        self.main_volume = tk.IntVar(value=40)
        self.zone2_volume = tk.IntVar(value=30)
        self.status_var = tk.StringVar(value="Not connected")
        self.main_power_state = tk.StringVar(value="\u25cf Unknown")
        self.zone2_power_state = tk.StringVar(value="\u25cf Unknown")
        self.power_labels = {}  # is_zone2 -> ttk.Label
        self.main_mute_state = tk.StringVar(value="\u25cf Unknown")
        self.zone2_mute_state = tk.StringVar(value="\u25cf Unknown")
        self.mute_labels = {}  # is_zone2 -> ttk.Label
        self.main_source = tk.StringVar(value="")
        self.zone2_source = tk.StringVar(value="")
        self.source_combos = {}  # is_zone2 -> ttk.Combobox
        # Tone: (is_zone2, "bass"/"treble") -> IntVar / StringVar for display
        # Main zone only (Zone 2 tone isn't supported on this unit).
        self.tone_vars = {}
        self.tone_text = {}
        for kind in ("bass", "treble"):
            self.tone_vars[(False, kind)] = tk.IntVar(value=0)
            self.tone_text[(False, kind)] = tk.StringVar(value="0 dB")

        self._load_config()
        self._build_ui()

        if self.host:
            self.status_var.set(f"Configured: {self.host}")
            self.after(300, self._query_all_status)

    # ---- config ----
    def _load_config(self):
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH) as f:
                    cfg = json.load(f)
                    self.host = cfg.get("host")
            except Exception:
                self.host = None

    def _save_config(self):
        try:
            with open(CONFIG_PATH, "w") as f:
                json.dump({"host": self.host}, f)
        except Exception:
            pass

    # ---- UI ----
    def _build_ui(self):
        pad = {"padx": 10, "pady": 6}

        conn_frame = ttk.LabelFrame(self, text="Receiver")
        conn_frame.grid(row=0, column=0, columnspan=2, sticky="ew", **pad)

        self.host_entry = ttk.Entry(conn_frame, width=20)
        self.host_entry.grid(row=0, column=0, padx=6, pady=6)
        if self.host:
            self.host_entry.insert(0, self.host)
        else:
            self.host_entry.insert(0, "receiver IP")

        ttk.Button(conn_frame, text="Set IP", command=self._set_host).grid(row=0, column=1, padx=4)
        ttk.Button(conn_frame, text="Discover", command=self._discover).grid(row=0, column=2, padx=4)
        ttk.Button(conn_frame, text="Fetch Status", command=self._fetch_status).grid(row=0, column=3, padx=4)

        ttk.Label(conn_frame, textvariable=self.status_var, foreground="gray").grid(
            row=1, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 6)
        )

        main_frame = self._zone_frame("Main Zone", is_zone2=False)
        main_frame.grid(row=1, column=0, sticky="nsew", **pad)

        zone2_frame = self._zone_frame("Zone 2", is_zone2=True)
        zone2_frame.grid(row=1, column=1, sticky="nsew", **pad)

    def _zone_frame(self, title, is_zone2):
        frame = ttk.LabelFrame(self, text=title)

        state_var = self.zone2_power_state if is_zone2 else self.main_power_state
        status_label = ttk.Label(frame, textvariable=state_var, foreground="gray")
        status_label.pack(pady=(6, 0))
        self.power_labels[is_zone2] = status_label

        power_row = ttk.Frame(frame)
        power_row.pack(padx=10, pady=8)
        ttk.Button(power_row, text="Power On",
                   command=lambda: self._power(is_zone2, True)).pack(side="left", padx=4)
        ttk.Button(power_row, text="Power Off",
                   command=lambda: self._power(is_zone2, False)).pack(side="left", padx=4)

        var = self.zone2_volume if is_zone2 else self.main_volume
        vol_label = ttk.Label(frame, text="Volume")
        vol_label.pack(pady=(4, 0))

        vol_row = ttk.Frame(frame)
        vol_row.pack(padx=10, pady=4)
        ttk.Button(vol_row, text="-", width=3,
                   command=lambda: self._volume_step(is_zone2, -1)).pack(side="left")
        scale = ttk.Scale(vol_row, from_=0, to=100, orient="horizontal", length=160,
                           variable=var, command=lambda v: self._volume_set(is_zone2, int(float(v))))
        scale.pack(side="left", padx=6)
        ttk.Button(vol_row, text="+", width=3,
                   command=lambda: self._volume_step(is_zone2, 1)).pack(side="left")

        ttk.Label(frame, textvariable=var).pack(pady=(0, 6))

        mute_state_var = self.zone2_mute_state if is_zone2 else self.main_mute_state
        mute_status_label = ttk.Label(frame, textvariable=mute_state_var, foreground="gray")
        mute_status_label.pack(pady=(2, 0))
        self.mute_labels[is_zone2] = mute_status_label

        mute_row = ttk.Frame(frame)
        mute_row.pack(padx=10, pady=(4, 8))
        ttk.Button(mute_row, text="Mute", width=8,
                   command=lambda: self._mute(is_zone2, True)).pack(side="left", padx=4)
        ttk.Button(mute_row, text="Unmute", width=8,
                   command=lambda: self._mute(is_zone2, False)).pack(side="left", padx=4)

        ttk.Label(frame, text="Source").pack(pady=(0, 2))
        source_var = self.zone2_source if is_zone2 else self.main_source
        combo = ttk.Combobox(frame, textvariable=source_var, state="readonly",
                              values=[label for _, label in INPUT_SOURCES], width=20)
        combo.pack(padx=10, pady=(0, 10))
        combo.bind("<<ComboboxSelected>>",
                   lambda event: self._select_source(is_zone2, source_var.get()))
        self.source_combos[is_zone2] = combo

        if is_zone2:
            # Zone 2 tone (ZTN) didn't work on this unit, so Zone 2 has no tone controls.
            return frame

        tone_frame = ttk.Frame(frame)
        tone_frame.pack(padx=10, pady=(0, 10))
        for row, kind in enumerate(("bass", "treble")):
            ttk.Label(tone_frame, text=kind.capitalize(), width=7).grid(row=row, column=0, sticky="w")
            ttk.Button(tone_frame, text="-", width=3,
                       command=lambda k=kind: self._tone_step(is_zone2, k, -TONE_STEP)).grid(row=row, column=1)
            ttk.Scale(tone_frame, from_=TONE_MIN, to=TONE_MAX, orient="horizontal", length=110,
                      variable=self.tone_vars[(is_zone2, kind)],
                      command=lambda v, k=kind: self._tone_drag(is_zone2, k, v)).grid(row=row, column=2, padx=4)
            ttk.Button(tone_frame, text="+", width=3,
                       command=lambda k=kind: self._tone_step(is_zone2, k, TONE_STEP)).grid(row=row, column=3)
            ttk.Label(tone_frame, textvariable=self.tone_text[(is_zone2, kind)], width=6,
                      anchor="e").grid(row=row, column=4, padx=(4, 0))

        return frame

    # ---- actions ----
    def _set_host(self):
        self.host = self.host_entry.get().strip()
        self._save_config()
        self.status_var.set(f"Configured: {self.host}")
        self._query_all_status()

    STATUS_QUERIES = [
        ("PWRQSTN", "PWR"), ("ZPWQSTN", "ZPW"),
        ("MVLQSTN", "MVL"), ("ZVLQSTN", "ZVL"),
        ("AMTQSTN", "AMT"), ("ZMTQSTN", "ZMT"),
        ("SLIQSTN", "SLI"), ("SLZQSTN", "SLZ"),
        ("TFRQSTN", "TFR"),  # Main zone tone only
    ]

    def _query_all_status(self, on_done=None):
        """Query every tracked setting for both zones over a single
        connection, then retry once for anything that didn't answer."""
        if not self.host:
            return
        conn = ReceiverConnection(self.host)
        queries = self.STATUS_QUERIES

        def worker():
            results = conn.query_batch(queries)
            missing = [q for q in queries if q[1] not in results]
            if missing:
                time.sleep(0.5)
                results.update(conn.query_batch(missing))
            self.after(0, lambda: self._apply_status(results, on_done))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_status(self, results, on_done=None):
        for prefix, text in results.items():
            self._apply_reply(prefix, text)
        # Power/mute with no answer show "Unknown" rather than a stale value
        for prefix, is_zone2 in (("PWR", False), ("ZPW", True)):
            if prefix not in results:
                self._update_power_indicator(is_zone2, None)
        for prefix, is_zone2 in (("AMT", False), ("ZMT", True)):
            if prefix not in results:
                self._update_mute_indicator(is_zone2, None)
        if on_done:
            on_done(len(results), len(self.STATUS_QUERIES))

    def _apply_reply(self, prefix, text):
        value = text[len(prefix):]
        unavailable = value.upper().startswith("N/A")
        if prefix in ("PWR", "ZPW"):
            self._update_power_indicator(prefix == "ZPW", None if unavailable else value[:2] == "01")
        elif prefix in ("AMT", "ZMT"):
            self._update_mute_indicator(prefix == "ZMT", None if unavailable else value[:2] == "01")
        elif prefix in ("MVL", "ZVL") and not unavailable:
            try:
                self._update_volume(prefix == "ZVL", int(value, 16))
            except ValueError:
                pass
        elif prefix in ("SLI", "SLZ") and not unavailable:
            label = SOURCE_CODE_TO_LABEL.get(value[:2].upper())
            if label:
                self._update_source(prefix == "SLZ", label)
        elif prefix == "TFR" and not unavailable:
            bass, treble = parse_tone_response(text, "TFR")
            self._update_tone(False, bass, treble)

    def _discover(self):
        self.status_var.set("Discovering...")
        self.update_idletasks()

        def worker():
            found = discover_receivers()
            if not found:
                self.status_var.set("No receivers found on this network")
                return
            ip = list(found.keys())[0]
            model = found[ip]
            self.host = ip
            self.host_entry.delete(0, tk.END)
            self.host_entry.insert(0, ip)
            self._save_config()
            self.status_var.set(f"Found {model} at {ip}")
            self.after(0, self._query_all_status)

        threading.Thread(target=worker, daemon=True).start()

    def _require_host(self):
        if not self.host:
            messagebox.showwarning("No receiver", "Set the receiver's IP address first (or click Discover).")
            return False
        return True

    def _fetch_status(self):
        if not self._require_host():
            return
        self.status_var.set("Fetching status...")

        def done(got, total):
            if got == total:
                self.status_var.set(f"Status updated: {self.host}")
            else:
                self.status_var.set(f"Status: {got}/{total} replies from {self.host} - try again")

        self._query_all_status(on_done=done)

    def _send(self, command, coalesce_key=None):
        """Send a command in the background. With a coalesce_key (used by the
        volume and tone sliders), only the newest pending value for that key
        is sent, so dragging a slider doesn't queue up dozens of commands."""
        if not self._require_host():
            return
        host = self.host
        if coalesce_key is None:
            threading.Thread(target=self._send_now, args=(host, command), daemon=True).start()
            return

        if not hasattr(self, "_pending"):
            self._pending, self._senders, self._pending_lock = {}, set(), threading.Lock()
        with self._pending_lock:
            self._pending[coalesce_key] = command
            if coalesce_key in self._senders:
                return  # a sender is already running; it will pick this up
            self._senders.add(coalesce_key)

        def worker():
            while True:
                with self._pending_lock:
                    cmd = self._pending.pop(coalesce_key, None)
                    if cmd is None:
                        self._senders.discard(coalesce_key)
                        return
                self._send_now(host, cmd)

        threading.Thread(target=worker, daemon=True).start()

    def _send_now(self, host, command):
        try:
            ReceiverConnection(host).send_command(command, read_response=False)
        except (socket.timeout, OSError) as e:
            self.after(0, lambda: self.status_var.set(f"Error: {e}"))

    def _power(self, is_zone2, on):
        prefix = "ZPW" if is_zone2 else "PWR"
        self._send(f"{prefix}{'01' if on else '00'}")
        # Optimistic update, then confirm against the receiver shortly after
        # (some AVRs take a moment to actually report the new state).
        self._update_power_indicator(is_zone2, on)
        self.after(1200, lambda: self._query_power(is_zone2))
        if on:
            self.after(1200, lambda: self._query_volume(is_zone2))
            if not is_zone2:
                self.after(1200, lambda: self._query_tone(False))

    def _query_power(self, is_zone2):
        if not self.host:
            return
        prefix = "ZPW" if is_zone2 else "PWR"
        conn = ReceiverConnection(self.host)

        def worker():
            state = None
            try:
                resp = conn.send_command(f"{prefix}QSTN", read_response=True, expect_prefix=prefix)
                if resp.startswith(prefix):
                    state = resp[len(prefix):len(prefix) + 2] == "01"
            except (socket.timeout, OSError):
                state = None
            self.after(0, lambda: self._update_power_indicator(is_zone2, state))

        threading.Thread(target=worker, daemon=True).start()

    def _update_power_indicator(self, is_zone2, on):
        var = self.zone2_power_state if is_zone2 else self.main_power_state
        label = self.power_labels.get(is_zone2)
        if on is True:
            var.set("\u25cf On")
            color = "#1a7a1a"
        elif on is False:
            var.set("\u25cf Off")
            color = "#a02020"
        else:
            var.set("\u25cf Unknown")
            color = "gray"
        if label is not None:
            label.configure(foreground=color)

    def _mute(self, is_zone2, mute_on):
        prefix = "ZMT" if is_zone2 else "AMT"
        self._send(f"{prefix}{'01' if mute_on else '00'}")
        self._update_mute_indicator(is_zone2, mute_on)
        self.after(800, lambda: self._query_mute(is_zone2))

    def _query_mute(self, is_zone2):
        if not self.host:
            return
        prefix = "ZMT" if is_zone2 else "AMT"
        conn = ReceiverConnection(self.host)

        def worker():
            state = None
            try:
                resp = conn.send_command(f"{prefix}QSTN", read_response=True, expect_prefix=prefix)
                if resp.startswith(prefix):
                    state = resp[len(prefix):len(prefix) + 2] == "01"
            except (socket.timeout, OSError):
                state = None
            self.after(0, lambda: self._update_mute_indicator(is_zone2, state))

        threading.Thread(target=worker, daemon=True).start()

    def _update_mute_indicator(self, is_zone2, muted):
        var = self.zone2_mute_state if is_zone2 else self.main_mute_state
        label = self.mute_labels.get(is_zone2)
        if muted is True:
            var.set("\u25cf Muted")
            color = "#a02020"
        elif muted is False:
            var.set("\u25cf Not muted")
            color = "#1a7a1a"
        else:
            var.set("\u25cf Unknown")
            color = "gray"
        if label is not None:
            label.configure(foreground=color)

    def _select_source(self, is_zone2, label):
        code = SOURCE_LABEL_TO_CODE.get(label)
        if code is None:
            return
        prefix = "SLZ" if is_zone2 else "SLI"
        self._send(f"{prefix}{code}")
        self.after(800, lambda: self._query_source(is_zone2))

    def _query_source(self, is_zone2):
        if not self.host:
            return
        prefix = "SLZ" if is_zone2 else "SLI"
        conn = ReceiverConnection(self.host)

        def worker():
            label = None
            try:
                resp = conn.send_command(f"{prefix}QSTN", read_response=True, expect_prefix=prefix)
                if resp.startswith(prefix):
                    code = resp[len(prefix):len(prefix) + 2].upper()
                    label = SOURCE_CODE_TO_LABEL.get(code)
            except (socket.timeout, OSError):
                label = None
            if label is not None:
                self.after(0, lambda: self._update_source(is_zone2, label))

        threading.Thread(target=worker, daemon=True).start()

    def _update_source(self, is_zone2, label):
        var = self.zone2_source if is_zone2 else self.main_source
        var.set(label)

    # ---- tone (bass / treble) ----
    def _snap_tone(self, value):
        value = int(round(float(value) / TONE_STEP)) * TONE_STEP
        return max(TONE_MIN, min(TONE_MAX, value))

    def _show_tone(self, is_zone2, kind, value):
        self.tone_vars[(is_zone2, kind)].set(value)
        self.tone_text[(is_zone2, kind)].set(f"{value:+d} dB" if value else "0 dB")

    def _tone_drag(self, is_zone2, kind, raw_value):
        value = self._snap_tone(raw_value)
        if value == getattr(self, "_last_tone_sent", {}).get((is_zone2, kind)):
            # Still snap the slider/label, but don't resend the same value
            self._show_tone(is_zone2, kind, value)
            return
        self._set_tone(is_zone2, kind, value)

    def _tone_step(self, is_zone2, kind, delta):
        current = self.tone_vars[(is_zone2, kind)].get()
        self._set_tone(is_zone2, kind, self._snap_tone(current + delta))

    def _set_tone(self, is_zone2, kind, value):
        if not hasattr(self, "_last_tone_sent"):
            self._last_tone_sent = {}
        self._last_tone_sent[(is_zone2, kind)] = value
        self._show_tone(is_zone2, kind, value)
        prefix = "ZTN" if is_zone2 else "TFR"
        letter = "B" if kind == "bass" else "T"
        self._send(f"{prefix}{letter}{encode_tone(value)}", coalesce_key=f"{prefix}{letter}")
        # Confirm what the receiver actually applied
        key = f"_tone_confirm_{int(is_zone2)}"
        pending = getattr(self, key, None)
        if pending:
            self.after_cancel(pending)
        setattr(self, key, self.after(800, lambda: self._query_tone(is_zone2)))

    def _query_tone(self, is_zone2):
        if not self.host:
            return
        prefix = "ZTN" if is_zone2 else "TFR"
        conn = ReceiverConnection(self.host)

        def worker():
            bass = treble = None
            try:
                resp = conn.send_command(f"{prefix}QSTN", read_response=True, expect_prefix=prefix)
                bass, treble = parse_tone_response(resp, prefix)
            except (socket.timeout, OSError):
                pass
            self.after(0, lambda: self._update_tone(is_zone2, bass, treble))

        threading.Thread(target=worker, daemon=True).start()

    def _update_tone(self, is_zone2, bass, treble):
        sent = getattr(self, "_last_tone_sent", {})
        for kind, value in (("bass", bass), ("treble", treble)):
            if value is not None:
                sent[(is_zone2, kind)] = value
                self._show_tone(is_zone2, kind, value)

    def _query_volume(self, is_zone2):
        if not self.host:
            return
        prefix = "ZVL" if is_zone2 else "MVL"
        conn = ReceiverConnection(self.host)

        def worker():
            value = None
            try:
                resp = conn.send_command(f"{prefix}QSTN", read_response=True, expect_prefix=prefix)
                if resp.startswith(prefix):
                    hex_part = resp[len(prefix):]
                    try:
                        value = int(hex_part, 16)
                    except ValueError:
                        value = None
            except (socket.timeout, OSError):
                value = None
            if value is not None:
                self.after(0, lambda: self._update_volume(is_zone2, value))

        threading.Thread(target=worker, daemon=True).start()

    def _update_volume(self, is_zone2, value):
        var = self.zone2_volume if is_zone2 else self.main_volume
        var.set(max(0, min(100, value)))

    def _volume_set(self, is_zone2, value):
        # ttk.Scale writes raw float precision to its linked variable while
        # dragging; re-set it here as a clean int so the label doesn't show
        # long decimal noise.
        var = self.zone2_volume if is_zone2 else self.main_volume
        var.set(int(value))

        prefix = "ZVL" if is_zone2 else "MVL"
        self._send(f"{prefix}{value:02X}", coalesce_key=prefix)

    def _volume_step(self, is_zone2, delta):
        var = self.zone2_volume if is_zone2 else self.main_volume
        new_val = max(0, min(100, var.get() + delta))
        var.set(new_val)
        self._volume_set(is_zone2, new_val)


if __name__ == "__main__":
    app = OnkyoApp()
    app.mainloop()