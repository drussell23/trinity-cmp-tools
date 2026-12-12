"""Contracts of footprint_watch.py and footprint_report.py. Reads only; writes only under tmp_path."""
import asyncio
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import footprint_report as fr  # noqa: E402
import footprint_watch as fw  # noqa: E402

CFG_PATH = HERE / "footprint_watch.json"


@pytest.fixture
def cfg(tmp_path):
    cfg = fw.load_config(CFG_PATH)
    cfg["paths"].update(log_dir=str(tmp_path / "logs"), ov_debug_glob=str(tmp_path / "ov" / "bt-*" / "debug.log"),
                        spend_ledger=str(tmp_path / "ledger.db"), out_dir=str(tmp_path / "out"))
    (tmp_path / "logs").mkdir()
    return cfg


def table(*procs):
    return {p.pid: p for p in procs}


K = fw.Proc(10, 1, "/venv/bin/python unified_supervisor.py", "/venv/bin/python")
ROLES = fw.Roles(json.loads(CFG_PATH.read_text())["roles"])


# ------------------------------------------------------------------ whose process is it

def test_a_named_process_and_its_descendants_are_jarvis_and_nothing_else_is():
    child = fw.Proc(11, 10, "/venv/bin/python -m backend.embedder --secret=abc", "/venv/bin/python")
    grand = fw.Proc(12, 11, "/usr/bin/vm_stat", "/usr/bin/vm_stat")
    chrome = fw.Proc(20, 1, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    roles = ROLES.assign(table(K, child, grand, chrome))
    assert roles == {10: "kernel", 11: "kernel/backend.embedder", 12: "kernel/vm_stat"}


def test_a_child_with_a_role_of_its_own_keeps_it():
    worker = fw.Proc(11, 10, "/venv/bin/python backend/ghost_hands/cgevent_worker.py", "/venv/bin/python")
    assert ROLES.assign(table(K, worker))[11] == "hands_worker"


def test_a_parent_loop_or_a_missing_parent_ends_and_assigns_nothing():
    a, b = fw.Proc(30, 31, "x", "/bin/x"), fw.Proc(31, 30, "y", "/bin/y")
    orphan = fw.Proc(40, 9999, "z", "/bin/z")
    assert ROLES.assign(table(a, b, orphan)) == {}


def test_a_childs_name_never_carries_its_arguments():
    proc = fw.Proc(1, 0, "/usr/bin/curl -H 'Authorization: Bearer sk-secret' https://x", "/usr/bin/curl")
    assert fw.child_name(proc) == "curl"
    script = fw.Proc(2, 0, "python3 /a/b/tool.py --token sk-secret", "/usr/bin/python3")
    assert fw.child_name(script) == "tool.py"


def test_an_app_is_named_by_its_bundle():
    helper = "/Applications/Google Chrome.app/Contents/Frameworks/X.framework/Helpers/Google Chrome Helper (Renderer).app/Contents/MacOS/Google Chrome Helper (Renderer)"
    assert fw.app_name(helper) == "Google Chrome"
    assert fw.app_name("/usr/sbin/cfprefsd") == "cfprefsd"
    assert fw.app_name("") == "?"


def test_ps_lines_that_are_not_processes_are_ignored():
    got = fw.parse_table("  10     1 /bin/a b c\ngarbage\n 11 x /bin/y\n", "10 /bin/a\n")
    assert list(got) == [10] and got[10] == fw.Proc(10, 1, "/bin/a b c", "/bin/a")


# ------------------------------------------------------------------ rates

def test_a_rate_needs_two_readings_and_never_goes_negative():
    rates = fw.Rates()
    assert rates.of(1, 100.0, {"cpu_ms": 50.0}) == {"cpu_ms_per_s": None}
    assert rates.of(1, 110.0, {"cpu_ms": 150.0}) == {"cpu_ms_per_s": 10.0}
    assert rates.of(1, 120.0, {"cpu_ms": 100.0}) == {"cpu_ms_per_s": 0.0}     # a pid reused: counters restart
    assert rates.of(1, 120.0, {"cpu_ms": 100.0}) == {"cpu_ms_per_s": None}    # no time passed


def test_ended_processes_are_forgotten():
    rates = fw.Rates()
    for pid in range(50):
        rates.of(pid, 1.0, {"cpu_ms": 1.0})
    rates.keep([3])
    assert list(rates._last) == [3]


# ------------------------------------------------------------------ following files

def test_tail_gives_only_new_complete_lines(tmp_path):
    path = tmp_path / "a.log"
    path.write_text("old line\n")
    tail = fw.Tail(str(path), False, 1 << 20)
    assert tail.read() == []                                  # what was there before is not replayed
    with open(path, "a") as fh:
        fh.write("one\ntw")
    assert tail.read() == ["one"]
    with open(path, "a") as fh:
        fh.write("o\n")
    assert tail.read() == ["two"]


def test_tail_survives_truncation_replacement_and_absence(tmp_path):
    path = tmp_path / "a.log"
    tail = fw.Tail(str(path), False, 1 << 20)
    assert tail.read() == []                                  # not there yet
    path.write_text("first\n")
    assert tail.read() == ["first"]                           # born later: read whole
    path.write_text("x\n")                                    # truncated and rewritten shorter
    assert tail.read() == ["x"]
    path.unlink()
    assert tail.read() == []
    path.write_text("again\n")                                # a new file under the same name
    assert tail.read() == ["again"]


def test_tail_reads_a_bounded_amount_per_tick_and_loses_nothing(tmp_path):
    path = tmp_path / "a.log"
    tail = fw.Tail(str(path), True, 16)
    path.write_text("".join(f"line{i}\n" for i in range(20)))
    got = []
    for _ in range(40):
        got += tail.read()
    assert got == [f"line{i}" for i in range(20)]


def test_follow_moves_to_a_newer_file_and_reads_it_whole(tmp_path):
    old = tmp_path / "supervisor-1.log"
    old.write_text("before the sampler\n")
    os.utime(old, (time.time() - 100, time.time() - 100))
    follow = fw.Follow(str(tmp_path / "supervisor-*.log"), 1 << 20, time.time() + 1)
    assert follow.read() == []                                # born before the start: from its end
    new = tmp_path / "supervisor-2.log"
    new.write_text("boot line\n")
    follow._started = time.time() - 5
    assert follow.read() == ["boot line"]
    assert fw.Follow(str(tmp_path / "none-*.log"), 10, 0.0).read() == []


# ------------------------------------------------------------------ parsing what the Mac says

VM = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                3000.
Pages active:                            200000.
Pages inactive:                            1000.
Pages speculative:                          500.
Pages wired down:                        100000.
"Translation faults":                    999999.
Pages stored in compressor:              400000.
Pages occupied by compressor:            150000.
Pageins:                                  50000.
Pageouts:                                   200.
Swapins:                                   7000.
Swapouts:                                  9000.
"""


def test_vm_stat_and_swap_are_read_as_numbers():
    size, pages = fw.parse_vm_stat(VM)
    assert size == 16384 and pages["pages free"] == 3000 and pages["translation faults"] == 999999
    assert pages["pages occupied by compressor"] == 150000 and pages["swapouts"] == 9000
    assert fw.parse_swap("total = 10240.00M  used = 8764.75M  free = 1475.25M  (encrypted)") == {
        "total": 10240.0, "used": 8764.75, "free": 1475.25}
    assert fw.parse_vm_stat("nothing") == (0, {}) and fw.parse_swap("") == {}


def canned(vm=VM, level="1", pageins=None):
    text = vm if pageins is None else vm.replace("Pageins:                                  50000.", f"Pageins: {pageins}.")
    async def run(cmd, timeout):
        return text if cmd[0] == "vm_stat" else f"17179869184\n{level}\n50\ntotal = 10240.00M  used = 100.00M  free = 1.00M\n"
    return run


def test_the_system_reading_reports_memory_and_marks_pressure(cfg, monkeypatch):
    shared = fw.Shared()
    system = fw.System(cfg, shared)
    monkeypatch.setattr(fw, "run", canned())
    row = asyncio.run(system.collect())[0]
    assert row["free_pct"] == round(100 * 4500 * 16384 / 17179869184, 1)
    assert row["compressor_mb"] == round(150000 * 16384 / 2**20, 1) and row["swap_mb"]["used"] == 100.0
    assert row["pageins_per_s"] is None and row["pressured"] is False and shared.pressured is False
    monkeypatch.setattr(fw, "run", canned(level="2"))
    assert asyncio.run(system.collect())[0]["pressured"] is True and shared.pressured is True


def test_a_page_in_storm_alone_marks_pressure(cfg, monkeypatch):
    shared = fw.Shared()
    system = fw.System(cfg, shared)
    monkeypatch.setattr(fw, "run", canned())
    asyncio.run(system.collect())
    system._last = (time.time() - 1.0, system._last[1])
    monkeypatch.setattr(fw, "run", canned(pageins=50000 + 10 * cfg["pressure"]["pageins_per_s"]))
    row = asyncio.run(system.collect())[0]
    assert row["pageins_per_s"] > cfg["pressure"]["pageins_per_s"] and shared.pressured is True


# ------------------------------------------------------------------ stages, stalls, lag

def test_boot_stages_are_named_and_the_rest_of_the_line_is_not_kept(cfg):
    stages = fw.Stages(cfg, fw.Shared())
    lines = ["10:54:40.112  INFO      jarvis.kernel  ━━ 🚀 BOOT │ Zone 5.1 | Phase 1: Preflight",
             "10:54:23.780  INFO      jarvis.kernel  [Kernel] Phase -1: Clean Slate (v181.0)",
             "10:54:41.106  INFO      jarvis.shutdown.diagnostics  [CHECKPOINT] Checkpoint 'preflight_complete' reached (from unified_supervisor.py:_p",
             "10:54:41.156  INFO      backend.core.memory_budget_broker  Phase transition: BOOT_CRITICAL -> BOOT_OPTIONAL",
             "10:55:00.000  INFO      voice  the user said: my password is hunter2"]
    rows = stages.rows(lines)
    assert [r["name"] for r in rows] == ["5.1 | Phase 1: Preflight", "-1: Clean Slate", "preflight_complete",
                                         "BOOT_CRITICAL -> BOOT_OPTIONAL"]
    assert rows[0]["clock"] == "10:54:40.112" and "hunter2" not in json.dumps(rows)


def test_stalls_and_lag_are_numbers_only(cfg):
    stalls = fw.Stalls(cfg, fw.Shared())
    head = "===== STALL DUMP past the cap of 8 in 900 s, the worst stall yet: capture 26 of this run — loop wedged 5.24s — 2026-12-03T11:33:50 ====="
    assert stalls.stall_rows("kernel", [head, '  File "x.py", line 3 in f']) == [
        {"kind": "stall", "loop": "kernel", "seconds": 5.24}]
    said = "held: gc: generation 2 collection RUNNING NOW for 4.50s"
    assert stalls.stall_rows("kernel", [said, head, "held: speech gate: free", said, head]) == [
        {"kind": "stall", "loop": "kernel", "seconds": 5.24, "collector": "generation 2 collection RUNNING NOW for 4.50s"},
        {"kind": "stall", "loop": "kernel", "seconds": 5.24}]
    lag = "2026-12-03T11:05:54 [Ouroboros.ControlPlaneWatchdog] WARNING [ControlPlaneStarvation] lag_ms=860.3 (requested=100.0 observed=960.3)"
    assert stalls.lag_rows([lag, "other"]) == [{"kind": "lag", "loop": "ov", "ms": 860.3}]


def test_the_stall_reading_follows_both_loops_and_the_newest_ov_session(cfg, tmp_path):
    logs = Path(cfg["paths"]["log_dir"])
    (logs / "loop-stalls.log").write_text("===== STALL DUMP 1/8 in 900 s — loop wedged 9.00s — old =====\n")
    stalls = fw.Stalls(cfg, fw.Shared(started=time.time() - 5))
    with open(logs / "loop-stalls.log", "a") as fh:
        fh.write("===== STALL DUMP 2/8 in 900 s — loop wedged 1.50s — new =====\n")
    (logs / "ov-loop-stalls.log").write_text("===== STALL DUMP 1/8 in 900 s — loop wedged 2.25s — new =====\n")
    session = tmp_path / "ov" / "bt-1"
    session.mkdir(parents=True)
    (session / "debug.log").write_text("x [ControlPlaneStarvation] lag_ms=700.0 y\n")
    rows = asyncio.run(stalls.collect())
    assert sorted((r["kind"], r["loop"], r.get("seconds", r.get("ms"))) for r in rows) == [
        ("lag", "ov", 700.0), ("stall", "kernel", 1.5), ("stall", "ov", 2.25)]


# ------------------------------------------------------------------ libraries, context, calls

def test_library_families_are_found_from_mapped_file_names(cfg):
    libs = fw.Libs(cfg, fw.Shared())
    listing = "p123\nfcwd\nn/Users/x\nftxt\nn/venv/lib/python3.11/site-packages/torch/lib/libtorch_cpu.dylib\nftxt\nn/venv/site-packages/numpy/core/_multiarray_umath.so\nf5\nn/models/ecapa.mlmodelc/model.mil\nf6\nn->0xabc\n"
    assert libs.families(listing) == (("model_weights", "numpy", "torch"), 4)
    assert libs.families("") == ((), 0)


def test_libraries_are_reported_once_until_they_change(cfg, monkeypatch):
    shared = fw.Shared(roles={10: "kernel", os.getpid(): "sampler"})
    libs = fw.Libs(cfg, shared)
    listing = {"text": "n/a/numpy/x.so\n"}
    async def run(cmd, timeout):
        assert cmd[:2] == ["lsof", "-p"] and cmd[2] == "10"
        return listing["text"]
    monkeypatch.setattr(fw, "run", run)
    assert [r["families"] for r in asyncio.run(libs.collect())] == [["numpy"]]
    assert asyncio.run(libs.collect()) == []
    listing["text"] = "n/a/numpy/x.so\nn/a/scipy/y.so\n"
    assert [r["families"] for r in asyncio.run(libs.collect())] == [["numpy", "scipy"]]
    shared.roles = {}
    asyncio.run(libs.collect())
    assert libs._seen == {}


class _Info:
    def __init__(self, mb):
        self.ri_phys_footprint = int(mb * 2**20)


def test_other_apps_are_grouped_by_bundle_ranked_and_never_include_jarvis(cfg, monkeypatch):
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    procs = [fw.Proc(1, 0, "c", chrome), fw.Proc(2, 1, "h", chrome.replace("MacOS/Google Chrome", "Helpers/H.app/Contents/MacOS/H")),
             fw.Proc(3, 0, "code", "/Applications/Visual Studio Code.app/Contents/MacOS/Electron"), K, fw.Proc(5, 0, "gone", "/bin/gone")]
    sizes = {1: 1000, 2: 500, 3: 800, 10: 9000}
    monkeypatch.setattr(fw, "rusage", lambda pid: _Info(sizes[pid]) if pid in sizes else None)
    cfg["context_top"] = 1
    shared = fw.Shared(table=table(*procs), roles={10: "kernel"})
    assert asyncio.run(fw.Context(cfg, shared).collect()) == [
        {"kind": "context", "apps": [{"name": "Google Chrome", "footprint_mb": 1500.0, "procs": 2}]}]
    assert asyncio.run(fw.Context(cfg, fw.Shared()).collect()) == []


def ledger(path, rows):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE holds (id TEXT, provider TEXT, model TEXT, job TEXT, mode TEXT, state TEXT, "
               "created_at REAL, closed_at REAL, actual_usd REAL, detail TEXT)")
    db.executemany("INSERT INTO holds VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def test_paid_calls_are_read_without_their_content_and_without_writing(cfg):
    path = cfg["paths"]["spend_ledger"]
    ledger(path, [("a", "claude", "m1", "voice", "realtime", "settled", 100.0, 102.5, 0.01, '{"usage": "secret words"}'),
                  ("b", "doubleword", "m2", "ov", "realtime", "settled", 200.0, 230.0, 0.02, ""),
                  ("c", "claude", "m1", "voice", "realtime", "open", 300.0, None, None, "")])
    before = os.stat(path).st_mtime_ns
    rows = fw.closed_calls(path, 150.0)
    assert rows == [{"kind": "call", "provider": "doubleword", "model": "m2", "job": "ov", "mode": "realtime",
                     "state": "settled", "duration_s": 30.0, "usd": 0.02, "closed_at": 230.0}]
    assert "secret" not in json.dumps(fw.closed_calls(path, 0.0)) and os.stat(path).st_mtime_ns == before
    assert fw.closed_calls(str(Path(path).with_name("absent.db")), 0.0) == []


def test_the_ledger_is_opened_so_that_it_cannot_be_written(cfg, monkeypatch):
    path, opened = cfg["paths"]["spend_ledger"], []
    ledger(path, [])
    real = sqlite3.connect
    monkeypatch.setattr(fw.sqlite3, "connect", lambda *a, **k: opened.append((a, k)) or real(*a, **k))
    fw.closed_calls(path, 0.0)
    (args, kwargs), = opened
    db = real(*args, **kwargs)
    with pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM holds")
    db.close()


def test_each_paid_call_is_reported_once(cfg):
    ledger(cfg["paths"]["spend_ledger"], [("a", "claude", "m", "j", "realtime", "settled", 1.0, time.time() + 50, 0.0, "")])
    calls = fw.Calls(cfg, fw.Shared())
    assert len(asyncio.run(calls.collect())) == 1 and asyncio.run(calls.collect()) == []


# ------------------------------------------------------------------ the collector and first tokens

def test_the_collection_record_becomes_rows_named_by_role():
    roles = {10: "kernel"}
    pause = json.dumps({"kind": "pause", "t": 5.0, "pid": 10, "generation": 2, "ms": 812.5, "collected": 9})
    totals = json.dumps({"kind": "totals", "t": 6.0, "pid": 77, "count": [9, 2, 1], "total_ms": [1.0, 2.0, 812.5],
                         "max_ms": [0.2, 1.5, 812.5], "dropped": 0})
    assert fw.collector_row(pause, roles) == {"kind": "gc_pause", "pid": 10, "role": "kernel", "at": 5.0,
                                              "generation": 2, "ms": 812.5}
    got = fw.collector_row(totals, roles)
    assert got["kind"] == "gc_totals" and got["role"] == "?" and got["count"] == [9, 2, 1] and got["max_ms"][2] == 812.5
    for junk in ("", "not json", "[1]", '{"kind": "pause"}', '{"pid": "x", "kind": "pause"}', '{"pid": 1, "kind": "other"}'):
        assert fw.collector_row(junk, roles) is None


def test_the_collector_reading_follows_the_record_from_its_end(cfg):
    path = Path(cfg["paths"]["log_dir"]) / cfg["paths"]["gc_log"]
    path.write_text(json.dumps({"kind": "pause", "t": 1.0, "pid": 10, "generation": 2, "ms": 99.0}) + "\n")
    reading = fw.Collector(cfg, fw.Shared(roles={10: "kernel"}))
    assert asyncio.run(reading.collect()) == []              # an earlier session's lines are not this capture's
    with open(path, "a") as fh:
        fh.write(json.dumps({"kind": "pause", "t": 2.0, "pid": 10, "generation": 1, "ms": 60.0}) + "\ngarbage\n")
    assert [(r["kind"], r["ms"], r["role"]) for r in asyncio.run(reading.collect())] == [("gc_pause", 60.0, "kernel")]


def test_first_tokens_are_given_once_and_only_from_this_capture():
    state = {"samples": {"m1": [{"ttft_ms": 900, "sample_unix": 50.0}, {"ttft_ms": 1200, "sample_unix": 150.0}],
                         "m2": [{"ttft_ms": 300, "sample_unix": 120.0}, {"sample_unix": 130.0}, "junk"],
                         "m3": "junk"}}
    seen = set()
    assert fw.first_tokens(state, 100.0, seen) == [
        {"kind": "first_token", "model": "m2", "ms": 300.0, "at": 120.0},
        {"kind": "first_token", "model": "m1", "ms": 1200.0, "at": 150.0}]
    assert fw.first_tokens(state, 100.0, seen) == []
    state["samples"]["m1"] = [{"ttft_ms": 700, "sample_unix": 160.0}]          # the other process rewrote the file
    assert [r["ms"] for r in fw.first_tokens(state, 100.0, seen)] == [700.0]
    for junk in (None, [], {"samples": []}, {}):
        assert fw.first_tokens(junk, 0.0, set()) == []


def test_the_first_token_file_is_read_only_when_it_changes_and_a_torn_read_is_a_fault(cfg, tmp_path):
    path = tmp_path / "ttft.json"
    cfg["paths"]["first_token_state"] = str(path)
    reading = fw.FirstToken(cfg, fw.Shared(started=100.0))
    assert asyncio.run(reading.collect()) == []              # not there yet
    path.write_text(json.dumps({"samples": {"m": [{"ttft_ms": 500, "sample_unix": 200.0}]}}))
    before = os.stat(path).st_mtime_ns
    assert len(asyncio.run(reading.collect())) == 1 and asyncio.run(reading.collect()) == []
    assert os.stat(path).st_mtime_ns == before
    path.write_text(json.dumps({"samples": {"m": [{"ttft_ms": 1, "sample_unix": 201.0}]}}))
    os.utime(path, ns=(before, before))
    assert asyncio.run(reading.collect()) == []              # unchanged by its timestamp: not opened again
    path.write_text('{"samples": {"m": [')
    os.utime(path, ns=(before + 10**9, before + 10**9))
    fault = asyncio.run(fw.measure(reading, cfg, fw.Backoff(cfg["faults"])))
    assert fault[0]["kind"] == "fault" and fault[0]["reading"] == "first_token"
    path.write_text(json.dumps({"samples": {"m": [{"ttft_ms": 800, "sample_unix": 300.0}]}}))
    os.utime(path, ns=(before + 10**9, before + 10**9))      # the same timestamp the torn read saw
    assert [r["ms"] for r in asyncio.run(reading.collect())] == [800.0]         # retried once the file is whole


# ------------------------------------------------------------------ the schedule

class Fake(fw.Reading):
    def __init__(self, cfg, shared, name, behaviour, adaptive=False):
        super().__init__(cfg, shared)
        self.name, self.adaptive, self._behaviour, self.ticks = name, adaptive, behaviour, 0

    async def collect(self):
        self.ticks += 1
        return await self._behaviour(self.ticks)


async def _ok(n):
    return [{"kind": "x", "n": n}]


async def _boom(n):
    raise ValueError("no")


async def _hang(n):
    await asyncio.sleep(60)


def test_a_failed_reading_becomes_a_fault_row_and_a_timeout_does_too(cfg):
    cfg["timeouts_s"]["collector"] = 0.05
    wait = fw.Backoff(cfg["faults"])
    rows = asyncio.run(fw.measure(Fake(cfg, fw.Shared(), "a", _boom), cfg, wait))
    assert rows == [{"kind": "fault", "reading": "a", "count": 1, "error": "ValueError: no"}]
    rows = asyncio.run(fw.measure(Fake(cfg, fw.Shared(), "b", _hang), cfg, fw.Backoff(cfg["faults"])))
    assert rows[0]["kind"] == "fault" and rows[0]["error"].startswith("TimeoutError")


def test_a_reading_that_recovers_returns_to_its_own_period(cfg):
    wait = fw.Backoff(cfg["faults"])
    asyncio.run(fw.measure(Fake(cfg, fw.Shared(), "a", _boom), cfg, wait))
    assert wait.delay(5.0) > 5.0
    assert asyncio.run(fw.measure(Fake(cfg, fw.Shared(), "a", _ok), cfg, wait)) == [{"kind": "x", "n": 1}]
    assert wait.delay(5.0) == 5.0


def test_cancellation_is_never_recorded_as_a_fault(cfg):
    async def go():
        task = asyncio.create_task(fw.measure(Fake(cfg, fw.Shared(), "a", _hang), cfg, fw.Backoff(cfg["faults"])))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())


def test_backoff_reports_the_first_failure_then_every_nth_and_caps_its_delay(cfg):
    faults = dict(cfg["faults"], report_every=3, backoff_factor=2, backoff_max_s=40)
    wait = fw.Backoff(faults)
    reported = [bool(wait.failed("r", ValueError("x"))) for _ in range(7)]
    assert reported == [True, False, True, False, False, True, False]
    assert wait.delay(5.0) == 40 and fw.Backoff(faults).delay(5.0) == 5.0
    one = fw.Backoff(faults)
    one.failed("r", ValueError("x"))
    assert one.delay(5.0) == 10.0
    one.ok()
    assert one.delay(5.0) == 5.0


def test_only_adaptive_readings_speed_up_under_pressure(cfg):
    shared = fw.Shared()
    fast, slow = Fake(cfg, shared, "procs", _ok, adaptive=True), Fake(cfg, shared, "power", _ok)
    assert fw.period_of(fast, cfg, shared) == cfg["periods_s"]["procs"]
    shared.pressured = True
    assert fw.period_of(fast, cfg, shared) == cfg["pressure"]["fast_period_s"]
    assert fw.period_of(slow, cfg, shared) == cfg["periods_s"]["power"]


def test_one_failing_reading_does_not_stop_another_and_stop_ends_both_promptly(cfg):
    cfg["periods_s"].update(good=0.01, bad=0.01)
    cfg["faults"].update(backoff_max_s=0.02)
    async def go():
        shared, out, stop = fw.Shared(), asyncio.Queue(), asyncio.Event()
        good, bad = Fake(cfg, shared, "good", _ok), Fake(cfg, shared, "bad", _boom)
        tasks = [asyncio.create_task(fw.drive(r, cfg, out, stop)) for r in (good, bad)]
        await asyncio.sleep(0.2)
        stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1.0)
        return good.ticks, bad.ticks, [out.get_nowait() for _ in range(out.qsize())]
    good, bad, rows = asyncio.run(go())
    assert good >= 5 and bad >= 2
    assert all("t" in row for row in rows) and {row["kind"] for row in rows} == {"x", "fault"}


def test_a_reading_far_later_than_its_period_is_marked_as_a_gap():
    assert fw.gap_row("procs", None, 100.0, 5.0, 4) == []                      # the first reading
    assert fw.gap_row("procs", 100.0, 120.0, 5.0, 4) == []                     # exactly at the bound
    assert fw.gap_row("procs", 100.0, 420.5, 5.0, 4) == [{"kind": "gap", "reading": "procs", "seconds": 320.5}]


def test_a_sleep_between_readings_is_written_before_the_next_rows(cfg, monkeypatch):
    cfg["periods_s"]["procs"] = 0.01
    clock = iter([1000.0, 1000.0, 5000.0] + [5000.0] * 50)
    async def go():
        out, stop = asyncio.Queue(), asyncio.Event()
        reading = Fake(cfg, fw.Shared(), "procs", _ok)
        real = time.time
        monkeypatch.setattr(fw.time, "time", lambda: next(clock))
        task = asyncio.create_task(fw.drive(reading, cfg, out, stop))
        while reading.ticks < 2:
            await asyncio.sleep(0.005)
        stop.set()
        await asyncio.wait_for(task, 1.0)
        monkeypatch.setattr(fw.time, "time", real)
        return [out.get_nowait()["kind"] for _ in range(out.qsize())]
    assert asyncio.run(go())[:3] == ["x", "gap", "x"]


def test_a_long_period_does_not_delay_stopping(cfg):
    cfg["periods_s"]["slow"] = 3600
    async def go():
        out, stop = asyncio.Queue(), asyncio.Event()
        task = asyncio.create_task(fw.drive(Fake(cfg, fw.Shared(), "slow", _ok), cfg, out, stop))
        await asyncio.sleep(0.05)
        began = time.monotonic()
        stop.set()
        await asyncio.wait_for(task, 1.0)
        return time.monotonic() - began
    assert asyncio.run(go()) < 0.5


def test_the_writer_writes_every_row_as_a_line_and_ends_on_the_sentinel(tmp_path):
    async def go(fh):
        out = asyncio.Queue()
        for row in ({"kind": "a"}, {"kind": "b"}, None):
            out.put_nowait(row)
        await fw.write(out, fh)
    path = tmp_path / "o.jsonl"
    with open(path, "w") as fh:
        asyncio.run(go(fh))
    assert [json.loads(line)["kind"] for line in path.read_text().splitlines()] == ["a", "b"]


def test_a_row_is_on_disk_before_the_next_one_arrives(tmp_path):
    path = tmp_path / "o.jsonl"
    async def go(fh):
        out = asyncio.Queue()
        task = asyncio.create_task(fw.write(out, fh))
        out.put_nowait({"kind": "a"})
        await asyncio.sleep(0.05)
        on_disk = path.read_text()                         # what a killed session would keep
        out.put_nowait(None)
        await task
        return on_disk
    with open(path, "w") as fh:
        assert asyncio.run(go(fh)) == '{"kind":"a"}\n'


# ------------------------------------------------------------------ files and configuration

def test_the_capture_is_private_and_never_overwrites(tmp_path):
    path = tmp_path / "caps" / "c.jsonl"
    with fw.open_private(path) as fh:
        fh.write("x")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    with pytest.raises(FileExistsError):
        fw.open_private(path)


def test_the_shipped_configuration_is_complete_and_every_pattern_compiles():
    import re
    cfg = fw.load_config(CFG_PATH)
    assert set(cfg["periods_s"]) == {kind.name for kind in fw.READINGS}
    assert all(period > 0 for period in cfg["periods_s"].values()) and len(cfg["digest"]) == 12
    patterns = list(cfg["roles"].values()) + list(cfg["library_families"].values()) + cfg["patterns"]["stage"] + [
        cfg["patterns"]["stall"], cfg["patterns"]["lag"]]
    assert all(re.compile(text) for text in patterns)
    assert all("name" in re.compile(text).groupindex for text in cfg["patterns"]["stage"])


def test_a_configuration_missing_a_section_is_refused_by_name(tmp_path):
    cfg = json.loads(CFG_PATH.read_text())
    del cfg["roles"], cfg["patterns"]
    path = tmp_path / "c.json"
    path.write_text(json.dumps(cfg))
    with pytest.raises(SystemExit) as refused:
        fw.load_config(path)
    assert "roles" in str(refused.value) and "patterns" in str(refused.value)


def test_no_function_is_longer_than_thirty_executable_lines():
    import ast
    for name in ("footprint_watch.py", "footprint_report.py"):
        src = (HERE / name).read_text()
        text = src.splitlines()
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            body = node.body[1:] if ast.get_docstring(node) is not None else node.body
            lines = {n for part in body for sub in ast.walk(part) if hasattr(sub, "lineno")
                     for n in range(sub.lineno, sub.end_lineno + 1)}
            count = sum(1 for n in lines if text[n - 1].strip() and not text[n - 1].strip().startswith("#"))
            assert count <= 30, f"{name}:{node.name} has {count} lines"


# ------------------------------------------------------------------ the report

def capture(tmp_path, rows, torn=False):
    path = tmp_path / "cap.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + ("\n{\"kind\": \"pro" if torn else "\n"))
    return str(path)


ROWS = [
    {"kind": "meta", "t": 1000.0, "unavailable": {"gc_times": "not recorded by JARVIS"}},
    {"kind": "proc", "t": 1000.0, "pid": 1, "role": "kernel", "footprint_mb": 400.0, "cpu_ms_per_s": None, "wakeups_per_s": None, "pageins_per_s": None},
    {"kind": "proc", "t": 1000.0, "pid": 9, "role": "sampler", "footprint_mb": 20.0},
    {"kind": "stage", "t": 1001.0, "name": "Phase 1: Preflight", "clock": "10:00:01"},
    {"kind": "proc", "t": 1005.0, "pid": 1, "role": "kernel", "footprint_mb": 900.0, "cpu_ms_per_s": 100.0, "wakeups_per_s": 10.0, "pageins_per_s": 3.0},
    {"kind": "proc", "t": 1005.0, "pid": 2, "role": "ov_engine", "footprint_mb": 600.0, "cpu_ms_per_s": 50.0, "wakeups_per_s": 4.0, "pageins_per_s": 0.0},
    {"kind": "stage", "t": 1006.0, "name": "Phase 3: Backend", "clock": "10:00:06"},
    {"kind": "proc", "t": 1010.0, "pid": 1, "role": "kernel", "footprint_mb": 1200.0, "cpu_ms_per_s": 300.0, "wakeups_per_s": 30.0, "pageins_per_s": 9.0},
    {"kind": "proc", "t": 1010.0, "pid": 2, "role": "ov_engine", "footprint_mb": 700.0, "cpu_ms_per_s": 50.0, "wakeups_per_s": 6.0, "pageins_per_s": 0.0},
    {"kind": "stage", "t": 5000.0, "name": "after the last reading", "clock": None},
    {"kind": "libs", "t": 1010.0, "pid": 1, "role": "kernel", "families": ["numpy", "torch"], "open_files": 300},
    {"kind": "system", "t": 1010.0, "free_pct": 12.5, "pressure_level": 2, "pressured": True, "swap_mb": {"used": 7000.0}, "pageins_per_s": 950.0, "swapouts_per_s": 5.0, "compressor_mb": 3000.0, "disk_free_gb": 80.0, "load": 6.5},
    {"kind": "system", "t": 1015.0, "free_pct": 30.0, "pressure_level": 1, "pressured": False, "swap_mb": {"used": 6000.0}, "pageins_per_s": 1.0, "swapouts_per_s": 0.0, "compressor_mb": 2000.0, "disk_free_gb": 81.0, "load": 2.0},
    {"kind": "context", "t": 1010.0, "apps": [{"name": "Google Chrome", "footprint_mb": 4700.0, "procs": 30}]},
    {"kind": "context", "t": 1015.0, "apps": [{"name": "Google Chrome", "footprint_mb": 4100.0, "procs": 28}]},
    {"kind": "stall", "t": 1011.0, "loop": "kernel", "seconds": 9.45, "collector": "generation 2 collection RUNNING NOW for 9.10s"},
    {"kind": "gc_totals", "t": 1005.0, "at": 1000.0, "pid": 1, "role": "kernel", "count": [100, 10, 1], "total_ms": [50.0, 50.0, 400.0], "max_ms": [1.0, 9.0, 400.0], "dropped": 0},
    {"kind": "gc_pause", "t": 1012.0, "at": 1011.0, "pid": 1, "role": "kernel", "generation": 2, "ms": 9100.0},
    {"kind": "gc_totals", "t": 1012.0, "at": 1020.0, "pid": 1, "role": "kernel", "count": [300, 30, 2], "total_ms": [150.0, 250.0, 9500.0], "max_ms": [1.0, 9.0, 9100.0], "dropped": 0},
    {"kind": "gc_totals", "t": 1012.0, "at": 1020.0, "pid": 2, "role": "ov_engine", "count": [5, 0, 0], "total_ms": [1.0, 0.0, 0.0], "max_ms": [0.4, 0.0, 0.0], "dropped": 0},
    {"kind": "first_token", "t": 1012.0, "at": 1011.0, "model": "claude-haiku", "ms": 400.0},
    {"kind": "first_token", "t": 1012.0, "at": 1012.0, "model": "claude-haiku", "ms": 3000.0},
    {"kind": "stall", "t": 1012.0, "loop": "kernel", "seconds": 0.5},
    {"kind": "lag", "t": 1012.0, "loop": "ov", "ms": 21205.2},
    {"kind": "call", "t": 1013.0, "provider": "claude", "model": "m", "duration_s": 2.0, "usd": 0.01},
    {"kind": "call", "t": 1014.0, "provider": "claude", "model": "m", "duration_s": 8.0, "usd": 0.03},
    {"kind": "power", "t": 1010.0, "low_power": True, "thermal_limits": {"CPU_Speed_Limit": 80}},
    {"kind": "gap", "t": 1010.0, "reading": "procs", "seconds": 300.0},
    {"kind": "gap", "t": 1010.0, "reading": "power", "seconds": 300.0},
    {"kind": "fault", "t": 1010.0, "reading": "libs", "count": 10, "error": "TimeoutError: "},
]


def test_the_report_states_what_was_measured(tmp_path):
    text = fr.report(fr.load(capture(tmp_path, ROWS, torn=True)), "cap")
    lines = {}
    for line in text.splitlines():
        if line.strip():
            lines.setdefault(line.split()[0], line.split())
    assert "peak total JARVIS footprint: 1900.0 MB" in text
    assert fr.totals(ROWS)[0] == (1000, 400.0)                                     # the sampler is not JARVIS
    assert lines["kernel"][1:4] == ["1200.0", "833.3", "1200.0"] and lines["kernel"][4] == "200.0"
    assert "Phase 1: Preflight      1500.0  -" in text and "Phase 3: Backend        1900.0  400.0" in text
    assert "after the last reading  -       -" in text                             # no reading after it: not a zero
    assert "numpy, torch" in text and "Google Chrome  4700.0" in text
    stall = next(line.split() for line in text.splitlines() if "kernel loop stalls" in line)
    assert stall[-4:] == ["2", "9.45", "0.50", "1"]
    assert next(line.split() for line in text.splitlines() if "ov loop-lag" in line)[-4:] == ["1", "21.21", "21.21", "-"]
    assert lines["kernel"] and next(l.split() for l in text.splitlines() if "300/30/2" in l) == [
        "kernel", "1", "300/30/2", "9100.0", "1", "9.40", "47.00"]             # 9.4 s of a 20 s span in the collector
    assert next(l.split() for l in text.splitlines() if "5/0/0" in l) == ["ov_engine", "2", "5/0/0", "0.4", "0", "-", "-"]
    assert lines["claude-haiku"] == ["claude-haiku", "2", "0.40", "3.00", "3.00"]
    assert "garbage collection: JARVIS wrote no collection record" not in text
    assert lines["claude"] == ["claude", "m", "2", "2.00", "8.00", "0.0400"]
    assert "least free memory %" in text and "12.5" in text and "7000.0" in text and "950.0" in text
    assert "in Low Power Mode    1" in text and "CPU_Speed_Limit=80" in text
    assert "the sampler was not running 1 time(s), 300 s in all" in text
    assert "gc_times: not recorded by JARVIS" in text and "reading 'libs' failed 10 time(s)" in text


def test_a_capture_with_nothing_in_a_section_says_so_and_never_shows_zero(tmp_path):
    text = fr.report(fr.load(capture(tmp_path, ROWS[:2])), "cap")
    assert text.count("nothing recorded") >= 8
    assert "garbage collection: JARVIS wrote no collection record in this capture" in text
    once = fr.report([{"kind": "system", "t": 1.0, "free_pct": 20.0, "pressure_level": 1, "swap_mb": {},
                       "pageins_per_s": None, "swapouts_per_s": None}], "cap")
    assert "peak page-ins per second                               -" in once       # one reading has no rate
    assert fr.report([], "empty").startswith("empty: no rows")


def test_quantile_is_nearest_rank():
    assert fr.quantile([], 0.5) is None and fr.quantile([3.0], 0.9) == 3.0
    assert fr.quantile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0 and fr.quantile([1.0, 2.0, 3.0, 4.0], 0.9) == 4.0


# ------------------------------------------------------------------ the real Mac, read only

def test_one_real_pass_reads_this_mac_and_changes_nothing(tmp_path, cfg):
    cfg["paths"]["log_dir"] = str(Path("~/Library/Logs/JARVIS").expanduser())
    cfg_path, out = tmp_path / "cfg.json", tmp_path / "real.jsonl"
    cfg.pop("digest")
    cfg_path.write_text(json.dumps(cfg))
    done = subprocess.run([sys.executable, str(HERE / "footprint_watch.py"), "--config", str(cfg_path),
                           "--out", str(out), "--once"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    rows = fr.load(str(out))
    kinds = {row["kind"] for row in rows}
    assert {"meta", "proc", "system", "context", "power"} <= kinds, kinds
    assert [row for row in rows if row["kind"] == "fault"] == []
    sampler = [row for row in rows if row.get("role") == "sampler"]
    assert len(sampler) == 1 and 1 < sampler[0]["footprint_mb"] < 200
    system = [row for row in rows if row["kind"] == "system"][0]
    assert 0 < system["free_pct"] < 100 and system["pressure_level"] in (1, 2, 4) and system["swap_mb"]["total"] >= 0
    assert "peak total JARVIS footprint" in fr.report(rows, str(out))
