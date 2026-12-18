"""Self-check for ForumIssues' Resolved buttons on an archived post.

Discord won't edit a message in an archived post (400, code 50083), so set_buttons opens the post for the edits
and archives it again, as set_tag does.

Run from the repo root: python tests/test_forumissues_archived_buttons.py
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
from forumissues.forumissues import ForumIssues  # noqa: E402


class Message:
    def __init__(self, thread, mid):
        self.thread, self.mid = thread, mid

    async def edit(self, view=None):
        if self.thread.archived:
            raise RuntimeError("edited a message in an archived post")
        self.thread.calls.append(("message", self.mid, view))


class Thread:
    def __init__(self, archived):
        self.archived, self.calls = archived, []

    def get_partial_message(self, mid):
        return Message(self, mid)

    async def edit(self, archived):
        self.archived = archived
        self.calls.append(("archived", archived))


def run(archived):
    cog = ForumIssues.__new__(ForumIssues)
    cog.view = object()
    thread = Thread(archived)

    async def post_thread(p):
        return thread

    async def save(p):
        pass
    cog.post_thread, cog.save = post_thread, save
    p = {"buttons": ["5", "6"]}
    asyncio.run(cog.set_buttons(p, False))
    assert p["buttons_on"] is False
    return thread


t = run(True)
assert t.calls == [("archived", False), ("message", 5, None), ("message", 6, None), ("archived", True)], t.calls
assert t.archived
t = run(False)
assert t.calls == [("message", 5, None), ("message", 6, None)], t.calls
assert not t.archived
print("ok")
