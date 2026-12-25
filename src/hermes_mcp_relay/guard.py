"""Runs one Guard script for runner.py, which it never outlives.

The runner holds the other end of stdin, as the relay does for the runner: the first
line is the script's input and end of file after it means the runner has died. The
script gets that line as an ordinary file on its own stdin."""

import os
import select
import signal
import subprocess
import sys
import tempfile


def main(script):
    line = b""
    while not line.endswith(b"\n"):
        part = os.read(0, 65536)
        if not part:
            return 1
        line += part
    with tempfile.TemporaryFile() as data:
        data.write(line)
        data.seek(0)
        # The same process group, so that one signal reaches all of the check.
        child = subprocess.Popen([sys.executable, "-I", script], stdin=data)
    while child.poll() is None:
        readable, _, _ = select.select([0], [], [], 0.05)
        if readable and not os.read(0, 4096):
            os.killpg(os.getpid(), signal.SIGKILL)
    return 1 if child.returncode else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
