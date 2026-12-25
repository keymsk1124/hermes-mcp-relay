import asyncio
import base64
import errno
import hmac
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from hermes_mcp_relay import config
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.plugins import Extensions
from hermes_mcp_relay.service import Service

HOST = "127.0.0.1"


@contextmanager
def receiver(events, status=204):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            events.append(
                (self.headers, self.rfile.read(int(self.headers["Content-Length"])))
            )
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer((HOST, 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{HOST}:{server.server_port}/events"
        finally:
            server.shutdown()
            thread.join()


def setup(home, hook=None, timeout=60):
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    path = home / "config.toml"
    config.init(path)
    method = "webhook" if hook else "none"
    path.write_text(f"""
[server]
port={port}
[agents]
allow=["default"]
turn_timeout_minutes={timeout}
[notify]
method="{method}"
""")
    env = home / "secrets.env"
    raw = os.urandom(32)
    if hook:
        env.write_text(
            env.read_text()
            .replace("NOTIFY_URL=", f"NOTIFY_URL={hook}")
            .replace(
                "NOTIFY_KEY=", "NOTIFY_KEY=whsec_" + base64.b64encode(raw).decode()
            )
        )
    key = config.credentials(env)[0]["API_KEY"]
    return path, f"http://{HOST}:{port}/mcp", key, raw


@asynccontextmanager
async def running(path, url, key):
    with (path.parent / "output").open("ab") as out:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "hermes_mcp_relay.cli",
            "serve",
            "--config",
            str(path),
            env={
                "HOME": str(path.parent),
                "PATH": str(path.parent),
                "LANG": "en_US.UTF-8",
            },
            stdout=out,
            stderr=out,
        )
        try:
            async with httpx.AsyncClient(trust_env=False) as http:
                for _ in range(200):
                    assert process.returncode is None, (
                        path.parent / "output"
                    ).read_text()
                    try:
                        assert (await http.get(url)).status_code == 401
                        break
                    except httpx.ConnectError:
                        await asyncio.sleep(0.05)
                else:
                    raise AssertionError("Server did not start")
                http.headers["Authorization"] = "Bearer wrong"
                assert (await http.get(url)).status_code == 401
                http.headers["Authorization"] = "Bearer " + key
                assert (
                    await http.post(url, json={}, headers={"Host": "invalid"})
                ).status_code == 421
                assert (
                    await http.post(url, json={}, headers={"Origin": "https://invalid"})
                ).status_code == 403
                assert (await http.post(url, content=b"x" * 65537)).status_code == 413
                async with (
                    streamable_http_client(
                        url, http_client=http, terminate_on_close=False
                    ) as (read, write, _),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    yield process, session
        finally:
            if process.returncode is None:
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()


async def call(session, tool, **params):
    result = await session.call_tool(tool, params)
    assert not result.isError, result.content
    return result.structuredContent


async def wait_status(session, key, status):
    for _ in range(120):
        result = await call(session, "get_result", id=key)
        if result["status"] == status:
            return result
        if result["status"] in ("done", "failed"):
            break
        await asyncio.sleep(0.1)
    raise AssertionError(result)


def test_webhook_conversation(isolated):
    events = []

    async def scenario():
        with receiver(events) as hook:
            path, url, key, raw = setup(isolated, hook)
            async with running(path, url, key) as (_, session):
                assert len((await session.list_tools()).tools) == 5
                assert (await session.call_tool("list_agents", {"extra": True})).isError
                assert (
                    await session.call_tool(
                        "get_result", {"id": "t_" + "a" * 16, "offset": "0"}
                    )
                ).isError
                assert "error" in await call(session, "get_result", id="t_12345678")
                assert "error" in await call(session, "get_result", id="t_" + "a" * 32)
                params = {
                    "title": "color",
                    "body": "choose one",
                    "request_id": "request-1",
                }
                missing = await call(session, "submit_task", **params, agent_id="null")
                assert missing == {"error": "Agent not found."}
                task = await call(session, "submit_task", **params)
                assert re.fullmatch("t_[0-9a-f]{16}", task["id"])
                assert task == await call(session, "submit_task", **params)
                assert "error" in await call(
                    session, "submit_task", **{**params, "body": "different"}
                )
                question = await wait_status(session, task["id"], "needs_reply")
                assert question["body"] == "Which color?"
                assert (
                    await call(
                        session, "reply", **task, answer="blue", turn=question["turn"]
                    )
                )["status"] == "queued"
                assert "error" in await call(session, "reply", **task, answer="blue")
                result = await wait_status(session, task["id"], "done")
                assert result["next_offset"] == 4000
                part = await call(session, "get_result", **task, offset=4000)
                assert part["next_offset"] is None
                assert result["body"] + part["body"] == "accepted " + "x" * 4100
                for _ in range(100):
                    if len(events) >= 2:
                        break
                    await asyncio.sleep(0.1)
                assert len(events) == 2
                seen = set()
                for (headers, data), event in zip(
                    events, ["question", "done"], strict=True
                ):
                    once = headers["webhook-id"]
                    assert once not in seen
                    seen.add(once)
                    stamp = headers["webhook-timestamp"]
                    assert abs(int(stamp) - time.time()) < 30
                    signed = f"{once}.{stamp}.".encode() + data
                    mac = hmac.digest(raw, signed, "sha256")
                    assert (
                        headers["webhook-signature"]
                        == "v1," + base64.b64encode(mac).decode()
                    )
                    assert json.loads(data) == {**task, "event": event, "once": once}
            assert (isolated / "calls").read_text().splitlines() == [
                "default --source",
                "default --resume",
            ]
            assert "choose one" not in (isolated / "output").read_text()

    asyncio.run(scenario())


def test_timeout(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated, timeout=0.02)
        async with running(path, url, key) as (_, session):
            task = await call(
                session,
                "submit_task",
                title="work",
                body="long-running",
                request_id="one",
            )
            failure = await wait_status(session, task["id"], "failed")
            assert "Time limit" in failure["body"]
            assert (isolated / "stopped").exists()

    asyncio.run(scenario())


def test_kill_and_restart(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        async with running(path, url, key) as (process, session):
            task = await call(
                session,
                "submit_task",
                title="work",
                body="long-running",
                request_id="one",
            )
            for _ in range(100):
                if (isolated / "started").exists():
                    break
                await asyncio.sleep(0.05)
            assert (isolated / "started").exists()
            process.kill()
            await asyncio.wait_for(process.wait(), 5)
        async with running(path, url, key) as (_, session):
            failure = await wait_status(session, task["id"], "failed")
            assert "already" in failure["body"]
            assert (isolated / "stopped").exists()
            assert len((isolated / "calls").read_text().splitlines()) == 1

    asyncio.run(scenario())


def test_rejected_log(isolated):
    async def scenario():
        events = []
        with receiver(events, 403) as hook:
            path, url, key, raw = setup(isolated, hook)
            async with running(path, url, key) as (_, session):
                task = await call(
                    session,
                    "submit_task",
                    title="sample-title",
                    body="sample-body",
                    request_id="sample-id",
                )
                await wait_status(session, task["id"], "done")
                for _ in range(80):
                    if events:
                        break
                    await asyncio.sleep(0.1)
                assert events
            log = (isolated / "output").read_text()
            assert f"{task['id']} done rejected" in log
            for value in (
                "sample-title",
                "sample-body",
                "sample-id",
                key,
                hook,
                base64.b64encode(raw).decode(),
            ):
                assert value not in log

    asyncio.run(scenario())


def test_busy_port(isolated):
    path, _, _, _ = setup(isolated)
    root = isolated / ".local/state/hermes-mcp-relay"
    root.mkdir(mode=0o700, parents=True)
    cfg = config.load(path)
    ledger = Ledger(root)
    Service(cfg, ledger, Extensions(cfg)).submit("queued", "text", "first")
    with socket.create_server((HOST, cfg.server.port)):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "hermes_mcp_relay.cli",
                "serve",
                "--config",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    assert result.returncode != 0
    assert ledger.active()[0]["status"] == "queued"
    assert not (isolated / "calls").exists()
    assert os.strerror(errno.EADDRINUSE) in result.stderr


def test_public_url_and_modes(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        host = "localhost:9443"
        origin = "https://" + host
        path.write_text(
            path.read_text().replace("[server]", f'[server]\npublic_url="{origin}"')
        )
        async with running(path, url, key):
            root = isolated / ".local/state/hermes-mcp-relay"
            assert root.stat().st_mode & 0o777 == 0o700
            assert (root / "ledger.sqlite").stat().st_mode & 0o777 == 0o600
            assert (isolated / "secrets.env").stat().st_mode & 0o777 == 0o600
            headers = {"Authorization": "Bearer " + key, "Host": host, "Origin": origin}
            async with httpx.AsyncClient(trust_env=False, headers=headers) as http:
                async with (
                    streamable_http_client(
                        url, http_client=http, terminate_on_close=False
                    ) as (read, write, _),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    assert (await call(session, "list_agents"))["agents"]
                assert (
                    await http.post(url, json={}, headers={"Origin": "https://invalid"})
                ).status_code == 403
                assert (
                    await http.post(url, json={}, headers={"Host": "invalid"})
                ).status_code == 421
            assert url in (isolated / "output").read_text()

    asyncio.run(scenario())


def test_raising_check(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        (isolated / "sample_check.py").write_text(
            "def factory():\n    def check(agent,text):\n        raise RuntimeError(text)\n    return check\n"
        )
        with path.open("a") as f:
            f.write('[checks]\nplugins=["sample_check:factory"]\n')
        async with running(path, url, key) as (_, session):
            result = await call(
                session,
                "submit_task",
                title="test",
                body="private-content",
                request_id="first",
            )
            assert "error" in result and "private-content" not in result["error"]
            assert not (await call(session, "list_items"))["items"]
        assert "private-content" not in (isolated / "output").read_text()

    asyncio.run(scenario())


def test_ctrl_c(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        async with running(path, url, key) as (process, _):
            process.send_signal(signal.SIGINT)
            await asyncio.wait_for(process.wait(), 5)
        output = (isolated / "output").read_text()
        assert "Traceback" not in output and "KeyboardInterrupt" not in output
        assert process.returncode == 0

    asyncio.run(scenario())
