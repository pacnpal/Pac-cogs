"""Self-check for ForumIssues' catch-up scan (fi link, fi reopen): every message not on GitHub yet goes,
whatever the relay mode, and an old "resolved" doesn't close the issue.

Run from the repo root: python tests/test_forumissues_catchup.py
"""
import asyncio
import copy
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
    # Sent again after its author's data was deleted (fi reopen drops queued text): the erased author stays erased.
    p = {"thread_id": "100", "cursor": "99", "to_github": [], "authors": {"105": None}}
    await cog.flush(None, p, [msg(105, A), msg(106, POSTER)])
    assert p["authors"] == {"105": None, "106": str(POSTER)}, p

    # An unlinked post's opening message is the issue body, so it isn't copied again.
    p = {"thread_id": "100", "guild_id": "5", "creator_id": str(POSTER), "to_github": []}
    ForumIssues.catch_up(p, thread)
    msgs[:] = msgs[:2]
    await cog.scan(None, p, {})
    assert p["to_github"] == [] and "catchup" not in p and p["cursor"] == "101", p
    # "works great" gets asked about closing the issue, unless it's closed already. It's relayed either way.
    everyone = msgs[:]
    msgs[:] = [msg(107, POSTER, "works great, thanks!")]
    thread.last_message_id = 107
    for state, asked in (("open", 1), ("closed", 0)):
        p = {"thread_id": "100", "guild_id": "5", "creator_id": str(POSTER), "cursor": "106", "to_github": [],
             "issue_state": [state, "completed" if state == "closed" else None, False]}
        await cog.scan(None, p, {"confirm": True, "relay": "all"})
        assert p["to_github"] == ["107"] and len(p.get("offers", [])) == asked, (state, p)
    msgs[:] = everyone
    # A post with only its opening message has nothing to read: no mark is left behind to block retiring.
    thread.last_message_id = 100
    p = {"thread_id": "100", "catchup": "90"}
    ForumIssues.catch_up(p, thread)
    assert "catchup" not in p and p["cursor"] == "100", p

    # fi reopen: the follower check uses where the issue is now, pending close work is dropped, and the reopen
    # is queued for the worker, which retries it and its comment until both land.
    thread.last_message_id, thread.mention = 106, "<#100>"
    p = {"thread_id": "100", "guild_id": "5", "forum_id": "1", "repo": "o/old", "issue_number": 3, "gave_up": True,
         "resolve": {"id": "1"}, "waiting": {"since": 0}, "notified_closures": [], "relayed": ["103", "105"],
         "reopening": "S", "reopen_note": "S", "resolution": {"closed_at": "T", "content": "x"},
         "to_github": ["> q\n\n<!-- discord-message:105 -->"]}
    other = {"thread_id": "200", "forum_id": "1", "repo": "O/new", "issue_number": 9}
    # a post fi reopen already enabled for the same moved issue, which the worker hasn't moved yet
    stale = {"thread_id": "300", "forum_id": "1", "repo": "o/old", "issue_number": 3}
    guild = {"forums": {"1": {}}, "posts": {"100": p, "200": other, "300": stale}}

    # Config hands out copies and keeps only what's written back, so a change that isn't saved is lost.
    class Posts:
        async def __aenter__(self):
            self.v = copy.deepcopy(guild["posts"])
            return self.v

        async def __aexit__(self, *a):
            guild["posts"] = self.v
            return False
    cog.lock, cog.hot, cog.queue = asyncio.Lock(), {}, asyncio.Queue()
    cog.config.all_guilds = mock.AsyncMock(side_effect=lambda: copy.deepcopy({5: guild}))
    cog.save = mock.AsyncMock(side_effect=lambda q: guild["posts"].__setitem__(q["thread_id"], copy.deepcopy(q)))
    cog.config.guild.return_value.posts = lambda: Posts()
    gh = mock.MagicMock()
    gh.issue = mock.AsyncMock(return_value={"repository_url": "https://api.github.com/repos/o/new", "number": 9,
                                            "state": "closed", "closed_at": "T", "html_url": "u"})
    cog.github = mock.AsyncMock(return_value=gh)
    ctx = mock.MagicMock(guild=mock.MagicMock(id=5), author=mock.MagicMock(id=42), message=mock.MagicMock(id=7))
    ctx.author.name = "mod"
    ctx.send = mock.AsyncMock()
    async def relinked(*a):  # another moderator relinks the post while the issue is being read
        guild["posts"]["100"] = {**p, "issue_number": 4}
        return {"repository_url": "https://api.github.com/repos/o/old", "number": 3, "state": "closed",
                "closed_at": "T", "html_url": "u"}
    cog.github = mock.AsyncMock(return_value=mock.MagicMock(issue=relinked))
    await ForumIssues.fi_reopen.callback(cog, ctx, thread)
    q = guild["posts"]["100"]
    assert "changed while" in ctx.send.call_args[0][0] and "reopen" not in q and q.get("gave_up"), q
    guild["posts"]["100"] = p
    cog.github = mock.AsyncMock(return_value=gh)
    await ForumIssues.fi_reopen.callback(cog, ctx, thread)
    assert "<#200> follows" in ctx.send.call_args[0][0] and guild["posts"]["100"].get("gave_up"), ctx.send.call_args
    guild["posts"]["200"]["gave_up"] = True
    await ForumIssues.fi_reopen.callback(cog, ctx, thread)
    assert "<#300> follows" in ctx.send.call_args[0][0] and guild["posts"]["100"].get("gave_up"), ctx.send.call_args
    guild["posts"]["300"]["gave_up"] = True
    guild["forums"] = {}  # fi remove dropped the forum: the worker would never send the reopen
    await ForumIssues.fi_reopen.callback(cog, ctx, thread)
    assert "isn't watched" in ctx.send.call_args[0][0] and guild["posts"]["100"].get("gave_up"), ctx.send.call_args
    guild["forums"] = {"1": {}}
    gh.renamed = mock.AsyncMock(return_value=False)  # a transfer, not a rename
    await ForumIssues.fi_reopen.callback(cog, ctx, thread)
    p = guild["posts"]["100"]  # what was stored
    # the issue moved: the post goes where it is now before the lock lets a fi link look for followers
    assert (p["repo"], p["issue_number"]) == ("o/new", 9), p
    # a confirm reopen left pending would start a new wait that closes it again; the resolved notice is moot
    assert not any(k in p for k in ("gave_up", "resolve", "waiting", "reopening", "reopen_note")), p
    assert "resolution" in p and p["resolution"] is None, p
    assert p["reopen"]["mod"] and p["reopen"]["closed_at"] == "T" and p["catchup"] == "106", p
    assert p["notified_closures"] == ["T"], p  # so process() won't follow a duplicate closure and drop the reopen
    # it wasn't syncing, so the queued text may be stale: catch-up renders 105 again from Discord instead
    assert p["to_github"] == [] and p["relayed"] == ["103"], p
    assert ctx.send.call_args[0][0].startswith("Reopening"), ctx.send.call_args
    # so linking another post to the issue's new address finds this one, before the worker has run
    other_thread = mock.MagicMock(spec=discord.Thread, id=400, parent_id=1, last_message_id=400)
    other_thread.fetch_message = mock.AsyncMock(return_value=msg(400, A))
    cog.config.guild.return_value.forums = mock.AsyncMock(return_value={"1": {}})
    cog.config.guild.return_value.posts = mock.AsyncMock(side_effect=lambda: copy.deepcopy(guild["posts"]))
    await ForumIssues.fi_link.callback(cog, ctx, other_thread, "o/new#9")
    assert "<#100> already follows" in ctx.send.call_args[0][0], ctx.send.call_args

    # fi link again to the same issue: a queued comment's messages aren't reused (they may have been edited or
    # deleted while unlinked), so they leave relayed for catch-up to render again; pending edits and held text stay.
    was = {"thread_id": "100", "repo": "o/r", "issue_number": 3, "gave_up": True, "relayed": ["101", "102", "103"],
           "linked": True, "authors": {"101": None},
           "to_github": ["> q\n\n<!-- discord-message:102 --><!-- discord-message:103 -->"],
           "edits": {"101": False, "102": True}, "held": {"104": "x"}, "followed": [["o/dup", 1]], "sent_to": [2]}
    saved = {}
    posts = mock.AsyncMock(return_value={"100": was})
    posts.set_raw = mock.AsyncMock(side_effect=lambda k, value: saved.update({k: value}))
    cog.config.guild.return_value.posts = posts
    cog.config.guild.return_value.forums = mock.AsyncMock(return_value={"1": {}})
    cog.config.all_guilds = mock.AsyncMock(return_value={5: {"forums": {"1": {}}, "posts": {"100": was}}})
    gh.issue = mock.AsyncMock(return_value={"repository_url": "https://api.github.com/repos/o/r", "number": 3,
                                            "html_url": "u", "closed_at": None})
    cog.baseline = mock.AsyncMock()
    thread.parent_id, thread.name = 1, "t"
    thread.fetch_message = mock.AsyncMock(return_value=msg(100, POSTER))
    await ForumIssues.fi_link.callback(cog, ctx, thread, "o/r#3")
    q = saved["100"]
    assert q["relayed"] == ["101"] and q["edits"] == {"101": False} and q["held"] == {"104": "x"}, q
    assert q["followed"] == [["o/dup", 1]] and q["sent_to"] == [2], q  # where sync_edit finds the older comments
    assert q["authors"] == {"101": None}, q  # an erased author stays unpinged
    assert q["to_github"] == [] and q["catchup"] == "106" and q["cursor"] == "99", q

    # The post opened this issue itself: its opening message is the body, so it isn't copied as a comment too,
    # and the issue moved while the post was unlinked, so where it sent comments before becomes followed.
    was = {"thread_id": "100", "repo": "o/r0", "issue_number": 2, "gave_up": True, "relayed": ["101"], "edits": {},
           "sent_to": [2, 5]}
    posts.return_value = {"100": was}
    await ForumIssues.fi_link.callback(cog, ctx, thread, "o/r#3")
    q = saved["100"]
    assert q["relayed"] == ["101"] and not q["linked"] and q["cursor"] == "100" and q["catchup"] == "106", q
    assert q["followed"] == [["o/r0", 5]] and "sent_to" not in q, q
    # Renamed instead: the PRs moved with the repo, so comments sent to them are still found under the new name.
    was = {"thread_id": "100", "repo": "o/r0", "issue_number": 3, "gave_up": True, "relayed": ["101"], "edits": {},
           "sent_to": [2, 5]}
    posts.return_value = {"100": was}
    gh.renamed = mock.AsyncMock(return_value=True)
    await ForumIssues.fi_link.callback(cog, ctx, thread, "o/r#3")
    q = saved["100"]
    assert q["sent_to"] == [2, 5] and not q.get("followed"), q
    print("forumissues catchup ok")


if __name__ == "__main__":
    asyncio.run(main())
