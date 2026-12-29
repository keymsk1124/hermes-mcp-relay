"""The shipped plugin, with an offline Hermes and no additional plugin."""

import asyncio
import json
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_http import call, running, setup, wait_status

from hermes_mcp_relay import config
from hermes_mcp_relay.ledger import Ledger
from hermes_mcp_relay.messages import Refuse
from hermes_mcp_relay.muse import agents, cards, google_auth, muse_profiles, policy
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
            profile = path.parent / ".hermes/profiles/brief"
            async with asyncio.timeout(10):
                while profile.exists():
                    await asyncio.sleep(0.1)
            archives = (
                path.parent
                / ".local/state/hermes-mcp-relay/plugins/muse/archived-profiles"
            )
            (archive,) = archives.glob("*-brief.tar.gz")
            assert archive.read_text() == "private archive"
            assert archive.stat().st_mode & 0o777 == 0o600

    asyncio.run(scenario())
    for name in ("editor", "unlisted"):
        assert (
            path.parent / ".hermes/profiles" / name / "config.yaml"
        ).read_text() == "{}"
    assert "fixture-key" not in (path.parent / "output").read_text()


@pytest.fixture
def start_muse(configured, monkeypatch):
    path, _, _ = configured
    root = path.parent / "state"
    monkeypatch.setattr(muse_profiles, "ROOT", path.parent / ".hermes")
    monkeypatch.setattr(muse_profiles, "PROFILES", muse_profiles.ROOT / "profiles")
    monkeypatch.setattr(policy, "current", policy.Policy())
    monkeypatch.setattr(google_auth, "listen", Mock())
    initial = path.read_text()
    env = path.parent / "secrets.env"
    secrets = env.read_text()

    @contextmanager
    def start(*, google=False, model=True, allowed=True):
        settings = initial
        if google:
            settings += '\ngoogle_origin = "https://relay.example"\n'
        if not model:
            settings = settings.split("secrets =")[0]
        if not allowed:
            settings = settings.replace(', "brief"', "")
        path.write_text(settings)
        env.write_text(secrets if model else secrets.split("MUSE_MODEL_KEY")[0])
        ext = Extensions(config.load(path), path, root)
        ext.prepare()
        ledger = Ledger(root)
        ext.bind(ledger)
        ext.apply_schema(ledger)
        ext.start()
        try:
            yield ext.tool_fns
        finally:
            ext.stop()

    return start


def install_test_client():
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


def test_google_opt_in(configured, start_muse):
    path, _, _ = configured
    initial = path.read_text()
    for origin in ("http://relay.example", "https://relay.example/path", ""):
        path.write_text(initial + f'\ngoogle_origin = "{origin}"\n')
        with pytest.raises(ValueError, match="plugins.settings"):
            Extensions(config.load(path), path, path.parent / "state")
    for enabled in (False, True, False):
        with start_muse(google=enabled) as tools:
            if not enabled:
                google_auth.listen.assert_not_called()
                with pytest.raises(Refuse):
                    tools["manage_agent"](action="connect_google", agent_id="brief")
                with pytest.raises(Refuse):
                    tools["change_agent"](
                        **(CREATE | {"request_id": "disabled"}),
                        capabilities=["drive_read"],
                    )
                with pytest.raises(Refuse):
                    tools["submit_task"](**SUBMIT)
                continue
            google_auth.listen.assert_called_once_with()
            install_test_client()
            made = tools["change_agent"](**CREATE, capabilities=["drive_read"])
            assert made["status"] == "needs_google"
            assert made["connect"]["url"].startswith(
                "https://relay.example/hermes-google/start?"
            )
            with pytest.raises(Refuse):
                tools["submit_task"](**SUBMIT)
        google_auth.listen.return_value.shutdown.assert_called_once()
        google_auth.listen.reset_mock()


def jobs():
    path = muse_profiles.PROFILES / "brief/cron/jobs.json"
    return [
        (j["schedule"]["expr"], j["enabled"])
        for j in json.loads(path.read_text())["jobs"]
    ]


@pytest.mark.parametrize(
    ("google", "keep_model"), [(False, False), (True, True), (True, False)]
)
def test_pause_after_removing_configuration(
    start_muse, monkeypatch, google, keep_model
):
    home = muse_profiles.PROFILES / "brief"
    with start_muse(google=google) as tools:
        if google:
            install_test_client()
        tools["change_agent"](
            **CREATE,
            capabilities=["drive_read"] if google else [],
            schedule="daily 08:00",
        )
        assert jobs() == [("0 8 * * *", True)]
    before = {
        name: (home / name).read_bytes() for name in (".env", "config.yaml", "SOUL.md")
    }
    with start_muse(model=keep_model) as tools:
        with monkeypatch.context() as checks:
            checks.setattr(
                muse_profiles, "credentials", Mock(side_effect=AssertionError)
            )
            checks.setattr(google_auth, "client", Mock(side_effect=AssertionError))
            pause = tools["manage_agent"](action="pause", agent_id="brief")
            assert pause["status"] == "paused"
            assert jobs() == [("0 8 * * *", False)]
        for action, args in (
            ("resume", {}),
            ("run", {"request_id": "run"}),
            ("schedule", {"schedule": "none"}),
        ):
            with pytest.raises(Refuse):
                tools["manage_agent"](action=action, agent_id="brief", **args)
        with pytest.raises(Refuse):
            tools["change_agent"](
                action="update",
                agent_id="brief",
                request_id="upgrade",
                capabilities=["drive_write"],
            )
        with pytest.raises(Refuse):
            tools["submit_task"](**SUBMIT)
    with start_muse(model=keep_model) as tools:
        assert tools["manage_agent"](action="pause", agent_id="brief") == pause
        assert jobs() == [("0 8 * * *", False)]
        for name, contents in before.items():
            assert (home / name).read_bytes() == contents


@pytest.mark.parametrize("action", ["pause", "schedule", "resume"])
def test_recover_only_explicit_pause_without_model(start_muse, monkeypatch, action):
    with start_muse() as tools:
        tools["change_agent"](**CREATE, schedule="daily 08:00")
        manage = tools["manage_agent"]
        if action != "pause":
            manage(action="pause", agent_id="brief")
        args = {"schedule": "daily 12:00"} if action == "schedule" else {}
        with monkeypatch.context() as crash:
            crash.setattr(muse_profiles, "execute", Mock(side_effect=KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                manage(action=action, agent_id="brief", **args)
        before = jobs()
    with start_muse(model=False, allowed=False):
        assert jobs() == before
    with start_muse(model=False):
        assert jobs() == [("0 8 * * *", False)]
        with cards.connect() as db:
            pending = db.execute("select count(*) from muse_agent_ops").fetchone()[0]
        assert pending == (0 if action == "pause" else 1)
    with start_muse():
        assert jobs() == [
            ("0 12 * * *" if action == "schedule" else "0 8 * * *", action == "resume")
        ]


def test_pause_protects_unowned_or_changed_profile(start_muse):
    with start_muse(model=False) as tools, pytest.raises(Refuse):
        tools["change_agent"](**CREATE)
    with start_muse() as tools:
        tools["change_agent"](**CREATE, schedule="daily 08:00")
    home = muse_profiles.PROFILES / "brief"
    with start_muse(model=False, allowed=False) as tools, pytest.raises(Refuse):
        tools["manage_agent"](action="pause", agent_id="brief")
    with start_muse(model=False) as tools:
        for name in (".muse-owner", "config.yaml", ".env"):
            path = home / name
            original = path.read_bytes()
            path.write_text("UNEXPECTED=value")
            with pytest.raises(Refuse):
                tools["manage_agent"](action="pause", agent_id="brief")
            assert path.read_text() == "UNEXPECTED=value"
            path.write_bytes(original)
        (home / "cron").rename(home / "saved")
        (home / "cron").symlink_to(home / "saved")
        with pytest.raises(Refuse):
            tools["manage_agent"](action="pause", agent_id="brief")
        assert jobs() == [("0 8 * * *", True)]


def test_pause_recovery_checks_generation_and_files(start_muse, monkeypatch):
    with start_muse(google=True) as tools:
        install_test_client()
        tools["change_agent"](
            **CREATE, capabilities=["drive_read"], schedule="daily 08:00"
        )
        with monkeypatch.context() as crash:
            crash.setattr(muse_profiles, "execute", Mock(side_effect=KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                tools["manage_agent"](action="pause", agent_id="brief")
        with cards.transaction() as db:
            generation = db.execute(
                "select generation from muse_native_profiles"
            ).fetchone()[0]
            db.execute(
                "update muse_native_profiles set generation=?", ("muse-" + "0" * 24,)
            )
    with start_muse() as tools:
        with pytest.raises(muse_profiles.Busy):
            tools["manage_agent"](action="pause", agent_id="brief")
        assert jobs() == [("0 8 * * *", True)]
        with cards.transaction() as db:
            db.execute("update muse_native_profiles set generation=?", (generation,))
        config_file = muse_profiles.PROFILES / "brief/config.yaml"
        original = config_file.read_bytes()
        config_file.write_bytes(b"{}")
        agents.recover()
        assert jobs() == [("0 8 * * *", True)]
        assert config_file.read_bytes() == b"{}"
        config_file.write_bytes(original)
        agents.recover()
        assert jobs() == [("0 8 * * *", False)]


def test_pause_recovery_after_config_migration(start_muse, monkeypatch):
    home = muse_profiles.PROFILES / "brief"
    with start_muse() as tools:
        tools["change_agent"](**CREATE, schedule="daily 08:00")
        assert jobs() == [("0 8 * * *", True)]
        with monkeypatch.context() as crash:
            crash.setattr(muse_profiles, "execute", Mock(side_effect=KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                tools["manage_agent"](action="pause", agent_id="brief")
        with cards.connect() as db:
            assert (
                db.execute(
                    "select paused from muse_agents where agent_id='brief'"
                ).fetchone()[0]
                == 1
            )
            assert db.execute("select count(*) from muse_agent_ops").fetchone()[0] == 1
            config_hash = db.execute(
                "select config_hash from muse_native_profiles"
            ).fetchone()[0]
        config_file = home / "config.yaml"
        migrated = config_file.read_bytes() + b"\n"
        config_file.write_bytes(migrated)
        assert jobs() == [("0 8 * * *", True)]
    with start_muse() as tools:
        assert jobs() == [("0 8 * * *", False)]
        with cards.connect() as db:
            assert db.execute("select count(*) from muse_agent_ops").fetchone()[0] == 0
            assert (
                db.execute("select config_hash from muse_native_profiles").fetchone()[0]
                == config_hash
            )
            assert (
                db.execute(
                    "select paused from muse_agents where agent_id='brief'"
                ).fetchone()[0]
                == 1
            )
        assert config_file.read_bytes() == migrated
        agents.recover()
        assert jobs() == [("0 8 * * *", False)]
        with cards.connect() as db:
            assert db.execute("select count(*) from muse_agent_ops").fetchone()[0] == 0
        result = tools["manage_agent"](action="resume", agent_id="brief")
        assert result["status"] == "active"
        assert jobs() == [("0 8 * * *", True)]


def pause_interrupted_with_config_migration(start_muse, monkeypatch):
    with start_muse() as tools:
        tools["change_agent"](**CREATE, schedule="daily 08:00")
        with monkeypatch.context() as crash:
            crash.setattr(muse_profiles, "execute", Mock(side_effect=KeyboardInterrupt))
            with pytest.raises(KeyboardInterrupt):
                tools["manage_agent"](action="pause", agent_id="brief")
    home = muse_profiles.PROFILES / "brief"
    config_file = home / "config.yaml"
    migrated = config_file.read_bytes() + b"\n"
    config_file.write_bytes(migrated)
    return config_file, migrated


def test_pause_recovery_after_migration_requires_run_settings(start_muse, monkeypatch):
    config_file, migrated = pause_interrupted_with_config_migration(
        start_muse, monkeypatch
    )
    with start_muse(model=False):
        assert jobs() == [("0 8 * * *", True)]
        with cards.connect() as db:
            assert db.execute("select count(*) from muse_agent_ops").fetchone()[0] == 1
        assert config_file.read_bytes() == migrated
    with start_muse():
        assert jobs() == [("0 8 * * *", False)]
        with cards.connect() as db:
            assert db.execute("select count(*) from muse_agent_ops").fetchone()[0] == 0


@pytest.mark.parametrize("tamper", ["owner", "keys", "links", "generation", "plan"])
def test_pause_recovery_with_settings_still_protects_profile(
    start_muse, monkeypatch, tamper
):
    config_file, migrated = pause_interrupted_with_config_migration(
        start_muse, monkeypatch
    )
    home = muse_profiles.PROFILES / "brief"
    with cards.connect() as db:
        config_hash = db.execute(
            "select config_hash from muse_native_profiles"
        ).fetchone()[0]
        plan = json.loads(db.execute("select plan from muse_agent_ops").fetchone()[0])
    if tamper == "owner":
        (home / ".muse-owner").write_text("not-ours")
    elif tamper == "keys":
        (home / ".env").write_text("OTHER_KEY=value\n")
    elif tamper == "links":
        moved = home / "config.saved"
        config_file.rename(moved)
        config_file.symlink_to(moved)
    elif tamper == "generation":
        with cards.transaction() as db:
            db.execute(
                "update muse_native_profiles set generation=?",
                ("muse-" + "0" * 24,),
            )
    else:
        plan["cron"]["paused"] = False
        with cards.transaction() as db:
            db.execute(
                "update muse_agent_ops set plan=? where op='edit'",
                (json.dumps(plan),),
            )
    with start_muse():
        assert jobs() == [("0 8 * * *", True)]
        with cards.connect() as db:
            assert db.execute("select count(*) from muse_agent_ops").fetchone()[0] == 1
            assert (
                db.execute("select config_hash from muse_native_profiles").fetchone()[0]
                == config_hash
            )
        if tamper == "links":
            assert config_file.is_symlink()
        else:
            assert config_file.read_bytes() == migrated


def test_scheduling_and_pending_limits(start_muse):
    with start_muse() as tools:
        tools["change_agent"](**CREATE)
        manage = tools["manage_agent"]
        with pytest.raises(Refuse):
            manage(action="pause", agent_id="editor")
        with pytest.raises(Refuse):
            manage(action="schedule", agent_id="brief", schedule="daily 23:30,00:29")
        manage(action="schedule", agent_id="brief", schedule="weekdays 08:00,16:00")
        assert jobs() == [("0 8,16 * * 1-5", True)]
        manage(action="pause", agent_id="brief")
        assert jobs() == [("0 8,16 * * 1-5", False)]
        manage(action="resume", agent_id="brief")
        assert jobs() == [("0 8,16 * * 1-5", True)]
        tools["submit_task"](**SUBMIT)
        with pytest.raises(Refuse, match="未完了"):
            manage(action="run", agent_id="brief", request_id="second")
        manage(action="pause", agent_id="brief")
        assert jobs() == [("0 8,16 * * 1-5", False)]
        for i in range(policy.current.max_pending):
            tools["submit_task"](
                **(SUBMIT | {"agent_id": "editor", "request_id": f"extra-{i}"})
            )
        with pytest.raises(Refuse, match="未完了"):
            manage(action="resume", agent_id="brief")
        assert jobs() == [("0 8,16 * * 1-5", False)]


@pytest.mark.parametrize("remote", [True, False])
def test_google_consent_and_revocation(start_muse, monkeypatch, remote):
    with start_muse(google=True) as tools:
        install_test_client()
        home = muse_profiles.PROFILES / "brief"
        tools["change_agent"](**CREATE, capabilities=["drive_read"])
        drive = json.loads((home / "config.yaml").read_text())["google_servers"][
            "drive"
        ]
        assert drive == {
            "url": "https://drivemcp.googleapis.com/mcp/v1",
            "scope": "https://www.googleapis.com/auth/drive.readonly",
        }
        tokens = home / "mcp-tokens"
        tokens.mkdir()
        token = tokens / "drive.json"
        approved = tokens / "drive.approved"
        token.write_text('{"refresh_token":"fake-refresh"}')
        with pytest.raises(Refuse):
            tools["submit_task"](**SUBMIT)
        approved.write_text("1")
        result = tools["change_agent"](
            action="update",
            agent_id="brief",
            request_id="write",
            capabilities=["drive_read", "drive_write"],
        )
        assert result["status"] == "needs_google"
        assert not token.exists() and not approved.exists()
        drive = json.loads((home / "config.yaml").read_text())["google_servers"][
            "drive"
        ]
        assert drive == {
            "url": "https://drivemcp.googleapis.com/mcp/v1self",
            "scope": "https://www.googleapis.com/auth/drive",
        }
        token.write_text('{"refresh_token":"fake-refresh"}')
        approved.write_text("2")
        other = muse_profiles.PROFILES / "editor/mcp-tokens"
        other.mkdir()
        (other / "drive.json").write_text("other")

        def revoke(value):
            assert value == "fake-refresh"
            assert not approved.exists()
            return remote

        monkeypatch.setattr(google_auth, "revoke_token", revoke)
        assert google_auth.availability(["drive_write"], "brief") == 2
        result = tools["manage_agent"](action="revoke_google")
        assert result["remote"] == ("revoked" if remote else "unconfirmed")
        assert not token.exists() and not approved.exists()
        assert (other / "drive.json").read_text() == "other"
        with pytest.raises(Refuse):
            tools["submit_task"](**SUBMIT)


def test_terminal_capability(monkeypatch):
    from hermes_mcp_relay.muse import native_runtime

    assert "terminal" in muse_profiles.CAPABILITIES
    group, tools = native_runtime.NATIVE["terminal"]
    assert group == "terminal"
    assert {"terminal", "process_manage", "read_file", "write_file"} <= set(tools)
    monkeypatch.setattr(policy.current, "model", {"key_env": "MUSE_MODEL_KEY"})
    monkeypatch.setattr(policy.current, "shared", True)
    monkeypatch.setattr(google_auth, "ORIGIN", "https://example.invalid")
    muse_profiles.check_features(["memory", "terminal"])
    for features in (["terminal", "gmail_read"], ["terminal", "shared"]):
        with pytest.raises(Refuse):
            muse_profiles.check_features(features)
