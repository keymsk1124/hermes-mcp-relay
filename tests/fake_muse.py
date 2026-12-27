"""Temporary offline Hermes CLI for the installed-package Muse tests."""

import json
import secrets
import shutil
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
profiles = root / ".hermes/profiles"
args = sys.argv[1:]

if args[0] == "--print-runtime-command":
    print(json.dumps([str(Path(__file__).resolve())]))
elif args[0] == "-I":
    request = json.load(sys.stdin)
    assert "fixture-key" not in str(request)
    if request.get("op") == "check":
        print(json.dumps({"inventory": True, "equal": True}))
    else:
        assert request["verify"]
        print(json.dumps({"config": request["data"]}))
elif args[:2] == ["profile", "install"]:
    target = profiles / args[4]
    shutil.copytree(args[2], target)
elif args[:2] == ["profile", "export"]:
    Path(args[4]).write_text("private archive")
elif args[:2] == ["profile", "delete"]:
    shutil.rmtree(profiles / args[2])
elif args[2] == "cron":
    path = profiles / args[1] / "cron/jobs.json"
    jobs = json.loads(path.read_text())["jobs"]
    if args[3] == "create":
        jobs.append(
            {
                "id": secrets.token_hex(6),
                "name": args[args.index("--name") + 1],
                "schedule": {"kind": "cron", "expr": args[4]},
                "enabled": "--paused" not in args,
            }
        )
    elif args[3] == "remove":
        jobs.remove(next(j for j in jobs if j["id"] == args[4]))
    else:
        raise AssertionError(args)
    path.write_text(json.dumps({"jobs": jobs}))
elif args[2] == "chat":
    prompt = sys.stdin.read()
    assert "fixture-key" not in prompt
    print("session_id: draft", file=sys.stderr)
    if "--resume" in args:
        assert args[-1] == "draft" and "blue" in prompt
        print("【blue】")
    else:
        print("Which color?\n[[返事待ち]]")
else:
    raise AssertionError(args)
