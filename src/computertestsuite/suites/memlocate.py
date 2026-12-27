# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 TheMrGeeBee

"""Memory error locator: which physical addresses fail, and does the fault follow a module or a slot.

memtester only reports a position inside its own buffer. This test writes patterns over (almost)
all free RAM, verifies them, and records the *physical* address of every bad word (from
/proc/self/pagemap, root only). Ordinary (non-ECC) PCs spread addresses over both modules in a
way that is not documented, so one run cannot name a module. Comparing runs can:

  * the same addresses fail again in the same layout: a repeatable defect (bad cells);
    different addresses every time: usually timing, voltage or heat, not a bad module
  * modules swapped between slots: errors moved -> a module; errors stayed -> the slot / board
  * a module taken out (or a single module moved to another slot): names the faulty one

Each run saves memory-locate.json; the newest earlier run on the same machine is compared.
"""

from __future__ import annotations

import array
import bisect
import ctypes
import json
import mmap
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..core import proc
from ..core.base import StressTest
from ..core.context import RunContext
from ..core.model import Status, TestResult
from ..core.sysinfo import dmi, meminfo, memory_modules

MIB = 2**20
CHUNK = MIB
WORD = 8
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
MAX_RECORDED = 2000      # distinct bad addresses kept
RESULT_FILE = "memory-locate.json"
COMPACTION = Path("/proc/sys/vm/compact_unevictable_allowed")  # 0: locked pages are never moved
SAME_SHARE = 0.7         # this share of both error sets on the same cache lines: "the same addresses"
MOVED_SHARE = 0.1        # at most this share of either set in common: "moved"; in between: unclear

# ------------------------------------------------------------------ patterns

_INVERT = bytes(255 - i for i in range(256))


STAMP_BYTES = (3, 4, 5)  # bytes of each word that hold the chunk number (up to 16 TiB of RAM)


def _word_index_block() -> bytes:
    """Little-endian 8-byte words 0, 1, 2, ... in the lower 3 bytes (a chunk holds 131072 words)."""
    n = CHUNK // WORD
    b = bytearray(CHUNK)
    for k in range(3):
        b[k::WORD] = bytes((i >> (8 * k)) & 0xFF for i in range(n))
    return bytes(b)


class Pattern:
    """A solid byte, or a base block with the chunk number stamped into every word (bytes 3-5;
    6 and 7 are zero), so each word in the test area holds a unique value: finds address-line
    faults and data showing up at the wrong address. Inverted: every bit flipped."""

    def __init__(self, name: str, solid: bytes | None = None, base: bytes | None = None, invert: bool = False):
        self.name, self.solid, self.invert = name, solid, invert
        self._buf: bytearray | None = None
        if base is not None:
            b = bytearray(base)
            for k in (*STAMP_BYTES, 6, 7):
                b[k::WORD] = bytes(CHUNK // WORD)
            self._buf = bytearray(bytes(b).translate(_INVERT)) if invert else b

    def block(self, chunk_index: int) -> bytes | bytearray:
        """The data for one chunk. A stamped block is reused: use it before asking for the next."""
        if self.solid is not None:
            return self.solid
        assert self._buf is not None
        n = CHUNK // WORD
        for k, pos in enumerate(STAMP_BYTES):
            v = (chunk_index >> (8 * k)) & 0xFF
            self._buf[pos::WORD] = bytes([v ^ 0xFF if self.invert else v]) * n
        return self._buf


def patterns(seed: bytes) -> list[Pattern]:
    idx = _word_index_block()
    rnd = (seed * (CHUNK // len(seed) + 1))[:CHUNK]
    return [Pattern("zeros", b"\x00" * CHUNK), Pattern("ones", b"\xff" * CHUNK),
            Pattern("checker 55", b"\x55" * CHUNK), Pattern("checker AA", b"\xaa" * CHUNK),
            Pattern("address", base=idx), Pattern("address inverted", base=idx, invert=True),
            Pattern("random", base=rnd), Pattern("random inverted", base=rnd, invert=True)]


def fill(buf: Any, size: int, pat: Pattern) -> None:
    for i, off in enumerate(range(0, size, CHUNK)):
        buf[off:off + CHUNK] = pat.block(i)


def verify(buf: Any, size: int, pat: Pattern, limit: int = 10_000) -> Iterator[tuple[int, int, int]]:
    """Yield (offset, expected word, actual word) for every word that does not hold the pattern."""
    found = 0
    for i, off in enumerate(range(0, size, CHUNK)):
        want = pat.block(i)
        got = buf[off:off + CHUNK]
        if got == want:
            continue
        for p in range(0, CHUNK, PAGE):  # narrow down: page, then word
            if got[p:p + PAGE] == want[p:p + PAGE]:
                continue
            for w in range(p, p + PAGE, WORD):
                if got[w:w + WORD] != want[w:w + WORD]:
                    yield (off + w, int.from_bytes(want[w:w + WORD], "little"),
                           int.from_bytes(got[w:w + WORD], "little"))
                    found += 1
                    if found >= limit:
                        return


# ------------------------------------------------------------------ physical addresses

PFN_MASK = (1 << 55) - 1


def physical(pagemap_fd: int, vaddr: int) -> int | None:
    """Physical address of a virtual address in this process (needs root for the frame number)."""
    entry = int.from_bytes(os.pread(pagemap_fd, 8, (vaddr // PAGE) * 8), "little")
    if not entry >> 63 & 1:
        return None
    pfn = entry & PFN_MASK
    return pfn * PAGE + vaddr % PAGE if pfn else None


def tested_ranges(pagemap_fd: int, base: int, size: int) -> list[list[int]]:
    """The physical pages behind [base, base+size) as [first page frame, count] runs; [] if the
    frame numbers are not readable (not root)."""
    ranges: list[list[int]] = []
    first, total = base // PAGE, size // PAGE
    step = 65536  # pagemap entries per read
    for start in range(0, total, step):
        n = min(step, total - start)
        entries = array.array("Q")
        entries.frombytes(os.pread(pagemap_fd, n * 8, (first + start) * 8))
        for e in entries:
            pfn = e & PFN_MASK
            if not pfn:
                return []
            if ranges and ranges[-1][0] + ranges[-1][1] == pfn:
                ranges[-1][1] += 1
            else:
                ranges.append([pfn, 1])
    ranges.sort()
    return ranges


def in_ranges(ranges: list[list[int]], addr: int) -> bool:
    pfn = addr // PAGE
    i = bisect.bisect_right(ranges, [pfn, float("inf")]) - 1
    return i >= 0 and ranges[i][0] <= pfn < ranges[i][0] + ranges[i][1]


# ------------------------------------------------------------------ comparing runs

def layout(modules: list[dict[str, str]]) -> list[dict[str, str]]:
    return [{"slot": m.get("Locator", "?"), "id": m.get("id", ""), "size": m.get("Size", ""),
             "part": " ".join(x for x in (m.get("Manufacturer", ""), m.get("Part Number", "")) if x)}
            for m in modules]


def machine_id(d: dict[str, str]) -> str:
    return " ".join(d.get(k, "") for k in ("sys_vendor", "product_name", "board_name")).strip()


LINE = 64  # a cache line: the smallest unit a memory controller spreads over modules (channels)


def overlap(a: list[int], b: list[int]) -> str:
    """'same', 'moved' or 'mixed': do two error sets hit the same cache lines? Compared by line, not
    page: dual-channel controllers switch modules every 64-256 bytes, so after a swap a bad module's
    cells land in the same pages but on other lines."""
    la, lb = {x // LINE for x in a}, {x // LINE for x in b}
    if not la or not lb:
        return "moved"
    common = len(la & lb)
    if common >= SAME_SHARE * max(len(la), len(lb)):
        return "same"
    if common <= MOVED_SHARE * min(len(la), len(lb)):  # at most a stray coincidence
        return "moved"
    return "mixed"


def _mod_text(m: dict[str, str]) -> str:
    return ", ".join(x for x in (m.get("size", ""), m.get("part", "")) if x) or "unknown module"


def _ident(m: dict[str, str]) -> str:
    return m.get("id") or f"{m.get('size', '')}|{m.get('part', '')}"


def compare(prev: dict[str, Any], cur: dict[str, Any]) -> tuple[Status | None, str]:
    """What the previous run and this one say together. Returns (status for a finding or None, text)."""
    extra: dict[str, str] = {}
    status, text = _compare(prev, cur, extra)
    return status, text + extra.get("note", "")


def _compare(prev: dict[str, Any], cur: dict[str, Any], extra: dict[str, str]) -> tuple[Status | None, str]:
    p_err = [e["addr"] for e in prev.get("errors", [])]
    c_err = [e["addr"] for e in cur.get("errors", [])]
    p_lay, c_lay = prev.get("layout", []), cur.get("layout", [])
    when = prev.get("run", "the previous run")
    p_set = {(m["slot"], _ident(m)) for m in p_lay}
    c_set = {(m["slot"], _ident(m)) for m in c_lay}
    p_ids, c_ids = [_ident(m) for m in p_lay], [_ident(m) for m in c_lay]
    # Modules can be followed between slots only when each one can be told apart.
    distinct = len(set(p_ids)) == len(p_ids) and len(set(c_ids)) == len(c_ids)

    if not p_err and not c_err:
        return None, f"no errors now or in {when}"

    # Where the addresses are compared, count only memory that both runs tested: each run tests
    # whatever is free at the time, and an error outside the other run's memory says nothing.
    p_all, c_all = p_err, c_err
    p_err = [a for a in p_all if in_ranges(cur.get("tested", []), a)]
    c_err = [a for a in c_all if in_ranges(prev.get("tested", []), a)]
    extra["note"] = " (counting only memory both runs tested)" if (p_err, c_err) != (p_all, c_all) else ""
    untested = (None, f"the errors in this run and {when} lie in memory only one of them could test: nothing to "
                      "compare. Run again after a fresh boot, with nothing else running")
    same_slots = p_set == c_set
    moved = distinct and sorted(p_ids) == sorted(c_ids) and not same_slots
    if (same_slots or moved) and not p_err and not c_err:
        extra["note"] = ""
        return untested

    if same_slots:  # nothing changed (or identical modules that cannot be told apart)
        prefix = "" if distinct else ("(the modules look identical and report no serial numbers, so a swap "
                                      "cannot be detected) ")
        if p_err and c_err:
            o = overlap(p_err, c_err)
            if o == "same":
                return Status.FAIL, (prefix + f"the same addresses fail as in {when}: a repeatable fault. Swap the "
                                     "modules between their slots and run again: if the errors move it is a module, "
                                     "if they stay it is the slot or board")
            if o == "mixed":
                return Status.FAIL, (prefix + f"partly the same addresses as in {when}: some cells fail every time, "
                                     "other errors come and go")
            return Status.FAIL, (prefix + f"errors at other addresses than in {when}: if nothing was changed, "
                                 "this is usually timing, voltage or heat (check XMP/EXPO memory overclocking in "
                                 "the BIOS and the cooling) rather than one bad module")
        if c_err:
            return Status.FAIL, f"errors now, none in {when}: a fault that comes and goes, or a new one"
        return Status.WARN, f"no errors now, but {when} had errors: intermittent. Run again to be sure"

    if moved:  # the same modules in other slots
        p_slot = {_ident(m): m["slot"] for m in p_lay}
        if len(c_lay) == 1:
            m = c_lay[0]
            old = p_slot[_ident(m)]
            if not p_err:
                return None, f"the module moved since {when}, which had no errors"
            if c_err:
                return Status.FAIL, (f"the module ({_mod_text(m)}) still fails after moving from {old} to "
                                     f"{m['slot']}: the module is faulty")
            return Status.WARN, (f"no errors since the module moved from {old} to {m['slot']}: "
                                 f"slot {old} (or its contacts) is the likely fault")
        if not p_err:
            return None, f"modules were moved since {when}, which had no errors: nothing to compare yet"
        if not c_err:
            return Status.WARN, (f"no errors since the modules were moved ({when} had errors): intermittent, or "
                                 "re-seating fixed a bad contact. Run again to be sure")
        o = overlap(p_err, c_err)
        if o == "same":
            return Status.FAIL, ("the same addresses fail as before the modules were swapped: the fault stays with "
                                 "the slot or the board, not a module")
        if o == "mixed":
            return Status.FAIL, ("after the swap, some errors stayed at the same addresses and others moved: "
                                 "unclear (more than one fault, or errors that come and go). Run again in this "
                                 "layout; if it stays unclear, test each module on its own")
        return Status.FAIL, ("the errors moved when the modules were swapped: a module is faulty. "
                             "To name it, take one module out and run memory-locate again")

    if c_set < p_set:  # a module was taken out: addresses map differently now, so only "errors or not" counts
        p_err, c_err, extra["note"] = p_all, c_all, ""
        removed = [m for m in p_lay if (m["slot"], _ident(m)) not in c_set]
        rest = ", ".join(f"{m['slot']} ({_mod_text(m)})" for m in c_lay)
        gone = ", ".join(f"{_mod_text(m)}, was in {m['slot']}" for m in removed)
        if not p_err:
            return None, f"a module was taken out since {when}, which had no errors"
        if c_err:
            return Status.FAIL, f"still errors with only {rest} installed: that module (or its slot) is faulty"
        return Status.WARN, (f"no errors with {gone} taken out ({when} had errors): the removed module "
                             "(or its slot) is the likely fault")
    return None, "the installed modules differ from the previous run: nothing to compare"


def previous_result(reports_dir: Path, current_run: Path, machine: str) -> dict[str, Any] | None:
    """The newest earlier memory-locate result on this machine."""
    if not reports_dir.is_dir():
        return None
    older = (d for d in reports_dir.iterdir() if d.is_dir() and d.name < current_run.name)  # names are timestamps
    for run in sorted(older, reverse=True):
        f = run / "logs" / RESULT_FILE
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        # Only runs whose addresses can be trusted: finished, physical addresses read, memory locked,
        # and the tested memory recorded.
        if data.get("machine") == machine and data.get("complete") and data.get("reliable") and data.get("tested"):
            return data
    return None


# ------------------------------------------------------------------ the test

class MemoryLocate(StressTest):
    name = "memory-locate"
    subsystem = "memory"
    description = "Physical addresses of memory errors; compares runs to tell a bad module from a bad slot"
    needs_root = True
    order = 32
    default = False  # a diagnosis step after memory errors, not part of every run

    def run(self, ctx: RunContext, result: TestResult) -> None:
        log = ctx.log_path(self.name)
        mods = memory_modules()
        avail = meminfo().get("MemAvailable", 0)
        size = max(0, avail - max(512 * MIB, int(avail * 0.10))) // CHUNK * CHUNK
        if size < 64 * MIB:
            result.add(Status.SKIP, "not enough free memory to test")
            return
        machine = machine_id(dmi())
        cur: dict[str, Any] = {"machine": machine, "layout": layout(mods), "run": ctx.log_dir.parent.name,
                               "tested_bytes": size, "errors": [], "complete": False}
        bad: dict[int, dict[str, Any]] = {}
        problems: list[str] = []  # anything that makes the addresses unfit for comparing runs
        if not cur["layout"]:
            problems.append("the installed modules could not be read (dmidecode)")
        compaction = COMPACTION
        old_compaction = None
        mm = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS | getattr(mmap, "MAP_POPULATE", 0))
        anchor = ctypes.c_char.from_buffer(mm)
        base = ctypes.addressof(anchor)
        fd = os.open("/proc/self/pagemap", os.O_RDONLY)
        passes = 0
        t0 = time.monotonic()
        try:
            # Keep every page at the same physical address for the whole test.
            if hasattr(mm, "madvise") and hasattr(mmap, "MADV_NOHUGEPAGE"):
                mm.madvise(mmap.MADV_NOHUGEPAGE)
            libc = ctypes.CDLL(None, use_errno=True)
            locked = libc.mlock(ctypes.c_void_p(base), ctypes.c_size_t(size)) == 0
            if not locked:
                problems.append("the test memory could not be locked")
            try:  # locked pages may still be moved by memory compaction unless this is 0
                old_compaction = compaction.read_text().strip()
                compaction.write_text("0")
            except OSError:
                if old_compaction != "0":
                    problems.append("memory compaction could not be paused")
            ranges_before = tested_ranges(fd, base, size)
            if not ranges_before:
                problems.append("physical addresses not readable (needs root)")
            with open(log, "a") as f:
                f.write(f"testing {size // MIB} MiB at virtual 0x{base:x}\nmodules: {cur['layout']}\n")
            deadline = t0 + ctx.seconds
            while not proc.ABORT.is_set():
                for pat in patterns(os.urandom(64)):
                    if proc.ABORT.is_set():
                        break
                    fill(mm, size, pat)
                    for off, want, got in verify(mm, size, pat):
                        phys = physical(fd, base + off)
                        key = phys if phys is not None else -(base + off)
                        e = bad.get(key)
                        if e is None and len(bad) < MAX_RECORDED:
                            e = bad[key] = {"addr": key, "hits": 0, "bits": 0, "passes": set()}
                        if e is not None:
                            e["hits"] += 1
                            e["bits"] |= want ^ got
                            e["passes"].add(passes)
                    with open(log, "a") as f:
                        f.write(f"[{time.strftime('%H:%M:%S')}] pass {passes + 1} {pat.name}: "
                                f"{len(bad)} bad address(es) so far\n")
                passes += 1
                if time.monotonic() >= deadline:
                    break
            cur["tested"] = tested_ranges(fd, base, size)
            if cur["tested"] != ranges_before:
                problems.append("pages moved during the test")
        finally:
            if old_compaction is not None:
                try:
                    compaction.write_text(old_compaction)
                except OSError:
                    pass
            os.close(fd)
            del anchor
            mm.close()

        errs = sorted(bad.values(), key=lambda e: e["addr"])
        unknown_phys = any(e["addr"] < 0 for e in errs)
        cur["errors"] = [{"addr": e["addr"], "hits": e["hits"], "bits": f"0x{e['bits']:016x}",
                          "passes": len(e["passes"])} for e in errs]
        cur["passes"] = passes
        cur["complete"] = passes > 0 and not proc.ABORT.is_set()
        cur["reliable"] = not problems and not unknown_phys
        cur["problems"] = problems
        log.with_name(RESULT_FILE).write_text(json.dumps(cur, indent=1))

        result.metrics["tested"] = f"{size / 2**30:.1f} GiB, {passes} pass(es) of 8 patterns"
        result.metrics["modules"] = "; ".join(f"{m['slot']}: {_mod_text(m)}" for m in cur["layout"]) or "unknown"
        if errs:
            repeat = sum(1 for e in errs if len(e["passes"]) > 1)
            result.add(Status.FAIL, f"{sum(e['hits'] for e in errs)} memory errors at {len(errs)} address(es)")
            shown = ", ".join(f"0x{e['addr']:x}" for e in errs[:8] if e["addr"] >= 0)
            if shown:
                result.metrics["addresses"] = shown + (" ..." if len(errs) > 8 else "")
            if passes > 1:
                result.metrics["repeat"] = (f"{repeat} of {len(errs)} address(es) failed in more than one pass"
                                            + (": bad cells" if repeat * 2 >= len(errs) else
                                               ": mostly one-off errors, typical of timing, voltage or heat"))
        if problems:
            result.metrics["note"] = "not comparable with other runs: " + "; ".join(problems)
        if not cur["complete"] or not cur["reliable"]:
            return
        prev = previous_result(ctx.log_dir.parent.parent, ctx.log_dir.parent, machine)
        if prev is None:
            if errs:
                n = len(cur["layout"])
                result.metrics["next step"] = (
                    "swap the two modules between their slots and run memory-locate again: if the errors move "
                    "it is a module, if they stay it is the slot or board" if n == 2 else
                    "move the module to another slot and run memory-locate again" if n == 1 else
                    "take one module out (or swap two) and run memory-locate again")
            return
        status, text = compare(prev, cur)
        result.metrics["compared with"] = prev.get("run", "?")
        if status is None:
            result.metrics["comparison"] = text
        else:
            result.add(status, text)
