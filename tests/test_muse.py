"""The shipped plugin, with an offline Hermes and no additional plugin."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_http import call, running, setup, wait_status

from hermes_mcp_relay import config
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.messages import Refuse
from hermes_mcp_relay.muse import google_auth, muse_profiles, policy
from hermes_mcp_relay.plugins import Extensions

HERE = Path(__file__).resolve().parent
CREATE = {
    "action": "create",
    "agent_id": "brief",
    "request_id": "create",
    "name": "Draft",
    "purpose": "Review",
    "instructions": "Ask for a color",
}
SUBMIT = {
    "title": "Draft",
    "body": "Choose",
    "agent_id": "brief",
    "request_id": "request",
}


@pytest.fixture
def configured(isolated):
    path, url, key, _ = setup(isolated)
    port = config.load(path).server.port
    example = (HERE.parent / "examples/muse.toml").read_text()
    path.write_text(example.replace("[server]", f"[server]\nport = {port}"))
    with (isolated / "secrets.env").open("a") as file:
        file.write("MUSE_MODEL_KEY=fixture-key\n")
    for name in ("editor", "unlisted"):
        profile = isolated / ".hermes/profiles" / name
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text("{}")
    (isolated / "hermes").write_text(
        f"#!{sys.executable}\n" + (HERE / "fake_muse.py").read_text()
    )
    return path, url, key


def test_muse_over_http(configured):
    path, url, key = configured
    subprocess.run(
        [sys.executable, "-m", "hermes_mcp_relay.cli", "check", "--config", str(path)],
        check=True,
        timeout=20,
    )

    async def scenario():
        async with running(path, url, key) as (_, session):
            assert len((await session.list_tools()).tools) == 7
            assert [
                item["agent_id"]
                for item in (await call(session, "manage_agent", action="list"))[
                    "agents"
                ]
            ] == ["editor"]
            for name in ("editor", "unlisted"):
                assert "error" in await call(
                    session, "change_agent", **(CREATE | {"agent_id": name})
                )
            for feature in ("gmail_read", "drive_write", "shared"):
                assert "error" in await call(
                    session, "change_agent", **CREATE, capabilities=[feature]
                )
            assert "error" in await call(
                session, "manage_agent", action="revoke_google"
            )
            for name, body in (("unlisted", "test"), ("editor", "token: forbidden")):
                assert "error" in await call(
                    session,
                    "submit_task",
                    **(SUBMIT | {"agent_id": name, "body": body}),
                )
            made = await call(session, "change_agent", **CREATE)
            assert made["status"] == "active", made
            submitted = await call(session, "submit_task", **SUBMIT)
            task = submitted["id"]
            question = await wait_status(session, task, "返事待ち")
            assert question["body"] == "Which color?"
        async with running(path, url, key) as (_, session):
            assert made == await call(session, "change_agent", **CREATE)
            assert submitted == await call(session, "submit_task", **SUBMIT)
            assert "error" in await call(
                session, "submit_task", **(SUBMIT | {"body": "Changed"})
            )
            assert "error" in await call(
                session, "reply", id=task, answer="token: forbidden"
            )
            assert (await call(session, "reply", id=task, answer="blue"))["id"] == task
            result = await wait_status(session, task, "完了")
            assert result["body"] == "［blue］"
            proposal = await call(
                session,
                "change_agent",
                agent_id="brief",
                action="delete",
                request_id="remove",
            )
            assert proposal["confirmation_required"]
            assert (path.parent / ".hermes/profiles/brief/.muse-owner").exists()
            confirm = {"proposal_id": proposal["proposal_id"], "request_id": "confirm"}
            receipt = await call(session, "confirm_agent", **confirm)
            assert receipt["status"] == "archived"
            assert await call(session, "confirm_agent", **confirm) == receipt

    asyncio.run(scenario())
    for name in ("editor", "unlisted"):
        assert (
            path.parent / ".hermes/profiles" / name / "config.yaml"
        ).read_text() == "{}"
    assert "fixture-key" not in (path.parent / "output").read_text()


def test_google_opt_in(configured, monkeypatch):
    path, _, _ = configured
    root = path.parent / "state"
    monkeypatch.setattr(muse_profiles, "ROOT", path.parent / ".hermes")
    monkeypatch.setattr(muse_profiles, "PROFILES", muse_profiles.ROOT / "profiles")
    monkeypatch.setattr(policy, "current", policy.Policy())
    listener = Mock()
    monkeypatch.setattr(google_auth, "listen", listener)
    initial = path.read_text()
    for origin in ("http://relay.example", "https://relay.example/path", ""):
        path.write_text(initial + f'\ngoogle_origin = "{origin}"\n')
        with pytest.raises(ValueError, match="plugins.settings"):
            Extensions(config.load(path), path, root)
    for enabled in (False, True, False):
        path.write_text(
            initial + ('\ngoogle_origin = "https://relay.example"\n' if enabled else "")
        )
        ext = Extensions(config.load(path), path, root)
        ext.prepare()
        ledger = Ledger(root)
        ext.bind(ledger)
        ext.apply_schema(ledger)
        ext.start()
        try:
            if not enabled:
                listener.assert_not_called()
                with pytest.raises(Refuse):
                    ext.tool_fns["manage_agent"](
                        action="connect_google", agent_id="brief"
                    )
                with pytest.raises(Refuse):
                    ext.tool_fns["change_agent"](
                        **(CREATE | {"request_id": "disabled"}),
                        capabilities=["drive_read"],
                    )
                with pytest.raises(Refuse):
                    ext.tool_fns["submit_task"](**SUBMIT)
                continue
            listener.assert_called_once_with()
            client = google_auth.ROOT / "client-mcp.json"
            client.parent.mkdir(mode=0o700)
            client.write_text(
                json.dumps(
                    {
                        "web": {
                            "client_id": "example",
                            "client_secret": "fake",
                            "redirect_uris": [google_auth.CALLBACK],
                        }
                    }
                )
            )
            client.chmod(0o600)
            made = ext.tool_fns["change_agent"](**CREATE, capabilities=["drive_read"])
            assert made["status"] == "needs_google"
            assert made["connect"]["url"].startswith(
                "https://relay.example/hermes-google/start?"
            )
            with pytest.raises(Refuse):
                ext.tool_fns["submit_task"](**SUBMIT)
        finally:
            ext.stop()
            if enabled:
                listener.return_value.shutdown.assert_called_once()
                listener.reset_mock()
