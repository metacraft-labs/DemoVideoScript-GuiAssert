#!/usr/bin/env python3
"""The mutation engine's fail-safes, on a scratch harness whose kill command
can be made to fail, pass or hang. The kill command is a real process tree (a
script that starts a grandchild in a session of its own, holding its output),
not a stand-in for the engine: the engine is what is under test.

    python3 tests/mutation/test_mutation_engine.py
"""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent / "mutation_engine.py"

CHECK = r'''
import os, subprocess, sys, time
mode = open("subject.txt").read().strip()
if mode == "slow":
    time.sleep(1.5)
if mode == "fail":
    print("the suite is red")
    sys.exit(1)
if mode == "hang":
    # a grandchild that leaves the process group, holding our output open,
    # and a command that never ends
    g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"],
                         start_new_session=True)
    open("grandchild.pid", "w").write(str(g.pid))
    time.sleep(600)
print("the suite is green")
'''

HARNESS = r'''
import sys
sys.path.insert(0, {engine_dir!r})
from pathlib import Path
from mutation_engine import Arm, main
ROOT = Path(__file__).resolve().parent
ARMS = [
    Arm("F1", "subject.txt", "{clean}", "fail", "the suite turned red"),
    Arm("H1", "subject.txt", "{clean}", "hang", "the suite hangs"),
]
main("scratch", ROOT, ARMS, [sys.executable, "check.py"])
'''

failures = []


def check(cond, what):
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        failures.append(what)


def scratch(clean: str):
    d = Path(tempfile.mkdtemp(prefix="engine-test-"))
    (d / "subject.txt").write_text(clean + "\n")
    (d / "check.py").write_text(CHECK)
    (d / "run-scratch-mutations.py").write_text(
        HARNESS.format(engine_dir=str(ENGINE.parent), clean=clean))
    return d


def grade(d: Path, env: dict):
    h = str(d / "run-scratch-mutations.py")
    subprocess.run([sys.executable, h, "--record-control-hashes"], cwd=d, check=True,
                   capture_output=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, h], cwd=d, env=env, capture_output=True, text=True,
                       timeout=120)
    return r, time.time() - t0


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    st = Path(f"/proc/{pid}/stat")
    return st.exists() and st.read_text().split(") ")[1][0] != "Z"


env = dict(os.environ, MUTATION_ARM_MIN_S="3", MUTATION_ARM_FACTOR="3")

# 1. a hanging arm is ended at its limit, with the grandchild that left its
#    group, and counts as killed when the clean run is well inside the limit
d = scratch("pass")
r, dt = grade(d, env)
print(r.stdout + r.stderr)
results = (d / "scratch-mutation-results.txt").read_text()
check(r.returncode == 0, "the gate is met: the failing arm and the hanging arm are both killed")
check("KILLED   F1" in results, "the failing arm is KILLED")
check("TIMEOUT  H1" in results, "the hanging arm is TIMEOUT")
check("counted as killed" in results, "the results say the timeout counts as killed, and why")
check(dt < 30, f"grading ends near the limit, not when the hang would ({dt:.1f}s)")
gpid = int((d / "grandchild.pid").read_text())
check(not alive(gpid), "the grandchild that left the process group is gone too")
check((d / "subject.txt").read_text() == "pass\n", "the subject is restored")

# 2. a clean run that takes more than half the limit: a timeout says nothing
#    about the arm and counts as survived
d = scratch("slow")
r, dt = grade(d, dict(env, MUTATION_ARM_TIMEOUT_S="2", MUTATION_ARM_MIN_S="2"))
results = (d / "scratch-mutation-results.txt").read_text()
check(r.returncode == 1, "the gate is not met")
check("TIMEOUT  H1" in results and "survived (the clean run took more than half the limit)" in results,
      "the timeout counts as survived, and the results say why")

# 3. a red suite on the unmutated tree grades nothing
d = scratch("fail")
r, dt = grade(d, env)
check(r.returncode != 0 and "does not pass on the unmutated tree" in r.stderr,
      "a kill command red on the unmutated tree stops the grading")
check(not (d / "scratch-mutation-results.txt").exists(), "and writes no results")

sys.exit(1 if failures else 0)
