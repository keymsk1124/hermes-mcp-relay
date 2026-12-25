import asyncio
import base64
import errno
import hmac
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import asynccontextmanager, closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

import httpx
import pytest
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


@asynccontextmanager
async def serving(path, url, key):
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
            yield process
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
            "from hermes_mcp_relay.plugins import Plugin\n"
            "def create(ctx):\n"
            "    def check(agent,text):\n"
            "        raise RuntimeError(text)\n"
            "    return Plugin(name='sample_check', checks=[check])\n"
        )
        with path.open("a") as f:
            f.write('[[plugins]]\nuse="sample_check:create"\n')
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


def test_plugin_start_failure_cleans_up(isolated):
    path, url, _, _ = setup(isolated)
    port = urlsplit(url).port
    log = isolated / "lifecycle.log"
    (isolated / "sample_start_failure.py").write_text(
        textwrap.dedent(
            """
            import fcntl
            import socket
            from pathlib import Path
            from hermes_mcp_relay.plugins import Plugin

            def create(ctx):
                log = Path(ctx.settings["log"])
                label = ctx.settings["label"]

                def write(message):
                    with log.open("a") as f:
                        f.write(message + "\\n")

                def start():
                    write("start " + label)
                    sock = socket.socket()
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        sock.bind(("127.0.0.1", ctx.settings["port"]))
                        write("port-free")
                    except OSError:
                        write("port-busy")
                    finally:
                        sock.close()
                    lock = ctx.data_dir.parent.parent / "server.lock"
                    with lock.open("a") as file:
                        try:
                            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            write("lock-free")
                        except BlockingIOError:
                            write("lock-held")
                    if ctx.settings.get("fail"):
                        raise RuntimeError("start failed")

                def stop():
                    write("stop " + label)

                return Plugin(name=ctx.settings["name"], start=start, stop=stop)
            """
        )
    )

    def entry(name, label, fail=False):
        settings = [
            f'name = "{name}"',
            f'label = "{label}"',
            f"port = {port}",
            f"log = {json.dumps(str(log))}",
        ]
        if fail:
            settings.append("fail = true")
        return (
            '[[plugins]]\nuse = "sample_start_failure:create"\n'
            + "[plugins.settings]\n"
            + "\n".join(settings)
            + "\n"
        )

    path.write_text(
        path.read_text()
        + "\n"
        + entry("sample_a", "a")
        + entry("sample_b", "b")
        + entry("sample_c", "c", fail=True)
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermes_mcp_relay.cli",
            "serve",
            "--config",
            str(path),
        ],
        env={
            "HOME": str(isolated),
            "PATH": str(isolated),
            "LANG": "en_US.UTF-8",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "plugins.start" in result.stderr
    assert log.read_text().splitlines() == [
        "start a",
        "port-busy",
        "lock-held",
        "start b",
        "port-busy",
        "lock-held",
        "start c",
        "port-busy",
        "lock-held",
        "stop b",
        "stop a",
    ]
    with socket.create_server((HOST, port)):
        pass


@pytest.mark.parametrize(
    "sig", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"]
)
def test_signal_stops_plugins_then_workers(isolated, sig):
    async def scenario():
        path, url, key, _ = setup(isolated)
        log = isolated / "lifecycle.log"
        (isolated / "sample_lifecycle.py").write_text(
            textwrap.dedent(
                """
                import time
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin, Worker

                def create(ctx):
                    log = Path(ctx.settings["log"])
                    label = ctx.settings["label"]
                    name = ctx.settings["name"]

                    def write(message):
                        with log.open("a") as f:
                            f.write(message + "\\n")

                    def start():
                        write("start " + label)

                    def stop():
                        write("stop " + label + " start")
                        if ctx.settings.get("sleep"):
                            time.sleep(ctx.settings["sleep"])
                        write("stop " + label + " end")

                    def tick():
                        write("tick " + label)

                    def schema(db):
                        db.execute(f"create table {name}_tick(id text)")

                    workers = (
                        [Worker(every=0.03, fn=tick)]
                        if ctx.settings.get("worker")
                        else []
                    )
                    return Plugin(
                        name=name,
                        schema=schema,
                        start=start,
                        stop=stop,
                        workers=workers,
                    )
                """
            )
        )

        def entry(name, label, worker=False, sleep=0):
            lines = [
                "[[plugins]]",
                'use = "sample_lifecycle:create"',
                "[plugins.settings]",
                f'name = "{name}"',
                f'label = "{label}"',
                f"log = {json.dumps(str(log))}",
            ]
            if worker:
                lines.append("worker = true")
            if sleep:
                lines.append(f"sleep = {sleep}")
            return "\n".join(lines) + "\n"

        path.write_text(
            path.read_text()
            + "\n"
            + entry("sample_alpha", "alpha", worker=True, sleep=0.2)
            + entry("sample_beta", "beta")
            + entry("sample_gamma", "gamma")
        )
        async with serving(path, url, key) as process:
            for _ in range(100):
                lines = log.read_text().splitlines() if log.exists() else []
                if "start gamma" in lines and "tick alpha" in lines:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError(lines)
            process.send_signal(sig)
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0
        lines = log.read_text().splitlines()
        stops = [line for line in lines if line.startswith("stop ")]
        assert stops == [
            "stop gamma start",
            "stop gamma end",
            "stop beta start",
            "stop beta end",
            "stop alpha start",
            "stop alpha end",
        ]
        first_stop = lines.index("stop gamma start")
        assert "tick alpha" in lines[:first_stop]
        assert not any(line.startswith("tick ") for line in lines[first_stop:])
        before = log.read_text()
        await asyncio.sleep(0.1)
        assert log.read_text() == before
        ledger = isolated / ".local/state/hermes-mcp-relay/ledger.sqlite"
        with closing(sqlite3.connect(ledger)) as db:
            tables = {
                row[0]
                for row in db.execute(
                    "select name from sqlite_master where type='table'"
                )
            }
        assert {"sample_alpha_tick", "sample_beta_tick", "sample_gamma_tick"} <= tables

    asyncio.run(scenario())


def test_worker_exception_continues_and_log_file(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        out = isolated / "worker.txt"
        count = isolated / "count.txt"
        log = isolated / "logs/relay.log"
        (isolated / "sample_worker.py").write_text(
            textwrap.dedent(
                """
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin, Worker

                def create(ctx):
                    out = Path(ctx.settings["out"])
                    count = Path(ctx.settings["count"])

                    def tick():
                        calls = int(count.read_text()) if count.exists() else 0
                        count.write_text(str(calls + 1))
                        if calls == 0:
                            raise ValueError("private worker detail")
                        out.write_text("recovered")

                    return Plugin(
                        name="sample_worker",
                        workers=[Worker(every=0.05, fn=tick)],
                    )
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[log]
file = {json.dumps(str(log))}

[[plugins]]
use = "sample_worker:create"
[plugins.settings]
out = {json.dumps(str(out))}
count = {json.dumps(str(count))}
"""
        )
        async with serving(path, url, key) as process:
            for _ in range(100):
                if out.exists() and out.read_text() == "recovered":
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("worker did not recover")
            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0
        assert int(count.read_text()) >= 2
        logged = log.read_text()
        assert "plugin worker failed sample_worker ValueError" in logged
        assert "private worker detail" not in logged
        output = (isolated / "output").read_text()
        assert "plugin worker failed sample_worker ValueError" in output
        assert "private worker detail" not in output

    asyncio.run(scenario())


def test_check_does_not_start_plugins(isolated):
    path, _, _, _ = setup(isolated)
    log = isolated / "check.log"
    (isolated / "sample_check_plugin.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            from hermes_mcp_relay.plugins import Plugin

            def create(ctx):
                log = Path(ctx.settings["log"])
                with log.open("a") as f:
                    f.write("create\\n")

                def start():
                    with log.open("a") as f:
                        f.write("start\\n")
                    raise RuntimeError("start called")

                def stop():
                    with log.open("a") as f:
                        f.write("stop\\n")

                return Plugin(
                    name="sample_check_plugin",
                    messages={"ok": "Plugin checked."},
                    start=start,
                    stop=stop,
                )
            """
        )
    )
    path.write_text(
        path.read_text()
        + f"""
[[plugins]]
use = "sample_check_plugin:create"
[plugins.settings]
log = {json.dumps(str(log))}
"""
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermes_mcp_relay.cli",
            "check",
            "--config",
            str(path),
        ],
        env={
            "HOME": str(isolated),
            "PATH": str(isolated),
            "LANG": "en_US.UTF-8",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Plugin checked."
    assert log.read_text().splitlines() == ["create"]
    assert not (isolated / ".local/state/hermes-mcp-relay/server.lock").exists()


def test_invalid_schema_rejected_by_serve(isolated):
    path, _, _, _ = setup(isolated)
    log = isolated / "schema.log"
    (isolated / "sample_schema_plugin.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            from hermes_mcp_relay.plugins import Plugin

            def create(ctx):
                log = Path(ctx.settings["log"])

                def schema(db):
                    db.execute("create table sample_schema_ok(id text)")
                    db.execute("create table outside_prefix(id text)")

                def start():
                    with log.open("a") as f:
                        f.write("start\\n")

                return Plugin(
                    name="sample_schema_plugin",
                    schema=schema,
                    start=start,
                )
            """
        )
    )
    path.write_text(
        path.read_text()
        + f"""
[[plugins]]
use = "sample_schema_plugin:create"
[plugins.settings]
log = {json.dumps(str(log))}
"""
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermes_mcp_relay.cli",
            "serve",
            "--config",
            str(path),
        ],
        env={
            "HOME": str(isolated),
            "PATH": str(isolated),
            "LANG": "en_US.UTF-8",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "plugins.schema" in result.stderr
    assert not log.exists()
    ledger = isolated / ".local/state/hermes-mcp-relay/ledger.sqlite"
    with closing(sqlite3.connect(ledger)) as db:
        names = {
            row[0]
            for row in db.execute(
                """select name from sqlite_master
                   where name in ('sample_schema_ok','outside_prefix')"""
            )
        }
    assert names == set()


def test_server_name(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        path.write_text(
            path.read_text().replace("[server]", '[server]\nname = "Sample Relay"')
        )
        async with serving(path, url, key) as process:
            async with httpx.AsyncClient(trust_env=False) as http:
                http.headers["Authorization"] = "Bearer " + key
                async with (
                    streamable_http_client(
                        url, http_client=http, terminate_on_close=False
                    ) as (read, write, _),
                    ClientSession(read, write) as session,
                ):
                    result = await session.initialize()
                    assert result.serverInfo.name == "Sample Relay"
            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0

    asyncio.run(scenario())


def test_create_secret_not_in_cli_output(isolated):
    secret = "secret-value-for-cli-error"
    (isolated / "sample_leak_plugin.py").write_text(
        textwrap.dedent(
            """
            from hermes_mcp_relay.plugins import Plugin

            def create(ctx):
                int(ctx.secret("SAMPLE_TOKEN"))
                return Plugin(name="sample_leak_plugin")
            """
        )
    )
    path, _, _, _ = setup(isolated)
    path.write_text(
        path.read_text()
        + """
[[plugins]]
use = "sample_leak_plugin:create"
secrets = ["SAMPLE_TOKEN"]
"""
    )
    env_path = isolated / "secrets.env"
    env_path.write_text(env_path.read_text() + f"SAMPLE_TOKEN={secret}\n")
    env_path.chmod(0o600)
    env = {
        "HOME": str(isolated),
        "PATH": str(isolated),
        "LANG": "en_US.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for command in ("check", "serve"):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "hermes_mcp_relay.cli",
                command,
                "--config",
                str(path),
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0
        assert "plugins.settings" in result.stderr
        assert secret not in result.stdout + result.stderr


def test_schema_executescript_rejected_on_second_serve(isolated):
    (isolated / "sample_retry_schema.py").write_text(
        textwrap.dedent(
            """
            from hermes_mcp_relay.plugins import Plugin

            def create(ctx):
                def schema(db):
                    db.executescript(
                        "create table if not exists other(id text)"
                    )
                return Plugin(name="sample_retry_schema", schema=schema)
            """
        )
    )
    path, _, _, _ = setup(isolated)
    path.write_text(
        path.read_text()
        + """
[[plugins]]
use = "sample_retry_schema:create"
"""
    )
    env = {
        "HOME": str(isolated),
        "PATH": str(isolated),
        "LANG": "en_US.UTF-8",
    }
    for _ in range(2):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "hermes_mcp_relay.cli",
                "serve",
                "--config",
                str(path),
            ],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode != 0
        assert "plugins.schema" in result.stderr
        with closing(
            sqlite3.connect(isolated / ".local/state/hermes-mcp-relay/ledger.sqlite")
        ) as db:
            names = {row[0] for row in db.execute("select name from sqlite_master")}
        assert "other" not in names


def queue_task(isolated):
    root = isolated / ".local/state/hermes-mcp-relay"
    root.mkdir(mode=0o700, parents=True)
    ledger = Ledger(root)
    with ledger.transaction() as db:
        ledger.accept(
            db,
            request_id="queued-start",
            signature="sig",
            agent="default",
            title="queued",
            body="body",
        )


def queued_status(isolated):
    root = isolated / ".local/state/hermes-mcp-relay"
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
        row = db.execute(
            "select status from tasks where request_id=?",
            (__import__("hashlib").sha256(b"queued-start").hexdigest(),),
        ).fetchone()
    return row[0]


@pytest.mark.parametrize(
    ("stage", "expected_lines"),
    [
        ("schema", None),
        ("alpha", ["start alpha"]),
        (
            "beta",
            [
                "start alpha",
                "start alpha done",
                "start beta",
                "stop alpha",
            ],
        ),
        (
            "gamma",
            [
                "start alpha",
                "start alpha done",
                "start beta",
                "start beta done",
                "start gamma",
                "stop beta",
                "stop alpha",
            ],
        ),
    ],
)
def test_sigterm_during_startup_stages(isolated, stage, expected_lines):
    log = isolated / "startup.log"
    (isolated / "sample_startup_signal.py").write_text(
        textwrap.dedent(
            """
            import os
            import signal
            import time
            from pathlib import Path
            from hermes_mcp_relay.plugins import Plugin

            def create(ctx):
                log = Path(ctx.settings["log"])
                label = ctx.settings["label"]
                target = ctx.settings["signal_at"]
                name = ctx.settings["name"]

                def write(message):
                    with log.open("a") as f:
                        f.write(message + "\\n")

                def start():
                    write("start " + label)
                    if target == label:
                        os.kill(os.getpid(), signal.SIGTERM)
                        time.sleep(0.5)
                    write("start " + label + " done")

                def stop():
                    write("stop " + label)

                def schema(db):
                    if target == "schema" and label == "alpha":
                        os.kill(os.getpid(), signal.SIGTERM)
                        time.sleep(0.05)
                    db.execute(f"create table {name}_item(id text)")

                return Plugin(
                    name=name,
                    schema=schema,
                    start=start,
                    stop=stop,
                )
            """
        )
    )
    path, _, _, _ = setup(isolated)
    entries = []
    for label in ("alpha", "beta", "gamma"):
        entries.append(
            f"""
[[plugins]]
use = "sample_startup_signal:create"
[plugins.settings]
name = "sample_{label}"
label = "{label}"
signal_at = "{stage}"
log = {json.dumps(str(log))}
"""
        )
    path.write_text(path.read_text() + "".join(entries))
    queue_task(isolated)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermes_mcp_relay.cli",
            "serve",
            "--config",
            str(path),
        ],
        env={
            "HOME": str(isolated),
            "PATH": str(isolated),
            "LANG": "en_US.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert queued_status(isolated) == "queued"
    assert not (isolated / "calls").exists()
    lines = log.read_text().splitlines() if log.exists() else []
    if stage == "schema":
        assert lines == []
    else:
        assert lines == expected_lines


def test_sigterm_immediately_after_listening(isolated):
    async def once(path, url, key):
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
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            while True:
                line = await asyncio.wait_for(process.stderr.readline(), 5)
                assert line, (path.parent / "output").read_text()
                if b"Listening at" in line:
                    break
            process.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                process.kill()
                await process.wait()
                return False
            assert process.returncode == 0
            return True
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def scenario():
        path, url, key, _ = setup(isolated)
        for _ in range(60):
            assert await once(path, url, key)

    asyncio.run(scenario())


def test_second_signal_forces_exit(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        log = isolated / "hang-stop.log"
        (isolated / "sample_hang.py").write_text(
            textwrap.dedent(
                """
                import time
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin

                def create(ctx):
                    log = Path(ctx.settings["log"])

                    def stop():
                        with log.open("a") as f:
                            f.write("stop start\\n")
                        time.sleep(10)

                    return Plugin(name="sample_hang", stop=stop)
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[[plugins]]
use = "sample_hang:create"
[plugins.settings]
log = {json.dumps(str(log))}
"""
        )
        async with serving(path, url, key) as process:
            process.send_signal(signal.SIGTERM)
            for _ in range(100):
                if log.exists():
                    break
                await asyncio.sleep(0.02)
            process.send_signal(signal.SIGTERM)
            started = time.monotonic()
            await asyncio.wait_for(process.wait(), 2)
            assert time.monotonic() - started < 1.5
            assert process.returncode == 1

    asyncio.run(scenario())


def test_stop_limit_for_hanging_worker(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        (isolated / "sample_hang_worker.py").write_text(
            textwrap.dedent(
                """
                import time
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin, Worker

                def create(ctx):
                    log = Path(ctx.settings["log"])
                    started = time.monotonic()

                    def tick():
                        time.sleep(10)

                    def stop():
                        log.write_text(str(time.monotonic() - started))

                    return Plugin(
                        name="sample_hang_worker",
                        stop=stop,
                        workers=[
                            Worker(every=0.01, fn=tick),
                            Worker(every=0.01, fn=tick),
                            Worker(every=0.01, fn=tick),
                        ],
                    )
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[[plugins]]
use = "sample_hang_worker:create"
[plugins.settings]
log = {json.dumps(str(isolated / "hang-worker-stop.txt"))}
"""
        )
        async with serving(path, url, key) as process:
            await asyncio.sleep(0.1)
            process.send_signal(signal.SIGTERM)
            started = time.monotonic()
            await asyncio.wait_for(process.wait(), 6)
            assert time.monotonic() - started < 5
            assert process.returncode == 0
        stop_delay = float((isolated / "hang-worker-stop.txt").read_text())
        assert stop_delay >= 2.5

    asyncio.run(scenario())


def test_stop_limit_for_hanging_start(isolated):
    async def scenario():
        path, _, _, _ = setup(isolated)
        log = isolated / "hang-start.log"
        (isolated / "sample_hang_start.py").write_text(
            textwrap.dedent(
                """
                import time
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin

                def create(ctx):
                    log = Path(ctx.settings["log"])

                    def start():
                        with log.open("a") as f:
                            f.write("start start\\n")
                        time.sleep(10)

                    return Plugin(name="sample_hang_start", start=start)
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[[plugins]]
use = "sample_hang_start:create"
[plugins.settings]
log = {json.dumps(str(log))}
"""
        )
        queue_task(isolated)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "hermes_mcp_relay.cli",
            "serve",
            "--config",
            str(path),
            env={
                "HOME": str(isolated),
                "PATH": str(isolated),
                "LANG": "en_US.UTF-8",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                if log.exists():
                    break
                await asyncio.sleep(0.02)
            assert log.exists()
            process.send_signal(signal.SIGTERM)
            started = time.monotonic()
            await asyncio.wait_for(process.wait(), 3)
            assert time.monotonic() - started < 2
            assert process.returncode == 0
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert queued_status(isolated) == "queued"
        assert not (isolated / "calls").exists()

    asyncio.run(scenario())


def test_stop_limit_for_hanging_plugin_stop(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        (isolated / "sample_hang_stop.py").write_text(
            textwrap.dedent(
                """
                import time
                from hermes_mcp_relay.plugins import Plugin

                def create(ctx):
                    def stop():
                        time.sleep(10)

                    return Plugin(name="sample_hang_stop", stop=stop)
                """
            )
        )
        path.write_text(
            path.read_text()
            + """
[[plugins]]
use = "sample_hang_stop:create"
"""
        )
        async with serving(path, url, key) as process:
            process.send_signal(signal.SIGTERM)
            started = time.monotonic()
            await asyncio.wait_for(process.wait(), 6)
            assert time.monotonic() - started < 5
            assert process.returncode == 0

    asyncio.run(scenario())


def test_stop_limit_for_hanging_check(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        marker = isolated / "check-started"
        (isolated / "sample_hang_check.py").write_text(
            textwrap.dedent(
                """
                import time
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin

                def create(ctx):
                    marker = Path(ctx.settings["marker"])

                    def check(agent, text):
                        marker.write_text("started")
                        time.sleep(10)

                    return Plugin(name="sample_hang_check", checks=[check])
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[[plugins]]
use = "sample_hang_check:create"
[plugins.settings]
marker = {json.dumps(str(marker))}
"""
        )
        try:
            async with running(path, url, key) as (process, session):
                request = asyncio.create_task(
                    call(
                        session,
                        "submit_task",
                        title="work",
                        body="text",
                        request_id="hanging-check",
                    )
                )
                for _ in range(100):
                    if marker.exists():
                        break
                    await asyncio.sleep(0.02)
                assert marker.exists()
                process.send_signal(signal.SIGTERM)
                started = time.monotonic()
                await asyncio.wait_for(process.wait(), 8)
                assert time.monotonic() - started < 7
                assert process.returncode == 0
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        except ExceptionGroup:
            pass

    asyncio.run(scenario())


def test_stop_limit_for_incomplete_request_body(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        port = urlsplit(url).port
        async with serving(path, url, key) as process:
            _, writer = await asyncio.open_connection(HOST, port)
            writer.write(
                (
                    "POST /mcp HTTP/1.1\r\n"
                    f"Host: {HOST}:{port}\r\n"
                    f"Authorization: Bearer {key}\r\n"
                    "Content-Type: application/json\r\n"
                    "Content-Length: 1000\r\n"
                    "\r\n"
                    "{"
                ).encode()
            )
            await writer.drain()
            process.send_signal(signal.SIGTERM)
            started = time.monotonic()
            await asyncio.wait_for(process.wait(), 7)
            assert time.monotonic() - started < 6
            assert process.returncode == 0
            writer.close()
            await writer.wait_closed()

    asyncio.run(scenario())


def test_log_file_contains_listening_and_startup_warnings(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        port = urlsplit(url).port
        log = isolated / "logs/relay.log"
        path.write_text(
            f"""
[server]
port = {port}

[agents]
allow = []

[notify]
method = "webhook"

[log]
file = {json.dumps(str(log))}
"""
        )
        async with serving(path, url, key) as process:
            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0
        text = log.read_text()
        assert "Listening at" in text
        assert "NOTIFY_URL is empty" in text
        assert "agents.allow is empty" in text
        output = (isolated / "output").read_text()
        assert "Listening at" in output
        assert "NOTIFY_URL is empty" in output
        assert "agents.allow is empty" in output

    asyncio.run(scenario())


def test_cli_serve_with_declared_secret(isolated):
    async def scenario():
        path, url, key, _ = setup(isolated)
        out = isolated / "secret-read.txt"
        (isolated / "sample_secret_plugin.py").write_text(
            textwrap.dedent(
                """
                from pathlib import Path
                from hermes_mcp_relay.plugins import Plugin

                def create(ctx):
                    out = Path(ctx.settings["out"])

                    def start():
                        out.write_text(ctx.secret("SAMPLE_TOKEN"))

                    return Plugin(name="sample_secret_plugin", start=start)
                """
            )
        )
        path.write_text(
            path.read_text()
            + f"""
[[plugins]]
use = "sample_secret_plugin:create"
secrets = ["SAMPLE_TOKEN"]
[plugins.settings]
out = {json.dumps(str(out))}
"""
        )
        env = isolated / "secrets.env"
        env.write_text(env.read_text() + "SAMPLE_TOKEN=secret-value\n")
        env.chmod(0o600)
        async with serving(path, url, key) as process:
            for _ in range(100):
                if out.exists():
                    break
                await asyncio.sleep(0.02)
            assert out.exists() and out.read_text() == "secret-value"
            process.send_signal(signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 5)
            assert process.returncode == 0

    asyncio.run(scenario())
