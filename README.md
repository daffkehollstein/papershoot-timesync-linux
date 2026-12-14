# Paper Shoot Camera Time Sync for Linux

A Linux tool to synchronize your computer's clock to a [Paper Shoot](https://www.paper-shoot.com/) camera. Paper Shoot cameras lack an internal battery for timekeeping, so the date/time resets when power is lost. This tool restores the correct timestamp.

Reverse-engineered from the official Windows utility (`PaperShootTimeSync_win.exe`) and rewritten in Python for Linux.

## How it works

The tool auto-detects which USB mode the camera is in and syncs accordingly:

| Mode | Camera appears as | How time is sent |
|------|-------------------|------------------|
| **UVC (webcam)** | `/dev/videoX` | 8-byte payload via UVC Extension Unit (V4L2 ioctl) |
| **Mass storage** | Mounted drive | `update_time.txt` written to the SD card root |

## Requirements

- **Python 3.6+** (no external dependencies — standard library only)
- **Linux** with the `uvcvideo` kernel module (most distributions)
- **Root access** for UVC mode (or appropriate udev rules)
- `lsusb` (from `usbutils`) — optional, used for auto-detecting the Extension Unit ID

## Installation

```bash
# Download the script
curl -O https://raw.githubusercontent.com/daffkehollstein/papershoot_timesync.py

# Make it executable
chmod +x papershoot_timesync.py
```

No `pip install` needed.

## Usage

### Basic (auto-detect mode)

```bash
sudo python3 papershoot_timesync.py
```

The tool will:
1. Search for the camera as a UVC device (VID `0603`, PID `8611`)
2. If not found, search for it as a mounted USB drive
3. Sync the current system time
4. Print `OK` on success, `NG` on verification failure

### Options

```
Usage: papershoot_timesync.py [OPTIONS]

Options:
  --debug              Print detailed debug output
  --mode {auto,uvc,storage}
                       Force a specific sync mode (default: auto)
  --device PATH        Specify device path (/dev/videoX or mount point)
  --selector N         UVC control selector ID (default: 1)
  --unit N             UVC Extension Unit ID (auto-detected if omitted)
  -h, --help           Show help message
```

### Examples

```bash
# Auto-detect everything (most common usage)
sudo python3 papershoot_timesync.py

# With debug output to see what's happening
sudo python3 papershoot_timesync.py --debug

# Force mass storage mode (no root needed)
python3 papershoot_timesync.py --mode storage

# Specify the video device directly
sudo python3 papershoot_timesync.py --device /dev/video2

# Specify a mount point directly
python3 papershoot_timesync.py --device /media/user/PAPERSHOOT

# Override Extension Unit ID and selector (if auto-detect fails)
sudo python3 papershoot_timesync.py --unit 4 --selector 2
```

## Troubleshooting

### Camera not found

```bash
# Check if the camera is connected at all
lsusb | grep 0603:8611

# For UVC mode — check video devices
ls -la /dev/video*

# For mass storage mode — check mounted drives
lsblk
mount | grep -i sd
```

### UVC mode: "Permission denied"

Either run with `sudo` or create a udev rule:

```bash
# Create udev rule for the Paper Shoot camera
sudo tee /etc/udev/rules.d/99-papershoot.rules << 'EOF'
# Paper Shoot Camera — allow video device access without root
SUBSYSTEM=="video4linux", ATTRS{idVendor}=="0603", ATTRS{idProduct}=="8611", MODE="0666"
EOF

# Reload udev rules
sudo udevadm control --reload-rules
sudo udevadm trigger
```

Then reconnect the camera.

### UVC mode: "SET_CUR failed: Invalid argument"

The Extension Unit ID or control selector may differ on your camera model. To find the correct values:

```bash
# Show USB descriptors — look for EXTENSION_UNIT and bUnitID
sudo lsusb -d 0603:8611 -v 2>/dev/null | grep -A5 -i "extension"
```

Then pass the values explicitly:

```bash
sudo python3 papershoot_timesync.py --unit <bUnitID> --selector <N> --debug
```

### Mass storage mode: file not being read by camera

Make sure:
- The file is named exactly `update_time.txt` (case-sensitive)
- It is in the **root** of the SD card, not in a subfolder
- Safely eject the camera after syncing: `sync && umount /media/your/mount`

## Technical details

### USB identifiers

| Field | Value |
|-------|-------|
| Vendor ID | `0x0603` |
| Product ID | `0x8611` |

### UVC Extension Unit protocol

| Field | Value |
|-------|-------|
| GUID | `{C987A729-59D3-4569-8467-FF0849FC19E8}` |
| Data size | 8 bytes |
| SET flags | `KSPROPERTY_TYPE_SET \| KSPROPERTY_TYPE_TOPOLOGY` |

**8-byte time payload:**

| Byte | Content | Example (2026-12-14 15:30:45) |
|------|---------|-------------------------------|
| 0 | `0x00` (constant) | `0x00` |
| 1 | Year >> 8 | `0x07` |
| 2 | Year & 0xFF | `0xEA` |
| 3 | Month (1–12) | `0x0C` |
| 4 | Day (1–31) | `0x0E` |
| 5 | Hour (0–23) | `0x0F` |
| 6 | Minute (0–59) | `0x1E` |
| 7 | Second (0–59) | `0x2D` |

After sending (SET_CUR), the tool reads back (GET_CUR) and compares bytes 1–7 for verification.

### Mass storage protocol

Writes the local time as `YYYY/MM/DD HH:MM:SS` to `update_time.txt` in the root directory of the camera's SD card.

## Tested on

- *(add your distro/camera model here after testing)*

## License

Public domain / CC0 — do whatever you want with it.

## Credits

Reverse-engineered from `PaperShootTimeSync_win.exe` (the official Windows utility by Paper Shoot Co.).
