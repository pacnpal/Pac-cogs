"""Self-check for ForumIssues' hold path: a GitHub comment that names the agent never reaches the post.

Also covers the mod-channel send, fi agent's login=Name parsing and fi holdwords' none/reset rules.

Run from the repo root: python tests/test_forumissues_hold.py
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
from forumissues.forumissues import HOLD_WORDS, ForumIssues  # noqa: E402

SLUG = "fi-app"


def relay(login, body, forum, sent=True):
    cog = ForumIssues.__new__(ForumIssues)
    cog.bot = mock.MagicMock()
    p = {"thread_id": "3", "repo": "o/r", "issue_number": 10, "creator_id": "77", "prs": [], "to_discord": []}
    c = {"issue_url": "https://api.github.com/repos/o/r/issues/10", "html_url": "https://github.com/o/r/issues/10#c1",
         "user": {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}, "body": body,
         "author_association": "NONE" if login.endswith("[bot]") else "MEMBER"}
    assert cog.from_github(SLUG, p, {"relay": "all", **forum}, c) is sent
    return p


async def commands_and_mods():
    cog = ForumIssues.__new__(ForumIssues)
    cog.save = mock.AsyncMock()
    # held comments go to the mod channel without pings or previews, and are dropped from the queue either way
    sent = []

    class Chan(discord.abc.Messageable):
        async def _get_channel(self):
            return self

        async def send(self, content, **kw):
            sent.append((content, kw))
    cog.channel = mock.AsyncMock(return_value=Chan())
    p = {"thread_id": "3", "to_mods": ["held one"], "to_discord": []}
    await cog.to_discord(p, {"mod_channel": "55"})
    assert sent[0][0] == "held one" and sent[0][1]["suppress_embeds"] and p["to_mods"] == [], sent
    assert sent[0][1]["allowed_mentions"].users is False, sent
    p = {"thread_id": "3", "to_mods": ["held two"], "to_discord": []}
    await cog.to_discord(p, {})
    assert len(sent) == 1 and p["to_mods"] == []

    # fi agent and fi holdwords write the forum's settings
    cog.lock = asyncio.Lock()
    forums = {"2": {"repo": "o/r"}}

    class Forums:
        async def __aenter__(self):
            return forums

        async def __aexit__(self, *a):
            return False
    cog.config = mock.MagicMock()
    cog.config.guild.return_value.forums = lambda: Forums()
    ctx = mock.MagicMock()
    ctx.send = mock.AsyncMock()
    forum = mock.MagicMock(id=2, mention="<#2>")
    await ForumIssues.fi_agent.callback(cog, ctx, forum, "My-Agent[bot]=Support", "helper[bot]")
    assert forums["2"]["agents"] == {"my-agent[bot]": "Support", "helper[bot]": ""}, forums
    await ForumIssues.fi_agent.callback(cog, ctx, forum, "not a login=x")
    assert "Not GitHub logins" in ctx.send.call_args[0][0] and "my-agent[bot]" in forums["2"]["agents"]
    await ForumIssues.fi_holdwords.callback(cog, ctx, forum, "None", "claude")
    assert "hold_words" not in forums["2"] and "by itself" in ctx.send.call_args[0][0]
    await ForumIssues.fi_holdwords.callback(cog, ctx, forum, "none")
    assert forums["2"]["hold_words"] == []
    await ForumIssues.fi_holdwords.callback(cog, ctx, forum, "C++", "claude", "claude")
    assert forums["2"]["hold_words"] == ["c++", "claude"]
    await ForumIssues.fi_holdwords.callback(cog, ctx, forum)
    assert forums["2"]["hold_words"] == HOLD_WORDS


def main():
    # even in relay all, a comment that doesn't mention the App stays on GitHub
    p = relay("maint", "Fixed in 1.2.", {}, sent=False)
    assert not p["to_discord"] and not p.get("to_mods"), p
    # one that does goes to the post
    p = relay("maint", "@fi-app Fixed in 1.2.", {})
    assert p["to_discord"] and not p.get("to_mods"), p
    # one that names the agent goes to the moderators, with the word it matched
    p = relay("maint", "@fi-app Asked Claude to look, fixed in 1.2.", {})
    assert not p["to_discord"] and "says `claude`" in p["to_mods"][0], p
    # the shown name counts: an agent whose login is the product name is held without a display name
    p = relay("claude[bot]", "Fixed in 1.2.", {"agents": {"claude[bot]": ""}})
    assert not p["to_discord"] and p["to_mods"], p
    # and goes through under its display name, with the login nowhere in the post
    p = relay("claude[bot]", "Fixed in 1.2.", {"agents": {"claude[bot]": "Support"}})
    text = p["to_discord"][0][0]  # [text, user, reply target]
    assert "**Support**" in text and "claude" not in text.lower(), p
    # a forum with hold words off lets it through
    p = relay("maint", "@fi-app Asked Claude to look.", {"hold_words": []})
    assert p["to_discord"] and not p.get("to_mods"), p
    asyncio.run(commands_and_mods())
    print("forumissues hold ok")


if __name__ == "__main__":
    main()
