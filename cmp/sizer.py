"""How big a PR's comparison is: DOC_ONLY, FULL or FOCUSED (operator rule 2026-12-09; SIZING.md).

    python -m cmp.sizer --tree <branch worktree> --base <commit> --vetted <list> --out <list to run> [--rules <ref>]

The tier is computed, never judged, from what the branch's index holds against *base*, the
``cmp_sizing`` policy at *rules* (default: the base; never the branch's index, so a PR never
sizes itself by its own rules -- name another ref only while the base predates the section), the runtime reverse
index (``reach`` in the profiles, measured on main by an anchor run) and the static import
graph. Writes the file list and ``<out>.json`` (tier, reasons, breakdown). Exit 70 when it
cannot decide (no change, unreadable policy); a doubt about the index decides FULL.
"""
from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import yaml

from . import graph
from . import profiles as profiles_store

POLICY_PATH = "backend/core/ouroboros/governance/brain_selection_policy.yaml"
SPINE_PATH = "backend/core/event_spine.py"
KEYS = ("doc_only_globs", "always_full_globs", "full_suite_fan_in_ratio",
        "max_package_folder_files", "static_reach_depth", "reverse_index_max_age_commits",
        "anchor_every_n_focused_merges", "canary_budget_s")
INVALID = 70


class Undecided(Exception):
    """The sizer cannot say: no change, or no policy to size by."""


def git(tree: str, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", "-C", tree, *args], capture_output=True, text=True, check=check).stdout


def _side(head: Optional[str]) -> List[str]:
    """The git arguments naming what a change is read at: the index (``--cached``), or commit *head*."""
    return ["--cached"] if head is None else [head]


def changed_files(tree: str, base: str, head: Optional[str] = None) -> List[str]:
    """What the branch's index -- or commit *head* -- holds that *base* does not."""
    return sorted(line for line in git(tree, "diff", "--name-only", base, *_side(head)).splitlines() if line)


def _yaml_at(tree: str, spec: str) -> Optional[Dict[str, Any]]:
    text = subprocess.run(["git", "-C", tree, "show", spec], capture_output=True, text=True).stdout
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return doc if isinstance(doc, dict) else None


def sizing_policy(tree: str, ref: str) -> Dict[str, Any]:
    """The ``cmp_sizing`` section at commit *ref*, every key present."""
    found = subprocess.run(["git", "-C", tree, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                           capture_output=True, text=True)
    if found.returncode != 0:
        raise Undecided(f"the rules must come from a commit, not {ref!r} (the branch's index, or nothing)")
    ref = found.stdout.strip()
    doc = _yaml_at(tree, f"{ref}:{POLICY_PATH}") or {}
    found = doc.get("cmp_sizing")
    if not isinstance(found, dict) or any(key not in found for key in KEYS):
        raise Undecided(f"the base's policy has no complete cmp_sizing section (needs {', '.join(KEYS)})")
    return found


def matches(path: str, globs: Iterable[str]) -> bool:
    """``*`` spans folders here: ``*.md`` is every Markdown file, ``docs/*`` all under docs."""
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in globs)


def changed_sections(tree: str, base: str, changed: Iterable[str], head: Optional[str] = None) -> Optional[Set[str]]:
    """Top-level policy sections whose value differs; ``None`` when either side does not parse."""
    if POLICY_PATH not in changed:
        return set()
    before, after = _yaml_at(tree, f"{base}:{POLICY_PATH}"), _yaml_at(tree, f"{head or ''}:{POLICY_PATH}")
    if before is None or after is None:
        return None
    return {key for key in set(before) | set(after) if before.get(key) != after.get(key)}


def _kinds_in(source: str) -> Set[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(getattr(t, "id", "") == "KINDS" for t in targets):
                return {n.value for n in ast.walk(node.value) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    return set()


def changed_kinds(tree: str, base: str, head: Optional[str] = None) -> Set[str]:
    """Spine kinds named on a changed line of a changed Python file."""
    kinds = (_kinds_in(git(tree, "show", f"{base}:{SPINE_PATH}", check=False))
             | _kinds_in(git(tree, "show", f"{head or ''}:{SPINE_PATH}", check=False)))
    if not kinds:
        return set()
    diff = git(tree, "diff", "-U0", base, *_side(head), "--", "*.py")
    lines = [line[1:] for line in diff.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---"))]
    named: Set[str] = set()
    for line in lines:
        named.update(kind for kind in kinds if f'"{kind}"' in line or f"'{kind}'" in line)
    return named


# ------------------------------------------------------------------ the runtime reverse index
def reach_of(profiles: Dict[str, Any], file: str) -> Optional[Dict[str, Any]]:
    found = profiles.get(file)
    reach = found.get("reach") if isinstance(found, dict) else None
    return reach if isinstance(reach, dict) and "commit" in reach else None


def index_state(tree: str, base: str, profiles: Dict[str, Any], on_base: Iterable[str]) -> Tuple[Optional[str], int]:
    """Why the index cannot be trusted (``None`` when it can), and its age in first-parent commits."""
    commits: Set[str] = set()
    for file in on_base:
        reach = reach_of(profiles, file)
        if reach is None:
            return f"no reach recorded for {file}", -1
        commits.add(reach["commit"])
    age = 0
    for commit in commits:
        if subprocess.run(["git", "-C", tree, "merge-base", "--is-ancestor", commit, base]).returncode != 0:
            return f"reach measured on {commit[:10]}, not an ancestor of the base", -1
        age = max(age, int(git(tree, "rev-list", "--count", "--first-parent", f"{commit}..{base}").strip() or 0))
    return None, age


def _hits(reach: Dict[str, Any], files: Set[str], sections: Set[str], kinds: Set[str]) -> bool:
    if files & (set(reach.get("modules", ())) | set(reach.get("opened", ()))):
        return True
    read = set(reach.get("policy", ()))
    if sections and (read & sections or "*" in read):
        return True
    return bool(kinds and (set(reach.get("kinds", ())) & kinds or reach.get("spine_reader")))


def meets(reach: Dict[str, Any], files: Set[str], sections: Set[str], kinds: Set[str], named: Set[str]) -> str:
    """How a runtime footprint meets a change ("" when it does not): it loaded or opened a changed file, read a
    changed policy section, met a changed spine kind, or loaded a module that names a changed file -- the way
    a data file is read in a child process, or before the probe could see it. The last is a guess, made only for a
    footprint recorded before the probe followed child processes (``children`` absent)."""
    if _hits(reach, files, sections, kinds):
        return "its runtime footprint meets the change"
    if reach.get("children") != "followed" and named & set(reach.get("modules", ())):
        return "a module it loads names a changed file"
    return ""


def runtime_reverse(profiles: Dict[str, Any], tests: Iterable[str], changed: Iterable[str],
                    sections: Set[str], kinds: Set[str], named: Set[str] = frozenset()) -> Set[str]:
    """Tests whose footprint on main meets the change (:func:`meets`); *named*: files naming a changed one."""
    files = set(changed) - {POLICY_PATH}
    return {test for test in tests if (reach := reach_of(profiles, test)) and meets(reach, files, sections, kinds, set(named))}


# ------------------------------------------------------------------ static reach
def static_reverse(edges: Dict[str, Set[str]], changed_py: Iterable[str], tests: Set[str], depth: int) -> Set[str]:
    """Tests within *depth* import steps of a changed module, the changed files themselves not counted
    (a changed test is its own part of the union); a conftest is not a step: it reaches everything."""
    importers: Dict[str, Set[str]] = {}
    for path, targets in edges.items():
        if not path.endswith("conftest.py"):
            for target in targets:
                importers.setdefault(target, set()).add(path)
    seen = set(changed_py)
    front = set(seen)
    for _ in range(depth):
        front = {i for f in front for i in importers.get(f, ())} - seen
        seen |= front
    return (seen - set(changed_py)) & tests


def _unique_names(tree: str, changed: Iterable[str], head: Optional[str] = None) -> Set[str]:
    """The file names of changed non-Python files that no other tracked file shares: code reads a data file
    by its name beside the code (``Path(__file__).with_name("zones.yaml")``) as often as by its path."""
    data = {path.rsplit("/", 1)[-1] for path in changed if not path.endswith(".py") and path != POLICY_PATH}
    if not data:
        return set()
    counts: Dict[str, int] = {}
    listed = ["ls-files", "-z", "--cached"] if head is None else ["ls-tree", "-r", "-z", "--name-only", head]
    for path in git(tree, *listed).split("\0"):
        name = path.rsplit("/", 1)[-1]
        if name in data:
            counts[name] = counts.get(name, 0) + 1
    return {name for name, count in counts.items() if count == 1}


def naming(tree: str, changed: Iterable[str], where: str = "tests/", head: Optional[str] = None) -> Set[str]:
    """Files under *where* that name a changed file's path, module, or unique file name (a subprocess's
    ``python -m``, a path read, a data file found beside its reader)."""
    changed = list(changed)
    needles: Set[str] = _unique_names(tree, changed, head)
    for path in changed:
        if path == POLICY_PATH:
            continue
        needles.add(path)
        needles.update(graph.module_names(path) if path.endswith(".py") else ())
    if not needles:
        return set()
    args = [part for needle in sorted(needles) for part in ("-e", needle)]
    found = git(tree, "grep", "-l", "-z", "-F", *args, *_side(head), "--", where, check=False)
    prefix = f"{head}:" if head is not None else ""
    return {path[len(prefix):] if path.startswith(prefix) else path for path in filter(None, found.split("\0"))}


def text_reverse(tree: str, changed: Iterable[str], tests: Set[str], head: Optional[str] = None) -> Set[str]:
    """Tests that name a changed file's path or module."""
    return naming(tree, changed, "tests/", head) & tests


# ------------------------------------------------------------------ packages, folders, canaries
def is_test(path: str) -> bool:
    return path.startswith("tests/") and path.rsplit("/", 1)[-1].startswith("test_") and path.endswith(".py")


def code_files(changed: Iterable[str], policy: Dict[str, Any]) -> List[str]:
    """Changed files that are neither docs, tests, test helpers, nor the policy file (sized by section)."""
    return [p for p in changed if not matches(p, policy["doc_only_globs"]) and not p.startswith("tests/") and p != POLICY_PATH]


def package_tests(code: Iterable[str], tests: Set[str], limit: int) -> Set[str]:
    """Each changed file's test folder (``tests/**/<its folder's name>``) when no bigger than *limit*;
    otherwise its own test family (``test_<module>*.py``)."""
    found: Set[str] = set()
    for path in code:
        folder = path.split("/")[-2] if "/" in path else ""
        mirror = {t for t in tests if folder and t.split("/")[-2] == folder}
        if mirror and len(mirror) <= limit:
            found |= mirror
            continue
        stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        stem = folder if stem == "__init__" else stem
        found |= {t for t in tests if t.rsplit("/", 1)[-1].startswith(f"test_{stem}")}
    return found


def canary(profiles: Dict[str, Any], tests: Iterable[str], budget_s: float) -> Set[str]:
    """The fastest recorded file of each test folder, fastest first, until *budget_s* is spent."""
    fastest: Dict[str, Tuple[float, str]] = {}
    for test in sorted(tests):
        took = (profiles.get(test) or {}).get("duration_s") if isinstance(profiles.get(test), dict) else None
        if isinstance(took, (int, float)):
            folder = test.rsplit("/", 1)[0]
            fastest[folder] = min(fastest.get(folder, (float("inf"), "")), (float(took), test))
    ring, spent = set(), 0.0
    for took, test in sorted(fastest.values()):
        if spent + took > budget_s:
            break
        ring.add(test)
        spent += took
    return ring


# ------------------------------------------------------------------ the decision
def full_reasons(changed: List[str], policy: Dict[str, Any], sections: Optional[Set[str]], stale: Optional[str]) -> List[str]:
    """Reasons that decide FULL before any list is built."""
    reasons = [f"{p} matches always_full_globs" for p in changed if matches(p, policy["always_full_globs"])]
    if sections is None:
        reasons.append("the policy file does not parse on one side")
    if stale:
        reasons.append(f"runtime reverse index not usable: {stale}")
    return reasons


def changed_tests(tree: str, changed: List[str], present: Optional[Set[str]] = None) -> Set[str]:
    """The changed test files the branch still holds: on disk in *tree*, or among *present* (a commit's files)."""
    return {p for p in changed if is_test(p) and (p in present if present is not None else Path(tree, p).is_file())}


def focused(tree: str, changed: List[str], policy: Dict[str, Any], profiles: Dict[str, Any], tests: Set[str],
            sections: Set[str], kinds: Set[str]) -> Dict[str, Set[str]]:
    """Each part of the FOCUSED union."""
    edges = graph.build(tree)
    code = code_files(changed, policy)
    return {"changed_tests": changed_tests(tree, changed),
            "static": static_reverse(edges, [p for p in changed if p.endswith(".py")], tests, int(policy["static_reach_depth"]))
                      | text_reverse(tree, changed, tests),
            "runtime_reverse": runtime_reverse(profiles, tests, changed, sections, kinds, naming(tree, changed, ".")),
            "package_folder": package_tests(code, tests, int(policy["max_package_folder_files"])),
            "canary": canary(profiles, tests, float(policy["canary_budget_s"]))}


def doc_only(tree: str, changed: List[str], profiles: Dict[str, Any], tests: Set[str]) -> Dict[str, Set[str]]:
    """What a doc-only change still runs: the tests that opened, or name, a changed doc."""
    return {"runtime_reverse": runtime_reverse(profiles, tests, changed, set(), set(), naming(tree, changed, ".")),
            "static": text_reverse(tree, changed, tests)}


def _decision(tier: str, reasons: List[str], parts: Dict[str, Set[str]], vetted: List[str]) -> Dict[str, Any]:
    """FULL runs the vetted list plus the branch's own changed tests, which the list predates."""
    chosen = (set(vetted) | parts.get("changed_tests", set())) if tier == "FULL" else set().union(*parts.values()) if parts else set()
    return {"tier": tier, "reasons": reasons, "files": sorted(chosen),
            "breakdown": {**{name: len(found) for name, found in sorted(parts.items())}, "total": len(chosen)}}


def classify(tree: str, base: str, vetted: List[str], profiles: Dict[str, Any], rules: str = "") -> Dict[str, Any]:
    """The tier, why, and the files to run."""
    changed = changed_files(tree, base)
    if not changed:
        raise Undecided(f"the branch's index holds nothing that {base[:10]} does not")
    policy = sizing_policy(tree, rules or base)
    on_base = set(git(tree, "ls-tree", "-r", "--name-only", base, "--", "tests/").split())
    tests = {t for t in vetted if t in on_base}
    if all(matches(p, policy["doc_only_globs"]) for p in changed):
        return _decision("DOC_ONLY", ["every changed file matches doc_only_globs"], doc_only(tree, changed, profiles, tests), vetted)
    sections = changed_sections(tree, base, changed)
    stale, age = index_state(tree, base, profiles, [t for t in vetted if t in on_base])
    if stale is None and age > int(policy["reverse_index_max_age_commits"]):
        stale = f"{age} commits old (reverse_index_max_age_commits {policy['reverse_index_max_age_commits']})"
    reasons = full_reasons(changed, policy, sections, stale)
    if reasons:
        return {**_decision("FULL", reasons, {"changed_tests": changed_tests(tree, changed)}, vetted), "index_age": age}
    kinds = changed_kinds(tree, base)
    parts = focused(tree, changed, policy, profiles, tests, sections or set(), kinds)
    decided = _decision("FOCUSED", [], parts, vetted)
    share = len(set(decided["files"]) & set(vetted)) / max(1, len(vetted))
    if share >= float(policy["full_suite_fan_in_ratio"]):
        return {**_decision("FULL", [f"fan-in {share:.0%} of the suite (full_suite_fan_in_ratio "
                                     f"{policy['full_suite_fan_in_ratio']})"], {"changed_tests": parts["changed_tests"]}, vetted),
                "index_age": age}
    due = age >= int(policy["anchor_every_n_focused_merges"])
    return {**decided, "sections": sorted(sections or ()), "kinds": sorted(kinds), "index_age": age, "anchor_due": due}


def summary_line(decision: Dict[str, Any]) -> str:
    """One line for the PR text."""
    parts = ", ".join(f"{name} {count}" for name, count in decision["breakdown"].items() if name != "total")
    why = "; ".join(decision["reasons"])
    return (f"Comparison tier **{decision['tier']}**: {decision['breakdown']['total']} files"
            + (f" ({parts})" if parts else "") + (f" -- {why}" if why else "")
            + (" -- anchor due" if decision.get("anchor_due") else ""))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--tree", "--base", "--vetted", "--out"):
        parser.add_argument(name, required=True)
    parser.add_argument("--profiles", default=str(Path.home() / ".jarvis/tools/state/test_profiles.json"))
    parser.add_argument("--rules", default="", help="the commit whose cmp_sizing decides (default: the base)")
    args = parser.parse_args(argv)
    try:
        vetted = [line.strip() for line in Path(args.vetted).read_text().splitlines() if line.strip()]
        profiles = profiles_store.load(Path(args.profiles))
        decision = classify(args.tree, args.base, vetted, profiles, args.rules)
    except (Undecided, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"UNDECIDED: {exc}", file=sys.stderr)
        return INVALID
    Path(args.out).write_text("".join(f"{f}\n" for f in decision["files"]))
    said = {k: v for k, v in decision.items() if k != "files"}
    Path(args.out + ".json").write_text(json.dumps({**said, "base": args.base, "rules": args.rules or args.base}, indent=1))
    print(summary_line(decision))
    return 0


if __name__ == "__main__":
    sys.exit(main())
