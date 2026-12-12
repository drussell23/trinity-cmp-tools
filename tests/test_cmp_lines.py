"""cmp.lines: one rule for which lines are failures, for a run parsed now and a result kept from before."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cmp import engine, lines  # noqa: E402

LOG = "ERROR    asyncio:base_events.py:1785 Unclosed client session"
OUT = "\n".join([LOG, "FAILED tests/test_a.py::test_x - AssertionError: no", LOG,
                 "ERROR tests/test_a.py::test_y - RuntimeError: x", "1 failed, 1 error, 3 passed in 0.1s"])


def _old_parse(text: str, root: str = "") -> dict:
    """What the engine kept before 2026-12-11: every line that began with FAILED or ERROR."""
    said = [l for l in text.splitlines() if re.match(r"^(FAILED|ERROR) ", l)]
    failures = [re.sub(r" - .*", "", l) for l in said]
    return {"summary": [l for l in text.splitlines() if engine.SUMMARY.search(l)][-1], "failures": failures,
            "signatures": {f: engine.signature(l, root) for f, l in zip(failures, said)}, "tests": 5, "rc": 1}


def test_a_result_kept_by_the_old_rule_reads_as_a_run_parsed_now():
    now = engine.parse(OUT, 1, False, "tests/test_a.py")
    kept = lines.current(_old_parse(OUT), "tests/test_a.py")
    assert kept["failures"] == now["failures"] == ["FAILED tests/test_a.py::test_x", "ERROR tests/test_a.py::test_y"]
    assert kept["signatures"] == now["signatures"]


def test_reading_a_current_result_changes_nothing():
    now = engine.parse(OUT, 1, False, "tests/test_a.py")
    assert lines.current(now, "tests/test_a.py") is now


def test_a_counted_failure_no_line_names_is_unlisted_once():
    kept = {"summary": "2 failed in 0.1s", "failures": ["FAILED tests/test_a.py::a"], "signatures": {"FAILED tests/test_a.py::a": "E|1"}}
    read = lines.current(kept, "tests/test_a.py")
    assert read["failures"] == ["FAILED tests/test_a.py::a", "UNLISTED tests/test_a.py"]
    assert read["signatures"] == {"FAILED tests/test_a.py::a": "E|1", "UNLISTED tests/test_a.py": ""}
    assert lines.current(read, "tests/test_a.py") is read


def test_the_engines_own_failures_are_kept():
    for own in ("TIMEOUT tests/test_a.py", "NOSUMMARY tests/test_a.py", "NOTESTS tests/test_a.py"):
        kept = {"summary": "", "failures": [own, LOG], "signatures": {own: "", LOG: "x|1"}}
        assert lines.current(kept, "tests/test_a.py")["failures"] == [own]


def test_a_result_without_signatures_keeps_none():
    kept = {"summary": "1 failed in 0.1s", "failures": ["FAILED tests/test_a.py::a", LOG], "signatures": None}
    assert lines.current(kept, "tests/test_a.py")["signatures"] is None


def test_unlisted_counts_failures_and_errors():
    assert lines.unlisted("1 failed, 2 errors in 0.1s", 2) and not lines.unlisted("1 failed, 2 errors in 0.1s", 3)
    assert lines.unlisted("1 error in 0.1s", 0) and not lines.unlisted("5 passed in 0.1s", 0)
