# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 TheMrGeeBee

import json
import mmap
import os

from computertestsuite.core.model import Status
from computertestsuite.core.monitor import edac_where, read_counters
from computertestsuite.core.sysinfo import module_id
from computertestsuite.suites.memlocate import CHUNK, PAGE, compare, fill, patterns, physical, previous_result, verify


def test_patterns_find_a_flipped_bit():
    size = 4 * CHUNK
    mm = mmap.mmap(-1, size)
    for pat in patterns(os.urandom(64)):
        fill(mm, size, pat)
        assert list(verify(mm, size, pat)) == [], pat.name
        off = 3 * CHUNK + 5 * PAGE + 16
        mm[off + 2] ^= 0x04  # one flipped bit
        [(at, want, got)] = verify(mm, size, pat)
        assert at == off and want ^ got == 0x04 << 16


def test_address_pattern_words_are_unique():
    size = 2 * CHUNK
    mm = mmap.mmap(-1, size)
    addr = next(p for p in patterns(b"x" * 64) if p.name == "address")
    fill(mm, size, addr)
    words = {mm[o:o + 8] for o in range(0, size, 8)}
    assert len(words) == size // 8  # a word copied to another address would be noticed


def test_physical_address_from_pagemap(tmp_path):
    f = tmp_path / "pagemap"
    entries = [0] * 8
    entries[5] = (1 << 63) | 0x1234  # page 5 present, frame 0x1234
    f.write_bytes(b"".join(e.to_bytes(8, "little") for e in entries))
    fd = os.open(f, os.O_RDONLY)
    try:
        assert physical(fd, 5 * PAGE + 0x10) == 0x1234 * PAGE + 0x10
        assert physical(fd, 2 * PAGE) is None  # not present
    finally:
        os.close(fd)


ALL = [[0, 1 << 36]]  # tested memory: everything


def _run(layout, addrs, run="20261201-100000-cts", tested=ALL):
    return {"run": run, "layout": [{"slot": s, "id": i, "size": "8 GB", "part": "Maker P"} for s, i in layout],
            "errors": [{"addr": a} for a in addrs], "complete": True, "reliable": True, "tested": tested}


A, B = "aaaa", "bbbb"
ERR = [0x1000_0000 + n * 0x1000 + 128 for n in range(20)]  # one bad line in each of 20 pages
OTHER = [0x3000_0000 + n * 0x1000 + 128 for n in range(20)]


def test_swap_errors_moved_means_a_module():
    status, text = compare(_run([("DIMM A", A), ("DIMM B", B)], ERR), _run([("DIMM A", B), ("DIMM B", A)], OTHER))
    assert status == Status.FAIL and "a module is faulty" in text


def test_swap_errors_stayed_means_the_slot():
    status, text = compare(_run([("DIMM A", A), ("DIMM B", B)], ERR), _run([("DIMM A", B), ("DIMM B", A)], ERR))
    assert status == Status.FAIL and "slot or the board" in text


def test_module_taken_out_names_it():
    prev = _run([("DIMM A", A), ("DIMM B", B)], ERR)
    status, text = compare(prev, _run([("DIMM A", A)], []))
    assert status == Status.WARN and "was in DIMM B" in text and "removed module" in text
    status, text = compare(prev, _run([("DIMM A", A)], ERR[:5]))
    assert status == Status.FAIL and "only DIMM A" in text


def test_same_layout_repeatable_or_random():
    lay = [("DIMM A", A), ("DIMM B", B)]
    assert "repeatable" in compare(_run(lay, ERR), _run(lay, ERR))[1]
    assert "timing, voltage or heat" in compare(_run(lay, ERR), _run(lay, OTHER))[1]
    assert compare(_run(lay, []), _run(lay, []))[0] is None


def test_identical_modules_without_serials():
    # No serial numbers and the same part: a swap cannot be seen, so say so.
    status, text = compare(_run([("DIMM A", ""), ("DIMM B", "")], ERR), _run([("DIMM A", ""), ("DIMM B", "")], ERR))
    assert status == Status.FAIL and "cannot be detected" in text


def test_previous_result_same_machine(tmp_path):
    for run, machine in (("20261201-100000-cts", "LENOVO 20252"), ("20261202-100000-cts", "OTHER PC")):
        d = tmp_path / run / "logs"
        d.mkdir(parents=True)
        (d / "memory-locate.json").write_text(json.dumps(
            {"machine": machine, "complete": True, "reliable": True, "tested": ALL, "run": run}))
    cur = tmp_path / "20261203-100000-cts"
    assert previous_result(tmp_path, cur, "LENOVO 20252")["run"] == "20261201-100000-cts"
    assert previous_result(tmp_path, cur, "NOBODY") is None
    # A run whose addresses can't be trusted (not root, unlocked memory, pages moved) is never used,
    # and neither is a run newer than the current one.
    for run, extra in (("20261202-120000-cts", {"reliable": False}), ("20261204-100000-cts", {})):
        d = tmp_path / run / "logs"
        d.mkdir(parents=True)
        (d / "memory-locate.json").write_text(json.dumps(
            {"machine": "LENOVO 20252", "complete": True, "reliable": True, "tested": ALL, "run": run, **extra}))
    assert previous_result(tmp_path, cur, "LENOVO 20252")["run"] == "20261201-100000-cts"


def test_only_memory_both_runs_tested_counts():
    # Swapped modules; the earlier errors lie in memory this run could not test (it was in use).
    # Without the coverage check this would read "the errors moved: a module is faulty".
    swap = ([("DIMM A", A), ("DIMM B", B)], [("DIMM A", B), ("DIMM B", A)])
    elsewhere = [[0x3000_0000 // PAGE, 0x1000_0000 // PAGE]]  # tested 0x30000000-0x40000000 only
    status, text = compare(_run(swap[0], ERR), _run(swap[1], OTHER, tested=elsewhere))
    assert status is None and "nothing to compare" in text
    # Errors gone after the swap, but this run never reached the earlier error addresses.
    status, text = compare(_run(swap[0], ERR), _run(swap[1], [], tested=elsewhere))
    assert status is None and "nothing to compare" in text
    # Partly covered: compared on the common part, and the report says so.
    status, text = compare(_run(swap[0], ERR + OTHER), _run(swap[1], OTHER, tested=elsewhere))
    assert status == Status.FAIL and "slot or the board" in text and "both runs tested" in text


def test_module_id_hides_the_serial():
    a = module_id({"Manufacturer": "Samsung", "Part Number": "M471B", "Size": "8 GB", "Serial Number": "12345678"})
    assert a and "12345678" not in a
    assert module_id({"Serial Number": "Not Specified"}) == ""


def test_edac_per_module(tmp_path):
    mc = tmp_path / "devices" / "system" / "edac" / "mc" / "mc0"
    for name, label, ce in (("dimm0", "ChannelA-DIMM0", 0), ("dimm1", "ChannelB-DIMM0", 3)):
        (mc / name).mkdir(parents=True)
        (mc / name / "dimm_label").write_text(label + "\n")
        (mc / name / "dimm_ce_count").write_text(f"{ce}\n")
        (mc / name / "dimm_ue_count").write_text("0\n")
    (mc / "ce_count").write_text("3\n")
    (mc / "ue_count").write_text("0\n")
    c = read_counters(tmp_path)
    assert c["edac_ce"] == 3 and c["edac_ce@ChannelB-DIMM0"] == 3
    assert edac_where(c, "ce") == " on ChannelB-DIMM0 (3)"
    assert edac_where(c, "ue") == ""


def test_two_runs_with_swapped_modules(tmp_path, monkeypatch):
    # Whole test, twice: errors at an offset in run 1; modules swapped; errors elsewhere in run 2.
    from computertestsuite.core.context import RunContext
    from computertestsuite.core.model import TestResult
    from computertestsuite.suites import memlocate as ml

    monkeypatch.setattr(ml, "meminfo", lambda: {"MemAvailable": 600 * ml.MIB})
    monkeypatch.setattr(ml, "dmi", lambda: {"sys_vendor": "LENOVO", "product_name": "20252"})
    monkeypatch.setattr(RunContext, "seconds", property(lambda self: 0))
    # Frame numbers need root: pretend physical address = offset in the test area.
    base = {}

    def ranges(fd, start, size):
        base["v"] = start
        return [[0, size // ml.PAGE]]
    monkeypatch.setattr(ml, "tested_ranges", ranges)
    (tmp_path / "compaction").write_text("1\n")
    monkeypatch.setattr(ml, "COMPACTION", tmp_path / "compaction")
    monkeypatch.setattr(ml, "physical", lambda fd, vaddr: vaddr - base["v"])

    def one_run(run, slots, bad_offset):
        mods = [{"Locator": s, "Size": "8 GB", "Manufacturer": "Maker", "Part Number": "P", "id": i} for s, i in slots]
        monkeypatch.setattr(ml, "memory_modules", lambda: mods)
        real_verify = ml.verify

        def verify(buf, size, pat, limit=10_000):
            buf[bad_offset] ^= 0x01  # a weak bit
            yield from real_verify(buf, size, pat, limit)
        monkeypatch.setattr(ml, "verify", verify)
        ctx = RunContext()
        ctx.log_dir = tmp_path / run / "logs"
        t = ml.MemoryLocate()
        r = TestResult(t.name, t.subsystem)
        t.run(ctx, r)
        monkeypatch.setattr(ml, "verify", real_verify)
        return r

    r1 = one_run("20261201-100000-cts", [("DIMM A", "aaaa"), ("DIMM B", "bbbb")], 5 * ml.MIB + 64)
    assert r1.status == Status.FAIL and "swap the two modules" in r1.metrics["next step"]
    assert (tmp_path / "compaction").read_text() == "1"  # restored after the test
    r2 = one_run("20261202-100000-cts", [("DIMM A", "bbbb"), ("DIMM B", "aaaa")], 50 * ml.MIB + 64)
    assert r2.metrics["compared with"] == "20261201-100000-cts"
    assert any("a module is faulty" in f.message for f in r2.findings)


def test_compared_by_cache_line_not_page():
    # After a swap the bad module's cells land 64 bytes away, in the same 4 KiB pages: that is
    # "moved", not "stays with the slot".
    swap = ([("DIMM A", A), ("DIMM B", B)], [("DIMM A", B), ("DIMM B", A)])
    nearby = [a + 64 for a in ERR]
    assert all(a // PAGE == b // PAGE for a, b in zip(ERR, nearby))
    status, text = compare(_run(swap[0], ERR), _run(swap[1], nearby))
    assert "a module is faulty" in text


def test_one_coinciding_error_does_not_decide():
    # 20 errors before the swap, 1 after at one of the same addresses: unclear, not "the slot".
    swap = ([("DIMM A", A), ("DIMM B", B)], [("DIMM A", B), ("DIMM B", A)])
    status, text = compare(_run(swap[0], ERR), _run(swap[1], ERR[:1]))
    assert status == Status.FAIL and "unclear" in text and "slot or the board" not in text
    # Half the same, half moved: unclear too.
    status, text = compare(_run(swap[0], ERR), _run(swap[1], ERR[:10] + OTHER[:10]))
    assert "unclear" in text


def test_ecc_status_and_errors_before_the_run(tmp_path):
    from computertestsuite.core.sysinfo import _ecc_widths, ecc_status, format_ecc

    assert _ecc_widths({"Total Width": "72 bits", "Data Width": "64 bits"})
    assert not _ecc_widths({"Total Width": "64 bits", "Data Width": "64 bits"})
    # No EDAC controller: ECC modules that don't do ECC are worth saying.
    assert format_ecc(ecc_status([{"ecc": False}], tmp_path)) == ["no (ordinary memory without error correction)"]
    assert "not active" in format_ecc(ecc_status([{"ecc": True}], tmp_path))[0]
    assert "run as root" in format_ecc(ecc_status([], tmp_path))[0]  # modules unknown: don't guess
    # Active, with corrected errors counted since boot on one module.
    mc = tmp_path / "devices" / "system" / "edac" / "mc" / "mc0"
    (mc / "dimm1").mkdir(parents=True)
    (mc / "mc_name").write_text("Skylake Socket#0 IMC#0\n")
    (mc / "ce_count").write_text("12\n")
    (mc / "ue_count").write_text("0\n")
    (mc / "dimm1" / "dimm_label").write_text("CPU_SrcID#0_MC#0_Chan#1_DIMM#0\n")
    (mc / "dimm1" / "dimm_edac_mode").write_text("SECDED\n")
    (mc / "dimm1" / "dimm_ce_count").write_text("12\n")
    lines = format_ecc(ecc_status([{"ecc": True}], tmp_path))
    assert lines[0] == "active (Skylake Socket#0 IMC#0, SECDED)"
    assert lines[1] == ("12 corrected error(s) logged since boot, before this run, "
                        "on CPU_SrcID#0_MC#0_Chan#1_DIMM#0 (12)")


def test_edac_controller_without_ecc_is_not_active(tmp_path):
    from computertestsuite.core.sysinfo import ecc_status, format_ecc

    mc = tmp_path / "devices" / "system" / "edac" / "mc" / "mc0"
    (mc / "dimm0").mkdir(parents=True)
    (mc / "mc_name").write_text("ie31200\n")
    (mc / "dimm0" / "dimm_edac_mode").write_text("None\n")
    e = ecc_status([{"ecc": True}], tmp_path)
    assert not e["active"] and e["state"] == "off"
    assert format_ecc(e)[0].startswith("not active: the memory controller (ie31200) reports no error correction")
    (mc / "dimm0" / "dimm_edac_mode").write_text("Unknown\n")  # the driver doesn't say
    assert format_ecc(ecc_status([], tmp_path))[0].startswith("unknown: an EDAC driver is loaded (ie31200)")


def test_detection_only_edac_modes_are_not_ecc(tmp_path):
    from computertestsuite.core.sysinfo import ecc_status, format_ecc

    mc = tmp_path / "devices" / "system" / "edac" / "mc" / "mc0"
    (mc / "dimm0").mkdir(parents=True)
    (mc / "mc_name").write_text("test\n")
    # The kernel writes "PARITY" (edac_mc_sysfs.c); detection only, no correction (edac.h).
    for mode in ("PARITY", "EC", "Parity"):
        (mc / "dimm0" / "dimm_edac_mode").write_text(f"{mode}\n")
        e = ecc_status([{"ecc": True}], tmp_path)
        assert not e["active"] and e["state"] == "detect", mode
        assert "only detects errors" in format_ecc(e)[0]
    for mode in ("Reserved", "Bogus"):  # not a known correction mode: never "active"
        (mc / "dimm0" / "dimm_edac_mode").write_text(f"{mode}\n")
        assert ecc_status([], tmp_path)["state"] == "unknown", mode
    for mode in ("SECDED", "S4ECD4ED", "S16ECD16ED"):
        (mc / "dimm0" / "dimm_edac_mode").write_text(f"{mode}\n")
        assert ecc_status([], tmp_path)["active"], mode
    # Older drivers report the mode per chip-select row.
    (mc / "dimm0" / "dimm_edac_mode").write_text("Unknown\n")
    (mc / "csrow0").mkdir()
    (mc / "csrow0" / "edac_mode").write_text("SECDED\n")
    assert ecc_status([], tmp_path)["active"]
