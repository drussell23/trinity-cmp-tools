"""A cleanroom for the tests: a tree with the policy at its place and a launcher that keeps the
repository's contract (``scripts/ci/cleanroom.py``: --scratch --policy --cwd [--uncapped] -- COMMAND,
an empty environment but for the declared names, exec).

The real launcher lives in the repository under comparison; these tests must not need one."""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cmp import engine, sizer  # noqa: E402

#: DRIFT_FILE and FLAKY_MARK are the fixtures' inputs from outside the repository.
RUNTIME_ENV = {"pass_through": ["PATH", "PYTHONPATH", "CMP_PROBE_OUT", "JARVIS_NATIVE_CACHE_DIR", "DRIFT_FILE", "FLAKY_MARK"],
               "set": {"TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1"}, "per_file_dirs": ["HOME", "TMPDIR"]}

LAUNCHER = '''import argparse, os, sys, tempfile
import yaml
p = argparse.ArgumentParser()
p.add_argument("--scratch", required=True); p.add_argument("--policy", required=True)
p.add_argument("--cwd"); p.add_argument("--uncapped", action="store_true")
p.add_argument("command", nargs=argparse.REMAINDER)
a = p.parse_args()
command = a.command[1:] if a.command[:1] == ["--"] else a.command
doc = yaml.safe_load(open(a.policy))
section = doc["ci"]["runtime_env"]
env = {n: os.environ[n] for n in section["pass_through"] if n in os.environ}
env.update({k: str(v) for k, v in section["set"].items()})
if not a.uncapped:
    env.update({k: str(v) for k, v in (doc.get("comparison") or {}).get("thread_caps", {}).items()})
os.makedirs(a.scratch, exist_ok=True)
for name in section["per_file_dirs"]:
    env[name] = tempfile.mkdtemp(prefix=name.lower() + "-", dir=a.scratch)
if a.cwd:
    os.chdir(a.cwd)
os.execvpe(command[0], command, env)
'''


def files(comparison=None, runtime_env=None, **sections) -> dict:
    """A tree's cleanroom files: the policy (its *comparison* section, *runtime_env*, and any other
    *sections*) and the launcher."""
    doc = {"comparison": comparison if comparison is not None else {"thread_caps": {"OMP_NUM_THREADS": 1}},
           "ci": {"runtime_env": runtime_env if runtime_env is not None else RUNTIME_ENV}, **sections}
    return {sizer.POLICY_PATH: yaml.safe_dump(doc), engine.Cleanroom.LAUNCHER: LAUNCHER,
            "scripts/__init__.py": "", "scripts/ci/__init__.py": ""}


def make(root: Path, comparison=None, runtime_env=None) -> engine.Cleanroom:
    """A cleanroom tree under *root* (see ``files``)."""
    for rel, text in files(comparison, runtime_env).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    policy = root / sizer.POLICY_PATH
    return engine.Cleanroom(str(policy), yaml.safe_load(policy.read_text()), native_cache=str(root / "native-cache"))


#: One cleanroom for every test of the session (its tree is never written again).
ROOM = make(Path(tempfile.mkdtemp(prefix="cmp-cleanroom-")))
