"""Isolated Google checks for the core runner. Standard library only."""

import json
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path


def probe(job, server):
    try:
        done = subprocess.run(
            [*job["argv"], "mcp", "get", server, "--probe", "--json"],
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            cwd=job["cwd"],
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "google_temporary"
    if done.returncode:
        # Never return the diagnostic itself: it can contain the response body.
        if re.search(
            rb"HTTP\s+40[13]\b|needs_reauth|invalid_grant|re-authenticat|not authenticated|hermes mcp login",
            done.stdout + done.stderr,
            re.IGNORECASE,
        ):
            return "google"
        return "google_temporary"


def google_result(job, session):
    """Check only this turn, before any model answer reaches the result file."""
    if not session:
        return "google_temporary", []
    path = Path(job["cwd"]) / "state.db"
    lost = set()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute(
                """select tool_name,content from messages
                where session_id=? and role='tool' and timestamp>=?""",
                (session, job["since"]),
            )
            for name, text in rows:
                server = (name or "").split("__")
                if (
                    len(server) != 3
                    or server[0] != "mcp"
                    or server[1] not in job["servers"]
                ):
                    continue
                # Hermes wraps the JSON in an untrusted_tool_result warning.
                if re.search(r'"needs_reauth"\s*:\s*true', text or ""):
                    lost.add(server[1])
            shown = db.execute(
                """select p.prompt from sessions s
                join system_prompts p on p.hash=s.tool_names where s.id=?""",
                (session,),
            ).fetchone()
            tools = json.loads(shown[0])["tools"] if shown else []
            if not isinstance(tools, list):
                raise TypeError
            given = set()
            for tool in tools:
                name = tool["function"]["name"]
                if not isinstance(name, str) or not name:
                    raise ValueError
                prefix, _, action = name.rpartition("__")
                if action:
                    given.add(prefix)
            failed = any("mcp__" + name not in given for name in job["servers"])
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        failed = True
    if lost:
        return "google", sorted(lost)
    return ("google_temporary" if failed else None), []


def check(question):
    data = question["data"]
    servers = data["servers"]
    job = {"cwd": Path.cwd(), "servers": servers, "since": question["started"]}
    if question["stage"] == "before":
        job["argv"] = [question["command"], "-p", data["agent"]]
        with ThreadPoolExecutor(max_workers=len(servers)) as pool:
            errors = list(pool.map(lambda name: probe(job, name), servers))
        if not any(errors):
            return {}
        lost = [name for name, error in zip(servers, errors) if error == "google"]
    else:
        error, lost = google_result(job, question["session"])
        if not error:
            return {}
    # Never send command diagnostics or transcript content to the relay.
    return {"ended": "google", "detail": {"lost": lost}}


if __name__ == "__main__":
    print(json.dumps(check(json.load(sys.stdin))))
