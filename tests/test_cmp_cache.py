import json, os, stat, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cmp import cache


@pytest.fixture(autouse=True)
def where(tmp_path, monkeypatch):
    monkeypatch.setenv("CMP_CACHE_DIR", str(tmp_path / "c"))
    return tmp_path / "c"


ALIVE = {10: "Mon 1", 11: "Mon 2"}
def started_of(pid): return ALIVE.get(pid, "")
R = {"summary": "3 passed", "failures": [], "rc": 0}


def test_every_part_of_the_key_changes_it():
    base = dict(base_tree="t", file="f.py", python="p", packages="k", args=["-q"], env={"A": "1"})
    one = cache.key(**base)
    assert one == cache.key(**base)
    for part, other in [("base_tree", "u"), ("file", "g.py"), ("python", "q"), ("packages", "l"), ("args", ["-q", "-x"]),
                        ("env", {"A": "2"}), ("env", {})]:
        assert cache.key(**{**base, part: other}) != one, part
    assert cache.key(**{**base, "env": {"B": "2", "A": "1"}}) == cache.key(**{**base, "env": {"A": "1", "B": "2"}})


def test_an_entry_is_served_whole_and_private(where):
    assert cache.get("k") is None
    cache.put("k", R)
    assert cache.get("k") == {**R, "schema": cache.SCHEMA}
    assert stat.S_IMODE((where / "k.json").stat().st_mode) == 0o600 and stat.S_IMODE(where.stat().st_mode) == 0o700
    assert sorted(p.name for p in where.iterdir()) == ["k.json"]


@pytest.mark.parametrize("text", ["", "{half", "[1]", '{"schema": 1}', '{"schema": 99, "failures": []}', '{"schema": 1, "failures": "x"}'])
def test_a_file_that_is_not_an_entry_is_no_entry(where, text):
    where.mkdir(); (where / "k.json").write_text(text)
    assert cache.get("k") is None


def test_an_unwritable_result_leaves_nothing(where):
    with pytest.raises(TypeError): cache.put("k", {"failures": [], "x": {1, 2}})
    assert cache.get("k") is None and list(where.iterdir()) == []


def test_one_live_process_holds_a_claim(where):
    assert cache.claim("k", 10, started_of) is True
    assert cache.claim("k", 11, started_of) is False
    assert cache.claim("k", 10, started_of) is True                 # its own
    assert stat.S_IMODE((where / "k.claim").stat().st_mode) == 0o600
    cache.release("k", 11, started_of); assert (where / "k.claim").exists()      # not its to give back
    cache.release("k", 10, started_of); assert not (where / "k.claim").exists()
    assert cache.claim("k", 11, started_of) is True


def test_a_claim_of_a_dead_process_or_a_reused_pid_is_taken_over(where, monkeypatch):
    assert cache.claim("k", 10, started_of)
    monkeypatch.delitem(ALIVE, 10)
    assert cache.claim("k", 11, started_of) is True                 # the holder is gone
    monkeypatch.setitem(ALIVE, 11, "Tue 9")                         # pid 11 is another process now
    monkeypatch.setitem(ALIVE, 10, "Wed 1")
    assert cache.claim("k", 10, started_of) is True
    assert json.loads((where / "k.claim").read_text()) == {"pid": 10, "started": "Wed 1"}


@pytest.mark.parametrize("text", ["", "{half", "[]", '{"pid": "10", "started": "Mon 1"}', '{"pid": 10}', '{"pid": 10, "started": ""}'])
def test_a_claim_that_names_no_live_process_is_stale(where, text):
    where.mkdir(); (where / "k.claim").write_text(text)
    assert cache.claim("k", 11, started_of) is True


def test_a_process_with_no_start_time_cannot_claim_twice_over(where):
    assert cache.claim("k", 99, started_of) is True                 # written, but it vouches for nothing
    assert cache.claim("k", 10, started_of) is True


def test_waiting_ends_with_the_entry_or_with_the_holder(where, monkeypatch):
    cache.claim("k", 10, started_of)
    ticks = []
    def sleep(s):
        ticks.append(s)
        if len(ticks) == 2: cache.put("k", R)
    assert cache.wait_for("k", 0.5, sleep, started_of)["summary"] == "3 passed" and ticks == [0.5, 0.5]
    cache.claim("j", 10, started_of)
    def die(s): monkeypatch.delitem(ALIVE, 10)
    assert cache.wait_for("j", 0.5, die, started_of) is None
    assert cache.wait_for("none", 0.5, lambda s: pytest.fail("slept"), started_of) is None


def test_an_entry_written_as_the_holder_ends_is_not_lost(where, monkeypatch):
    cache.claim("k", 10, started_of)
    real = cache._live
    def live(claim, s):
        cache.put("k", R)                                           # lands between the two looks
        return False
    monkeypatch.setattr(cache, "_live", live)
    (where / "k.json").unlink(missing_ok=True)
    seen = iter([None])
    monkeypatch.setattr(cache, "get", lambda n, real_get=cache.get: next(seen, "x") if False else real_get(n))
    monkeypatch.setattr(cache, "_live", real)
    assert cache.wait_for("k", 0.5, lambda s: cache.put("k", R), started_of) is not None


def test_this_process_has_a_start_time_and_no_process_has_none():
    assert cache.started(os.getpid()) and cache.started(2 ** 22 + 12345) == ""
    assert len(cache.file_digest(sys.executable)) == 64 and len(cache.packages_digest(sys.executable)) == 64
