"""A small mutation-testing engine shared by the run-dvsN-mutations.py harnesses.

An arm is a named source edit: replace `old` (which must occur exactly once in
its file) with `new`, run the kill command, restore the file. The arm is KILLED
when the command fails, SURVIVED when it passes. A gate is met only when every
arm is killed.

Before the arms, the kill command runs once on the unmutated tree (the clean
run): it must pass, or grading stops, since a gate graded against a red suite
proves nothing. Its time sets each arm's limit: `MUTATION_ARM_FACTOR` (3) times
the clean run, at least `MUTATION_ARM_MIN_S` (300 s), at most
`MUTATION_ARM_TIMEOUT_S` (2400 s). An arm still running at its limit is ended
with every process it started (its session, including any that left its
process group) and graded TIMEOUT. A mutation that makes the suite hang is a
suite that cannot pass, so TIMEOUT counts as killed, but only when the clean
run finished well inside the limit (at most half of it); otherwise the limit
says nothing about the arm, and TIMEOUT counts as survived. The results file
says which.

The subject files' SHA-256 are recorded beside the harness
(`<name>-mutation-control.sha256`); a grading run refuses to start when a
subject changed since they were recorded, because an arm's needle may then no
longer mean what it meant.

    run-dvsN-mutations.py --needle-scan             check every needle, run nothing
    run-dvsN-mutations.py --record-control-hashes   record the subjects' hashes
    run-dvsN-mutations.py [--only=ID,...]           grade (writes <name>-mutation-results.txt)
"""
import hashlib
import re
import os
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Arm:
    id: str
    file: str
    old: str
    new: str
    why: str
    pre: list = field(default_factory=list)       # commands run after the edit, before the kill command
    restore: list = field(default_factory=list)   # further files the pre-commands rewrite


ARM_FACTOR = float(os.environ.get("MUTATION_ARM_FACTOR", "3"))
ARM_MIN_S = float(os.environ.get("MUTATION_ARM_MIN_S", "300"))
ARM_TIMEOUT_S = float(os.environ.get("MUTATION_ARM_TIMEOUT_S", "2400"))


def kill_session(sid: int):
    """SIGKILL everything the kill command started: every process in its session
    `sid` (its process group and any that left the group, as a test that runs a
    tool in a process group of its own does), and every descendant of it that
    left the session too, found through the parent links while its parents are
    alive. Descendants first, so that none is orphaned before it is found."""
    procs = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            stat = Path(f"/proc/{d}/stat").read_text()
            fields = stat[stat.rindex(")") + 2:].split()
            procs[int(d)] = (int(fields[1]), int(fields[3]))   # ppid, session id
        except (OSError, ValueError, IndexError):
            pass
    doomed = {pid for pid, (_, s) in procs.items() if s == sid}
    doomed.add(sid)
    grew = True
    while grew:
        grew = False
        for pid, (ppid, _) in procs.items():
            if ppid in doomed and pid not in doomed:
                doomed.add(pid)
                grew = True
    for pid in doomed:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def run_limited(kill: list, root: Path, env: dict, limit_s: float):
    """The kill command in a session of its own, its output in files (not
    pipes, which a surviving process would hold open), ended with its whole
    session at `limit_s`. Returns (returncode or None when it timed out,
    output, seconds)."""
    with tempfile.TemporaryFile() as out:
        t0 = time.time()
        p = subprocess.Popen(kill, cwd=root, env=env, stdout=out, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            code = p.wait(timeout=limit_s)
        except subprocess.TimeoutExpired:
            code = None
        dt = time.time() - t0
        # whatever the command left behind goes too, timed out or not
        kill_session(p.pid)
        if code is None:
            p.wait()
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    return code, text, dt


def scrub(text: str, root: Path, build: str) -> str:
    """Evidence names paths relative to the repository: no machine's directory
    layout ends up in a committed results file."""
    text = text.replace(build, "$BUILD_DIR")
    text = re.sub(r"/tmp/[^\s'\"]*?-mut-[a-z0-9_]+", "$BUILD_DIR", text)
    text = text.replace(str(root.parent) + "/", "../").replace(str(root) + "/", "")
    text = re.sub(r"/home/[^\s'\"]*", "<path>", text)
    return text


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main(name: str, root: Path, arms: list, kill: list):
    here = Path(sys.argv[0]).resolve().parent
    control = here / f"{name}-mutation-control.sha256"
    results = here / f"{name}-mutation-results.txt"
    subjects = sorted({a.file for a in arms})
    args = sys.argv[1:]
    only = None
    for a in args:
        if a.startswith("--only="):
            only = set(a[len("--only="):].split(","))

    bad = []
    for a in arms:
        n = (root / a.file).read_text().count(a.old)
        if n != 1:
            bad.append(f"{a.id}: needle occurs {n} times in {a.file}")
    if bad:
        print("\n".join(bad))
        sys.exit(2)
    if "--needle-scan" in args:
        print(f"{len(arms)} needles, each found exactly once")
        return
    if "--record-control-hashes" in args:
        control.write_text("".join(f"{sha(root / s)}  {s}\n" for s in subjects))
        print(f"recorded {len(subjects)} subject hashes in {control.name}")
        return
    if not control.exists():
        sys.exit(f"{control.name} is missing: run with --record-control-hashes")
    recorded = dict(reversed(l.split("  ", 1)) for l in control.read_text().splitlines())
    stale = [s for s in subjects if recorded.get(s) != sha(root / s)]
    if stale:
        sys.exit("stale harness: subjects changed since the control hashes were recorded: "
                 + ", ".join(stale) + " (review the needles, then --record-control-hashes)")

    build = tempfile.mkdtemp(prefix=f"{name}-mut-")
    env = dict(os.environ, BUILD_DIR=build)
    # the clean run: it must pass, and its time sets the arms' limit
    code, out, clean_s = run_limited(kill, root, env, ARM_TIMEOUT_S)
    if code != 0:
        tail = [l for l in out.splitlines() if l.strip()][-5:]
        sys.exit(f"the kill command does not pass on the unmutated tree "
                 f"({'timed out' if code is None else 'exit ' + str(code)}): nothing can be "
                 "graded against it\n" + "\n".join(scrub(t, root, build) for t in tail))
    limit_s = min(ARM_TIMEOUT_S, max(ARM_MIN_S, ARM_FACTOR * clean_s))
    timeout_counts = clean_s <= limit_s / 2
    lines = [f"# {name} mutation results — {time.strftime('%Y-%m-%d %H:%M:%S %z')}",
             f"# kill command: {scrub(' '.join(kill), root, build)}",
             f"# clean run {clean_s:.1f}s; each arm's limit {limit_s:.0f}s; a TIMEOUT counts as "
             + ("killed (the clean run finished within half the limit)" if timeout_counts
                else "survived (the clean run took more than half the limit)"), ""]
    print(lines[2], flush=True)
    survived = 0
    for a in arms:
        if only and a.id not in only:
            continue
        path = root / a.file
        saved = {a.file: path.read_text()}
        for r in a.restore:
            saved[r] = (root / r).read_text()
        try:
            path.write_text(saved[a.file].replace(a.old, a.new, 1))
            for cmd in a.pre:
                subprocess.run(cmd, cwd=root, env=env, check=True, capture_output=True)
            code, out, dt = run_limited(kill, root, env, limit_s)
        finally:
            for f, text in saved.items():
                (root / f).write_text(text)
        if code is None:
            verdict = "TIMEOUT"
            if not timeout_counts:
                survived += 1
        else:
            verdict = "KILLED" if code != 0 else "SURVIVED"
            if verdict == "SURVIVED":
                survived += 1
        tail = [l for l in out.splitlines() if l.strip()][-3:]
        lines.append(f"{verdict:8} {a.id:6} {dt:6.1f}s  {a.why}")
        for t in tail:
            lines.append(f"           | {scrub(t, root, build)[:160]}")
        print(lines[-1 - len(tail)], flush=True)
    for s in subjects:
        assert sha(root / s) == recorded[s], f"{s} was not restored"
    total = len([a for a in arms if not only or a.id in only])
    lines.append("")
    timeouts = sum(1 for l in lines if l.startswith("TIMEOUT "))
    lines.append(f"{total - survived}/{total} killed, {survived} survived" +
                 (f" ({timeouts} by timing out, counted as killed)" if timeouts and timeout_counts
                  else f" (including {timeouts} that timed out)" if timeouts else ""))
    if not only:
        results.write_text("\n".join(lines) + "\n")
    print(lines[-1])
    sys.exit(1 if survived else 0)
