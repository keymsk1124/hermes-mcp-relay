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
from pathlib import Path

GRACE = 60  # seconds Hermes gets to interrupt the turn before it is killed
LIMIT = 200_000  # characters of one answer


def stop(process):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            process.wait(GRACE)
        except subprocess.TimeoutExpired:
            pass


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


def run(job, lifeline=0):
    """Write the outcome to job["result"]. job["lock"] is the descriptor of the
    task's lock, which the relay took before starting this process. The lock is
    held while anything of the turn lives: the Hermes client inherits it."""
    lock = job["lock"]
    asked = []
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: asked.append(True))
    ended = None
    with (
        tempfile.TemporaryFile() as prompt,
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
    ):
        prompt.write(job["prompt"].encode())
        prompt.seek(0)
        # No turn begins for a relay that stopped while this process was starting.
        if gone(lifeline) or asked:
            record(
                Path(job["result"]),
                {
                    "turn": job["turn"],
                    "ended": "interrupted",
                    "exit": None,
                    "text": "",
                    "session": None,
                },
            )
            return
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
            os.ftruncate(lock, 0)
            os.pwrite(lock, str(process.pid).encode(), 0)
            deadline = time.monotonic() + job["budget"]
            while process.poll() is None and not ended:
                if gone(lifeline, 0.2) or asked:
                    ended = "interrupted"
                elif time.monotonic() >= deadline:
                    ended = "timeout"
        finally:
            stop(process)
        out.seek(0)
        err.seek(0)
        sessions = re.findall(
            r"(?m)^session_id: ([\w.:-]+)\s*$", err.read().decode(errors="replace")
        )
        record(
            Path(job["result"]),
            {
                "turn": job["turn"],
                "ended": ended,
                "exit": process.returncode,
                "text": out.read().decode(errors="replace")[:LIMIT],
                "session": sessions[-1] if sessions else None,
            },
        )


if __name__ == "__main__":
    os.umask(0o077)
    run(json.loads(sys.stdin.buffer.readline()))
