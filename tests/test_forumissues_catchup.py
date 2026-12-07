"""Self-check for ForumIssues' catch-up scan (fi link, fi reopen): every message not on GitHub yet goes,
whatever the relay mode, and an old "resolved" doesn't close the issue.

Run from the repo root: python tests/test_forumissues_catchup.py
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

BOT, POSTER, A, IGNORED = 1, 7, 8, 9


def msg(mid, author, content="hi", bot=False):
    return mock.MagicMock(id=mid, author=mock.MagicMock(id=author, bot=bot), content=content, mentions=[])


async def main():
    msgs = [msg(100, POSTER), msg(101, BOT, bot=True), msg(102, POSTER, "resolved"), msg(103, A),
            msg(104, IGNORED), msg(105, A), msg(106, A)]
    thread = mock.MagicMock(spec=discord.Thread, id=100, last_message_id=106)

    def history(after, **kw):
        async def gen():
            for m in msgs:
                if m.id > after.id:
                    yield m
        return gen()
    thread.history = history

    cog = ForumIssues.__new__(ForumIssues)
    cog.bot = mock.MagicMock()
    cog.bot.get_channel.return_value = thread
    cog.bot.user = mock.MagicMock(id=BOT)
    cog.seen = {}
    cog.config = mock.MagicMock()
    cog.config.guild_from_id.return_value.ignored = mock.AsyncMock(return_value=[str(IGNORED)])
    cog.config.guild_from_id.return_value.trust = mock.AsyncMock(return_value=[])
    cog.save = mock.AsyncMock()
    cog.relay = mock.AsyncMock(side_effect=lambda gh, p, batch: ",".join(str(m.id) for m in batch))

    # A linked post in mentions mode with confirm on; 103 already went to GitHub. 106 arrived after fi link.
    p = {"thread_id": "100", "guild_id": "5", "creator_id": str(POSTER), "linked": True,
         "to_github": [], "relayed": ["103"]}
    thread.last_message_id = 105
    ForumIssues.catch_up(p, thread)
    thread.last_message_id = 106
    assert (p["cursor"], p["catchup"]) == ("99", "105"), p
    await cog.scan(None, p, {"confirm": True})
    # The opening message and the old "resolved" go as one batch; the bot, 103 (already sent) and the
    # ignored user don't. 106 is past the catch-up and mentions no one, so mentions mode keeps it out.
    assert p["to_github"] == ["100,102", "105"], p["to_github"]
    assert not p.get("resolve") and not p.get("offers"), p
    assert "catchup" not in p and p["cursor"] == "106", p

    # An unlinked post's opening message is the issue body, so it isn't copied again.
    p = {"thread_id": "100", "guild_id": "5", "creator_id": str(POSTER), "to_github": []}
    ForumIssues.catch_up(p, thread)
    msgs[:] = msgs[:2]
    await cog.scan(None, p, {})
    assert p["to_github"] == [] and "catchup" not in p and p["cursor"] == "101", p
    # A post with only its opening message has nothing to read: no mark is left behind to block retiring.
    thread.last_message_id = 100
    p = {"thread_id": "100", "catchup": "90"}
    ForumIssues.catch_up(p, thread)
    assert "catchup" not in p and p["cursor"] == "100", p
    print("forumissues catchup ok")


if __name__ == "__main__":
    asyncio.run(main())
