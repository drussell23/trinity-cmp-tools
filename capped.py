"""capped.py SECONDS cmd...: run cmd in its own process group; at SECONDS kill the whole group.

Always ends with one line of its own on stdout -- ``CAPPED_RAN rc=N`` -- so a
reader can tell "the command ran and said nothing" from "this helper never
ran" (the 2026-12-02 comparison that ran zero tests and looked quiet).
On the cap: ``FILE_TIMEOUT Ns`` then ``CAPPED_RAN rc=124``.
"""
import os, signal, subprocess, sys
cap = float(sys.argv[1]); cmd = sys.argv[2:]
p = subprocess.Popen(cmd, start_new_session=True)
try:
    rc = p.wait(timeout=cap)
except subprocess.TimeoutExpired:
    os.killpg(p.pid, signal.SIGKILL); p.wait()
    print(f"FILE_TIMEOUT {cap:g}s", flush=True)
    rc = 124
print(f"CAPPED_RAN rc={rc}", flush=True)
sys.exit(rc)
