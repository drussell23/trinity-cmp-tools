"""Carrying a main-side result across merges (operator rule 2026-12-10; REUSE.md).

A cache entry is what one test file gave on one main tree (cache.py). After a merge main is
another tree, so that exact entry misses. Each file's last entry -- its *lineage*: the same
file, interpreter, packages, pytest arguments and worker settings -- may stand for the new
main only when every condition holds:

  - its commit is an ancestor of this main, at most ``cmp_cache.max_merge_hops`` first-parent
    commits back, and the whole range since (never only the last merge) is judged;
  - the range touches no ``cmp_sizing.always_full_globs`` file, and the policy parses on both sides;
  - the entry holds its whole runtime footprint (every probe reach field), and failure
    signatures for any failure it has;
  - sizing the range as if it were a PR would not pick the file: its runtime footprint, its
    static and text reach, its package folder, the spine kinds it met (the sizer's own functions);
  - no file in its runtime footprint names a changed file or module (a child process it starts);
  - its input digest is the same at both commits: the blob of every file in its closure (the test,
    its conftests, every module it loaded and file it opened, its static imports), every policy
    section it read, the interpreter, packages, arguments and caps.

Otherwise main is run fresh. A share of carried results (``cmp_cache.audit_sample_ratio``,
chosen by hashing the file and the commit) is run fresh anyway and compared; a mismatch that
holds on a second fresh run is drift: carrying is turned off (``reuse_disabled.json`` in the
cache folder) until the operator clears it, and the job that saw it is invalid.

Without a complete ``cmp_cache`` section carrying is off: exact entries and fresh runs only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import threading
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import cache, graph, lines, sizer

KEYS = ("max_merge_hops", "audit_sample_ratio")
REACH = ("modules", "opened", "policy", "kinds", "spine_reader")
#: Present (``"followed"``) on a footprint whose child processes were followed and whose source reads were
#: recorded: nothing it reached is hidden, so the sizer's naming guess is not needed for it.
FOLLOWED = "children"
FLAG = "reuse_disabled.json"
INVALID = 70


# ------------------------------------------------------------------ the rules
def rules_of(doc: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """The ``cmp_cache`` section with the ``cmp_sizing`` it leans on; ``(None, why)`` when carrying is off."""
    section, sizing = doc.get("cmp_cache"), doc.get("cmp_sizing")
    if not isinstance(section, dict) or any(key not in section for key in KEYS):
        return None, f"the policy has no complete cmp_cache section (needs {', '.join(KEYS)})"
    hops, ratio = section["max_merge_hops"], section["audit_sample_ratio"]
    if isinstance(hops, bool) or not isinstance(hops, int) or hops < 0:
        return None, "cmp_cache.max_merge_hops must be a whole number, 0 or more"
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1:
        return None, "cmp_cache.audit_sample_ratio must be a number from 0 to 1"
    if not isinstance(sizing, dict) or any(key not in sizing for key in sizer.KEYS):
        return None, "the policy has no complete cmp_sizing section"
    return {"max_merge_hops": hops, "audit_sample_ratio": float(ratio), "sizing": sizing}, ""


def flagged() -> Optional[Dict[str, Any]]:
    """Why carrying is turned off machine-wide (drift was seen), or ``None``."""
    return cache._read(cache.folder() / FLAG)


def has_reach(entry: Dict[str, Any]) -> bool:
    return all(isinstance(entry.get(name), list) for name in REACH[:4]) and "spine_reader" in entry


def usable(entry: Optional[Dict[str, Any]], file: str) -> Optional[Dict[str, Any]]:
    """*entry* for *file*, read by today's failure rule (``lines.current``), unless it has failures
    without their signatures (a branch failure cannot be matched to them)."""
    if entry is None:
        return None
    entry = lines.current(entry, file)
    if entry["failures"] and not isinstance(entry.get("signatures"), dict):
        return None
    return entry


# ------------------------------------------------------------------ lineage: each file's last entry
def _lineage_folder() -> Path:
    path = cache.folder() / "lineage"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def lineage_name(file: str, parts: Sequence[Any]) -> str:
    """One name per (file, interpreter, packages, arguments, caps): everything of the key but the tree."""
    return hashlib.sha256(json.dumps([cache.SCHEMA, "lineage", file, *parts]).encode()).hexdigest()


def lineage_get(name: str) -> Optional[Dict[str, Any]]:
    doc = cache._read(_lineage_folder() / f"{name}.json")
    if doc is None or not all(isinstance(doc.get(k), str) for k in ("commit", "tree", "name", "digest")):
        return None
    return doc


def lineage_put(name: str, doc: Dict[str, Any], newer: Callable[[str, str], bool]) -> bool:
    """Point the lineage at *doc*, unless it already holds a commit *doc*'s does not descend from."""
    held = lineage_get(name)
    if held is not None and held["commit"] != doc["commit"] and not newer(held["commit"], doc["commit"]):
        return False
    cache._write(_lineage_folder() / f"{name}.json", doc)
    return True


# ------------------------------------------------------------------ one main tree, and a file's input digest
def blobs_at(tree: str, ref: str = "HEAD") -> Dict[str, str]:
    """Every file commit *ref* holds (in *tree*'s object store), with its blob id."""
    out = subprocess.run(["git", "-C", tree, "ls-tree", "-r", "-z", ref], capture_output=True, text=True, check=True).stdout
    found = {}
    for item in filter(None, out.split("\0")):
        meta, path = item.split("\t", 1)
        found[path] = meta.split()[2]
    return found


class Snapshot:
    """One main commit as the carrying rules read it: its commit, blobs, policy, import graph and tests.
    Without *commit*: the clean tree *tree* checked out (its index is its HEAD). With *commit*: that
    commit, read from *tree*'s object store alone -- nothing need be checked out, so an engine whose
    trees sit at an older base can judge today's main."""

    def __init__(self, tree: str, commit: Optional[str] = None) -> None:
        self.tree = tree
        self.head = None if commit is None else sizer.git(tree, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()
        ref = self.head or "HEAD"
        self.commit = sizer.git(tree, "rev-parse", ref).strip()
        self.tree_id = sizer.git(tree, "rev-parse", f"{ref}^{{tree}}").strip()
        self.blobs = blobs_at(tree, ref)
        self.policy = sizer._yaml_at(tree, f"{ref}:{sizer.POLICY_PATH}") or {}
        self.edges = graph.build(tree, self.head)
        self.tests = {path for path in self.blobs if sizer.is_test(path)}

    def descends(self, older: str, newer: str) -> bool:
        return subprocess.run(["git", "-C", self.tree, "merge-base", "--is-ancestor", older, newer]).returncode == 0


def depth_of(snap: Snapshot) -> int:
    """The static import steps a digest follows: the snapshot's own ``cmp_sizing.static_reach_depth`` (0 without one),
    so a digest is the same whoever writes it on that commit, and a changed depth changes every digest."""
    found = (snap.policy.get("cmp_sizing") or {}).get("static_reach_depth") if isinstance(snap.policy.get("cmp_sizing"), dict) else None
    return found if isinstance(found, int) and not isinstance(found, bool) and found >= 0 else 0


def closure(snap: Snapshot, file: str, reach: Dict[str, Any], depth: int) -> Set[str]:
    """The files *file*'s result rests on: itself, its conftests, what it loaded and opened, its static imports."""
    seen = {file} | set(reach["modules"]) | set(reach["opened"])
    front = {file}
    for _ in range(depth):
        front = {target for path in front for target in snap.edges.get(path, ())} - seen
        seen |= front
    return (seen | graph._conftests(file, snap.blobs)) - {sizer.POLICY_PATH}


def digest(snap: Snapshot, file: str, reach: Dict[str, Any], parts: Sequence[Any], depth: int) -> str:
    """The input digest of *file* at *snap*: every closure blob, every policy section it read, the key parts."""
    files = sorted([path, snap.blobs.get(path, "")] for path in closure(snap, file, reach, depth))
    read = sorted(set(reach["policy"]))
    if "*" in read:
        sections = [["*", snap.blobs.get(sizer.POLICY_PATH, "")]]
    else:
        sections = [[name, snap.policy.get(name)] for name in read]
    return hashlib.sha256(json.dumps([files, sections, list(parts)], sort_keys=True, default=str).encode()).hexdigest()


# ------------------------------------------------------------------ the range since an entry
class Range:
    """What the snapshot holds that *against* (a commit or tree; default *since*) does not, read the way the
    sizer reads a PR. *since* is the main commit the result was recorded on: it bounds the merges (ancestry,
    ``max_merge_hops``). Measuring from another point -- a verified branch's tree -- judges what a merge
    added to that tree, with the same rules."""

    def __init__(self, snap: Snapshot, since: str, rules: Dict[str, Any], against: Optional[str] = None) -> None:
        self.files: Set[str] = set()
        self.sections: Set[str] = set()
        self.kinds: Set[str] = set()
        self.picked: Set[str] = set()
        self.named: Set[str] = set()
        self.against = against or since
        self.changed = sizer.changed_files(snap.tree, self.against, snap.head) if snap.descends(since, snap.commit) else []
        self.why = refusal(snap, since, rules, self.changed, self.against)
        if not self.why and self.changed:
            self._read(snap, self.against, rules["sizing"], self.changed)

    def _read(self, snap: Snapshot, since: str, sizing: Dict[str, Any], changed: List[str]) -> None:
        self.files = set(changed) - {sizer.POLICY_PATH}
        self.sections = sizer.changed_sections(snap.tree, since, changed, snap.head) or set()
        self.kinds = sizer.changed_kinds(snap.tree, since, snap.head)
        code = sizer.code_files(changed, sizing)
        self.picked = (sizer.changed_tests(snap.tree, changed, set(snap.blobs))
                       | sizer.static_reverse(snap.edges, [p for p in changed if p.endswith(".py")], snap.tests,
                                              int(sizing["static_reach_depth"]))
                       | sizer.text_reverse(snap.tree, changed, snap.tests, snap.head)
                       | sizer.package_tests(code, snap.tests, int(sizing["max_package_folder_files"])))
        self.named = sizer.naming(snap.tree, changed, ".", snap.head)

    def reaches(self, file: str, reach: Dict[str, Any]) -> str:
        """Why the change reaches *file* ("" when it does not)."""
        if file in self.picked:
            return "sizing the range picks it"
        return sizer.meets(reach, self.files, self.sections, self.kinds, self.named)


def refusal(snap: Snapshot, since: str, rules: Dict[str, Any], changed: List[str], against: Optional[str] = None) -> str:
    """Why nothing may be carried across the range ("" when it may be judged file by file)."""
    if not snap.descends(since, snap.commit):
        return f"{since[:10]} is not an ancestor of {snap.commit[:10]}"
    hops = int(sizer.git(snap.tree, "rev-list", "--count", "--first-parent", f"{since}..{snap.commit}").strip() or 0)
    if hops > rules["max_merge_hops"]:
        return f"{hops} merges since (max_merge_hops {rules['max_merge_hops']})"
    full = [path for path in changed if sizer.matches(path, rules["sizing"]["always_full_globs"])]
    if full:
        return f"{full[0]} changed since (always_full_globs)"
    if sizer.changed_sections(snap.tree, against or since, changed, snap.head) is None:
        return "the policy file does not parse on one side of the range"
    return ""


# ------------------------------------------------------------------ the decision, the audit, the record
class Carry:
    """Carrying onto one main snapshot, shared by every worker of a run (thread-safe)."""

    def __init__(self, snap: Snapshot, rules: Optional[Dict[str, Any]], off: str = "") -> None:
        self.snap, self.rules, self.off = snap, rules, off
        self.depth = depth_of(snap)
        self.ranges: Dict[str, Range] = {}
        self.lock = threading.Lock()
        self.counts: Dict[str, Counter] = {}
        self.drift: Optional[Dict[str, Any]] = None

    def range(self, since: str) -> Range:
        with self.lock:
            if since not in self.ranges:
                self.ranges[since] = Range(self.snap, since, self.rules)
            return self.ranges[since]

    def candidate(self, file: str, parts: Sequence[Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]:
        """The earlier entry that may stand for *file* here, its lineage, and why not when it may not."""
        if self.rules is None or flagged() is not None:
            return None, None, self.off or "carrying is turned off: drift was seen (reuse_disabled.json)"
        held = lineage_get(lineage_name(file, parts))
        if held is None:
            return None, None, "no earlier entry"
        entry = cache.get(held["name"])
        why = self.refuse(file, held, entry, parts)
        return (None, held, why) if why else (usable(entry, file), held, "")

    def refuse(self, file: str, held: Dict[str, Any], entry: Optional[Dict[str, Any]], parts: Sequence[Any]) -> str:
        if entry is None:
            return "the earlier entry is gone"
        if not has_reach(entry):
            return "the earlier entry has no runtime footprint"
        if usable(entry, file) is None:
            return "the earlier entry's failures have no signatures"
        span = self.range(held["commit"])
        why = span.why or span.reaches(file, entry)
        if why:
            return why
        if digest(self.snap, file, entry, parts, self.depth) != held["digest"]:
            return "its input digest changed"
        return ""

    def sampled(self, file: str) -> bool:
        """Whether *file*'s carried result is audited on this main (the same answer every time)."""
        ratio = self.rules["audit_sample_ratio"] if self.rules else 0.0
        point = int(hashlib.sha256(f"{file}\0{self.snap.commit}".encode()).hexdigest()[:12], 16) / float(1 << 48)
        return point < ratio

    def record(self, file: str, parts: Sequence[Any], name: str, result: Dict[str, Any]) -> bool:
        """Make *result* (kept under *name* for this main) the file's lineage."""
        if not has_reach(result) or usable(result, file) is None:
            return False
        doc = {"commit": self.snap.commit, "tree": self.snap.tree_id, "name": name,
               "digest": digest(self.snap, file, result, parts, self.depth)}
        return lineage_put(lineage_name(file, parts), doc, self.snap.descends)

    def note(self, job: str, kind: str, why: str = "") -> None:
        with self.lock:
            counted = self.counts.setdefault(job, Counter())
            counted[kind] += 1
            if why:
                counted[f"fresh because: {why}"] += 1

    def audit(self, file: str, held: Dict[str, Any], fresh: Dict[str, Any], again: Callable[[], Dict[str, Any]]) -> str:
        """Compare a carried result with a fresh one: "agreed", "flaky" (two fresh runs differ), or "drift"."""
        if outcome(held) == outcome(fresh):
            return "agreed"
        second = again()
        if outcome(second) != outcome(fresh):
            return "flaky"
        found = {"file": file, "commit": self.snap.commit, "carried": outcome(held), "fresh": outcome(fresh)}
        with self.lock:
            self.drift = self.drift or found
        cache._write(cache.folder() / FLAG, {"reason": "a carried main result differed from two fresh runs", **found})
        return "drift"


def outcome(result: Dict[str, Any]) -> List[Any]:
    """What a run gave, as the audit compares it: its failures, and their signatures when both sides have them."""
    signatures = result.get("signatures") if isinstance(result.get("signatures"), dict) else {}
    return [[failure, signatures.get(failure)] for failure in sorted(result["failures"])]


# ------------------------------------------------------------------ the command: record a lineage, clear drift, say
def record_tree(tree: str, files: Iterable[str], settings: Any, rules: Optional[Dict[str, Any]]) -> Counter:
    """Point each file's lineage at the entry its clean main tree *tree* already has."""
    snap, said = Snapshot(tree), Counter()
    carry = Carry(snap, rules)
    for file in files:
        caps = settings.caps_for(tree, file)
        name = settings.key(snap.tree_id, file, caps)
        entry = cache.get(name)
        said["recorded" if entry is not None and carry.record(file, settings.parts(caps), name, entry) else "skipped"] += 1
    return said


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="verb", required=True)
    rec = sub.add_parser("record", help="point lineages at a clean main tree's existing entries")
    for name in ("--tree", "--list", "--policy", "--python"):
        rec.add_argument(name, required=True)
    sub.add_parser("clear", help="turn carrying back on after drift").add_argument("--reason", required=True)
    sub.add_parser("status", help="say whether carrying is on")
    args = parser.parse_args(argv)
    if args.verb == "status":
        print(json.dumps(flagged() or {"carrying": "on"}))
        return 0
    if args.verb == "clear":
        return clear(args.reason)
    return _record(args)


def clear(reason: str) -> int:
    held = flagged()
    if held is None:
        print("carrying is already on")
        return 0
    cache._write(cache.folder() / "reuse_cleared.json", {"reason": reason, "cleared": held})
    (cache.folder() / FLAG).unlink()
    print(f"carrying turned back on: {reason}")
    return 0


def _record(args: argparse.Namespace) -> int:
    import yaml
    from . import engine
    doc = yaml.safe_load(Path(args.policy).read_text()) or {}
    try:
        engine.tree_id(args.tree)
        settings = engine.settings_of(args.python, args.policy, doc)
        files = [line.strip() for line in Path(args.list).read_text().splitlines() if line.strip()]
        said = record_tree(args.tree, files, settings, rules_of(doc)[0])
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return INVALID
    print(json.dumps(dict(said)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
