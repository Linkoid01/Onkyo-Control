# Onkyo TX-NR709 Control

A lightweight desktop app for controlling an Onkyo TX-NR709 AV receiver over your local network. It uses Onkyo's eISCP protocol (TCP port 60128), the same protocol the official mobile remote apps use.

Written in pure Python with tkinter, with no third-party dependencies.

## Features

- **Power** on/off for the Main zone and Zone 2, with live on/off indicators
- **Volume** control for both zones (slider and −/+ buttons)
- **Mute/unmute** for both zones, with mute indicators
- **Input source** selection for both zones
- **Bass and treble** for the Main zone (−10 to +10 dB)
- **Fetch Status** reads the receiver's current state for both zones, and runs automatically at launch
- **Auto-discovery** of the receiver on the network, or manual IP entry (saved between sessions)

## Requirements

- Python 3.7+ with tkinter (included in the standard Windows and macOS installers)
- On the receiver, enable **Setup → Hardware → Network → Network Control**. Without it, the receiver won't respond while in standby.

## Usage

```
python onkyo_control.py
```

On Windows, use `pythonw.exe` instead of `python.exe` to run it without a console window. You can also point a desktop shortcut at it:

```
"C:\Path\To\Python\pythonw.exe" "C:\Path\To\onkyo_control.py"
```

Enter the receiver's IP address and click **Set IP**, or click **Discover**. The IP is saved to `~/.onkyo_control.json`.

## Notes

- Zone 2 tone control isn't supported on this unit, so Zone 2 has no tone controls.
- Some sources in the input list are protocol-level codes that may not exist on your hardware. The receiver ignores those, and the dropdown snaps back to the current source.
- Built for the TX-NR709. Other Onkyo receivers from the same era use the same protocol and will likely work, but this hasn't been tested.
