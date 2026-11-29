#!/usr/bin/env python3
"""Zero-dependency userspace front-panel LED controller for UGREEN NASync on TrueNAS SCALE.

Communicates directly with the front-panel LED MCU at I2C address 0x3a on the
Intel SMBus I801 adapter via Linux i2c-dev — no out-of-tree kernel modules,
no DKMS, and nothing to recompile across TrueNAS OS updates.

Protocol reference: https://github.com/miskcoo/ugreen_leds_controller

Subcommands:
  status   Print current MCU LED states.
  run      Run the foreground LED daemon (Power, Network, Disks 1..N).
  ensure   Load i2c-dev and start/restart the ugreen-leds systemd service.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import glob
import logging
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

I2C_SLAVE = 0x0703
I2C_SMBUS = 0x0720
I2C_SMBUS_WRITE = 0
I2C_SMBUS_READ = 1
I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_I2C_BLOCK_DATA = 8

UGREEN_I2C_ADDR = 0x3A
MAX_RETRIES = 5

LED_POWER = 0
LED_NETDEV = 1
LED_DISKS = tuple(range(2, 10))  # disk1..disk8 -> IDs 2..9

LED_NAMES = (
    "power",
    "netdev",
    "disk1",
    "disk2",
    "disk3",
    "disk4",
    "disk5",
    "disk6",
    "disk7",
    "disk8",
)

MODE_OFF = 0
MODE_ON = 1
MODE_BLINK = 2
MODE_BREATH = 3
MODE_NAMES = {MODE_OFF: "off", MODE_ON: "on", MODE_BLINK: "blink", MODE_BREATH: "breath"}

CMD_BRIGHTNESS = 0x01
CMD_RGB = 0x02
CMD_ONOFF = 0x03
CMD_BLINK = 0x04
CMD_BREATH = 0x05

WHITE = (255, 255, 255)
RED = (255, 0, 0)
DEFAULT_BRIGHTNESS = 128

UNIT_NAME = "ugreen-leds.service"
RUNTIME_UNIT_PATH = Path("/run/systemd/system") / UNIT_NAME

LOG = logging.getLogger("ugreen-leds")


class SmbusData(ctypes.Union):
    _fields_ = [
        ("byte", ctypes.c_uint8),
        ("word", ctypes.c_uint16),
        ("block", ctypes.c_uint8 * 34),
    ]


class SmbusIoctlData(ctypes.Structure):
    _fields_ = [
        ("read_write", ctypes.c_uint8),
        ("command", ctypes.c_uint8),
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(SmbusData)),
    ]


@dataclass(frozen=True)
class LedTarget:
    mode: int
    brightness: int = DEFAULT_BRIGHTNESS
    rgb: tuple[int, int, int] = WHITE
    t_on: int = 0
    t_off: int = 0


def ensure_i2c_dev() -> None:
    if not Path("/sys/class/i2c-dev").exists():
        subprocess.run(["modprobe", "i2c-dev"], check=True)


def find_smbus_i2c_dev() -> str:
    ensure_i2c_dev()
    for dev_dir in sorted(Path("/sys/class/i2c-dev").glob("i2c-*")):
        name_file = dev_dir / "device" / "name"
        try:
            name = name_file.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if name.startswith("SMBus I801 adapter"):
            return f"/dev/{dev_dir.name}"
    raise RuntimeError("SMBus I801 adapter not found under /sys/class/i2c-dev")


class UgreenLedController:
    def __init__(self, i2c_path: str | None = None, addr: int = UGREEN_I2C_ADDR) -> None:
        self.i2c_path = i2c_path or find_smbus_i2c_dev()
        self.addr = addr
        self.fd = os.open(self.i2c_path, os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE, self.addr)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self) -> UgreenLedController:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _read_block(self, cmd: int, size: int) -> bytes:
        sd = SmbusData()
        sd.block[0] = size
        req = SmbusIoctlData(I2C_SMBUS_READ, cmd, I2C_SMBUS_I2C_BLOCK_DATA, ctypes.pointer(sd))
        fcntl.ioctl(self.fd, I2C_SMBUS, req)
        return bytes(sd.block[1 : size + 1])

    def _write_block(self, cmd: int, payload: bytes) -> None:
        sd = SmbusData()
        sd.block[0] = len(payload)
        for i, b in enumerate(payload):
            sd.block[i + 1] = b
        req = SmbusIoctlData(I2C_SMBUS_WRITE, cmd, I2C_SMBUS_I2C_BLOCK_DATA, ctypes.pointer(sd))
        fcntl.ioctl(self.fd, I2C_SMBUS, req)

    def _read_byte(self, cmd: int) -> int:
        sd = SmbusData()
        req = SmbusIoctlData(I2C_SMBUS_READ, cmd, I2C_SMBUS_BYTE_DATA, ctypes.pointer(sd))
        fcntl.ioctl(self.fd, I2C_SMBUS, req)
        return int(sd.byte)

    def get_status(self, led_id: int) -> dict[str, object] | None:
        for attempt in range(MAX_RETRIES):
            time.sleep(0.008 if attempt == 0 else 0.003)
            try:
                raw = self._read_block(0x81 + led_id, 0x0B)
            except OSError:
                continue
            if len(raw) != 0x0B:
                continue
            expected = sum(raw[:-2])
            actual = (raw[-2] << 8) | raw[-1]
            if expected == 0 or expected != actual:
                continue
            mode = raw[0]
            if mode not in MODE_NAMES:
                continue
            t_total = (raw[5] << 8) | raw[6]
            t_on = (raw[7] << 8) | raw[8]
            return {
                "id": led_id,
                "name": LED_NAMES[led_id],
                "mode": MODE_NAMES[mode],
                "brightness": raw[1],
                "rgb": (raw[2], raw[3], raw[4]),
                "t_on": t_on,
                "t_off": max(0, t_total - t_on),
            }
        return None

    def _send_cmd(self, led_id: int, command: int, params: tuple[int, ...] = ()) -> bool:
        p = list(params[:4]) + [0] * (4 - len(params[:4]))
        body = [0x00, 0xA0, 0x01, 0x00, 0x00, command, p[0], p[1], p[2], p[3]]
        cksum = sum(body)
        body.append((cksum >> 8) & 0xFF)
        body.append(cksum & 0xFF)
        body[0] = led_id
        payload = bytes(body)

        for attempt in range(MAX_RETRIES):
            time.sleep(0.001 if attempt == 0 else 0.003)
            try:
                self._write_block(led_id, payload)
                time.sleep(0.002)
                if self._read_byte(0x80) == 1:
                    return True
            except OSError:
                continue
        return False

    def apply(self, led_id: int, target: LedTarget) -> bool:
        if target.mode == MODE_OFF:
            return self._send_cmd(led_id, CMD_ONOFF, (0,))

        ok = True
        ok &= self._send_cmd(led_id, CMD_RGB, target.rgb)
        ok &= self._send_cmd(led_id, CMD_BRIGHTNESS, (target.brightness,))
        if target.mode == MODE_ON:
            ok &= self._send_cmd(led_id, CMD_ONOFF, (1,))
        elif target.mode in (MODE_BLINK, MODE_BREATH):
            t_total = min(0xFFFF, target.t_on + target.t_off)
            t_on = min(0xFFFF, target.t_on)
            cmd = CMD_BLINK if target.mode == MODE_BLINK else CMD_BREATH
            ok &= self._send_cmd(
                led_id,
                cmd,
                ((t_total >> 8) & 0xFF, t_total & 0xFF, (t_on >> 8) & 0xFF, t_on & 0xFF),
            )
        return ok


def detect_ata_disks(bays: int) -> dict[int, str]:
    """Map physical bay 1..bays (ata1..ataN) -> block device name (e.g. 'sda')."""
    mapping: dict[int, str] = {}
    for entry in sorted(glob.glob("/sys/block/sd*")):
        dev = os.path.basename(entry)
        try:
            real = os.path.realpath(entry)
        except OSError:
            continue
        m = re.search(r"/ata(\d+)/", real)
        if m:
            bay = int(m.group(1))
            if 1 <= bay <= bays:
                mapping[bay] = dev
    return mapping


def read_disk_io_counters(devs: dict[int, str]) -> dict[str, int]:
    """Read total completed reads + writes per block device."""
    counters: dict[str, int] = {}
    for dev in devs.values():
        try:
            fields = Path(f"/sys/block/{dev}/stat").read_text(encoding="utf-8").split()
            counters[dev] = int(fields[0]) + int(fields[4])
        except (OSError, ValueError, IndexError):
            continue
    return counters


def detect_unhealthy_zfs_disks() -> set[str]:
    """Return block device names (e.g. 'sda') whose ZFS vdev state is not ONLINE."""
    unhealthy: set[str] = set()
    try:
        out = subprocess.check_output(
            ["zpool", "status", "-L", "-P"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return unhealthy

    bad_states = {"DEGRADED", "FAULTED", "OFFLINE", "UNAVAIL", "REMOVED"}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("/dev/"):
            state = parts[1].upper()
            if state in bad_states:
                dev = os.path.basename(parts[0])
                dev = re.sub(r"p?\d+$", "", dev)
                unhealthy.add(dev)
    return unhealthy


def physical_nic_up() -> bool:
    """Return True if any physical Ethernet NIC (en*) has carrier=1."""
    for nic_dir in Path("/sys/class/net").glob("en*"):
        try:
            if (nic_dir / "carrier").read_text(encoding="utf-8").strip() == "1":
                return True
        except OSError:
            continue
    return False


def run_daemon(
    brightness: int,
    bays: int,
    blink_io: bool,
    poll_interval: float,
    zpool_interval: float,
) -> int:
    stop = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop
        LOG.info("Received signal %s, shutting down", signum)
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    with UgreenLedController() as ctrl:
        LOG.info("Connected to UGREEN LED MCU on %s (0x%02x)", ctrl.i2c_path, ctrl.addr)
        applied: dict[int, LedTarget] = {}
        prev_io: dict[str, int] = {}
        last_active_ts: dict[str, float] = {}
        unhealthy_disks: set[str] = set()
        last_zpool_check = 0.0

        while not stop:
            now = time.monotonic()

            if now - last_zpool_check >= zpool_interval:
                unhealthy_disks = detect_unhealthy_zfs_disks()
                last_zpool_check = now

            ata_disks = detect_ata_disks(bays)
            if blink_io:
                io_now = read_disk_io_counters(ata_disks)
                for dev, count in io_now.items():
                    if dev in prev_io and count != prev_io[dev]:
                        last_active_ts[dev] = now
                prev_io = io_now

            desired: dict[int, LedTarget] = {
                LED_POWER: LedTarget(MODE_ON, brightness=brightness, rgb=WHITE),
                LED_NETDEV: (
                    LedTarget(MODE_ON, brightness=brightness, rgb=WHITE)
                    if physical_nic_up()
                    else LedTarget(MODE_OFF)
                ),
            }

            for bay in range(1, bays + 1):
                led_id = LED_DISKS[bay - 1]
                dev = ata_disks.get(bay)
                if not dev:
                    desired[led_id] = LedTarget(MODE_OFF)
                elif dev in unhealthy_disks:
                    desired[led_id] = LedTarget(
                        MODE_BLINK, brightness=brightness, rgb=RED, t_on=400, t_off=400
                    )
                elif blink_io and now - last_active_ts.get(dev, 0.0) < 1.5:
                    desired[led_id] = LedTarget(
                        MODE_BLINK, brightness=brightness, rgb=WHITE, t_on=150, t_off=150
                    )
                else:
                    desired[led_id] = LedTarget(MODE_ON, brightness=brightness, rgb=WHITE)

            for led_id, target in desired.items():
                if applied.get(led_id) != target:
                    if ctrl.apply(led_id, target):
                        applied[led_id] = target
                    else:
                        LOG.warning("Failed to update LED %s (%d)", LED_NAMES[led_id], led_id)

            time.sleep(poll_interval)

    return 0


def cmd_status(bays: int) -> int:
    with UgreenLedController() as ctrl:
        print(f"MCU: {ctrl.i2c_path} @ 0x{ctrl.addr:02x}")
        for led_id in range(2 + bays):
            st = ctrl.get_status(led_id)
            if not st:
                print(f"  {LED_NAMES[led_id]:6s}: unavailable")
            else:
                extra = ""
                if st["mode"] in ("blink", "breath"):
                    extra = f" (on={st['t_on']}ms off={st['t_off']}ms)"
                print(
                    f"  {st['name']:6s}: {st['mode']:6s} bri={st['brightness']:3d} "
                    f"rgb={st['rgb']}{extra}"
                )
    return 0


def cmd_ensure(brightness: int, bays: int, blink_io: bool) -> int:
    ensure_i2c_dev()
    script_path = Path(__file__).resolve()
    extra_flags = "" if blink_io else " --no-blink"
    unit_content = f"""[Unit]
Description=UGREEN NASync front-panel LED controller
After=local-fs.target zfs-import.target network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {script_path} run --brightness {brightness} --bays {bays}{extra_flags}
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
"""
    RUNTIME_UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    RUNTIME_UNIT_PATH.write_text(unit_content, encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "restart", UNIT_NAME], check=True)
    LOG.info("Started %s", UNIT_NAME)
    return 0


def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--brightness",
        type=int,
        default=DEFAULT_BRIGHTNESS,
        help="LED brightness 1-255 (default: 128)",
    )
    p.add_argument(
        "--bays",
        type=int,
        default=8,
        choices=range(1, 9),
        metavar="1..8",
        help="Number of drive bays on your NAS (default: 8)",
    )
    p.add_argument(
        "--no-blink",
        action="store_true",
        help="Keep healthy drive LEDs solid white instead of blinking on disk I/O",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Userspace front-panel LED controller for UGREEN NASync on TrueNAS SCALE"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Show current LED status from the MCU")
    p_status.add_argument("--bays", type=int, default=8, choices=range(1, 9), metavar="1..8")

    p_run = sub.add_parser("run", help="Run the LED monitoring daemon in the foreground")
    _add_common_args(p_run)
    p_run.add_argument("--poll-interval", type=float, default=0.5)
    p_run.add_argument("--zpool-interval", type=float, default=10.0)

    p_ensure = sub.add_parser("ensure", help="Load i2c-dev and start/restart systemd service")
    _add_common_args(p_ensure)

    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.cmd == "status":
        return cmd_status(args.bays)
    if args.cmd == "run":
        return run_daemon(
            args.brightness,
            args.bays,
            not args.no_blink,
            args.poll_interval,
            args.zpool_interval,
        )
    if args.cmd == "ensure":
        return cmd_ensure(args.brightness, args.bays, not args.no_blink)
    return 1


if __name__ == "__main__":
    sys.exit(main())
