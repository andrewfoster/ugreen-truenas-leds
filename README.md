# ugreen-truenas-leds

A single-file, zero-dependency Python daemon that controls the front-panel LEDs on **UGREEN NASync** hardware (DXP2800 / DXP4800 / DXP4800 Plus / DXP6800 Pro / DXP8800 Plus) running **TrueNAS SCALE**.

## Why?

When you replace UGOS with TrueNAS SCALE, the front-panel LED microcontroller stays stuck in its default **left-to-right boot sweep animation** forever because nothing talks to it over I²C.

Most existing solutions compile an out-of-tree kernel module (`led-ugreen`), which requires DKMS or recompiling after every TrueNAS OS update. This script talks directly to the LED MCU at I²C address `0x3a` on the Intel SMBus (`i2c_i801`) using TrueNAS's built-in `i2c-dev` kernel module and Python's standard library (`ctypes` + `fcntl.ioctl`).

- **Zero external dependencies** (pure Python 3 standard library)
- **No kernel modules to compile** — survives TrueNAS SCALE updates cleanly
- **Minimal I²C bus traffic** — caches LED state and uses the MCU's native hardware blink mode

## LED Behavior

| LED | Condition | State |
| --- | --- | --- |
| **Power** | Running | Solid white |
| **Network** | Any physical `en*` NIC has carrier | Solid white (off when link down) |
| **Disk 1–N** | Empty bay | Off |
| **Disk 1–N** | Healthy, idle | Solid white |
| **Disk 1–N** | Healthy, active I/O | Blinking white (`150ms` on/off, disable with `--no-blink`) |
| **Disk 1–N** | ZFS vdev `DEGRADED` / `FAULTED` / `OFFLINE` / `UNAVAIL` / `REMOVED` | Blinking red (`400ms` on/off) |

## Quick Install on TrueNAS SCALE

1. **Download the script to a persistent ZFS pool** (replace `tank` with your pool name):

   ```sh
   sudo mkdir -p /mnt/tank/scripts
   sudo curl -fsSL https://raw.githubusercontent.com/andrewfoster/ugreen-truenas-leds/main/ugreen-leds.py \
     -o /mnt/tank/scripts/ugreen-leds.py
   sudo chmod 0755 /mnt/tank/scripts/ugreen-leds.py
   ```

2. **Start it immediately** (set `--bays` to match your NAS: `2`, `4`, `6`, or `8`):

   ```sh
   sudo /usr/bin/python3 /mnt/tank/scripts/ugreen-leds.py ensure --bays 8
   ```

3. **Verify LED status**:

   ```sh
   sudo /usr/bin/python3 /mnt/tank/scripts/ugreen-leds.py status --bays 8
   ```

4. **Make it survive reboots and TrueNAS upgrades**:
   In the TrueNAS Web UI, go to **System → Advanced Settings → Init/Shutdown Scripts → Add**:
   - **Description:** `UGREEN front-panel LED controller`
   - **Type:** `Command`
   - **Command:** `/usr/bin/python3 /mnt/tank/scripts/ugreen-leds.py ensure --bays 8`
   - **When:** `Post Init`
   - **Enabled:** Checked

   (Or via CLI with `midclt`:)
   ```sh
   sudo midclt call initshutdownscript.create '{"type":"COMMAND","command":"/usr/bin/python3 /mnt/tank/scripts/ugreen-leds.py ensure --bays 8","when":"POSTINIT","enabled":true,"timeout":30,"comment":"UGREEN front-panel LED controller"}'
   ```

## CLI Options

```text
ugreen-leds.py status [--bays 1..8]
ugreen-leds.py ensure [--brightness 1..255] [--bays 1..8] [--no-blink]
ugreen-leds.py run    [--brightness 1..255] [--bays 1..8] [--no-blink] [--poll-interval 0.5] [--zpool-interval 10.0]
```

- `--brightness`: LED brightness from `1` to `255` (default `128`).
- `--bays`: Number of drive bays (`1`–`8`, default `8`).
- `--no-blink`: Keep healthy drive LEDs solid white instead of blinking on disk I/O.

## How It Works

1. `ensure` loads `i2c-dev` (`modprobe i2c-dev`), writes a runtime unit to `/run/systemd/system/ugreen-leds.service`, and starts it via `systemctl`. Because nothing is written to the read-only root filesystem, TrueNAS updates never break it.
2. `run` finds the `SMBus I801 adapter` under `/sys/class/i2c-dev/`, opens `/dev/i2c-N` at address `0x3a`, and maps SATA ports `ata1`–`ataN` from `/sys/block/sd*` to `disk1`–`diskN`.
3. Every `0.5s` it checks `/sys/block/sd*/stat` and `/sys/class/net/en*/carrier`, and every `10s` it checks `zpool status -L -P` for unhealthy vdevs. Commands are only sent over I²C when an LED's desired state changes.

## Credits

The UGREEN I²C `0x3a` LED protocol was reverse-engineered and documented by [miskcoo/ugreen_leds_controller](https://github.com/miskcoo/ugreen_leds_controller).

## License

MIT — see [LICENSE](LICENSE).
