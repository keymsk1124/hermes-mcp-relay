"""Executable fixture, copied into a temporary directory by conftest."""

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
assert args[6:] in (["--source", "tool"], ["--resume", "test-session"])
with (home / "calls").open("a") as out:
    print(args[1], args[6], file=out)
print("session_id: test-session", file=sys.stderr)
if "long-running" in prompt:

    def handle(*_):
        (home / "stopped").touch()
        sys.exit(1)

    signal.signal(signal.SIGTERM, handle)
    (home / "started").touch()
    time.sleep(60)
elif "--resume" in args:
    assert "blue" in prompt
    print("accepted " + "x" * 4100)
elif "choose" in prompt:
    print("Which color?\n[[NEEDS_REPLY]]")
else:
    print("complete")
