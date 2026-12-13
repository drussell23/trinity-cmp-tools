"""The pool: every file of every job, one pytest process each, judged against the shared main side.

    python -m cmp.engine --jobs jobs.json --policy <brain_selection_policy.yaml> --python <venv python>

``jobs.json``: a list of ``{"name", "priority", "lane", "branch_trees", "base_trees", "list", "out"}``.
A job with ``"anchor": true`` runs the main side only (no branch trees): it fills the cache and
records what each file reached on main -- the sizer's runtime reverse index, kept in the
profiles under ``reach`` with the base commit it was measured on.
Each side names one or more worktrees holding the same content. A worker borrows
one base tree of its job's base (shared by every job on that base) and one tree of
its job's branch, and gives them back when its file is done: two processes never
run in one folder, a job waits only while its own trees are all busy (other jobs
run meanwhile), and the pool is never wider than the base trees there are.
For each file: the main side comes from the cache (or is run once and kept), the
branch side is run, and a branch failure the main side does not have is settled at
once by a live pair -- main, then branch, back to back. Verdicts:

    pre-existing   main fails it too, with the same failure signature (its exception type and a
                   hash of its message, tree paths, temp folders and addresses taken out)
    BRANCH-ONLY    it failed on the branch twice and main passed it live
    changed        main fails it too, but the branch fails it differently, twice the same way
    flake          it passed on the branch's second run, or its failure would not hold still

A cached main failure whose signature differs from the branch's is settled live like a new one.
The main side of a file is, in order: the exact entry for this main tree (run here, or promoted
from a verified branch by ``cmp.promote``), an earlier entry carried across the merges since
(``reuse.py``; audited at a sampled rate), or a fresh run -- kept, and made the file's lineage.

FAIL-CLOSED: exit 70 when a job did not run every file present in its tree, or
when a base tree is not clean (its results would be kept under the wrong key).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import cache, governor, profiles, reuse, schedule, sizer, branchcarry
from . import lines as lines_rule

HERE = Path(__file__).resolve().parent
SUMMARY = re.compile(r"^(=+ )?[0-9]+ (passed|failed|error)|no tests ran")
COUNT = re.compile(r"([0-9]+) (passed|failed|error)")
JARVIS = re.compile(r"[ /]unified_supervisor\.py|wake_calibration record")
INVALID = 70
REACH = reuse.REACH
NOISE = re.compile(r"0x[0-9a-fA-F]+|(?:/private)?(?:/var/folders|/tmp)/[^\s:'\"]+|pytest-[0-9]+")
IDENT = re.compile(r"^[A-Za-z_][\w.]*$")
PROBE = HERE / "plugin" / "cmp_probe.py"
PROBE_CHILD = HERE / "plugin" / "child" / "sitecustomize.py"     # how the probe follows child processes


class Cleanroom:
    """How every test file of a comparison starts: main's launcher (``scripts/ci/cleanroom.py``)
    with main's environment declaration (``ci.runtime_env``), for both sides alike, from an empty
    environment. Its identity (the launcher's bytes and the declaration) is part of every cache
    key, so a result from another environment is never taken for this one."""

    LAUNCHER = "scripts/ci/cleanroom.py"
    NATIVE_CACHE = "from backend.core import native_build as n; print(n.cache_root())"

    def __init__(self, policy_file: str, doc: Dict[str, Any], native_cache: str) -> None:
        self.policy_file = str(Path(policy_file).resolve())
        self.tree = tree = policy_tree(self.policy_file)
        launcher = Path(tree, self.LAUNCHER) if tree else None
        declared = (doc.get("ci") or {}).get("runtime_env")
        if launcher is None or not launcher.is_file() or not isinstance(declared, dict):
            raise ValueError(f"no cleanroom: {policy_file} must sit in a tree with {self.LAUNCHER} and declare ci.runtime_env")
        self.native_cache = native_cache
        self.digest = hashlib.sha256(json.dumps([cache.file_digest(str(launcher)), declared], sort_keys=True).encode()).hexdigest()

    NATIVE_BUILDER = "backend/core/native_build.py"

    @classmethod
    def of(cls, policy_file: str, doc: Dict[str, Any], python: str) -> "Cleanroom":
        """The cleanroom of *policy_file*'s tree. A tree with a native builder is asked once where its
        products are cached (a fresh HOME would otherwise hide them); one without has none to keep."""
        tree = policy_tree(str(Path(policy_file).resolve()))
        if not tree or not Path(tree, cls.NATIVE_BUILDER).is_file():
            return cls(policy_file, doc, "")
        done = subprocess.run([python, "-c", cls.NATIVE_CACHE], cwd=tree, capture_output=True, text=True, timeout=120)
        found = done.stdout.strip() if done.returncode == 0 else ""
        if not found:
            raise ValueError(f"no cleanroom: {tree} has a native builder that could not say where its products are cached")
        return cls(policy_file, doc, found)

    def command(self, python: str, scratch: str, tree: str, capped: bool, argv: Sequence[str]) -> List[str]:
        """The launcher's command line for *argv* in *tree*."""
        flags = [] if capped else ["--uncapped"]
        return [python, "-m", "scripts.ci.cleanroom", "--scratch", scratch, "--policy", self.policy_file,
                "--cwd", str(Path(tree).resolve()), *flags, "--", *argv]

    def caller_env(self, probe: str) -> Dict[str, str]:
        """What this engine hands the launcher: its own environment plus what a run adds. The
        launcher's declaration is the one filter; nothing else of this one reaches a test."""
        added = {"PYTHONPATH": str(HERE / "plugin"), "CMP_PROBE_OUT": probe}
        if self.native_cache:
            added["JARVIS_NATIVE_CACHE_DIR"] = self.native_cache
        return {**os.environ, **added}


def policy_tree(policy_file: str) -> str:
    """The tree *policy_file* is the policy of ('' when it is not at the policy's place in one)."""
    resolved = str(Path(policy_file).resolve())
    suffix = "/" + sizer.POLICY_PATH
    return resolved[: -len(suffix)] if resolved.endswith(suffix) else ""


class Settings:
    """What every run shares: the interpreter, the policy's worker settings, the cache key parts."""

    def __init__(self, python: str, policy: Dict[str, Any], rules: Optional[Dict[str, Any]] = None,
                 rules_off: str = "carrying is off: no cmp_cache rules were given", *, cleanroom: Cleanroom) -> None:
        self.rules, self.rules_off = rules, "" if rules else rules_off
        for name in ("file_cap_s", "test_timeout_s", "claim_poll_s", "thread_caps", "disabled_plugins"):
            if name not in policy:
                raise ValueError(f"policy comparison section lacks: {name}")
        self.python, self.policy = python, policy
        self.caps = {str(k): str(v) for k, v in policy["thread_caps"].items()}
        self.args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
                     f"--timeout={int(policy['test_timeout_s'])}", "-p", "cmp_probe",
                     *[part for name in policy["disabled_plugins"] for part in ("-p", f"no:{name}")]]
        self.cleanroom = cleanroom
        self.python_digest = ":".join([*(cache.file_digest(str(path)) for path in (python, PROBE, PROBE_CHILD)),
                                       f"cleanroom={cleanroom.digest}"])
        self.packages = cache.packages_digest(python)

    def key_parts(self) -> List[Any]:
        """What a verdict records of how it ran: a result stands elsewhere only where these are the same."""
        return [self.python_digest, self.packages, list(self.args), sorted([k, v] for k, v in self.caps.items())]

    def key(self, tree_id: str, file: str, caps: Dict[str, str]) -> str:
        return cache.key(tree_id, file, self.python_digest, self.packages, self.args, caps)

    def parts(self, caps: Dict[str, str]) -> List[Any]:
        """Every part of a key but the tree: what a file's lineage is named by."""
        return [self.python_digest, self.packages, list(self.args), sorted([k, v] for k, v in caps.items())]

    def caps_for(self, tree: str, file: str) -> Dict[str, str]:
        """The thread caps, unless the file says it tests threads (``pytest.mark.multithreaded``)."""
        try:
            marked = "pytest.mark.multithreaded" in Path(tree, file).read_text(errors="ignore")
        except OSError:
            marked = False
        return {} if marked else self.caps


def settings_of(python: str, policy_file: str, doc: Dict[str, Any], rules: Optional[Dict[str, Any]] = None,
                off: str = "carrying is off: no cmp_cache rules were given") -> Settings:
    """The settings every tool runs a comparison's files with: *doc*'s comparison section and the
    cleanroom of *policy_file*'s tree. Raises ValueError (or KeyError) when either is missing."""
    return Settings(python, doc["comparison"], rules, off, cleanroom=Cleanroom.of(policy_file, doc, python))


def base_commit(tree: str) -> str:
    return subprocess.run(["git", "-C", tree, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def branch_state(trees: Sequence[str]) -> Tuple[Optional[str], str]:
    """The tree a job's branch trees all hold (what their index would commit), or why there is none:
    a change that is not staged, an untracked file, or two trees that differ. Only a branch with
    one such tree can be promoted onto main after it merges (``cmp.promote``)."""
    found: Set[str] = set()
    for tree in trees:
        status = subprocess.run(["git", "-C", tree, "status", "--porcelain"], capture_output=True, text=True, check=True).stdout
        if any(line[1:2] != " " for line in status.splitlines() if line):
            return None, f"{tree} has unstaged or untracked changes"
        found.add(subprocess.run(["git", "-C", tree, "write-tree"], capture_output=True, text=True, check=True).stdout.strip())
    return (found.pop(), "") if len(found) == 1 else (None, "its branch trees do not hold one tree")


def tree_id(tree: str) -> str:
    """What the tree at *tree* holds (its HEAD's tree), when nothing in it is changed."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", tree, *args], capture_output=True, text=True, check=True).stdout.strip()
    if git("status", "--porcelain", "--untracked-files=no"):
        raise ValueError(f"base tree has uncommitted changes: {tree}")
    return git("rev-parse", "HEAD^{tree}")


def signature(line: str, root: str = "") -> str:
    """What one failure line says failed: its exception type and a hash of its message, with the
    tree's own path, temp folders and memory addresses taken out (they differ between trees and runs)."""
    said = line.split(" - ", 1)[1] if " - " in line else ""
    head = said.split(":", 1)[0].strip()
    said = NOISE.sub("<x>", said.replace(root, "<tree>") if root else said)
    return f"{head if IDENT.match(head) else ''}|{hashlib.sha256(said.encode()).hexdigest()[:16]}"


def parse(text: str, rc: int, timed_out: bool, file: str, root: str = "") -> Dict[str, Any]:
    """One run's output as a result: its summary, its failure ids and their signatures, how many tests ran."""
    lines = text.splitlines()
    summaries = [line for line in lines if SUMMARY.search(line)]
    summary = "FILE_TIMEOUT" if timed_out else (summaries[-1] if summaries else "")
    said = [line for line in lines if lines_rule.FAILED.match(line)]
    failures = [re.sub(r" - .*", "", line) for line in said]
    signatures = {failure: signature(line, root) for failure, line in zip(failures, said)}
    ran = sum(int(n) for n, _ in COUNT.findall(summary))
    if lines_rule.unlisted(summary, len(failures)):
        failures.append(f"UNLISTED {file}")             # the summary counts more than it names: never lose one
    if timed_out:
        failures.append(f"TIMEOUT {file}")
    elif not summary:
        failures.append(f"NOSUMMARY {file}")
    elif ran == 0:
        failures.append(f"NOTESTS {file}")
    signatures.update({failure: "" for failure in failures if failure not in signatures})
    return {"summary": summary, "failures": failures, "signatures": signatures, "tests": ran, "rc": rc}


def run_once(settings: Settings, tree: str, file: str) -> Dict[str, Any]:
    """One pytest process for *file* in *tree*, capped, in its own process group."""
    caps = settings.caps_for(tree, file)
    with tempfile.TemporaryDirectory(prefix="cmp-run-") as scratch:
        out, probe = Path(scratch, "out.txt"), Path(scratch, "probe.json")
        room = settings.cleanroom
        command = room.command(settings.python, str(Path(scratch, "env")), tree, bool(caps),
                               [settings.python, *settings.args, file])
        began = time.monotonic()
        with open(out, "wb") as sink:
            child = subprocess.Popen(command, cwd=room.tree, env=room.caller_env(str(probe)), stdout=sink,
                                     stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
            timer = threading.Timer(float(settings.policy["file_cap_s"]), _kill_group, [child.pid])
            timer.start()
            _, status, usage = os.wait4(child.pid, 0)
            timed_out = not timer.is_alive()
            timer.cancel()
            child.returncode = os.waitstatus_to_exitcode(status)
        result = parse(out.read_text(errors="replace"), child.returncode, timed_out, file, os.path.realpath(tree))
        seen = _probe(probe)
    scale = 1 << 20 if sys.platform == "darwin" else 1 << 10        # ru_maxrss: bytes on macOS, KB on Linux
    return {**result, "duration_s": round(time.monotonic() - began, 2), "rss_mb": round(usage.ru_maxrss / scale, 1), **seen}


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _probe(path: Path) -> Dict[str, Any]:
    try:
        seen = json.loads(path.read_text())
        found = {"modules": list(seen["modules"]), "threads": int(seen["threads"])}
        found.update({name: seen[name] for name in (*REACH[1:], reuse.FOLLOWED) if name in seen})
        return found
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def base_result(settings: Settings, job: Dict[str, Any], file: str, base: str) -> Dict[str, Any]:
    """The main side's result for *file*: kept for this tree, being filled by another worker, or filled now."""
    if not Path(base, file).is_file():
        return {"missing": True, "failures": [], "signatures": {}, "summary": "MISSING"}
    caps = settings.caps_for(base, file)
    name = settings.key(job["base_id"], file, caps)
    while True:
        found = reuse.usable(cache.get(name), file)
        if found is not None:
            return _noted(job, {**found, "cached": True}, "exact")
        if cache.claim(name):
            try:
                return fill(settings, job, file, base, name, caps)
            finally:
                cache.release(name)
        found = reuse.usable(cache.wait_for(name, float(settings.policy["claim_poll_s"])), file)
        if found is not None:
            return _noted(job, {**found, "cached": True}, "exact")


def fill(settings: Settings, job: Dict[str, Any], file: str, base: str, name: str, caps: Dict[str, str]) -> Dict[str, Any]:
    """Carry an earlier entry onto this tree when the rules allow (audited at the sampled rate), else run main now."""
    carry, parts = job.get("carry"), settings.parts(caps)
    if job.get("anchor") or carry is None:
        held, lineage, why = None, None, "an anchor runs main fresh" if job.get("anchor") else settings.rules_off
    else:
        held, lineage, why = carry.candidate(file, parts)
    if held is not None and not carry.sampled(file):
        kept = {**{k: v for k, v in held.items() if k != "schema"}, "recorded_at": job["base_commit"],
                "carried_from": {"commit": lineage["commit"], "name": lineage["name"]}}
        cache.put(name, kept)
        carry.record(file, parts, name, kept)
        return _noted(job, {**kept, "cached": True}, "carried")
    result = run_once(settings, base, file)
    kind = carry.audit(file, held, result, lambda: run_once(settings, base, file)) if held is not None else "fresh"
    cache.put(name, {**result, "recorded_at": job["base_commit"]})
    if carry is not None:
        carry.record(file, parts, name, result)
    return _noted(job, result, "audit " + kind if held is not None else kind, "" if held is not None else why)


def _noted(job: Dict[str, Any], result: Dict[str, Any], kind: str, why: str = "") -> Dict[str, Any]:
    if job.get("carry") is not None:
        job["carry"].note(job["name"], kind, why)
    return {**result, "main_side": kind}


def settle(settings: Settings, file: str, new: Sequence[str], base: str, branch: str, first: Dict[str, Any]) -> Dict[str, str]:
    """The live pair for failures the kept main side does not match: main, then branch, back to back."""
    main = run_once(settings, base, file)
    again = run_once(settings, branch, file)
    return {failure: verdict(failure, main, first, again) for failure in new}


def verdict(failure: str, main: Dict[str, Any], first: Dict[str, Any], again: Dict[str, Any]) -> str:
    """One failure of the branch's first run, judged by live main and the branch's second run."""
    def said(result: Dict[str, Any]) -> Optional[str]:
        return (result.get("signatures") or {}).get(failure) if failure in result["failures"] else None
    if failure in main["failures"]:
        if said(main) == said(first) or said(main) == said(again):
            return "pre-existing"
        return "changed" if said(again) is not None and said(again) == said(first) else "flake"
    return "BRANCH-ONLY" if failure in again["failures"] else "flake"


def reach_of(result: Dict[str, Any], commit: str) -> Optional[Dict[str, Any]]:
    """What a main-side run reached, stamped with the commit it ran on; ``None`` when not probed."""
    if not all(name in result for name in REACH):
        return None
    return {"commit": commit, **{name: result[name] for name in (*REACH, reuse.FOLLOWED) if name in result}}


def anchor_file(settings: Settings, job: Dict[str, Any], file: str, base_tree: str) -> Dict[str, Any]:
    """The main side only: kept in the cache, and its reach recorded."""
    base = base_result(settings, job, file, base_tree)
    return {"file": file, **base, "verdicts": {}, "paired": False, "base_reach": reach_of(base, job["base_commit"])}


def one_file(settings: Settings, job: Dict[str, Any], file: str, base_tree: str, branch_tree: Optional[str] = None) -> Dict[str, Any]:
    """Everything for one file of one job, in the trees lent to its worker. The record written for it."""
    if job.get("anchor"):
        return anchor_file(settings, job, file, base_tree)
    if not Path(branch_tree, file).is_file():
        return {"file": file, "missing": True, "summary": "MISSING", "failures": [], "verdicts": {}}
    base = base_result(settings, job, file, base_tree)
    branch = run_once(settings, branch_tree, file)
    kept = base.get("signatures") or {}
    same = [f for f in branch["failures"] if f in base["failures"] and kept.get(f) == branch["signatures"].get(f)]
    new = [failure for failure in branch["failures"] if failure not in same]
    verdicts = {failure: "pre-existing" for failure in same}
    if new:
        verdicts.update(settle(settings, file, new, base_tree, branch_tree, branch))
    return {"file": file, **branch, "verdicts": verdicts, "paired": bool(new), "base_summary": base.get("summary", ""),
            "base_cached": bool(base.get("cached")), "main_side": base.get("main_side", ""),
            "base_reach": reach_of(base, job["base_commit"])}


def jarvis_running() -> bool:
    listed = subprocess.run(["ps", "-Ao", "comm=,args="], capture_output=True, text=True).stdout
    return any(line.split(None, 1)[0].lower().endswith(("python", "python3", "python3.11")) and JARVIS.search(line)
               for line in listed.splitlines() if line.strip())


def held_jobs(jobs: Sequence[Dict[str, Any]]) -> Optional[Set[str]]:
    """The jobs whose lane may not run now; ``None`` when nothing may (JARVIS is up, or a global pause)."""
    sys.path.insert(0, str(HERE.parent)) if str(HERE.parent) not in sys.path else None
    import runner_control
    try:
        doc = runner_control.read(runner_control.control_path()) or {}
    except ValueError:
        return None
    if doc.get("global_pause") or jarvis_running():
        return None
    return {job["name"] for job in jobs if runner_control.held(doc, job.get("lane", ""))}


class Trees:
    """The worktrees workers borrow, one lender for all of them: a tree is lent to one worker at
    a time whichever job names it. A job may use the base trees holding its base and its own
    branch trees; two jobs may name the same tree (it is lent to one of them at a time)."""

    def __init__(self, jobs: Sequence[Dict[str, Any]]) -> None:
        self.base: Dict[str, List[str]] = {}
        self.branch: Dict[str, List[str]] = {}
        roles: Dict[str, str] = {}
        for job in jobs:
            pool = self.base.setdefault(job["base_id"], [])
            pool.extend(tree for tree in job["base_trees"] if tree not in pool)
            self.branch[job["name"]] = [] if job.get("anchor") else list(job["branch_trees"])
            for tree in job["base_trees"]:
                _one_role(roles, tree, f"a base tree of {job['base_id'][:10]}")
            for tree in self.branch[job["name"]]:
                _one_role(roles, tree, "a branch tree")
        self.lent: Set[str] = set()

    def _free(self, trees: Sequence[str]) -> Optional[str]:
        return next((tree for tree in trees if tree not in self.lent), None)

    def blocked(self, jobs: Dict[str, Dict[str, Any]]) -> Set[str]:
        """Jobs that cannot start a file now: no free base tree for their base, or no free branch tree."""
        return {name for name, job in jobs.items() if self._free(self.base[job["base_id"]]) is None
                or (not job.get("anchor") and self._free(self.branch[name]) is None)}

    def lend(self, job: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        base = self._free(self.base[job["base_id"]])
        branch = None if job.get("anchor") else self._free(self.branch[job["name"]])
        self.lent.update(tree for tree in (base, branch) if tree)
        return base, branch

    def give_back(self, job: Dict[str, Any], base: str, branch: Optional[str]) -> None:  # noqa: ARG002
        self.lent.difference_update({base, branch})

    def size(self) -> int:
        return sum(len(pool) for pool in self.base.values())


def _one_role(roles: Dict[str, str], tree: str, role: str) -> None:
    key = os.path.realpath(tree)
    if roles.setdefault(key, role) != role:
        raise ValueError(f"{tree} is named as {roles[key]} and as {role}: a tree has one role in a run")


class Run:
    """One engine run: the pool, the governor, the records."""

    def __init__(self, settings: Settings, jobs: List[Dict[str, Any]], gov: governor.Governor,
                 profiles_path: Path, backend: Any) -> None:
        self.settings, self.jobs, self.gov, self.backend = settings, {job["name"]: job for job in jobs}, gov, backend
        self.profiles_path = profiles_path
        self.profiles = profiles.load(profiles_path)
        self.pool = schedule.Pool()
        self.records: Dict[str, List[Dict[str, Any]]] = {job["name"]: [] for job in jobs}
        self.expected: Dict[str, int] = {}
        self.trees: Optional[Trees] = None

    def load(self) -> None:
        for job in self.jobs.values():
            ids = {tree_id(tree) for tree in job["base_trees"]}
            if len(ids) != 1 or not (job["branch_trees"] or job.get("anchor")):
                raise ValueError(f"{job['name']}: its base trees do not all hold one tree, or it has no branch tree")
            job["base_id"] = ids.pop()
            job["base_commit"] = base_commit(job["base_trees"][0])
            job["branch_id"], job["branch_why"] = (None, "an anchor has no branch") if job.get("anchor") else branch_state(job["branch_trees"])
            files = [line.strip() for line in Path(job["list"]).read_text().splitlines() if line.strip()]
            if not files:
                raise ValueError(f"list missing or empty: {job['list']}")
            self.expected[job["name"]] = len(files)
            files = self._carry_branch(job, files)
            changed = [] if job.get("anchor") else subprocess.run(["git", "-C", job["branch_trees"][0], "diff", "--name-only", "HEAD^{tree}", job["base_id"]],
                                     capture_output=True, text=True).stdout.split()
            staged = [] if job.get("anchor") else subprocess.run(["git", "-C", job["branch_trees"][0], "diff", "--name-only", "--cached"],
                                                                  capture_output=True, text=True).stdout.split()
            self.pool.add(schedule.tasks_for(job["name"], int(job["priority"]), files, self.profiles, changed + staged))
        self.trees = Trees(list(self.jobs.values()))
        self.carry()

    def _carry_branch(self, job: Dict[str, Any], files: List[str]) -> List[str]:
        """The files of *job* still to run: what an earlier run of it (``branch_from``) proves for its new
        branch tree is recorded now (``branchcarry``)."""
        if not job.get("branch_from") or job.get("anchor"):
            return files
        job["branch_carry"] = branchcarry.BranchCarry(job, self.settings)
        kept, files = job["branch_carry"].plan(files)
        self.records[job["name"]].extend(kept)
        with open(Path(job["out"], "records.jsonl"), "a") as out:
            out.writelines(json.dumps(record) + "\n" for record in kept)
        job["branch_carried"] = len(kept)
        return files

    def carry(self) -> None:
        """One carrying view per main tree, shared by the jobs on it."""
        made: Dict[str, reuse.Carry] = {}
        for job in self.jobs.values():
            if job["base_id"] not in made:
                made[job["base_id"]] = reuse.Carry(reuse.Snapshot(job["base_trees"][0]), self.settings.rules, self.settings.rules_off)
            job["carry"] = made[job["base_id"]]

    def room(self) -> Optional[float]:
        now = governor.machine(self.backend)
        return now["available_mb"] - self.gov.limits.min_free_mem_mb if "available_mb" in now else None

    def finish(self, task: schedule.Task, record: Dict[str, Any]) -> None:
        self.records[task.job].append(record)
        if self.jobs[task.job].get("branch_carry") is not None:
            self.jobs[task.job]["branch_carry"].audit(task.file, record)
        kept = dict(schedule.profile_of(self.profiles, task.file))
        if "duration_s" in record:
            kept.update({name: record[name] for name in ("duration_s", "rss_mb", "modules", "threads") if name in record})
        if record.get("base_reach"):
            kept["reach"] = record["base_reach"]
        self.profiles[task.file] = kept
        profiles.put(self.profiles_path, task.file, kept)
        job = self.jobs[task.job]
        with open(Path(job["out"], "records.jsonl"), "a") as out:
            out.write(json.dumps(record) + "\n")

    def width(self) -> int:
        """The most workers at once: the policy's ceiling, and never more than the base trees there are."""
        return max(1, min(self.gov.limits.max_lanes, self.trees.size()))

    def _start(self, workers: ThreadPoolExecutor, running: Dict[Future, Tuple[schedule.Task, str, Optional[str]]]) -> None:
        lanes = held_jobs(list(self.jobs.values()))
        while lanes is not None and len(running) < self.gov.look():
            task = self.pool.take(self.room(), len(running), lanes | self.trees.blocked(self.jobs))
            if task is None:
                return
            job = self.jobs[task.job]
            base, branch = self.trees.lend(job)
            running[workers.submit(one_file, self.settings, job, task.file, base, branch)] = (task, base, branch)

    def loop(self, sleep=time.sleep) -> None:
        running: Dict[Future, Tuple[schedule.Task, str, Optional[str]]] = {}
        with ThreadPoolExecutor(max_workers=self.width()) as workers:
            while self.pool.waiting or running:
                self._start(workers, running)
                if not running:
                    sleep(self.gov.limits.look_every_s)
                    continue
                done, _ = wait(list(running), timeout=self.gov.limits.look_every_s, return_when=FIRST_COMPLETED)
                for future in done:
                    task, base, branch = running.pop(future)
                    self.trees.give_back(self.jobs[task.job], base, branch)
                    self.finish(task, future.result())


def report(run: Run) -> int:
    """Write each job's files and say what it found. 70 when a job is not whole."""
    worst = 0
    for name, job in run.jobs.items():
        records = sorted(run.records[name], key=lambda r: r["file"])
        counts: Dict[str, List[str]] = {"pre-existing": [], "BRANCH-ONLY": [], "changed": [], "flake": []}
        for record in records:
            for failure, said in record["verdicts"].items():
                counts[said].append(failure)
        drift = (job["carry"].drift if job.get("carry") is not None else None) or (
            job["branch_carry"].drift if job.get("branch_carry") is not None else None)
        whole = len(records) == run.expected[name] and any(r.get("tests") for r in records) and drift is None
        doc = {"job": name, "base_tree_id": job["base_id"], "base_commit": job["base_commit"], "files": len(records),
               "expected": run.expected[name], "valid": whole,
               "passed": sum(int(n) for r in records for n, k in COUNT.findall(r.get("summary", "")) if k == "passed"),
               "paired_files": sum(1 for r in records if r.get("paired")), **{k: sorted(v) for k, v in counts.items()},
               **provenance(run, job, drift)}
        cache._write(Path(job["out"], "verdict.json"), doc)
        print(f"{'DONE' if whole else 'INVALID'} {name}: files {doc['files']}/{doc['expected']} passed {doc['passed']} "
              f"branch-only {len(counts['BRANCH-ONLY'])} changed {len(counts['changed'])} flake {len(counts['flake'])} "
              f"pre-existing {len(counts['pre-existing'])} paired {doc['paired_files']} main side {doc['main_side']}"
              + (f" DRIFT {drift}" if drift else ""), flush=True)
        worst = worst if whole else INVALID
    return worst


def provenance(run: Run, job: Dict[str, Any], drift: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Where the main side came from, and what ``cmp.promote`` needs to trust the branch side: the branch's
    tree, when its trees held it from the first file to the last."""
    counted = job["carry"].counts.get(job["name"], {}) if job.get("carry") is not None else {}
    settings, held, why = run.settings, job.get("branch_id"), job.get("branch_why", "")
    if held is not None and branch_state(job["branch_trees"]) != (held, ""):
        held, why = None, "its branch trees changed during the run"
    carried = job["branch_carry"].counts(job.get("branch_carried", 0)) if job.get("branch_carry") is not None else None
    return {"main_side": dict(sorted(counted.items())), "drift": drift, "branch_tree_id": held, "branch_why": why,
            "key_parts": settings.key_parts(), "branch_side": carried}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--jobs", "--policy", "--python"):
        parser.add_argument(name, required=True)
    parser.add_argument("--profiles", default=str(Path.home() / ".jarvis/tools/state/test_profiles.json"))
    args = parser.parse_args(argv)
    import yaml
    doc = yaml.safe_load(Path(args.policy).read_text()) or {}
    policy = doc.get("comparison")
    rules, off = reuse.rules_of(doc)
    if not isinstance(policy, dict):
        print("INVALID_HARNESS_FAILURE: the policy has no comparison section", file=sys.stderr)
        return INVALID
    jobs = json.loads(Path(args.jobs).read_text())
    try:
        for job in jobs:
            job["branch_earlier"] = branchcarry.earlier(job)        # before its folder (maybe ``out``) is cleared
            Path(job["out"]).mkdir(parents=True, exist_ok=True)
            Path(job["out"], "records.jsonl").write_text("")
        backend = governor.load_backend(jobs[0]["base_trees"][0])
        run = Run(settings_of(args.python, args.policy, doc, rules, off), jobs, governor.Governor(governor.Limits.of(policy), lambda: governor.machine(backend)),
                  Path(args.profiles), backend)
        run.load()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        print(f"INVALID_HARNESS_FAILURE: {exc}", file=sys.stderr)
        return INVALID
    run.loop()
    return report(run)


if __name__ == "__main__":
    sys.exit(main())
