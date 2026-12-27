# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 TheMrGeeBee

"""Hardware inventory collected at the start of every run."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
from pathlib import Path
from typing import Any

from . import proc
from .disks import list_disks


def meminfo() -> dict[str, int]:
    """/proc/meminfo values in bytes."""
    out: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[0].isdigit():
                mult = 1024 if len(parts) > 1 and parts[1] == "kB" else 1
                out[key] = int(parts[0]) * mult
    except OSError:
        pass
    return out


def cpu_info() -> dict[str, Any]:
    info: dict[str, Any] = {"logical_cpus": os.cpu_count() or 1}
    raw = proc.capture(["lscpu", "-J"])
    try:
        for f in json.loads(raw)["lscpu"]:
            key = f["field"].rstrip(":")
            if key in ("Model name", "Vendor ID", "Socket(s)", "Core(s) per socket",
                       "Thread(s) per core", "CPU max MHz", "Architecture", "Virtualization",
                       "Hypervisor vendor"):
                info[key] = f["data"]
            for child in f.get("children", []) or []:
                ck = child["field"].rstrip(":")
                if ck in ("Model name", "Socket(s)", "Core(s) per socket", "Thread(s) per core", "CPU max MHz"):
                    info[ck] = child["data"]
    except (json.JSONDecodeError, KeyError, TypeError):
        try:
            txt = Path("/proc/cpuinfo").read_text()
            m = re.search(r"model name\s*:\s*(.+)", txt)
            if m:
                info["Model name"] = m.group(1)
        except OSError:
            pass
    return info


def dmi() -> dict[str, str]:
    out = {}
    base = Path("/sys/class/dmi/id")
    for key in ("sys_vendor", "product_name", "board_vendor", "board_name", "bios_vendor",
                "bios_version", "bios_date"):
        try:
            out[key] = (base / key).read_text().strip()
        except OSError:
            pass
    return out


def memory_modules() -> list[dict[str, str]]:
    """DIMM list from dmidecode (root only)."""
    raw = proc.capture(["dmidecode", "-t", "17"])
    modules = []
    for block in raw.split("\n\n"):
        if "Memory Device" not in block:
            continue
        fields = dict(
            (k.strip(), v.strip())
            for k, _, v in (ln.partition(":") for ln in block.splitlines() if ":" in ln)
        )
        size = fields.get("Size", "")
        if not size or "No Module" in size:
            continue
        mod = {k: fields.get(k, "") for k in
               ("Locator", "Size", "Type", "Speed", "Configured Memory Speed", "Manufacturer", "Part Number")}
        mod["id"] = module_id(fields)
        mod["ecc"] = _ecc_widths(fields)
        modules.append(mod)
    return modules


def _ecc_widths(fields: dict[str, str]) -> bool:
    """ECC modules carry extra check bits: total width 72 (or 80) bits for 64 data bits."""
    def bits(key: str) -> int:
        m = re.match(r"(\d+)", fields.get(key, ""))
        return int(m.group(1)) if m else 0
    return bits("Total Width") > bits("Data Width") > 0


# EDAC modes as sysfs writes them (drivers/edac/edac_mc_sysfs.c, edac_caps[]); compared without
# regard to case. Only these correct errors; PARITY and EC only detect them (include/linux/edac.h),
# None/Unknown/Reserved say nothing.
CORRECTING_MODES = {"SECDED", "S2ECD2ED", "S4ECD4ED", "S8ECD8ED", "S16ECD16ED"}
DETECTING_MODES = {"PARITY", "EC"}


def ecc_status(modules: list[dict[str, Any]], root: Path = Path("/sys")) -> dict[str, Any]:
    """Whether ECC is active and the errors counted since boot, per module where reported.

    A registered EDAC memory controller alone does not prove it: some drivers register with error
    correction off. ECC counts as active only when the driver reports a correction mode (SECDED
    or chipkill) for at least one module or chip-select row; PARITY and EC only detect errors."""
    mcs = sorted((root / "devices" / "system" / "edac" / "mc").glob("mc[0-9]*"))
    out: dict[str, Any] = {"ecc_modules": any(m.get("ecc") for m in modules), "modules_known": bool(modules),
                           "controllers": [], "modes": [], "ce": 0, "ue": 0, "dimms": []}

    def num(path: Path) -> int:
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            return 0

    def text(path: Path) -> str:
        try:
            return path.read_text().strip()
        except OSError:
            return ""

    reported: list[str] = []
    for mc in mcs:
        out["controllers"].append(text(mc / "mc_name") or mc.name)
        out["ce"] += num(mc / "ce_count")
        out["ue"] += num(mc / "ue_count")
        for d in sorted(mc.glob("dimm[0-9]*")):
            mode = text(d / "dimm_edac_mode")
            reported.append(mode)
            out["dimms"].append({"label": text(d / "dimm_label") or f"{mc.name}/{d.name}", "mode": mode,
                                 "ce": num(d / "dimm_ce_count"), "ue": num(d / "dimm_ue_count")})
        reported += [text(r / "edac_mode") for r in sorted(mc.glob("csrow[0-9]*"))]  # older drivers
    out["modes"] = sorted({m for m in reported if m.upper() in CORRECTING_MODES})
    detecting = sorted({m for m in reported if m.upper() in DETECTING_MODES})
    out["detect_modes"] = detecting
    if out["modes"]:
        out["state"] = "active"
    elif detecting:
        out["state"] = "detect"     # errors are noticed but not corrected
    elif any(m.lower() == "none" for m in reported):
        out["state"] = "off"        # the controller says: no error correction
    elif mcs:
        out["state"] = "unknown"    # a driver is loaded but does not say
    else:
        out["state"] = "none"       # no EDAC driver
    out["active"] = out["state"] == "active"
    return out


def format_ecc(e: dict[str, Any]) -> list[str]:
    """Report lines: whether ECC is on, and errors counted before this run (information)."""
    if not e:
        return []
    ctrl = ", ".join(dict.fromkeys(e.get("controllers", [])))
    state = e.get("state", "active" if e.get("active") else "none")
    if state == "off":
        return [f"not active: the memory controller ({ctrl}) reports no error correction"
                + (" although ECC modules are installed (check the BIOS)" if e.get("ecc_modules") else "")]
    if state == "detect":
        return [f"not active: the memory controller ({ctrl}) only detects errors "
                f"({'/'.join(e.get('detect_modes', []))}), it does not correct them"]
    if state == "unknown":
        return [f"unknown: an EDAC driver is loaded ({ctrl}) but does not say whether error correction is on"]
    if state == "none":
        if e.get("ecc_modules"):
            return ["ECC modules installed, but ECC is not active (off in the BIOS, not supported by the "
                    "CPU/board, or no EDAC driver for this platform): memory errors are not reported"]
        if not e.get("modules_known", True):
            return ["not active (the modules could not be read, run as root to see whether they are ECC)"]
        return ["no (ordinary memory without error correction)"]
    lines = [f"active ({ctrl}, {'/'.join(e.get('modes', []))})"]
    for kind, word in (("ue", "uncorrectable"), ("ce", "corrected")):
        n = e.get(kind, 0)
        if n:
            where = [f"{d['label']} ({d[kind]})" for d in e.get("dimms", []) if d.get(kind)]
            lines.append(f"{n} {word} error(s) logged since boot, before this run"
                         + (f", on {', '.join(where)}" if where else "")
                         + (": data was lost at some point; the module(s) named should be replaced"
                            if kind == "ue" else ""))
    return lines


_NO_SERIAL = {"", "unknown", "not specified", "none", "00000000", "0000000000000000", "ffffffff"}


def module_id(fields: dict[str, str]) -> str:
    """A short fingerprint that tells modules apart (to notice when they change slots) without
    putting the serial number itself in the report. Empty when the module reports no serial."""
    serial = fields.get("Serial Number", "").strip()
    if serial.lower() in _NO_SERIAL:
        return ""
    text = "|".join([fields.get("Manufacturer", ""), fields.get("Part Number", ""), fields.get("Size", ""), serial])
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def gpus() -> list[str]:
    out = proc.capture(["lspci", "-mm"])
    res = []
    for line in out.splitlines():
        parts = re.findall(r'"([^"]*)"', line)
        if len(parts) >= 3 and re.search(r"VGA|3D|Display", parts[0]):
            res.append(f"{parts[1]} {parts[2]}")
    return res


def drm_cards() -> list[dict[str, str]]:
    """DRM cards with their kernel driver."""
    cards = []
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]")):
        drv = card / "device" / "driver"
        driver = os.path.basename(os.readlink(drv)) if drv.is_symlink() else ""
        cards.append({"card": card.name, "driver": driver, "render": _render_node(card)})
    return cards


def _render_node(card: Path) -> str:
    dev = card / "device" / "drm"
    if dev.is_dir():
        for n in dev.iterdir():
            if n.name.startswith("renderD"):
                return f"/dev/dri/{n.name}"
    return ""


def net_interfaces() -> list[dict[str, Any]]:
    out = []
    for iface in sorted(Path("/sys/class/net").iterdir()) if Path("/sys/class/net").is_dir() else []:
        if iface.name == "lo" or not (iface / "device").exists():
            continue  # skip virtual interfaces

        def rd(name: str) -> str:
            try:
                return (iface / name).read_text().strip()
            except OSError:
                return ""

        out.append({
            "name": iface.name,
            "mac": rd("address"),
            "state": rd("operstate"),
            "speed_mbps": int(rd("speed")) if rd("speed").lstrip("-").isdigit() and int(rd("speed")) > 0 else None,
            "wireless": (iface / "wireless").exists(),
        })
    return out


def is_virtual_machine() -> bool:
    return bool(cpu_info().get("Hypervisor vendor")) or "QEMU" in dmi().get("sys_vendor", "")


def collect() -> dict[str, Any]:
    mi = meminfo()
    return {
        "hostname": platform.node(),
        "kernel": platform.release(),
        "dmi": dmi(),
        "cpu": cpu_info(),
        "memory": {"total_bytes": mi.get("MemTotal", 0), "modules": (mods := memory_modules())},
        "ecc": ecc_status(mods),
        "disks": [d.describe() for d in list_disks()],
        "gpus": gpus(),
        "drm": drm_cards(),
        "network": net_interfaces(),
    }


def format_info(info: dict[str, Any]) -> str:
    lines = []
    d = info["dmi"]
    lines.append(f"System : {d.get('sys_vendor', '?')} {d.get('product_name', '')}".rstrip())
    lines.append(f"Board  : {d.get('board_vendor', '?')} {d.get('board_name', '')}  "
                 f"BIOS {d.get('bios_version', '?')} ({d.get('bios_date', '?')})")
    c = info["cpu"]
    lines.append(f"CPU    : {c.get('Model name', '?')}  ({c['logical_cpus']} threads)")
    m = info["memory"]
    lines.append(f"Memory : {m['total_bytes'] / 2**30:.1f} GiB")
    for mod in m["modules"]:
        lines.append(f"         {mod['Locator']}: {mod['Size']} {mod['Type']} "
                     f"{mod['Configured Memory Speed'] or mod['Speed']} {mod['Manufacturer']} {mod['Part Number']}")
    for i, ln in enumerate(format_ecc(info.get("ecc", {}))):
        lines.append(("ECC    : " if i == 0 else "         ") + ln)
    lines.append("Disks  :" + ("" if info["disks"] else " none"))
    lines += [f"         {x}" for x in info["disks"]]
    lines.append("GPUs   :" + ("" if info["gpus"] else " none"))
    lines += [f"         {x}" for x in info["gpus"]]
    for card in info["drm"]:
        lines.append(f"         {card['card']}: driver={card['driver'] or 'none'} {card['render']}")
    lines.append("Network:" + ("" if info["network"] else " none"))
    for n in info["network"]:
        sp = f"{n['speed_mbps']} Mb/s" if n["speed_mbps"] else "no link"
        lines.append(f"         {n['name']} {n['mac']} {n['state']} {sp}{' (wifi)' if n['wireless'] else ''}")
    lines.append(f"Kernel : {info['kernel']}")
    return "\n".join(lines)
