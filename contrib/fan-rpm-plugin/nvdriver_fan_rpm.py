#!/usr/bin/env python3
"""
nvdriver Cooling Fan RPM Display & Motherboard Telemetry Bridge Plugin.

Displays live cooling fan speed (RPM / %) for GPUs driven by `nvidia_rs.ko`
(`nvdriver`), including passive datacenter GPUs without an onboard fan
(e.g. Tesla V100 / P100) cooled by a motherboard fan controlled via IPMI BMC
(such as Supermicro X9/X10/X11/X12 with `v100-fancontrol.py`) or Linux
motherboard Super-I/O `hwmon` sensors.

Modes:
  --once        One-shot display of GPU telemetry and cooling fan RPM (default)
  --watch [S]   Live terminal monitor refreshing every S seconds (default: 2.0)
  --json        Machine-readable JSON output (Waybar/Polybar/scripts)
  --all-fans    Include every detected motherboard/IPMI fan sensor in output
  --daemon      Periodically publish motherboard fan RPM/duty into nvdriver's
                /sys/class/hwmon/hwmon*/ext_fan_rpm & ext_fan_pct so lm-sensors,
                btop, nvtop, and Prometheus node_exporter show fan1_input/pwm1.
"""

from __future__ import annotations

import argparse
import dataclasses
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Iterable, List, Optional, Sequence


HWMON_ROOT_DEFAULT = "/sys/class/hwmon"
IPMI_SDR_RPM_RE = re.compile(r"(\d+)\s*RPM\b", re.IGNORECASE)

BMC_FAN_MODES = {
    0x00: "Standard",
    0x01: "Full",
    0x02: "Optimal",
    0x04: "HeavyIO",
}


@dataclasses.dataclass
class FanReading:
    source: str
    name: str
    rpm: Optional[int]
    duty_pct: Optional[int] = None
    status: str = "ok"
    chip: Optional[str] = None
    label: Optional[str] = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class GpuTelemetry:
    hwmon_path: str
    pci_bdf: Optional[str] = None
    temp_c: Optional[float] = None
    power_w: Optional[float] = None
    volt_mv: Optional[int] = None
    gpc_mhz: Optional[int] = None
    mem_mhz: Optional[int] = None
    gpu_util_pct: Optional[int] = None
    mem_util_pct: Optional[int] = None
    pstate: Optional[str] = None
    fan_rpm: Optional[int] = None
    fan_pwm: Optional[int] = None

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _read_int(path: str) -> Optional[int]:
    txt = _read_text(path)
    if txt is None:
        return None
    try:
        return int(txt)
    except ValueError:
        return None


def _write_text(path: str, value: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(value)
        return True
    except OSError:
        return False


def parse_ipmi_sdr_fans(output: str) -> List[FanReading]:
    """Parse `ipmitool sdr type Fan` lines into FanReading entries.

    Example Supermicro X9DAX-HFT output:
      FAN1             | 41h | ok  | 29.1 | 1650 RPM
      FAN3             | 43h | ns  | 29.3 | No Reading
    """
    readings: List[FanReading] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "|" not in line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 5:
            continue
        name = parts[0]
        status = parts[2].lower()
        reading_str = parts[4]
        match = IPMI_SDR_RPM_RE.search(reading_str)
        rpm = int(match.group(1)) if match else None
        readings.append(
            FanReading(
                source="ipmi",
                name=name,
                rpm=rpm,
                status=status,
                chip="ipmi-bmc",
                label=name,
            )
        )
    return readings


def read_ipmi_fans(ipmitool: Optional[str] = None, timeout: float = 5.0) -> List[FanReading]:
    """Query all motherboard fan sensors via `ipmitool sdr type Fan`."""
    exe = ipmitool or shutil.which("ipmitool") or "/usr/bin/ipmitool"
    if not os.path.exists(exe):
        return []
    try:
        res = subprocess.run(
            [exe, "sdr", "type", "Fan"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return parse_ipmi_sdr_fans(res.stdout)


def read_ipmi_bmc_fan_mode(ipmitool: Optional[str] = None, timeout: float = 3.0) -> Optional[str]:
    """Read Supermicro IPMI BMC fan mode (`raw 0x30 0x45 0x00`), if supported."""
    exe = ipmitool or shutil.which("ipmitool") or "/usr/bin/ipmitool"
    if not os.path.exists(exe):
        return None
    try:
        res = subprocess.run(
            [exe, "raw", "0x30", "0x45", "0x00"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    tokens = res.stdout.strip().split()
    if not tokens:
        return None
    try:
        code = int(tokens[0], 16)
    except ValueError:
        return None
    return BMC_FAN_MODES.get(code, f"0x{code:02x}")


def read_motherboard_hwmon_fans(
    hwmon_root: str = HWMON_ROOT_DEFAULT,
    chip_filter: Optional[str] = None,
) -> List[FanReading]:
    """Scan non-nvdriver Linux `/sys/class/hwmon/hwmon*/fan*_input` sensors."""
    readings: List[FanReading] = []
    chip_needle = chip_filter.lower() if chip_filter else None
    for hwdir in sorted(glob.glob(os.path.join(hwmon_root, "hwmon*"))):
        chip = _read_text(os.path.join(hwdir, "name")) or os.path.basename(hwdir)
        if chip.lower() == "nvdriver":
            continue
        if chip_needle and chip_needle not in chip.lower():
            continue
        for fan_input in sorted(glob.glob(os.path.join(hwdir, "fan*_input"))):
            base = os.path.basename(fan_input)  # e.g. fan1_input
            channel = base[: -len("_input")]  # e.g. fan1
            idx = channel[3:]  # e.g. "1"
            rpm = _read_int(fan_input)
            label = _read_text(os.path.join(hwdir, f"{channel}_label"))
            pwm_raw = _read_int(os.path.join(hwdir, f"pwm{idx}"))
            duty_pct = (
                int((pwm_raw * 100 + 127) / 255)
                if pwm_raw is not None and 0 <= pwm_raw <= 255
                else None
            )
            readings.append(
                FanReading(
                    source="hwmon",
                    name=channel,
                    rpm=rpm,
                    duty_pct=duty_pct,
                    status="ok" if rpm is not None else "no_reading",
                    chip=chip,
                    label=label or channel,
                )
            )
    return readings


def _resolve_pci_bdf(hwdir: str) -> Optional[str]:
    dev_link = os.path.join(hwdir, "device")
    if os.path.islink(dev_link):
        target = os.path.realpath(dev_link)
        return os.path.basename(target)
    return None


def read_nvdriver_gpus(
    hwmon_root: str = HWMON_ROOT_DEFAULT,
    pci_bdf: Optional[str] = None,
) -> List[GpuTelemetry]:
    """Read live GPU telemetry from every `nvdriver` `/sys/class/hwmon` node."""
    gpus: List[GpuTelemetry] = []
    bdf_needle = pci_bdf.lower() if pci_bdf else None
    for hwdir in sorted(glob.glob(os.path.join(hwmon_root, "hwmon*"))):
        name = _read_text(os.path.join(hwdir, "name"))
        if name != "nvdriver":
            continue
        bdf = _resolve_pci_bdf(hwdir)
        if bdf_needle and (not bdf or bdf_needle not in bdf.lower()):
            continue
        temp_mc = _read_int(os.path.join(hwdir, "temp1_input"))
        power_uw = _read_int(os.path.join(hwdir, "power1_average"))
        gpus.append(
            GpuTelemetry(
                hwmon_path=hwdir,
                pci_bdf=bdf,
                temp_c=(temp_mc / 1000.0) if temp_mc is not None else None,
                power_w=(power_uw / 1_000_000.0) if power_uw is not None else None,
                volt_mv=_read_int(os.path.join(hwdir, "in0_input")),
                gpc_mhz=_read_int(os.path.join(hwdir, "gpc_clock_mhz")),
                mem_mhz=_read_int(os.path.join(hwdir, "mem_clock_mhz")),
                gpu_util_pct=_read_int(os.path.join(hwdir, "gpu_util_pct")),
                mem_util_pct=_read_int(os.path.join(hwdir, "mem_util_pct")),
                pstate=_read_text(os.path.join(hwdir, "pstate")),
                fan_rpm=_read_int(os.path.join(hwdir, "fan1_input")),
                fan_pwm=_read_int(os.path.join(hwdir, "pwm1")),
            )
        )
    return gpus


def sanitize_reading(reading: FanReading, max_valid_rpm: int = 10000) -> FanReading:
    """Discard out-of-range tachometer glitch spikes consistently for CLI & daemon."""
    if reading.rpm is not None and (reading.rpm < 0 or reading.rpm > max_valid_rpm):
        return dataclasses.replace(reading, rpm=None, duty_pct=None, status="glitch")
    return reading


def select_fan(
    readings: Sequence[FanReading],
    sensor_priority: Sequence[str] = (),
    max_valid_rpm: int = 10000,
) -> Optional[FanReading]:
    """Select the primary cooling fan reading using an optional priority list.

    Readings above `max_valid_rpm` (e.g. 3-pin tachometer glitches like 19125 RPM
    on Supermicro BMC) are sanitized to `rpm=None, status="glitch"` and ignored
    when selecting a live reading.
    """
    if not readings:
        return None

    cleaned = [sanitize_reading(r, max_valid_rpm=max_valid_rpm) for r in readings]

    def _is_valid(r: FanReading) -> bool:
        return r.rpm is not None

    if sensor_priority:
        fallback_match: Optional[FanReading] = None
        for wanted in sensor_priority:
            w = wanted.strip().lower()
            if not w or w == "auto":
                continue
            for r in cleaned:
                candidates = {r.name.lower()}
                if r.label:
                    candidates.add(r.label.lower())
                if r.chip:
                    candidates.add(f"{r.chip.lower()}:{r.name.lower()}")
                if w in candidates:
                    if _is_valid(r):
                        return r
                    if fallback_match is None:
                        fallback_match = r
        if fallback_match is not None:
            return fallback_match

    for r in cleaned:
        if _is_valid(r) and r.rpm and r.rpm > 0:
            return r
    for r in cleaned:
        if _is_valid(r):
            return r
    return cleaned[0]


def compute_duty_pct(reading: FanReading, max_rpm: Optional[int] = None) -> Optional[int]:
    """Return sensor duty % directly if known, or estimate from `max_rpm`."""
    if reading.duty_pct is not None:
        return max(0, min(100, reading.duty_pct))
    if max_rpm and max_rpm > 0 and reading.rpm is not None:
        return max(0, min(100, int(round(reading.rpm * 100.0 / max_rpm))))
    return None


def publish_to_nvdriver(
    gpus: Iterable[GpuTelemetry],
    rpm: Optional[int],
    duty_pct: Optional[int] = None,
) -> int:
    """Write motherboard fan RPM (and optional duty %) into nvdriver's sysfs feed.

    Returns the number of `nvdriver` hwmon nodes successfully updated.
    """
    updated = 0
    for gpu in gpus:
        ok = False
        if rpm is not None:
            if _write_text(os.path.join(gpu.hwmon_path, "ext_fan_rpm"), f"{rpm}\n"):
                ok = True
        if duty_pct is not None:
            if _write_text(os.path.join(gpu.hwmon_path, "ext_fan_pct"), f"{duty_pct}\n"):
                ok = True
        if ok:
            updated += 1
    return updated


def clear_nvdriver_ext_fan(gpus: Iterable[GpuTelemetry]) -> None:
    """Clear external fan overrides (`-1`) so stale values are never left behind."""
    for gpu in gpus:
        _write_text(os.path.join(gpu.hwmon_path, "ext_fan_rpm"), "-1\n")
        _write_text(os.path.join(gpu.hwmon_path, "ext_fan_pct"), "-1\n")


def collect_readings(
    source: str,
    hwmon_root: str = HWMON_ROOT_DEFAULT,
    chip_filter: Optional[str] = None,
    ipmitool: Optional[str] = None,
    gpus: Sequence[GpuTelemetry] = (),
) -> List[FanReading]:
    """Collect cooling fan readings from the requested source (`auto|ipmi|hwmon|nvdriver`)."""
    if source == "ipmi":
        return read_ipmi_fans(ipmitool=ipmitool)
    if source == "hwmon":
        return read_motherboard_hwmon_fans(hwmon_root=hwmon_root, chip_filter=chip_filter)
    if source == "nvdriver":
        out: List[FanReading] = []
        for idx, g in enumerate(gpus):
            duty = (
                int((g.fan_pwm * 100 + 127) / 255)
                if g.fan_pwm is not None and 0 <= g.fan_pwm <= 255
                else None
            )
            out.append(
                FanReading(
                    source="nvdriver",
                    name=f"gpu{idx}_fan1",
                    rpm=g.fan_rpm,
                    duty_pct=duty,
                    status="ok" if g.fan_rpm is not None else "no_reading",
                    chip="nvdriver",
                    label=g.pci_bdf or f"GPU {idx}",
                )
            )
        return out

    # source == "auto": prefer live motherboard hwmon, then IPMI BMC, then native nvdriver
    hwmon_fans = read_motherboard_hwmon_fans(hwmon_root=hwmon_root, chip_filter=chip_filter)
    if any(r.rpm is not None for r in hwmon_fans):
        return hwmon_fans
    ipmi_fans = read_ipmi_fans(ipmitool=ipmitool)
    if ipmi_fans:
        return ipmi_fans
    return collect_readings("nvdriver", hwmon_root=hwmon_root, gpus=gpus)


def format_report(
    gpus: Sequence[GpuTelemetry],
    selected: Optional[FanReading],
    all_fans: Sequence[FanReading],
    bmc_mode: Optional[str] = None,
    max_rpm: Optional[int] = None,
    show_all_fans: bool = False,
) -> str:
    lines: List[str] = []
    if gpus:
        for idx, g in enumerate(gpus):
            bdf = g.pci_bdf or os.path.basename(g.hwmon_path)
            temp_s = f"{g.temp_c:.1f}C" if g.temp_c is not None else "N/A"
            pwr_s = f"{g.power_w:.1f}W" if g.power_w is not None else "N/A"
            clk_s = f"{g.gpc_mhz}MHz" if g.gpc_mhz is not None else "N/A"
            util_s = f"{g.gpu_util_pct}%" if g.gpu_util_pct is not None else "N/A"
            lines.append(
                f"GPU{idx} [{bdf}] temp={temp_s} power={pwr_s} gpc={clk_s} util={util_s}"
            )
    else:
        lines.append("GPU: nvdriver hwmon node not found")

    if selected is not None:
        rpm_s = f"{selected.rpm} RPM" if selected.rpm is not None else "No Reading"
        duty = compute_duty_pct(selected, max_rpm=max_rpm)
        duty_s = f" ({duty}%)" if duty is not None else ""
        mode_s = f" [BMC: {bmc_mode}]" if bmc_mode else ""
        lines.append(
            f"Cooling Fan ({selected.source}:{selected.name}): {rpm_s}{duty_s}{mode_s}"
        )
    else:
        lines.append("Cooling Fan: no sensors found")

    if show_all_fans and all_fans:
        lines.append("Motherboard / IPMI Fans:")
        for r in all_fans:
            rpm_s = f"{r.rpm:5d} RPM" if r.rpm is not None else "No Reading"
            duty = compute_duty_pct(r, max_rpm=max_rpm)
            duty_s = f"  ({duty:3d}%)" if duty is not None else ""
            chip_s = f" [{r.chip}]" if r.chip else ""
            lines.append(f"  {r.name:<10} {rpm_s}{duty_s}  status={r.status}{chip_s}")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="nvdriver cooling fan RPM display & motherboard telemetry bridge plugin"
    )
    ap.add_argument(
        "--source",
        choices=("auto", "ipmi", "hwmon", "nvdriver"),
        default="auto",
        help="fan RPM source (default: auto -> hwmon -> ipmi -> nvdriver)",
    )
    ap.add_argument(
        "--sensor",
        default="",
        help="preferred fan sensor name(s), comma-separated fallback list (e.g. FAN3,FAN1 or fan1)",
    )
    ap.add_argument(
        "--chip",
        default=None,
        help="motherboard hwmon chip name filter (e.g. nct6775, it87)",
    )
    ap.add_argument(
        "--pci-bdf",
        default=None,
        help="target nvdriver GPU PCI BDF filter (e.g. 0000:04:00.0)",
    )
    ap.add_argument(
        "--max-rpm",
        type=int,
        default=None,
        help="optional fan max RPM to estimate duty %% when source provides RPM only",
    )
    ap.add_argument(
        "--max-valid-rpm",
        type=int,
        default=10000,
        help="discard tachometer glitch spikes above this RPM (default: 10000)",
    )
    ap.add_argument(
        "--hwmon-root",
        default=HWMON_ROOT_DEFAULT,
        help=f"sysfs hwmon root directory (default: {HWMON_ROOT_DEFAULT})",
    )
    ap.add_argument(
        "--all-fans",
        action="store_true",
        help="list all detected motherboard/IPMI fan sensors",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="emit JSON output",
    )
    ap.add_argument(
        "--once",
        action="store_true",
        help="run a single measurement and exit (default when neither --watch nor --daemon is set)",
    )
    ap.add_argument(
        "--watch",
        nargs="?",
        const=2.0,
        type=float,
        metavar="SEC",
        help="live terminal monitor refreshing every SEC seconds (default: 2.0)",
    )
    ap.add_argument(
        "--daemon",
        action="store_true",
        help="continuously publish motherboard fan RPM/%% to nvdriver ext_fan_rpm/ext_fan_pct",
    )
    ap.add_argument(
        "--interval",
        type=float,
        default=3.0,
        help="polling interval in seconds for --daemon mode (default: 3.0)",
    )
    return ap


def run_once(args: argparse.Namespace) -> int:
    sensor_priority = [s.strip() for s in args.sensor.split(",") if s.strip()]
    gpus = read_nvdriver_gpus(hwmon_root=args.hwmon_root, pci_bdf=args.pci_bdf)
    fans = collect_readings(
        source=args.source,
        hwmon_root=args.hwmon_root,
        chip_filter=args.chip,
        gpus=gpus,
    )
    selected = select_fan(
        fans, sensor_priority=sensor_priority, max_valid_rpm=args.max_valid_rpm
    )
    bmc_mode = read_ipmi_bmc_fan_mode() if (selected and selected.source == "ipmi") else None

    if args.json:
        payload = {
            "timestamp": int(time.time()),
            "gpus": [g.to_dict() for g in gpus],
            "cooling_fan": selected.to_dict() if selected else None,
            "cooling_fan_duty_pct": (
                compute_duty_pct(selected, max_rpm=args.max_rpm) if selected else None
            ),
            "bmc_fan_mode": bmc_mode,
        }
        if args.all_fans:
            payload["all_fans"] = [f.to_dict() for f in fans]
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            format_report(
                gpus=gpus,
                selected=selected,
                all_fans=fans,
                bmc_mode=bmc_mode,
                max_rpm=args.max_rpm,
                show_all_fans=args.all_fans,
            )
        )
    return 0


def run_daemon(args: argparse.Namespace) -> int:
    sensor_priority = [s.strip() for s in args.sensor.split(",") if s.strip()]
    interval = max(0.5, float(args.interval))
    running = True

    def _stop(_signum: int, _frame: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    print(
        f"nvdriver-fan-rpm daemon started (source={args.source}, "
        f"sensor={args.sensor or 'auto'}, interval={interval:.1f}s)",
        flush=True,
    )
    last_log = 0.0
    try:
        while running:
            gpus = read_nvdriver_gpus(hwmon_root=args.hwmon_root, pci_bdf=args.pci_bdf)
            fans = collect_readings(
                source=args.source,
                hwmon_root=args.hwmon_root,
                chip_filter=args.chip,
                gpus=gpus,
            )
            selected = select_fan(
                fans, sensor_priority=sensor_priority, max_valid_rpm=args.max_valid_rpm
            )
            rpm = (
                selected.rpm
                if (selected and selected.rpm is not None and 0 <= selected.rpm <= args.max_valid_rpm)
                else None
            )
            duty = compute_duty_pct(selected, max_rpm=args.max_rpm) if (selected and rpm is not None) else None
            updated = publish_to_nvdriver(gpus, rpm=rpm, duty_pct=duty)

            now = time.monotonic()
            if now - last_log >= 30.0:
                last_log = now
                src = f"{selected.source}:{selected.name}" if selected else "none"
                rpm_s = f"{rpm} RPM" if rpm is not None else "No Reading"
                duty_s = f" ({duty}%)" if duty is not None else ""
                print(
                    f"fan={src} {rpm_s}{duty_s} -> updated {updated}/{len(gpus)} nvdriver hwmon node(s)",
                    flush=True,
                )

            deadline = time.monotonic() + interval
            while running and time.monotonic() < deadline:
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    finally:
        gpus = read_nvdriver_gpus(hwmon_root=args.hwmon_root, pci_bdf=args.pci_bdf)
        clear_nvdriver_ext_fan(gpus)
        print("nvdriver-fan-rpm daemon stopped; cleared ext_fan overrides.", flush=True)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.daemon:
        return run_daemon(args)
    if args.watch is not None:
        interval = max(0.5, float(args.watch))
        try:
            while True:
                if not args.json and sys.stdout.isatty():
                    sys.stdout.write("\033[2J\033[H")
                    sys.stdout.flush()
                run_once(args)
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0
    return run_once(args)


if __name__ == "__main__":
    sys.exit(main())
