#!/usr/bin/env python3
"""
Paper Shoot Camera Time Sync for Linux

Synchronizes the system clock to a Paper Shoot camera via:
  1) UVC Extension Unit (camera in webcam/video mode)
  2) USB Mass Storage (camera mounted as a drive)

Reverse-engineered from PaperShootTimeSync_win.exe.

Usage:
    sudo python3 papershoot_timesync.py [--debug] [--selector N] [--unit N]

Requirements:
    - Python 3.6+
    - Running as root (for UVC ioctl access) or appropriate udev rules
    - Camera connected via USB
"""

import argparse
import ctypes
import ctypes.util
import fcntl
import glob
import os
import struct
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# --- Constants ---

VENDOR_ID = 0x0603
PRODUCT_ID = 0x8611

# Extension Unit GUID: {C987A729-59D3-4569-8467-FF0849FC19E8}
# Stored as little-endian GUID (first 3 fields LE, last 2 BE)
XU_GUID = bytes([
    0x29, 0xa7, 0x87, 0xc9,  # Data1 LE
    0xd3, 0x59,              # Data2 LE
    0x69, 0x45,              # Data3 LE
    0x84, 0x67,              # Data4 (big-endian bytes)
    0xff, 0x08, 0x49, 0xfc, 0x19, 0xe8
])

# UVC query types
UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81

# V4L2 UVC ioctl
UVCIOC_CTRL_QUERY = 0xc0107521  # _IOWR('u', 0x21, struct uvc_xu_control_query)

# Time payload size
TIME_DATA_SIZE = 8

# Default control selector
DEFAULT_SELECTOR = 1


class UvcXuControlQuery(ctypes.Structure):
    """struct uvc_xu_control_query from linux/uvcvideo.h"""
    _fields_ = [
        ("unit",     ctypes.c_uint8),
        ("selector", ctypes.c_uint8),
        ("query",    ctypes.c_uint8),
        ("size",     ctypes.c_uint16),
        ("data",     ctypes.c_void_p),
    ]


def build_time_payload(dt=None):
    """Build the 8-byte time payload for the UVC extension unit.

    Format: [0x00, year_hi, year_lo, month, day, hour, minute, second]
    """
    if dt is None:
        dt = datetime.now()

    year = dt.year
    return bytes([
        0x00,
        (year >> 8) & 0xFF,
        year & 0xFF,
        dt.month,
        dt.day,
        dt.hour,
        dt.minute,
        dt.second,
    ])


def build_mass_storage_time_string(dt=None):
    """Build the time string for mass storage mode.

    Format: YYYY/MM/DD HH:MM:SS
    """
    if dt is None:
        dt = datetime.now()
    return dt.strftime("%Y/%m/%d %H:%M:%S")


# --- Device Discovery ---

def find_video_devices():
    """Find /dev/videoX devices belonging to the Paper Shoot camera (VID:PID)."""
    devices = []

    for video_dev in sorted(glob.glob("/dev/video*")):
        dev_name = os.path.basename(video_dev)
        # Check via sysfs
        sysfs_paths = glob.glob(f"/sys/class/video4linux/{dev_name}/device/../../../idVendor")
        if not sysfs_paths:
            # Try alternative sysfs path structures
            sysfs_paths = glob.glob(f"/sys/class/video4linux/{dev_name}/device/../../idVendor")
        if not sysfs_paths:
            sysfs_paths = glob.glob(f"/sys/class/video4linux/{dev_name}/device/../idVendor")

        for vid_path in sysfs_paths:
            vid_path = os.path.realpath(vid_path)
            pid_path = os.path.join(os.path.dirname(vid_path), "idProduct")

            if os.path.exists(vid_path) and os.path.exists(pid_path):
                try:
                    vid = int(open(vid_path).read().strip(), 16)
                    pid = int(open(pid_path).read().strip(), 16)
                    if vid == VENDOR_ID and pid == PRODUCT_ID:
                        devices.append(video_dev)
                except (ValueError, IOError):
                    pass

    return devices


def find_xu_unit_id(video_dev):
    """Try to discover the Extension Unit ID from sysfs or uvcvideo debug info."""
    dev_name = os.path.basename(video_dev)

    # Method 1: Check uvcvideo sysfs entries for extension units
    # The UVC driver creates entries under /sys/class/video4linux/videoX/device/
    sysfs_base = f"/sys/class/video4linux/{dev_name}/device"

    # Method 2: Parse USB descriptors via lsusb
    try:
        result = subprocess.run(
            ["lsusb", "-d", f"{VENDOR_ID:04x}:{PRODUCT_ID:04x}", "-v"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            # Look for Extension Unit descriptor with our GUID
            lines = result.stdout.split('\n')
            in_xu = False
            for i, line in enumerate(lines):
                if 'EXTENSION_UNIT' in line or 'Extension Unit' in line:
                    in_xu = True
                if in_xu and 'bUnitID' in line:
                    try:
                        unit_id = int(line.strip().split()[-1])
                        return unit_id
                    except (ValueError, IndexError):
                        pass
                if in_xu and line.strip() == '':
                    in_xu = False
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    return None


def find_mass_storage_mount():
    """Find the mount point of the Paper Shoot camera in mass storage mode."""
    # Method 1: Check /proc/mounts for the camera's USB storage device
    try:
        result = subprocess.run(
            ["lsblk", "-o", "NAME,VENDOR,MODEL,MOUNTPOINT,TRAN", "-J"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            import json
            data = json.loads(result.stdout)
            for dev in data.get("blockdevices", []):
                if dev.get("tran") == "usb":
                    mount = _check_block_device(dev)
                    if mount:
                        return mount
    except (FileNotFoundError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass

    # Method 2: Look for the camera by VID:PID in sysfs and find its block device
    for usb_dev in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            vid = int(open(usb_dev).read().strip(), 16)
            pid_path = os.path.join(os.path.dirname(usb_dev), "idProduct")
            pid = int(open(pid_path).read().strip(), 16)

            if vid == VENDOR_ID and pid == PRODUCT_ID:
                usb_dir = os.path.dirname(usb_dev)
                # Find block device under this USB device
                for block_path in glob.glob(os.path.join(usb_dir, "*/*/block/*/partition")):
                    # Not all cameras have partitions; check for block devices
                    pass

                # Look for sd* devices
                for host_dir in glob.glob(os.path.join(usb_dir, "**/block/sd*"), recursive=True):
                    block_name = os.path.basename(host_dir)
                    # Check partitions (sd*1, sd*2, ...)
                    for part in sorted(glob.glob(f"/dev/{block_name}[0-9]*")):
                        mount = _get_mount_point(part)
                        if mount:
                            return mount
                    # Check the whole device
                    mount = _get_mount_point(f"/dev/{block_name}")
                    if mount:
                        return mount
        except (ValueError, IOError):
            pass

    # Method 3: Check common mount points
    for mount_base in ["/media", "/mnt", "/run/media"]:
        if not os.path.exists(mount_base):
            continue
        for root, dirs, files in os.walk(mount_base):
            # Paper Shoot cameras typically have DCIM folder
            if "DCIM" in dirs:
                return root
            # Don't recurse too deep
            if root.count(os.sep) - mount_base.count(os.sep) > 2:
                break

    return None


def _check_block_device(dev):
    """Recursively check block device tree for Paper Shoot mount point."""
    mount = dev.get("mountpoint") or dev.get("mountpoints", [None])[0]
    if mount and mount != "[SWAP]":
        # Verify this is actually a Paper Shoot camera by checking for DCIM
        if os.path.isdir(os.path.join(mount, "DCIM")):
            return mount

    for child in dev.get("children", []):
        result = _check_block_device(child)
        if result:
            return result
    return None


def _get_mount_point(device):
    """Get mount point for a device from /proc/mounts."""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == device:
                    return parts[1]
    except IOError:
        pass
    return None


# --- UVC Mode ---

def uvc_sync(video_dev, selector=DEFAULT_SELECTOR, unit_id=None, debug=False):
    """Sync time via UVC Extension Unit.

    Args:
        video_dev: Path to /dev/videoX
        selector: Control selector (default: 1)
        unit_id: Extension Unit ID (auto-detected if None)
        debug: Print debug information

    Returns:
        True if sync succeeded, False otherwise
    """
    # Auto-detect unit ID if not specified
    if unit_id is None:
        unit_id = find_xu_unit_id(video_dev)
        if unit_id is None:
            # Common default for simple UVC devices
            unit_id = 3
            if debug:
                print(f"  Could not auto-detect unit ID, using default: {unit_id}")
        elif debug:
            print(f"  Auto-detected Extension Unit ID: {unit_id}")

    # Build time payload
    now = datetime.now()
    payload = build_time_payload(now)

    if debug:
        print(f"  Time: {now.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  dataSet: {' '.join(f'0x{b:X}' for b in payload)}")

    try:
        fd = os.open(video_dev, os.O_RDWR)
    except OSError as e:
        print(f"Error: Cannot open {video_dev}: {e}")
        print("  Try running with sudo or add appropriate udev rules.")
        return False

    try:
        # SET_CUR: Send time data to the camera
        data_buf = (ctypes.c_uint8 * TIME_DATA_SIZE)(*payload)

        query = UvcXuControlQuery()
        query.unit = unit_id
        query.selector = selector
        query.query = UVC_SET_CUR
        query.size = TIME_DATA_SIZE
        query.data = ctypes.cast(data_buf, ctypes.c_void_p)

        try:
            fcntl.ioctl(fd, UVCIOC_CTRL_QUERY, query)
        except OSError as e:
            print(f"Error: SET_CUR failed: {e}")
            if e.errno == 22:  # EINVAL
                print("  The unit ID or selector may be wrong.")
                print("  Try --unit and --selector options, or run: lsusb -d 0603:8611 -v")
            return False

        # GET_CUR: Read back time data to verify
        get_buf = (ctypes.c_uint8 * TIME_DATA_SIZE)()

        query_get = UvcXuControlQuery()
        query_get.unit = unit_id
        query_get.selector = selector
        query_get.query = UVC_GET_CUR
        query_get.size = TIME_DATA_SIZE
        query_get.data = ctypes.cast(get_buf, ctypes.c_void_p)

        try:
            fcntl.ioctl(fd, UVCIOC_CTRL_QUERY, query_get)
        except OSError as e:
            print(f"Warning: GET_CUR (verification) failed: {e}")
            print("  Time was sent but could not be verified.")
            return True  # SET may have still worked

        get_data = bytes(get_buf)

        if debug:
            print(f"  dataGet: {' '.join(f'0x{b:X}' for b in get_data)}")

        # Compare bytes 1-7 (skip byte 0 which is always 0x00)
        if payload[1:] == get_data[1:]:
            print("OK")
            return True
        else:
            print("NG")
            if debug:
                print(f"  Mismatch!")
                print(f"    Sent: {payload[1:].hex()}")
                print(f"    Got:  {get_data[1:].hex()}")
            return False

    finally:
        os.close(fd)


# --- Mass Storage Mode ---

def mass_storage_sync(mount_point, debug=False):
    """Sync time by writing update_time.txt to the camera's storage.

    Args:
        mount_point: Mount point of the camera
        debug: Print debug information

    Returns:
        True if sync succeeded, False otherwise
    """
    now = datetime.now()
    time_str = build_mass_storage_time_string(now)
    file_path = os.path.join(mount_point, "update_time.txt")

    if debug:
        print(f"  Time: {now.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"  Writing to: {file_path}")
        print(f"  Content: {time_str}")

    try:
        with open(file_path, "w") as f:
            f.write(time_str)

        # Sync to ensure the file is written to the SD card
        os.sync()

        print("OK")
        return True

    except OSError as e:
        print(f"Error: Cannot write to {file_path}: {e}")
        return False


# --- Main ---

def main():
    parser = argparse.ArgumentParser(
        description="Paper Shoot Camera Time Sync for Linux",
        epilog=(
            "The camera can be connected in two modes:\n"
            "  - UVC mode (webcam): appears as /dev/videoX\n"
            "  - Mass storage mode: appears as a mounted drive\n"
            "\n"
            "The tool auto-detects the mode and syncs the system time."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="Print debug information"
    )
    parser.add_argument(
        "--selector", type=int, default=DEFAULT_SELECTOR,
        help=f"UVC control selector ID (default: {DEFAULT_SELECTOR})"
    )
    parser.add_argument(
        "--unit", type=int, default=None,
        help="UVC Extension Unit ID (auto-detected from USB descriptors if not specified)"
    )
    parser.add_argument(
        "--mode", choices=["auto", "uvc", "storage"], default="auto",
        help="Force a specific sync mode (default: auto-detect)"
    )
    parser.add_argument(
        "--device", type=str, default=None,
        help="Specify video device path (e.g. /dev/video0) or mount point"
    )

    args = parser.parse_args()

    print("Paper Shoot Camera Time Sync")
    print("=" * 35)

    # Try UVC mode
    if args.mode in ("auto", "uvc"):
        if args.device and args.device.startswith("/dev/video"):
            video_devices = [args.device]
        else:
            if args.debug:
                print("\nSearching for Paper Shoot camera (UVC mode)...")
                print(f"  VID:PID = {VENDOR_ID:04x}:{PRODUCT_ID:04x}")
            video_devices = find_video_devices()

        if video_devices:
            dev = video_devices[0]
            print(f"\nFound camera (UVC): {dev}")

            if len(video_devices) > 1 and args.debug:
                print(f"  (also found: {', '.join(video_devices[1:])})")

            success = uvc_sync(
                dev,
                selector=args.selector,
                unit_id=args.unit,
                debug=args.debug
            )
            sys.exit(0 if success else 1)

        elif args.mode == "uvc":
            print("\nError: No Paper Shoot camera found in UVC mode.")
            print("  Make sure the camera is connected and in video/webcam mode.")
            sys.exit(1)

        elif args.debug:
            print("  Not found in UVC mode.")

    # Try Mass Storage mode
    if args.mode in ("auto", "storage"):
        if args.device and not args.device.startswith("/dev/video"):
            mount_point = args.device
        else:
            if args.debug:
                print("\nSearching for Paper Shoot camera (mass storage mode)...")
            mount_point = find_mass_storage_mount()

        if mount_point:
            print(f"\nFound camera (storage): {mount_point}")
            success = mass_storage_sync(mount_point, debug=args.debug)
            sys.exit(0 if success else 1)

        elif args.mode == "storage":
            print("\nError: No Paper Shoot camera found in mass storage mode.")
            print("  Make sure the camera is connected and mounted.")
            sys.exit(1)

        elif args.debug:
            print("  Not found in mass storage mode.")

    # Nothing found
    print("\nError: No Paper Shoot camera found.")
    print()
    print("Make sure the camera is:")
    print("  1. Connected via USB")
    print("  2. Turned on")
    print("  3. In either webcam/video mode or storage mode")
    print()
    print("Troubleshooting:")
    print(f"  - Check USB connection: lsusb | grep {VENDOR_ID:04x}:{PRODUCT_ID:04x}")
    print("  - For UVC mode:     ls /dev/video*")
    print("  - For storage mode: lsblk")
    print("  - Try running with --debug for more info")
    sys.exit(1)


if __name__ == "__main__":
    main()
