"""Whether a comparison's verdict still holds on today's main (operator 2026-12-11; REUSE.md section 5).

    python -m cmp.current --out <job's out folder> --tree <clean worktree at main now> --python <venv python>

A verdict judges a branch against one main commit. Main moving on does not by itself make it stale.
It stays CURRENT when what main changed since reaches none of the files the run judged -- on the
main side (each file's recorded main reach) or on the branch side (its recorded reach) -- by the
rules that carry a main result across merges (``reuse.Range``: sizing the range picks the file, its
footprint meets the change, a module it loads names a changed file) and the blobs of its closure.
A merge of documents no test reads is the common case; a code merge that nothing the run judged
depends on is the same case, decided the same way.

STALE (exit 70), with every reason, when: the verdict is not whole and valid; it ran under another
interpreter, packages, arguments or caps; main no longer descends from its base, or is more than
``cmp_cache.max_merge_hops`` past it; the range touches an ``always_full_globs`` file or the policy
does not parse; main changed a file the branch changed too; main added or changed a test file the
run did not judge; or any judged file is reached on either side.

:func:`reached` is also how ``promote`` keeps a verified branch's results when its merge brought
main's later changes with it (the merged tree is then not the verified tree).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import engine, reuse, sizer

INVALID = 70


def load(out: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """A job's verdict and its records."""
    verdict = json.loads(Path(out, "verdict.json").read_text())
    lines = Path(out, "records.jsonl").read_text().splitlines()
    return verdict, [json.loads(line) for line in lines if line.strip()]


def standing(verdict: Dict[str, Any], settings: engine.Settings) -> str:
    """Why *verdict* cannot stand for anything beyond its own run ("" when it can)."""
    if not verdict.get("valid") or verdict.get("drift"):
        return "the run is not whole and valid, or it saw drift"
    if not verdict.get("branch_tree_id"):
        return f"the run recorded no branch tree ({verdict.get('branch_why') or 'an older run'})"
    if not verdict.get("base_commit"):
        return "the run recorded no base commit (an older run)"
    if verdict.get("key_parts") != settings.key_parts():
        return "the interpreter, packages, pytest arguments or caps differ from the run's"
    return ""


def _footprints(record: Dict[str, Any]) -> List[Tuple[str, Optional[Dict[str, Any]]]]:
    """The branch side's footprint (the record's own fields) and the main side's (its ``base_reach``). A file
    main did not have (``MISSING`` there) has no main side; a file still waiting has no branch side yet."""
    branch = {name: record[name] for name in (*reuse.REACH, reuse.FOLLOWED) if name in record}   # one missing: none (_why)
    sides = [] if record.get("waiting") else [("branch", branch)]
    return sides if record.get("base_summary") == "MISSING" else sides + [("main", record.get("base_reach"))]


def _why(span: reuse.Range, snap: reuse.Snapshot, record: Dict[str, Any], depth: int) -> Tuple[str, bool]:
    """How the range reaches one file on either side ("" when it does not), and whether it could be judged."""
    file = record["file"]
    if file in span.picked:
        return "sizing the range picks it", True
    unknown = ""
    for side, reach in _footprints(record):
        if not isinstance(reach, dict) or any(name not in reach for name in reuse.REACH):
            unknown = unknown or f"no {side} footprint was recorded"
            continue
        why = span.reaches(file, reach)
        if why:
            return f"{why} ({side})", True
        if reuse.closure(snap, file, reach, depth) & set(span.changed):
            return f"a file it rests on changed ({side})", True
    return unknown, not unknown


def assess(span: reuse.Range, snap: reuse.Snapshot, records: Sequence[Dict[str, Any]]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The files the range reaches, and the files it cannot be judged against, each with why."""
    if not span.changed:
        return {}, {}
    depth = reuse.depth_of(snap)
    hits: Dict[str, str] = {}
    unknown: Dict[str, str] = {}
    for record in records:
        if not record.get("missing"):
            why, known = _why(span, snap, record, depth)
            (hits if known else unknown).update({record["file"]: why} if why else {})
    return hits, unknown


def reached(span: reuse.Range, snap: reuse.Snapshot, records: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    """Each judged file the range reaches, and how; a file that cannot be judged counts as reached."""
    hits, unknown = assess(span, snap, records)
    return {**unknown, **hits}


def holds(tree: str, object_id: str) -> bool:
    """Whether the repository of *tree* has *object_id* (a verified tree written in another clone does not)."""
    return subprocess.run(["git", "-C", tree, "cat-file", "-e", object_id], capture_output=True).returncode == 0


def branch_changed(tree: str, base: str, branch_tree: str) -> Set[str]:
    """What the branch tree *branch_tree* changed against commit *base*."""
    said = sizer.git(tree, "diff", "--name-only", f"{base}^{{tree}}", branch_tree)
    return set(filter(None, said.splitlines()))


def range_reasons(span: reuse.Range, tree: str, base: str, branch_tree: str, judged: Set[str]) -> List[str]:
    """What in main's range makes a job's work stale as a whole."""
    reasons = [span.why] if span.why else []
    both = sorted(branch_changed(tree, base, branch_tree) & set(span.changed))
    if both:
        reasons.append(f"main changed {len(both)} file(s) the branch changed too: {', '.join(both[:5])}")
    unseen = sorted(t for t in span.changed if sizer.is_test(t) and t not in judged)
    if unseen:
        reasons.append(f"main added or changed {len(unseen)} test file(s) the run did not judge: {', '.join(unseen[:5])}")
    return reasons


def _listed(hits: Dict[str, str], limit: int = 20) -> List[str]:
    lines = [f"{file}: {how}" for file, how in sorted(hits.items())[:limit]]
    return lines + ([f"... {len(hits) - limit} more"] if len(hits) > limit else [])


def _moved(snap: reuse.Snapshot, base: str, span: reuse.Range, count: int) -> List[str]:
    return [f"main moved {snap.commit[:10]} since {base[:10]}: {len(span.changed)} file(s) changed, "
            f"none reaches the {count} file(s) the run judged"]


def judge(out: Path, tree: str, settings: engine.Settings, rules: Optional[Dict[str, Any]]) -> Tuple[bool, List[str]]:
    """Whether the verdict in *out* is current on the main checked out in *tree*, and why."""
    verdict, records = load(out)
    why = standing(verdict, settings) or ("" if rules else "the policy has no complete cmp_cache section")
    if why:
        return False, [why]
    engine.tree_id(tree)                                   # clean, or ValueError
    snap = reuse.Snapshot(tree)
    base, branch_tree = verdict["base_commit"], verdict["branch_tree_id"]
    if snap.commit == base:
        return True, ["main has not moved since the run"]
    if not holds(tree, branch_tree):
        return False, [f"the verified tree {branch_tree[:10]} is not in this repository: what the branch changed cannot be read"]
    span = reuse.Range(snap, base, rules)
    reasons = range_reasons(span, tree, base, branch_tree, {r["file"] for r in records})
    hits = {} if span.why else reached(span, snap, records)
    if reasons or hits:
        return False, reasons + _listed(hits)
    return True, _moved(snap, base, span, len(records))


def waiting_records(tree: str, base: str, waiting: Sequence[str], profiles: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Files a running job has not judged yet, as records: the main side is the profiles' footprint
    (none for a file *base* does not hold); the branch side is not known until the file runs."""
    held = reuse.blobs_at(tree, base)
    return [{"file": file, "waiting": True, **({"base_reach": sizer.reach_of(profiles, file)} if file in held
                                                 else {"base_summary": "MISSING"})} for file in waiting]


def judge_job(tree: str, base: str, main_commit: str, branch_tree: str, records: Sequence[Dict[str, Any]],
              waiting: Sequence[str], profiles: Dict[str, Any], rules: Optional[Dict[str, Any]]) -> Tuple[str, List[str]]:
    """A running job's work against main now, from commits alone (nothing checked out): ``"current"``,
    ``"stale"`` (what the range reaches anywhere in the job's list, or a range rule) or ``"unknown"``
    (nothing reached, but some file cannot be judged, or the judging itself failed -- never raised)."""
    if rules is None:
        return "unknown", ["the policy has no complete cmp_cache section"]
    try:
        snap = reuse.Snapshot(tree, main_commit)
        if snap.commit == sizer.git(tree, "rev-parse", f"{base}^{{commit}}").strip():
            return "current", ["main has not moved since the base"]
        span = reuse.Range(snap, base, rules)
        listed = [*records, *waiting_records(tree, base, waiting, profiles)]
        reasons = range_reasons(span, tree, base, branch_tree, {r["file"] for r in listed})
        hits, unknown = ({}, {}) if span.why else assess(span, snap, listed)
    except Exception as exc:                               # a run must never end on a judgement: unknown, said why
        return "unknown", [f"cannot be judged ({type(exc).__name__}): {exc}"]
    if reasons or hits:
        return "stale", reasons + _listed(hits)
    return ("unknown", _listed(unknown)) if unknown else ("current", _moved(snap, base, span, len(listed)))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--out", "--tree", "--python"):
        parser.add_argument(name, required=True)
    args = parser.parse_args(argv)
    import yaml
    try:
        policy_file = str(Path(args.tree, sizer.POLICY_PATH))
        doc = yaml.safe_load(Path(policy_file).read_text()) or {}
        rules, _ = reuse.rules_of(doc)
        current, reasons = judge(Path(args.out), args.tree, engine.settings_of(args.python, policy_file, doc), rules)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        print(f"UNDECIDED: {exc}", file=sys.stderr)
        return INVALID
    print(("CURRENT" if current else "STALE") + "\n" + "\n".join(f"  - {line}" for line in reasons))
    return 0 if current else INVALID


if __name__ == "__main__":
    sys.exit(main())
