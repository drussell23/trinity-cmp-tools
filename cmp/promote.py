"""Promote a verified branch's results to main's cache once the branch has merged (operator rule 2026-12-10).

    python -m cmp.promote --out <job's out folder> --tree <clean worktree at the merged main> --python <venv python>

A comparison runs every listed file on the branch's tree. When the branch merges and main's tree
*is* that tree (``main^{tree}`` equals the tree the run recorded), those branch results are main's
results, and keeping them costs nothing. When the merge also brought main's later changes, main's
tree is the verified tree plus those changes: a result stands for every file they do not reach,
judged as ``current`` judges a verdict (``reuse.Range`` measured from the verified tree), and a
file they reach is not promoted.

Refused (exit 70), with nothing written, unless: the run is whole and valid, saw no drift, found
nothing BRANCH-ONLY or changed, recorded one branch tree, and the interpreter, packages, pytest
arguments and caps are the ones the run used (``current.standing``); and, when main's tree is not
the verified tree, main descends from the run's base within ``cmp_cache.max_merge_hops`` and what
it added touches no ``always_full_globs`` file. A file whose result was a flake, has no runtime
footprint, has failures without signatures, or is reached by what the merge added is not promoted
(main is run fresh for it when next needed). An entry main already has is kept. Each promoted entry
is stamped with main's commit, becomes the file's lineage, and its reach becomes the profiles' reach.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import cache, current, engine, reuse
from . import profiles as profiles_store

DROPPED = ("file", "verdicts", "paired", "base_summary", "base_cached", "base_reach", "main_side", "schema")
BLOCKING = ("BRANCH-ONLY", "changed")


def refusal(verdict: Dict[str, Any], settings: engine.Settings) -> str:
    """Why this run's results may not become main's at all ("" when they may, file by file)."""
    if not verdict.get("valid") or verdict.get("drift"):
        return current.standing(verdict, settings)
    blocked = [kind for kind in BLOCKING if verdict.get(kind)]
    if blocked:
        return f"the run found {', '.join(blocked)} failures"
    return current.standing(verdict, settings)


def merge_added(verdict: Dict[str, Any], snap: reuse.Snapshot, settings: engine.Settings,
                records: List[Dict[str, Any]]) -> Dict[str, str]:
    """The judged files that what the merge added to the verified tree reaches (none when main's tree is it);
    ValueError when it cannot be judged."""
    verified = verdict["branch_tree_id"]
    if verified == snap.tree_id:
        return {}
    unlike = f"main's tree {snap.tree_id[:10]} is not the verified tree {verified[:10]}"
    if settings.rules is None or not current.holds(snap.tree, verified):
        raise ValueError(f"{unlike}, and {settings.rules_off or 'the verified tree is not in this repository'}")
    span = reuse.Range(snap, verdict["base_commit"], settings.rules, against=verified)
    if span.why:
        raise ValueError(f"{unlike}, and what the merge added cannot be judged: {span.why}")
    unheld = sorted(current.branch_changed(snap.tree, verdict["base_commit"], verified) & set(span.changed))
    if unheld:
        raise ValueError(f"{unlike}: main does not hold {len(unheld)} of the branch's files as verified "
                         f"(not merged, or merged differently): {', '.join(unheld[:5])}")
    return current.reached(span, snap, records)


def promotable(record: Dict[str, Any], added: Dict[str, str]) -> str:
    """Why one record is not promoted ("" when it is)."""
    if record["file"] in added:
        return f"what the merge added reaches it: {added[record['file']]}"
    if record.get("missing"):
        return "not on the branch"
    if any(said != "pre-existing" for said in record.get("verdicts", {}).values()):
        return "a failure that was not pre-existing"
    if not reuse.has_reach(record):
        return "no runtime footprint"
    if reuse.usable(record, record["file"]) is None:
        return "failures without signatures"
    return ""


def promote(out: Path, tree: str, settings: engine.Settings, profiles_path: Path) -> Counter:
    """Keep each promotable record as main's entry for *tree*; raise ValueError when the run may not be promoted."""
    verdict, records = current.load(out)
    engine.tree_id(tree)                                   # clean, or ValueError
    why = refusal(verdict, settings)
    if why:
        raise ValueError(why)
    snap = reuse.Snapshot(tree)
    added = merge_added(verdict, snap, settings, records)
    carry, profiles, said = reuse.Carry(snap, None, "promotion"), profiles_store.load(profiles_path), Counter()
    for record in records:
        skip = promotable(record, added)
        said[f"skipped: {skip}" if skip else _keep(record, tree, snap, settings, carry, profiles, str(out))] += 1
        if not skip:
            profiles_store.put(profiles_path, record["file"], profiles[record["file"]])
    return said


def _keep(record: Dict[str, Any], tree: str, snap: reuse.Snapshot, settings: engine.Settings,
          carry: reuse.Carry, profiles: Dict[str, Any], out: str) -> str:
    file = record["file"]
    caps = settings.caps_for(tree, file)
    name = settings.key(snap.tree_id, file, caps)
    entry = reuse.usable(cache.get(name), file)
    said = "already kept" if entry is not None else "promoted"
    if entry is None:
        entry = {**{k: v for k, v in record.items() if k not in DROPPED}, "recorded_at": snap.commit, "promoted_from": out}
        cache.put(name, entry)
    carry.record(file, settings.parts(caps), name, entry)
    kept = dict(profiles.get(file) or {})
    kept["reach"] = engine.reach_of(entry, snap.commit)
    profiles[file] = kept
    return said


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--out", "--tree", "--python"):
        parser.add_argument(name, required=True)
    parser.add_argument("--profiles", default=str(Path.home() / ".jarvis/tools/state/test_profiles.json"))
    args = parser.parse_args(argv)
    import yaml
    try:
        policy_file = str(Path(args.tree, reuse.sizer.POLICY_PATH))
        doc = yaml.safe_load(Path(policy_file).read_text()) or {}
        rules, off = reuse.rules_of(doc)
        settings = engine.settings_of(args.python, policy_file, doc, rules, off)
        said = promote(Path(args.out), args.tree, settings, Path(args.profiles))
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return engine.INVALID
    print(json.dumps(dict(sorted(said.items()))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
