"""One `hermes chat` turn on behalf of the relay, which it never outlives.

The relay holds the other end of stdin, so end of file there means the relay has
stopped and the turn is interrupted. SIGTERM makes the Hermes client interrupt the
turn it started in the gateway. SIGKILL alone would leave that turn running."""

import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path

GRACE = 60  # seconds Hermes gets to interrupt the turn before it is killed
LIMIT = 200_000  # characters of one answer
GUARD = Path(__file__).with_name("guard.py")
REPLY_LIMIT = 65536  # bytes of one Guard reply


def stop(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if process.poll() is not None:
            return
        # macOS refuses with EPERM once the leader has exited but is not reaped.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sig)
        with suppress(subprocess.TimeoutExpired):
            process.wait(GRACE)


def record(path, value):
    temp = path.with_suffix(".new")
    with temp.open("w") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(value, f)
    temp.replace(path)


def gone(lifeline, wait=0):
    """True once the relay has closed its end of the pipe."""
    readable, _, _ = select.select([lifeline], [], [], wait)
    return bool(readable) and not os.read(lifeline, 4096)


def mark(lock, pid):
    """Leave the process group to signal if only that group still holds the lock."""
    os.ftruncate(lock, 0)
    if pid:
        os.pwrite(lock, str(pid).encode(), 0)


def verdict(reply):
    """None if a Guard reply lets the turn go on, else (ended, detail)."""
    if len(reply) > REPLY_LIMIT:
        raise ValueError()
    value = json.loads(reply) if reply.strip() else None
    if value is None or value == {}:
        return None
    ended, detail = value["ended"], value.get("detail") or {}
    if ended is None:
        return None
    if not isinstance(ended, str) or not ended or not isinstance(detail, dict):
        raise ValueError()
    return ended, detail


def inspect(job, stage, stopped, *, session=None, started=None, owner=None):
    """Ask the Guard script. Returns what its answer changes in the result: nothing
    if the turn may go on. A check that fails or hangs ends the turn as well."""
    guard = job["guard"]
    question = {
        "stage": stage,
        "command": job["argv"][0],
        "session": session,
        "started": started,
        "data": guard["data"],
    }
    failed = {"ended": "guard", "detail": {}, "guard": stage}
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(
                [sys.executable, "-I", str(GUARD), guard["script"]],
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=subprocess.DEVNULL,
                env=job["env"],
                cwd=job["cwd"],
                start_new_session=True,
                pass_fds=(job["lock"],),
            )
        except OSError:
            return failed
        try:
            mark(job["lock"], process.pid)
            deadline = time.monotonic() + guard["limit"]
            with suppress(OSError):
                process.stdin.write(json.dumps(question).encode() + b"\n")
                process.stdin.flush()
            while process.poll() is None:
                if stopped(0.05):
                    return {"ended": "interrupted"}
                if time.monotonic() >= deadline:
                    return failed
        finally:
            # Also after a normal exit: the script may have left children behind.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            with suppress(OSError):
                process.stdin.close()
            mark(job["lock"], owner)
        if process.returncode:
            return failed
        out.seek(0)
        try:
            answer = verdict(out.read(REPLY_LIMIT + 1))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return failed
    if answer is None:
        return {}
    return {"ended": answer[0], "detail": answer[1], "guard": stage}


def run(job, lifeline=0):
    """Write the outcome to job["result"]. job["lock"] is the descriptor of the
    task's lock, which the relay took before starting this process. The lock is
    held while anything of the turn lives: the Hermes client and the Guard check
    inherit it. With a Guard, the answer is not recorded until the check after the
    run has passed."""
    lock = job["lock"]
    guard = job.get("guard")
    asked = []
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: asked.append(True))

    def stopped(wait=0):
        return gone(lifeline, wait) or bool(asked)

    result = {
        "turn": job["turn"],
        "ended": None,
        "exit": None,
        "text": "",
        "session": None,
    }
    with (
        tempfile.TemporaryFile() as prompt,
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
    ):
        prompt.write(job["prompt"].encode())
        prompt.seek(0)
        if guard and not stopped():
            result |= inspect(job, "before", stopped)
        # No turn begins for a relay that stopped while this process was starting.
        if not result["ended"] and stopped():
            result["ended"] = "interrupted"
        if result["ended"]:
            record(Path(job["result"]), result)
            return
        started = time.time()
        process = subprocess.Popen(
            job["argv"],
            stdin=prompt,
            stdout=out,
            stderr=err,
            env=job["env"],
            cwd=job["cwd"],
            start_new_session=True,
            pass_fds=(lock,),
        )
        try:
            mark(lock, process.pid)
            deadline = time.monotonic() + job["budget"]
            while process.poll() is None and not result["ended"]:
                if stopped(0.2):
                    result["ended"] = "interrupted"
                elif time.monotonic() >= deadline:
                    result["ended"] = "timeout"
        finally:
            stop(process)
        out.seek(0)
        err.seek(0)
        sessions = re.findall(
            r"(?m)^session_id: ([\w.:-]+)\s*$", err.read().decode(errors="replace")
        )
        result["exit"] = process.returncode
        result["session"] = sessions[-1] if sessions else None
        if guard and not result["ended"] and not process.returncode:
            result |= inspect(
                job,
                "after",
                stopped,
                session=result["session"],
                started=started,
                owner=process.pid,
            )
        # An unchecked answer is discarded, whatever kept the check from passing.
        if not guard or not (result["ended"] or process.returncode):
            result["text"] = out.read().decode(errors="replace")[:LIMIT]
        record(Path(job["result"]), result)


if __name__ == "__main__":
    os.umask(0o077)
    run(json.loads(sys.stdin.buffer.readline()))
