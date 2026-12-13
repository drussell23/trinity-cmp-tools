import json, os, subprocess, sys
from pathlib import Path
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cleanroom_stub import ROOM  # noqa: E402
from cmp import cache, engine, governor, graph, profiles, schedule

PY = sys.executable
POLICY = {"min_lanes": 2, "max_lanes": 3, "max_pageins_per_s": 1e9, "min_free_mem_mb": 0, "max_load_per_core": 1e9, "look_every_s": 0.05,
          "file_cap_s": 60, "test_timeout_s": 30, "claim_poll_s": 0.05, "thread_caps": {"OMP_NUM_THREADS": 1}, "disabled_plugins": []}
BASE = {"tests/test_ok.py": "def test_a():\n    assert True\n",
        "tests/test_pre.py": "def test_old():\n    assert False\n",
        "tests/test_new.py": "def test_n():\n    assert True\n",
        "tests/test_flaky.py": "def test_f():\n    assert True\n",
        "tests/test_caps.py": "import os\ndef test_c():\n    assert os.environ.get('OMP_NUM_THREADS') == '1'\n",
        "tests/test_free.py": "import os, pytest\npytestmark = []  # pytest.mark.multithreaded\ndef test_c():\n    assert 'OMP_NUM_THREADS' not in os.environ\n",
        "pytest.ini": "[pytest]\n"}
BRANCH = {"tests/test_new.py": "def test_n():\n    assert False\n",
          "tests/test_flaky.py": "import os\ndef test_f():\n    p = os.environ['FLAKY_MARK']\n    first = not os.path.exists(p)\n    open(p, 'w').close()\n    assert not first\n",
          "tests/test_added.py": "def test_x():\n    assert True\n"}


def repo(path: Path, files: dict) -> str:
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True); (path / rel).write_text(text)
    git = lambda *a: subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True)
    if not (path / ".git").exists(): git("init", "-q")
    git("add", "-A"); git("commit", "-q", "-m", "x")
    return str(path)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("CMP_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("RUNNER_CONTROL", str(tmp_path / "rc.json"))
    monkeypatch.setenv("FLAKY_MARK", str(tmp_path / "flaky.mark"))
    monkeypatch.setattr(graph, "STATE", tmp_path / "graph.json")
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    monkeypatch.setattr(engine, "jarvis_running", lambda: False)
    base = repo(tmp_path / "base", BASE)
    branch = repo(tmp_path / "branch", {**BASE, **BRANCH})
    base2 = repo(tmp_path / "base2", BASE)
    branch2 = repo(tmp_path / "branch2", {**BASE, **BRANCH})
    files = sorted(f for f in {**BASE, **BRANCH} if f.startswith("tests/"))
    (tmp_path / "list.txt").write_text("\n".join(files) + "\n")
    def job(name, priority=0, lane=""):
        return {"name": name, "priority": priority, "lane": lane, "branch_trees": [branch, branch2], "base_trees": [base, base2],
                "list": str(tmp_path / "list.txt"), "out": str(tmp_path / f"out_{name}")}
    def go(jobs, policy=POLICY):
        for j in jobs:
            Path(j["out"]).mkdir(exist_ok=True); Path(j["out"], "records.jsonl").write_text("")
        gov = governor.Governor(governor.Limits.of(policy), lambda: governor.machine(None))
        run = engine.Run(engine.Settings(PY, policy, cleanroom=ROOM), jobs, gov, tmp_path / "profiles.json", None)
        run.load(); run.loop(); return run, engine.report(run)
    return tmp_path, job, go, files


def test_one_job_is_judged_file_by_file(world, capsys):
    tmp, job, go, files = world
    run, rc = go([job("a")])
    doc = json.loads(Path(tmp, "out_a", "verdict.json").read_text())
    assert rc == 0 and doc["valid"] and doc["files"] == doc["expected"] == len(files) == 7
    assert doc["BRANCH-ONLY"] == ["FAILED tests/test_new.py::test_n"]
    assert doc["flake"] == ["FAILED tests/test_flaky.py::test_f"]
    assert doc["pre-existing"] == ["FAILED tests/test_pre.py::test_old"]
    assert doc["paired_files"] == 2 and doc["passed"] == 4                 # ok, caps, free, added
    by = {r["file"]: r for r in run.records["a"]}
    assert by["tests/test_caps.py"]["verdicts"] == {} and by["tests/test_free.py"]["verdicts"] == {}     # caps set; not for a file that tests threads
    assert by["tests/test_added.py"]["base_summary"] == "MISSING" and by["tests/test_ok.py"]["rss_mb"] > 1
    assert "DONE a: files 7/7" in capsys.readouterr().out
    assert len(Path(tmp, "out_a", "records.jsonl").read_text().splitlines()) == 7


def test_the_main_side_is_run_once_for_two_jobs_and_for_a_second_run(world, monkeypatch):
    tmp, job, go, files = world
    runs = []
    real = engine.run_once
    monkeypatch.setattr(engine, "run_once", lambda s, tree, f: (runs.append((Path(tree).name.rstrip("2"), f)), real(s, tree, f))[1])
    go([job("a"), job("b", priority=1)])
    base_first = [f for t, f in runs if t == "base"]
    # six base files, once each; plus one live pair for each of the two failing files, in each job
    assert sorted(base_first) == sorted([f for f in files if f != "tests/test_added.py"] + ["tests/test_new.py"] * 2 + ["tests/test_flaky.py"])
    del runs[:]
    Path(os.environ["FLAKY_MARK"]).unlink()
    run, _ = go([job("c")])
    assert sorted(f for t, f in runs if t == "base") == ["tests/test_flaky.py", "tests/test_new.py"]      # only the live pairs
    assert all(r["base_cached"] for r in run.records["c"] if r["file"] != "tests/test_added.py")
    assert not list(Path(tmp, "cache").glob("*.claim"))


def test_a_higher_priority_job_finishes_before_a_lower_one_starts(world):
    tmp, job, go, files = world
    order = []
    real = engine.one_file
    import threading
    lock = threading.Lock()
    def spy(s, j, f, *trees):
        with lock: order.append(j["name"])
        return real(s, j, f, *trees)
    engine_one, engine.one_file = engine.one_file, spy
    try: go([job("late", priority=1), job("first", priority=0)])
    finally: engine.one_file = engine_one
    assert order[:7] == ["first"] * 7 and order[7:] == ["late"] * 7


def test_a_paused_lane_waits_while_the_other_runs_and_then_runs(world, monkeypatch):
    tmp, job, go, files = world
    sys.path.insert(0, str(Path(engine.__file__).resolve().parents[1]))
    import runner_control as rc
    rc.write(Path(os.environ["RUNNER_CONTROL"]), {"global_pause": False, "poll_s": 0.05, "lanes": {"slow": {"state": "paused", "priority": 1, "match": ""}}})
    seen = []
    real = engine.one_file
    def spy(s, j, f, *trees):
        seen.append(j["name"])
        if seen.count("p0") == 7 and "freed" not in seen:
            seen.append("freed"); rc.main(["set-lane", "slow", "--state", "active"])
        return real(s, j, f, *trees)
    monkeypatch.setattr(engine, "one_file", spy)
    run, code = go([job("p1", priority=0, lane="slow"), job("p0", priority=1)])
    assert code == 0 and seen.index("freed") < seen.index("p1") and seen.count("p1") == 7


def test_a_global_pause_or_a_live_jarvis_holds_everything(world, monkeypatch):
    tmp, job, go, files = world
    assert engine.held_jobs([job("a")]) == set()
    monkeypatch.setattr(engine, "jarvis_running", lambda: True)
    assert engine.held_jobs([job("a")]) is None
    monkeypatch.setattr(engine, "jarvis_running", lambda: False)
    Path(os.environ["RUNNER_CONTROL"]).write_text('{"global_pause": true, "lanes": {}}')
    assert engine.held_jobs([job("a")]) is None
    Path(os.environ["RUNNER_CONTROL"]).write_text("{broken")
    assert engine.held_jobs([job("a")]) is None                      # an unreadable control holds; it never lets work through


def test_a_job_that_did_not_run_every_file_is_invalid(world, monkeypatch):
    tmp, job, go, files = world
    j = job("a")
    for jj in [j]:
        Path(jj["out"]).mkdir(exist_ok=True); Path(jj["out"], "records.jsonl").write_text("")
    gov = governor.Governor(governor.Limits.of(POLICY), lambda: governor.machine(None))
    run = engine.Run(engine.Settings(PY, POLICY, cleanroom=ROOM), [j], gov, tmp / "profiles.json", None)
    run.load(); run.pool.waiting.pop(); run.loop()
    assert engine.report(run) == 70 and json.loads(Path(j["out"], "verdict.json").read_text())["valid"] is False


def test_a_run_starts_from_the_profiles_already_kept(world):
    tmp, job, go, files = world
    profiles.put(tmp / "profiles.json", "tests/test_ok.py", {"duration_s": 42.0, "rss_mb": 7.0})
    gov = governor.Governor(governor.Limits.of(POLICY), lambda: governor.machine(None))
    run = engine.Run(engine.Settings(PY, POLICY, cleanroom=ROOM), [job("a")], gov, tmp / "profiles.json", None)
    assert run.profiles["tests/test_ok.py"] == {"duration_s": 42.0, "rss_mb": 7.0}   # the scheduler sizes from these


def test_a_changed_base_tree_is_refused_and_another_tree_is_another_key(world):
    tmp, job, go, files = world
    one = engine.tree_id(str(tmp / "base"))
    (tmp / "base" / "tests/test_ok.py").write_text("def test_a():\n    assert 1\n")
    with pytest.raises(ValueError, match="uncommitted"): engine.tree_id(str(tmp / "base"))
    repo(tmp / "base", {})
    assert engine.tree_id(str(tmp / "base")) != one
    assert engine.tree_id(str(tmp / "branch")) != one


def test_a_file_over_its_cap_is_a_timeout_and_its_group_is_gone(world):
    tmp, job, go, files = world
    (tmp / "branch" / "tests/test_hang.py").write_text("import time\ndef test_h():\n    time.sleep(60)\n")
    result = engine.run_once(engine.Settings(PY, {**POLICY, "file_cap_s": 1.5}, cleanroom=ROOM), str(tmp / "branch"), "tests/test_hang.py")
    assert result["failures"] == ["TIMEOUT tests/test_hang.py"] and result["summary"] == "FILE_TIMEOUT" and result["duration_s"] < 20


def test_the_run_records_what_the_scheduler_needs(world):
    tmp, job, go, files = world
    go([job("a")])
    seen = profiles.load(tmp / "profiles.json")
    assert set(seen) == set(files)
    one = seen["tests/test_ok.py"]
    assert one["duration_s"] > 0 and one["rss_mb"] > 1 and one["threads"] >= 1 and "tests/test_ok.py" in one["modules"]


def test_the_policy_must_name_every_worker_setting():
    for name in ("file_cap_s", "test_timeout_s", "claim_poll_s", "thread_caps", "disabled_plugins"):
        with pytest.raises(ValueError, match=name): engine.Settings(PY, {k: v for k, v in POLICY.items() if k != name}, cleanroom=ROOM)
    s = engine.Settings(PY, {**POLICY, "disabled_plugins": ["xyz"]}, cleanroom=ROOM)
    assert s.args[-2:] == ["-p", "no:xyz"] and "--timeout=30" in s.args
    assert s.key("t", "f", {"A": "1"}) != s.key("t", "f", {}) != engine.Settings(PY, POLICY, cleanroom=ROOM).key("t", "f", {})


def test_no_two_workers_share_a_tree_and_the_pool_is_no_wider_than_the_trees(world, monkeypatch):
    tmp, job, go, files = world
    import threading
    lock, busy, clashes, used = threading.Lock(), set(), [], set()
    real = engine.run_once
    def spy(s, tree, f):
        with lock:
            clashes.append(tree) if tree in busy else None
            busy.add(tree); used.add(Path(tree).name)
        try: return real(s, tree, f)
        finally:
            with lock: busy.discard(tree)
    monkeypatch.setattr(engine, "run_once", spy)
    run, code = go([job("a")], {**POLICY, "min_lanes": 3, "max_lanes": 3})
    assert code == 0 and clashes == [] and run.width() == 2
    assert used == {"base", "base2", "branch", "branch2"}


def test_base_trees_that_differ_are_refused(world):
    tmp, job, go, files = world
    repo(tmp / "base2", {"tests/test_ok.py": "def test_a():\n    assert 2\n"})
    with pytest.raises(ValueError, match="do not all hold one tree"): go([job("a")])


def test_an_anchor_runs_the_main_side_only_and_records_its_reach_by_commit(world, monkeypatch):
    tmp, job, go, files = world
    ran = []
    real = engine.run_once
    monkeypatch.setattr(engine, "run_once", lambda s, tree, f: ran.append(tree) or real(s, tree, f))
    anchor = {**job("anchor"), "anchor": True, "branch_trees": []}
    run, rc = go([anchor])
    base_files = [f for f in files if f in BASE]
    assert rc == 0 and set(ran) <= set(anchor["base_trees"]) and len(ran) == len(base_files)
    commit = subprocess.run(["git", "-C", anchor["base_trees"][0], "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    kept = profiles.load(Path(tmp, "profiles.json"))
    for f in base_files:
        reach = kept[f]["reach"]
        # The probe followed the test's child processes, and the record says so.
        assert reach["commit"] == commit and set(reach) == {"commit", *engine.REACH, engine.reuse.FOLLOWED}
        assert reach[engine.reuse.FOLLOWED] == "followed"
    doc = json.loads(Path(tmp, "out_anchor", "verdict.json").read_text())
    assert doc["valid"] and doc["files"] == len(files) and not doc["BRANCH-ONLY"]
    ran.clear()
    after, _ = go([job("after")])            # a comparison on the same base reuses every main result the anchor kept:
    paired = sum(1 for record in after.records["after"] if record["paired"])          # main runs again only live, for a pair
    assert paired and sum(1 for tree in ran if tree in anchor["base_trees"]) == paired


def test_a_comparison_keeps_the_main_sides_reach_not_the_branchs(world):
    tmp, job, go, files = world
    go([job("a")])
    kept = profiles.load(Path(tmp, "profiles.json"))
    commit = subprocess.run(["git", "-C", job("a")["base_trees"][0], "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert kept["tests/test_ok.py"]["reach"]["commit"] == commit
    assert "reach" not in kept["tests/test_added.py"]                 # not on main: nothing reached there
    assert "duration_s" in kept["tests/test_added.py"]


def test_a_result_without_every_reach_field_records_none():
    assert engine.reach_of({"modules": []}, "c") is None
    full = {name: [] for name in engine.REACH}
    assert engine.reach_of(full, "c") == {"commit": "c", **full}


def test_the_probes_own_digest_is_part_of_every_key():
    """The interpreter, the probe and the file that makes child processes run the probe: a change to
    any of them is another run, so each is part of every key."""
    settings = engine.Settings(PY, POLICY, cleanroom=ROOM)
    assert settings.python_digest.split(":")[1:] == [cache.file_digest(str(engine.PROBE)),
                                                      cache.file_digest(str(engine.PROBE_CHILD)),
                                                      f"cleanroom={ROOM.digest}"]



def test_jobs_with_one_branch_tree_each_run_side_by_side_on_the_shared_base_trees(world, monkeypatch):
    tmp, job, go, files = world
    import threading, time as _t
    lock, now, peak = threading.Lock(), [0], [0]
    real = engine.one_file
    def spy(s, j, f, *trees):
        with lock:
            now[0] += 1; peak[0] = max(peak[0], now[0])
        try:
            _t.sleep(0.2); return real(s, j, f, *trees)
        finally:
            with lock: now[0] -= 1
    monkeypatch.setattr(engine, "one_file", spy)
    one = {**job("one"), "branch_trees": [job("x")["branch_trees"][0]]}
    two = {**job("two"), "branch_trees": [job("x")["branch_trees"][1]]}
    run, code = go([one, two], {**POLICY, "min_lanes": 2, "max_lanes": 4})
    assert code == 0 and run.width() == 2 and peak[0] == 2          # one branch tree each, yet two at once
    for name in ("one", "two"):
        assert json.loads(Path(tmp, f"out_{name}", "verdict.json").read_text())["valid"]


def test_a_tree_named_in_two_roles_is_refused(world):
    tmp, job, go, files = world
    a = job("a")
    twice = {**job("c"), "branch_trees": [a["base_trees"][0]]}
    with pytest.raises(ValueError, match="a tree has one role"):
        go([twice])


def test_a_tree_two_jobs_share_is_lent_to_one_at_a_time_and_a_job_waits_without_holding_back_the_next():
    a = {"name": "a", "base_id": "t1", "base_trees": ["/b1", "/b2"], "branch_trees": ["/x"]}
    b = {"name": "b", "base_id": "t1", "base_trees": ["/b1", "/b2"], "branch_trees": ["/x", "/y"]}
    trees, jobs = engine.Trees([a, b]), {"a": a, "b": b}
    first = trees.lend(a)
    assert first[1] == "/x" and trees.blocked(jobs) == {"a"}                  # /x is out; b still has /y
    second = trees.lend(b)
    assert second == ("/b2", "/y") if first[0] == "/b1" else second[1] == "/y"
    assert trees.blocked(jobs) == {"a", "b"}                                  # both base trees are out
    trees.give_back(a, *first)
    assert trees.blocked(jobs) == set() and trees.size() == 2 and first[0] != second[0]


# -- which lines are failures (a captured log line once became a false BRANCH-ONLY, 2026-12-11) --

def _parsed(*lines: str, summary: str = "1 failed, 1 passed in 0.1s"):
    return engine.parse("\n".join([*lines, summary]), 1, False, "tests/test_a.py")


def test_a_captured_error_log_line_is_not_a_failure():
    got = _parsed("ERROR    asyncio:base_events.py:1785 Unclosed client session",
                  "FAILED tests/test_a.py::test_x - AssertionError: no", summary="1 failed in 0.1s")
    assert got["failures"] == ["FAILED tests/test_a.py::test_x"]


def test_log_lines_of_every_level_are_not_failures():
    for line in ("ERROR    backend.core.x:x.py:12 boom", "ERROR:root:said", "FAILED    nothing:x.py:1 said",
                 "ERROR asyncio:base_events.py:1785 Unclosed", "FAILED to start the helper",
                 "FAILED setup.pyproject was not found", "ERROR root:x.py - said"):
        assert engine.parse(line + "\n1 passed in 0.1s", 0, False, "tests/test_a.py")["failures"] == [], line


def test_node_ids_with_classes_and_spaced_parameters_are_failures():
    got = _parsed("FAILED tests/test_a.py::TestT::test_t[a b - c] - ValueError: x", summary="1 failed in 0.1s")
    assert got["failures"] == ["FAILED tests/test_a.py::TestT::test_t[a b"]
    assert list(got["signatures"]) == got["failures"]


def test_collection_and_setup_errors_are_failures():
    got = engine.parse("ERROR tests/test_a.py - ImportError: gone\nERROR tests/test_b.py\n"
                       "ERROR tests/test_c.py::test_c - RuntimeError: x\n3 errors in 0.1s", 2, False, "tests/test_a.py")
    assert got["failures"] == ["ERROR tests/test_a.py", "ERROR tests/test_b.py", "ERROR tests/test_c.py::test_c"]


def test_a_failure_the_summary_counts_but_no_line_names_is_never_lost():
    got = _parsed("FAILED tests/test_a.py::test_x", summary="2 failed, 1 error, 3 passed in 0.1s")
    assert got["failures"] == ["FAILED tests/test_a.py::test_x", "UNLISTED tests/test_a.py"]
    assert got["signatures"]["UNLISTED tests/test_a.py"] == ""


def test_no_unlisted_when_every_counted_failure_is_named():
    one = _parsed("FAILED tests/test_a.py::test_x", summary="1 failed, 2 passed in 0.1s")
    two = engine.parse("ERROR tests/test_a.py::a\nERROR tests/test_a.py::b\n2 errors in 0.1s", 1, False, "tests/test_a.py")
    single = engine.parse("ERROR tests/test_a.py::a\n1 error in 0.1s", 1, False, "tests/test_a.py")
    assert [f for r in (one, two, single) for f in r["failures"] if f.startswith("UNLISTED")] == []


def test_a_clean_run_counts_nothing_failed():
    assert engine.parse("5 passed in 0.1s", 0, False, "tests/test_a.py")["failures"] == []


def test_counted_errors_that_no_line_names_are_unlisted():
    lone = engine.parse("1 error in 0.1s", 1, False, "tests/test_a.py")
    plural = engine.parse("ERROR tests/test_a.py::a\n2 errors in 0.1s", 1, False, "tests/test_a.py")
    assert lone["failures"] == ["UNLISTED tests/test_a.py"]
    assert plural["failures"] == ["ERROR tests/test_a.py::a", "UNLISTED tests/test_a.py"]


def test_a_verdicts_key_parts_name_its_thread_caps():
    """A result run under one set of thread caps does not stand for a run under another."""
    one = engine.Settings(PY, POLICY, cleanroom=ROOM).key_parts()
    two = engine.Settings(PY, {**POLICY, "thread_caps": {"OMP_NUM_THREADS": 2}}, cleanroom=ROOM).key_parts()
    assert one != two and one[:3] == two[:3]
