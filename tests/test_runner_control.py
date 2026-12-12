import json, os, stat, subprocess, sys, threading, time
from pathlib import Path
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import runner_control as rc

@pytest.fixture
def path(tmp_path, monkeypatch):
    p = tmp_path / "state" / "rc.json"
    monkeypatch.setenv("RUNNER_CONTROL", str(p)); monkeypatch.delenv("CMP_LANE", raising=False)
    return p

def lanes(path, **states):
    rc.write(path, {"global_pause": False, "poll_s": 0.01,
                    "lanes": {k: {"state": v, "priority": i, "match": f"<{k}>"} for i, (k, v) in enumerate(states.items())}})

class Stop(Exception): pass
def sleeps(n):
    seen = []
    def sleep(s):
        seen.append(s)
        if len(seen) >= n: raise Stop
    return sleep, seen

def test_no_control_file_means_every_lane_runs(path):
    assert rc.gate(path, os.getpid()) == ""

def test_an_active_lane_passes_and_is_named(path, monkeypatch):
    lanes(path, a="active", b="paused"); monkeypatch.setenv("CMP_LANE", "a")
    assert rc.gate(path, os.getpid()) == "a"

def test_a_paused_lane_is_held_while_another_runs(path, monkeypatch):
    lanes(path, a="active", b="paused"); monkeypatch.setenv("CMP_LANE", "b")
    sleep, seen = sleeps(3)
    with pytest.raises(Stop): rc.gate(path, os.getpid(), sleep)
    assert seen == [0.01, 0.01, 0.01]

def test_a_draining_lane_becomes_paused_at_the_gate_and_stays_held(path, monkeypatch):
    lanes(path, a="active", b="draining"); monkeypatch.setenv("CMP_LANE", "b")
    sleep, _ = sleeps(2)
    with pytest.raises(Stop): rc.gate(path, 4242, sleep)
    doc = rc.read(path)
    assert doc["lanes"]["b"]["state"] == "paused" and doc["lanes"]["b"]["paused_pid"] == 4242
    assert doc["lanes"]["a"] == {"state": "active", "priority": 0, "match": "<a>"}

def test_a_held_lane_runs_once_it_is_set_active(path, monkeypatch):
    lanes(path, b="paused"); monkeypatch.setenv("CMP_LANE", "b")
    def sleep(_): rc.main(["set-lane", "b", "--state", "active"])
    assert rc.gate(path, os.getpid(), sleep) == "b"
    assert "paused_at" not in rc.read(path)["lanes"]["b"]

def test_global_pause_holds_every_lane_and_a_runner_in_no_lane(path, monkeypatch):
    lanes(path, a="active"); rc.main(["global-pause", "on"])
    for lane in ("a", ""):
        monkeypatch.setenv("CMP_LANE", lane) if lane else monkeypatch.delenv("CMP_LANE")
        sleep, _ = sleeps(1)
        with pytest.raises(Stop): rc.gate(path, os.getpid(), sleep)
    rc.main(["global-pause", "off"]); assert rc.gate(path, os.getpid()) == ""

def test_a_runner_in_no_lane_is_not_held_by_a_paused_lane(path):
    lanes(path, b="paused"); assert rc.gate(path, os.getpid()) == ""

def test_an_unreadable_control_file_holds_and_never_passes(path, monkeypatch, capsys):
    path.parent.mkdir(parents=True); path.write_text("{not json"); monkeypatch.setenv("CMP_LANE", "a")
    sleep, seen = sleeps(2)
    with pytest.raises(Stop): rc.gate(path, os.getpid(), sleep)
    assert seen == [rc.DEFAULT_POLL_S] * 2 and capsys.readouterr().err.count("held") == 1

def test_an_unknown_state_holds(path, monkeypatch):
    lanes(path, a="active"); d = rc.read(path); d["lanes"]["a"]["state"] = "weird"; rc.write(path, d)
    monkeypatch.setenv("CMP_LANE", "a"); sleep, _ = sleeps(1)
    with pytest.raises(Stop): rc.gate(path, os.getpid(), sleep)

def test_the_file_is_private_and_no_temp_is_left(path):
    lanes(path, a="active")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["rc.json"]

def test_pause_below_drains_only_lower_priority_active_lanes(path):
    rc.write(path, {"lanes": {"p0": {"state": "active", "priority": 0}, "p1": {"state": "active", "priority": 1},
                              "p1b": {"state": "paused", "priority": 1}}})
    rc.main(["pause-below", "0"]); got = {k: v["state"] for k, v in rc.read(path)["lanes"].items()}
    assert got == {"p0": "active", "p1": "draining", "p1b": "paused"}

def test_a_lane_is_found_from_an_ancestor_command_line(path):
    lanes(path, chain="paused")
    code = f"import sys; sys.path.insert(0, {os.path.dirname(rc.__file__)!r}); import runner_control as r, os; print(r.lane_of(r.read(r.control_path()), os.getpid()))"
    out = subprocess.run(["/bin/sh", "-c", f"{sys.executable} -c \"$0\"; : '<chain>'", code], capture_output=True, text=True)
    assert out.stdout.strip() == "chain", out
    assert rc.lane_of(rc.read(path), os.getpid()) == ""

def test_concurrent_updates_lose_nothing(path):
    lanes(path)
    ts = [threading.Thread(target=rc.main, args=(["set-lane", f"l{i}", "--state", "paused"],)) for i in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(rc.read(path)["lanes"]) == sorted(f"l{i}" for i in range(12))

def test_a_stale_lock_is_cleared(path, monkeypatch):
    lanes(path); lock = path.with_suffix(".lock"); lock.write_text(""); os.utime(lock, (1, 1))
    rc.main(["set-lane", "x"]); assert "x" in rc.read(path)["lanes"] and not lock.exists()
