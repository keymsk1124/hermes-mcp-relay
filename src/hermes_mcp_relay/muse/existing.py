"""Hermes profiles that Muse did not create. Read only: nothing in them is written."""

import re
import sqlite3

from .. import profiles as core
from . import muse_profiles as profiles
from . import policy

# Hermes' own rules for what a profile is (hermes_constants.PROFILE_ID_RE and
# named_profile_is_live).
ID = r"[a-z0-9][a-z0-9_-]{0,63}"
MARKERS = ("config.yaml", ".env", "SOUL.md", "profile.yaml", "auth.json", "state.db")


def home(agent_id):
    """The default profile is the Hermes root itself."""
    if agent_id == "default":
        return profiles.PROFILES.parent
    return profiles.PROFILES / agent_id


def live(path):
    return (
        path.is_dir()
        and any((path / m).is_file() or (path / m).is_symlink() for m in MARKERS)
        and not (path.parent / profiles.DELETED / path.name).exists()
    )


def names(db):
    """Every existing agent. Homes that are Muse's (in the ledger, being retired,
    or carrying its owner file) are not among them."""
    muse = {
        r[0]
        for r in db.execute(
            """select agent_id from muse_agents where archived_at is null
               or uid in (select uid from muse_agent_ops)"""
        )
    }
    found = (
        ["default"]
        if policy.current.allows("default") and home("default").is_dir()
        else []
    )
    if profiles.PROFILES.is_dir():
        for path in sorted(profiles.PROFILES.iterdir()):
            name = path.name
            if (
                re.fullmatch(ID, name)
                and name != "default"
                and policy.current.allows(name)
                and name not in muse
                and not path.is_symlink()
                and not (path / ".muse-owner").is_symlink()
                and not (path / ".muse-owner").exists()
                and live(path)
            ):
                found.append(name)
    return found


def exists(db, agent_id):
    return agent_id in names(db)


def description(agent_id):
    return core.description(home(agent_id))


def jobs(agent_id):
    return core.jobs_in(home(agent_id) / "cron")


def cron(agent_id):
    return [
        {
            "name": str(j.get("name") or job_id)[:200],
            "last_run": j.get("last_run_at"),
            "next_run": j.get("next_run_at"),
        }
        for job_id, j in jobs(agent_id).items()
    ]


def cron_running(agent_id):
    """True while one of the agent's own scheduled jobs runs. A state that cannot
    be read counts as running, so that nothing is started on top of it."""
    directory = home(agent_id) / "cron"
    try:
        if not (directory / "jobs.json").is_file():
            return False
        return core.cron_running(directory)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return True


def workdir(agent_id):
    """Scheduled jobs run in their project folder, where its instructions are read.
    A request starts in the same folder when all of them agree on one."""
    return core.workdir(home(agent_id) / "cron")
