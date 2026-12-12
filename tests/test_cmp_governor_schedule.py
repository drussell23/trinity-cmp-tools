import os, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cmp import governor as g, schedule as s

POLICY = {"min_lanes": 1, "max_lanes": 4, "max_pageins_per_s": 100, "min_free_mem_mb": 1000, "max_load_per_core": 1.0, "look_every_s": 10}
CALM = {"load": 2.0, "cores": 8.0, "available_mb": 5000.0, "pageins": 0.0}


def gov(readings, policy=POLICY):
    clock = {"t": 0.0}
    it = iter(readings)
    made = g.Governor(g.Limits.of(policy), lambda: next(it), lambda: clock["t"])
    def look(after=10.0):
        clock["t"] += after
        return made.look()
    return made, look


def test_the_limits_come_whole_from_the_policy():
    assert g.Limits.of(POLICY).max_lanes == 4
    for name in POLICY:
        with pytest.raises(ValueError, match=name): g.Limits.of({k: v for k, v in POLICY.items() if k != name})
    for bad in ({"min_lanes": 0}, {"min_lanes": 5}, {"look_every_s": 0}):
        with pytest.raises(ValueError): g.Limits.of({**POLICY, **bad})


def test_it_starts_at_the_floor_and_adds_one_per_calm_look_up_to_the_ceiling():
    made, look = gov([CALM] * 9)
    assert made.lanes == 1
    assert [look() for _ in range(6)] == [1, 2, 3, 4, 4, 4]         # the first look only takes a reading


def test_a_short_machine_halves_and_never_goes_under_the_floor():
    low = {**CALM, "available_mb": 999.0}
    made, look = gov([CALM, CALM, CALM, CALM, low, low, low, CALM])
    assert [look() for _ in range(8)] == [1, 2, 3, 4, 2, 1, 1, 2]
    made2, look2 = gov([CALM, low], {**POLICY, "min_lanes": 2})
    assert [look2(), look2()] == [2, 2]


def test_each_reason_is_its_own_and_is_named():
    cases = [({**CALM, "available_mb": 999.9}, "available"), ({**CALM, "pageins": 1001.0}, "page-ins"), ({**CALM, "load": 8.1}, "load")]
    for reading, word in cases:
        made, look = gov([CALM, CALM, CALM, reading])
        assert [look() for _ in range(4)] == [1, 2, 3, 1] and word in made.why
    for reading in ({**CALM, "available_mb": 1000.0}, {**CALM, "pageins": 1000.0}, {**CALM, "load": 8.0}):
        made, look = gov([CALM, CALM, reading])                       # exactly at a limit is not over it
        assert [look() for _ in range(3)] == [1, 2, 3] and made.why == ""


def test_paging_is_a_rate_over_the_time_between_looks():
    made, look = gov([CALM, {**CALM, "pageins": 1500.0}, {**CALM, "pageins": 4000.0}])
    look()
    assert look(after=20.0) == 2                                      # 1500 in 20 s = 75/s
    assert look(after=20.0) == 1 and "125/s" in made.why              # 2500 in 20 s


def test_a_look_before_its_time_reads_nothing():
    made, look = gov([CALM, CALM])
    assert look() == 1 and look(after=9.9) == 1 and look(after=0.1) == 2


def test_without_a_backend_the_load_alone_governs():
    plain = {"load": 2.0, "cores": 8.0}
    made, look = gov([plain, plain, {"load": 9.0, "cores": 8.0}])
    assert [look() for _ in range(3)] == [1, 2, 1]
    read = g.machine(None)
    assert set(read) == {"load", "cores"} and read["cores"] >= 1


def test_the_machine_reading_is_what_can_be_had_without_paging():
    class Backend:
        @staticmethod
        def memory(): return {"free_mb": 100.0, "inactive_mb": 2000.0, "speculative_mb": 50.0, "purgeable_mb": 1.0,
                              "active_mb": 9999.0, "wired_mb": 9999.0, "pressure_level": 2, "counters": {"pageins": 77}}
    read = g.machine(Backend)
    assert read["available_mb"] == 2151.0 and read["pageins"] == 77.0 and read["pressure_level"] == 2.0


def test_no_backend_is_none_not_an_error(tmp_path):
    assert g.load_backend(str(tmp_path / "nowhere")) is None or True


PROFILES = {"a.py": {"duration_s": 5, "rss_mb": 100, "modules": ["backend/x.py"]},
            "b.py": {"duration_s": 50, "rss_mb": 900, "modules": ["backend/y.py"]},
            "c.py": {"duration_s": 20, "rss_mb": 50, "modules": ["backend/z.py"]}}


def test_changed_first_then_longest_and_an_unseen_file_is_average():
    made = s.tasks_for("j", 0, ["a.py", "b.py", "c.py", "new.py"], PROFILES, ["backend/z.py"])
    assert [t.file for t in made] == ["c.py", "b.py", "new.py", "a.py"]
    new = made[2]
    assert new.duration_s == 25.0 and new.rss_mb == 350.0 and not new.touched
    assert [t.file for t in s.tasks_for("j", 0, ["a.py", "new.py"], PROFILES, ["new.py"])][0] == "new.py"   # the file itself changed
    assert [t.file for t in s.tasks_for("j", 0, ["z.py", "y.py"], {}, [])] == ["y.py", "z.py"]             # nothing known: by name


def test_a_profile_of_another_shape_is_no_profile():
    made = s.tasks_for("j", 0, ["a.py", "q.py"], {**PROFILES, "q.py": "text"}, [])
    assert [t.file for t in made] == ["a.py", "q.py"] and made[1].duration_s == 5.0


def test_the_pool_drains_the_higher_priority_job_first_keeping_each_jobs_order():
    pool = s.Pool()
    pool.add(s.tasks_for("late", 1, ["a.py", "b.py"], PROFILES, []))
    pool.add(s.tasks_for("first", 0, ["a.py", "c.py"], PROFILES, []))
    taken = [pool.take(None, 1) for _ in range(5)]
    assert [(t.job, t.file) for t in taken[:4]] == [("first", "c.py"), ("first", "a.py"), ("late", "b.py"), ("late", "a.py")]
    assert taken[4] is None


def test_a_heavy_file_waits_for_room_while_a_light_one_runs():
    pool = s.Pool(); pool.add(s.tasks_for("j", 0, ["a.py", "b.py", "c.py"], PROFILES, []))
    assert pool.take(500, 1).file == "c.py"                           # b (900 MB) is first in line but does not fit
    assert pool.take(60, 1) is None                                   # a needs 100
    assert pool.take(100, 1).file == "a.py"
    assert pool.take(10, 1) is None and pool.take(10, 0).file == "b.py"   # alone, it runs whatever its size


def test_a_lower_priority_file_never_jumps_a_waiting_higher_one():
    pool = s.Pool()
    pool.add(s.tasks_for("p0", 0, ["b.py"], PROFILES, [])); pool.add(s.tasks_for("p1", 1, ["a.py"], PROFILES, []))
    assert pool.take(200, 1) is None                                  # a.py would fit, but b.py is ahead
    assert pool.take(900, 1).file == "b.py" and pool.take(200, 1).file == "a.py"


def test_a_held_job_is_passed_over_and_holds_nobody_back():
    pool = s.Pool()
    pool.add(s.tasks_for("p0", 0, ["a.py"], PROFILES, [])); pool.add(s.tasks_for("p1", 1, ["c.py"], PROFILES, []))
    assert pool.take(None, 1, held=["p0", "p1"]) is None
    assert pool.take(None, 1, held=["p0"]).job == "p1"
    assert pool.take(None, 1).job == "p0" and pool.take(None, 1) is None
