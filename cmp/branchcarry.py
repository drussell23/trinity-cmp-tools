"""Carrying a branch-side result to the branch's next tree (operator 2026-12-12; REUSE.md section 8).

A job may name an earlier run of itself: ``"branch_from": <out dir>`` (the same folder as ``out`` is
fine: it is read before the run starts). That run must be valid and whole, on the same base commit,
with the same interpreter, packages, arguments and caps (``key_parts``), and must have recorded its
branch tree. A file's earlier record then stands for the branch's new tree only when the change from
the old branch tree to the new one is judged the way main's range is (``current.assess`` over a
``reuse.Range``): it does not reach the file on either side, sizing that change would not pick it, and
the change touches no always-full file; and the file's input digest (``reuse.digest``) is the same at
both trees. Everything else runs.

A share of carried files (``cmp_cache.audit_sample_ratio``) runs anyway and is compared with its
earlier record (``reuse.outcome``); a difference makes the job not valid (drift), and the operator
re-runs it without ``branch_from``.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import current, reuse, sizer


def earlier(job: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
    """The earlier run *job* names (its verdict and records), read now; ``None`` when it names none or it is unreadable."""
    if "branch_earlier" in job:                             # read before the run cleared its own folder
        return job["branch_earlier"]
    folder = job.get("branch_from")
    if not folder:
        return None
    try:
        return current.load(Path(folder))
    except (OSError, ValueError, KeyError):
        return None


def commit_of(tree: str, tree_id: str, base: str) -> str:
    """A commit object holding *tree_id* on *base*, so a branch tree can be read like any commit (no ref, no checkout)."""
    return sizer.git(tree, "commit-tree", tree_id, "-p", base, "-m", "cmp: a branch tree, for carrying").strip()


def refusal(job: Dict[str, Any], settings: Any, found: Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]]) -> str:
    """Why nothing of the earlier run may be carried ("" when it may be judged file by file)."""
    if found is None:
        return "no readable earlier run"
    verdict = found[0]
    if settings.rules is None:
        return "carrying is off: no complete cmp_cache section"
    if not job.get("branch_id"):
        return "this run's branch trees do not hold one tree"
    if verdict.get("base_commit") != job["base_commit"]:
        return "the earlier run is on another base"
    return current.standing(verdict, settings)


class BranchCarry:
    """What of an earlier run of a job stands for the job's new branch tree."""

    def __init__(self, job: Dict[str, Any], settings: Any) -> None:
        self.job, self.settings = job, settings
        found = earlier(job)
        self.why = refusal(job, settings, found)
        self.old = {r["file"]: r for r in found[1]} if found and not self.why else {}
        self.audits: Dict[str, Dict[str, Any]] = {}
        self.drift: Optional[Dict[str, Any]] = None
        self.reasons: Dict[str, str] = {}
        if not self.why and found[0]["branch_tree_id"] != job["branch_id"]:
            self._read(found[0]["branch_tree_id"])

    def _read(self, old_tree: str) -> None:
        tree, base = self.job["branch_trees"][0], self.job["base_commit"]
        try:
            self.old_snap = reuse.Snapshot(tree, commit_of(tree, old_tree, base))
            self.new_snap = reuse.Snapshot(tree, commit_of(tree, self.job["branch_id"], base))
            self.span = reuse.Range(self.new_snap, base, self.settings.rules, against=self.old_snap.commit)
            self.why = self.span.why
        except Exception as exc:  # noqa: BLE001 -- nothing carried is always safe
            self.why = f"the branch trees cannot be read ({type(exc).__name__}): {exc}"

    def plan(self, files: Sequence[str]) -> Tuple[List[Dict[str, Any]], List[str]]:
        """The earlier records that stand, and the files to run."""
        if self.why or not self.old:
            return [], list(files)
        carried, run = [], []
        for file in files:
            why = self.refuse(file)
            if why or self.sampled(file):
                run.append(file)
                self.reasons[file] = why or "audited"
                if not why:
                    self.audits[file] = self.old[file]
            else:
                carried.append({**self.old[file], "branch_carried": self.old_snap.tree_id})
        return carried, run

    def refuse(self, file: str) -> str:
        record = self.old.get(file)
        if record is None or record.get("missing") or not all(name in record for name in reuse.REACH):
            return "no earlier record with a branch footprint"
        hits, unknown = current.assess(self.span, self.new_snap, [record])
        if file in hits or file in unknown:
            return hits.get(file) or unknown[file]
        parts = self.settings.parts(self.settings.caps_for(self.job["branch_trees"][0], file))
        depth = reuse.depth_of(self.new_snap)
        if reuse.digest(self.old_snap, file, record, parts, depth) != reuse.digest(self.new_snap, file, record, parts, depth):
            return "its input digest changed"
        return ""

    def sampled(self, file: str) -> bool:
        point = int(hashlib.sha256(f"{file}\0{self.job['branch_id']}".encode()).hexdigest()[:12], 16) / float(1 << 48)
        return point < float(self.settings.rules["audit_sample_ratio"])

    def audit(self, file: str, fresh: Dict[str, Any]) -> None:
        """A carried-anyway file ran: its outcome must be the earlier record's."""
        held = self.audits.pop(file, None)
        if held is not None and self.drift is None and reuse.outcome(held) != reuse.outcome(fresh):
            self.drift = {"file": file, "carried": reuse.outcome(held), "fresh": reuse.outcome(fresh)}

    def counts(self, carried: int) -> Dict[str, Any]:
        return {"carried": carried, "why_not": self.why, "ran": len(self.reasons)}
