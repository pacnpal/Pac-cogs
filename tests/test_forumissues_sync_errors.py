"""Self-check for two ForumIssues sync failures.

A GitHub comment carrying the poster-ping marker queues a reply whose ping names the poster twice. Discord rejects
a repeated ID in allowed_mentions.users with 400 (code 50035), so the queue stalled. And the failure logs name
what failed: the GitHub call, and the field Discord rejected.

Run from the repo root: python tests/test_forumissues_sync_errors.py
"""
import asyncio
import sys
import types
from pathlib import Path
from unittest import mock

from discord.ext import commands as dcommands

# Stub just enough of Red to import the cog; nothing here talks to Discord or GitHub.
cmds = types.ModuleType("redbot.core.commands")
cmds.__dict__.update({k: getattr(dcommands, k) for k in dir(dcommands) if not k.startswith("__")})
cmds.admin_or_permissions = lambda **k: (lambda f: f)
core = types.ModuleType("redbot.core")
core.commands, core.Config = cmds, mock.MagicMock()
botmod = types.ModuleType("redbot.core.bot")
botmod.Red = object
sys.modules.update({"redbot": types.ModuleType("redbot"), "redbot.core": core,
                    "redbot.core.commands": cmds, "redbot.core.bot": botmod})
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import discord  # noqa: E402
from forumissues.forumissues import ForumIssues, discord_hint  # noqa: E402
from forumissues.github import GitHubError  # noqa: E402


class Thread:
    id = 3
    archived = locked = False

    def __init__(self):
        self.kwargs = None

    def history(self, limit=None):
        async def gen():
            return
            yield
        return gen()

    async def send(self, content, **kwargs):
        self.kwargs = kwargs
        return mock.MagicMock(id=99)


def notify(creator, user):
    cog = ForumIssues.__new__(ForumIssues)
    cog.bot = mock.MagicMock()
    cog.view = object()
    thread = Thread()

    async def post_thread(p):
        return thread
    cog.post_thread = post_thread
    p = {"thread_id": "3", "creator_id": creator}
    asyncio.run(cog.notify(p, "hi", True, user=user, reply="5", reply_ping=True))
    return [u["id"] if isinstance(u, dict) else u for u in thread.kwargs["allowed_mentions"].to_dict()["users"]]


assert notify("77", "77") == [77], "the poster named twice must be pinged once"
assert notify("77", "88") == [77, 88]
assert notify("77", None) == [77]

resp = mock.MagicMock(status=400, reason="Bad Request")
err = discord.HTTPException(resp, {"code": 50035, "message": "Invalid Form Body",
                                   "errors": {"allowed_mentions": {"_errors": [{"code": "X", "message": "dup"}]}}})
hint = discord_hint(err)
assert "50035" in hint and "allowed_mentions" in hint, hint

msg = str(GitHubError(403, where="GET /repos/o/r/issues/7/comments"))
assert msg.startswith("GitHub HTTP 403 on GET /repos/o/r/issues/7/comments: "), msg
assert str(GitHubError(403)).startswith("GitHub HTTP 403: ")
print("ok")
