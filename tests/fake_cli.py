"""Executable fixture, copied into a temporary directory by conftest."""

import json
import os
import signal
import sys
import time
from pathlib import Path

home = Path.home()
assert Path(__file__).parent.resolve() == home.resolve()
assert set(os.environ) <= {
    "HOME",
    "LANG",
    "HERMES_HOME",
    "LC_CTYPE",
    "__CF_USER_TEXT_ENCODING",
}
args = sys.argv[1:]
assert args[:6] == ["-p", args[1], "chat", "-Q", "--query-file", "-"]
prompt = sys.stdin.read()
assert "[[NEEDS_REPLY]]" in prompt
extra = [arg for arg in args[6:] if arg == "--accept-hooks"]
assert args[6:] in (
    ["--source", "tool", *extra],
    ["--resume", "test-session", *extra],
    extra,
)
with (home / "calls").open("a") as out:
    print(args[1], *args[6:7], file=out)
with (home / "launches").open("a") as out:
    launch = {"argv": sys.argv, "prompt": prompt, "cwd": os.getcwd()}
    print(json.dumps(launch | {"env": dict(os.environ)}), file=out)
if "anonymous" not in prompt:
    print("session_id: test-session", file=sys.stderr)
if "long-running" in prompt:

    def handle(*_):
        (home / "stopped").touch()
        sys.exit(1)

    signal.signal(signal.SIGTERM, handle)
    (home / "started").touch()
    time.sleep(60)
elif "stubborn" in prompt:

    def handle(*_):
        (home / "stopping").touch()

    signal.signal(signal.SIGTERM, handle)
    print("private-answer".upper(), flush=True)
    (home / "started").touch()
    end = time.monotonic() + 50
    while not (home / "release").exists() and time.monotonic() < end:
        time.sleep(0.02)
elif "reveal" in prompt:
    # Never spelled out here, so that a search for it finds real copies only.
    print("private-answer".upper())
    sys.exit(3 if "crash" in prompt else 0)
elif "--resume" in args:
    assert "blue" in prompt
    print("accepted " + "x" * 4100)
elif "choose" in prompt:
    print("Which color?\n[[NEEDS_REPLY]]")
else:
    print("complete")
