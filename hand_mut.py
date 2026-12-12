"""hand_mut.py <worktree> <file> <old> <new> <tests...>: apply one mutant, run the tests, restore.

Verdicts: rc 1 (a test failed) or the time cap (a test hung) -> killed; rc 0 -> NOT killed;
anything else (collection error, no tests) -> INVALID, which is neither.
Cap: env MUT_CAP_S (default 300). Never edit the worktree while this runs (it mutates in place).
"""
import os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
wt, path, old, new, *tests = sys.argv[1:]
p = os.path.join(wt, path); src = open(p).read()
assert src.count(old) == 1, f"{path}: anchor count {src.count(old)}"
try:
    open(p, "w").write(src.replace(old, new))
    rc = subprocess.run([sys.executable, os.path.join(here, "capped.py"), os.environ.get("MUT_CAP_S", "300"),
                         os.path.expanduser("~/.jarvis/venv/bin/python"), "-B", "-m", "pytest", "-q", "-x",
                         "-p", "no:cacheprovider", *tests],
                        # Not a pipe: a process a test leaks into its own session keeps a pipe open, and
                        # reading it to EOF waited out that orphan (46 min on 2026-12-03), not the cap.
                        cwd=wt, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}).returncode
finally:
    open(p, "w").write(src)
verdict = {1: "killed", 124: "killed: hung", 0: "NOT killed"}.get(rc, "INVALID")
print(f"{path}: rc={rc} ({verdict})")
