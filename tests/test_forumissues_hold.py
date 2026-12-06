"""Self-check for ForumIssues' hold path: a GitHub comment that names the agent never reaches the post.

Run from the repo root: python tests/test_forumissues_hold.py
"""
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
from forumissues.forumissues import ForumIssues  # noqa: E402

SLUG = "fi-app"


def relay(login, body, forum):
    cog = ForumIssues.__new__(ForumIssues)
    cog.bot = mock.MagicMock()
    p = {"thread_id": "3", "repo": "o/r", "issue_number": 10, "creator_id": "77", "prs": [], "to_discord": []}
    c = {"issue_url": "https://api.github.com/repos/o/r/issues/10", "html_url": "https://github.com/o/r/issues/10#c1",
         "user": {"login": login, "type": "Bot" if login.endswith("[bot]") else "User"}, "body": body,
         "author_association": "NONE" if login.endswith("[bot]") else "MEMBER"}
    assert cog.from_github(SLUG, p, {"relay": "all", **forum}, c)
    return p


def main():
    # a plain reply goes to the post
    p = relay("maint", "Fixed in 1.2.", {})
    assert p["to_discord"] and not p.get("to_mods"), p
    # one that names the agent goes to the moderators, with the word it matched
    p = relay("maint", "Asked Claude to look, fixed in 1.2.", {})
    assert not p["to_discord"] and "says `claude`" in p["to_mods"][0], p
    # the shown name counts: an agent whose login is the product name is held without a display name
    p = relay("claude[bot]", "Fixed in 1.2.", {"agents": {"claude[bot]": ""}})
    assert not p["to_discord"] and p["to_mods"], p
    # and goes through under its display name, with the login nowhere in the post
    p = relay("claude[bot]", "Fixed in 1.2.", {"agents": {"claude[bot]": "Support"}})
    assert "**Support**" in p["to_discord"][0] and "claude" not in p["to_discord"][0].lower(), p
    # a forum with hold words off lets it through
    p = relay("maint", "Asked Claude to look.", {"hold_words": []})
    assert p["to_discord"] and not p.get("to_mods"), p
    print("forumissues hold ok")


if __name__ == "__main__":
    main()
