"""Discord forum posts -> GitHub issues, with mention-based comment sync and completion replies."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red

from .github import (ATTACHMENT_BRANCH, MAX_ATTACHMENT_BYTES, GitHubApp, GitHubError, linked, load_key,
                     neutralize, parse_time, valid_url)
from .text import (clean, code_safe, decode, fit, held_word, md_text, mentions, quote, redact, safe_filename,
                   says_resolved, sounds_resolved, strip_mention)

log = logging.getLogger("red.pac-cogs.forumissues")

TOKEN_SERVICE = "forumissues"  # nosec B105
# ponytail: the routine fire endpoint's beta header; bump it when Anthropic ships a new dated one.
FIRE_BETA = "experimental-cc-routine-2026-04-01"
# Overlap for activation/archive cutoffs, so a host clock ahead of Discord does not drop new posts.
CLOCK_SKEW = timedelta(minutes=5)
# How long an uncertain create holds its repo's comment cursor, so a recovered issue's comments
# wait instead of being passed. After that, the post likely needs manual repair (see README).
RECOVERY_HOLD = 3600
# Polls in a row a post can find its thread or issue deleted before the cog stops tracking it.
# Only Gone counts: setup problems (keys, installs, permissions) hit every post and get fixed.
MAX_FAILURES = 5
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
LOGIN_RE = re.compile(r"^[A-Za-z0-9-]+(\[bot\])?$")
NEEDED_PERMS = ("view_channel", "read_message_history", "send_messages_in_threads", "manage_threads")
# How long after a closure the poster can press Still broken to reopen it.
BROKEN_WINDOW = 14 * 86400
# GitHub text with one of these words is held for moderators instead of reaching a post.
HOLD_WORDS = ["claude", "anthropic"]
# Relay modes that send replies to GitHub without a mention: everyone's, or only the poster's.
AUTO = ("all", "poster")
# GitHub accounts whose comments reach Discord. Anyone else on a public repo could phish the server.
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
# A GitHub comment carrying this never reaches Discord, whoever wrote it and whatever the relay mode.
SKIP = "<!-- discord-skip -->"
# A GitHub comment is a Discord reply to the last message these name that was relayed (or the opening post);
# else to the last one relayed before it, else to the opening post. The reply pings that message's author.
REPLY_RE = re.compile(r"<!-- discord-reply:(\d+) -->")
# A GitHub comment carrying this pings the poster too, e.g. when it asks them to confirm a fix.
PING_POSTER = "<!-- discord-ping-poster -->"
# On a line the bot wrote (not one starting with ">"): the Discord author is on the server's fi trust list.
TRUST_MARK = "<!-- discord-trusted -->"
# Consecutive messages from one person merged into a GitHub comment, at most.
BATCH = 10
# A post whose issue has been closed this long stops being polled until its thread or issue sees activity.
RETIRE_AFTER = 30 * 86400
RETIRED_RECHECK = 3600  # how often a retired post's issue is read again, for a reopen with no comment
# Work a post still owes; one with any of it never retires.
# Forum tags that show where a report stands. A tag matches when its name, with case, spaces and punctuation
# dropped, equals the key ("Fix ready" matches fixready) or the full name squashed the same way
# ("Fix ready, please test"). Checked in this order by status().
STATUS_TAGS = {"open": "Open", "needsinfo": "Needs info", "fixinprogress": "Fix in progress",
               "fixready": "Fix ready, please test", "resolved": "Resolved", "wontfix": "Won't fix"}
NEEDS_INFO = ("needsinfo", "needsmoreinfo", "moreinfoneeded", "waitingforinfo")
# How long a relayed comment is checked for a 👀 reaction.
SEEN_FOR = 1800
# Posts with activity this recently are polled every HOT_EVERY seconds, besides the normal poll.
HOT_FOR, HOT_EVERY = 600, 10
OWED = ("to_github", "to_discord", "to_mods", "offers", "edits", "reopen", "resolve", "waiting", "resolution",
        "catchup")
# Size of a relayed comment's quoted text, at most. GitHub refuses bodies over 65536 characters.
BODY_MAX = 60000


def quoted_size(m: discord.Message) -> int:
    """Roughly the most a message can take once quoted: "> " on every line, and neutralize doubles each @ and #."""
    return 3 * len(m.content) + 500 * len(m.attachments) + 100


def issue_marker(p: dict) -> str:
    return f"<!-- discord-forum-issue:{p['guild_id']}:{p['thread_id']} -->"


def message_url(p: dict, message_id: Union[int, str]) -> str:
    return f"https://discord.com/channels/{p['guild_id']}/{p['thread_id']}/{message_id}"


def agents(forum: dict) -> Dict[str, str]:
    """{login: display name} for the forum's agent accounts. Older configs stored a plain list."""
    a = forum.get("agents") or {}
    return {login: "" for login in a} if isinstance(a, list) else a


def pr_url(p: dict) -> str:
    return f"{p['issue_url'].rsplit('/issues/', 1)[0]}/pull/{p.get('pr')}"


class Pending(Exception):
    """A step that cannot finish yet; the next poll retries it."""


class Gone(Pending):
    """The post's thread or issue was deleted; counts toward MAX_FAILURES."""


def squash(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def status_tag(key: str, named: dict) -> Any:
    """The forum tag for a STATUS_TAGS key, from tags keyed by squashed name. Exact names only, so a
    poster's "Open source" tag is neither taken for Open nor removed."""
    return named.get(key) or named.get(squash(STATUS_TAGS[key]))


def issue_state(issue: dict) -> list:
    """What status() needs from a GitHub issue, as saved in p["issue_state"]."""
    return [issue.get("state"), issue.get("state_reason"),
            any(squash(lb["name"]) in NEEDS_INFO for lb in issue.get("labels", []))]


def status(p: dict) -> str:
    """Where p's report stands, as a STATUS_TAGS key."""
    state, reason, needs_info = p.get("issue_state") or ("open", None, False)
    if p.get("waiting"):
        return "fixready"
    if state == "closed":
        return "resolved" if reason == "completed" else "wontfix"
    return "fixinprogress" if p.get("pr") else "needsinfo" if needs_info else "open"


def discord_hint(e: Exception) -> str:
    if isinstance(e, discord.HTTPException):
        # Discord's own error text names the field it rejected; it holds field errors, not message content.
        detail = " ".join((e.text or "").split())[:300]
        return (f"Discord HTTP {e.status} (code {e.code}){': ' + detail if detail else ''}: check View Channel, "
                "Read Message History, Send Messages in Threads, and Manage Threads permissions")
    return f"Discord request failed: {type(e).__name__}"


class ButtonView(discord.ui.View):
    """One button. Persistent: its custom_id keeps working across restarts."""

    def __init__(self, label: str, custom_id: str, style: discord.ButtonStyle, callback: Any):
        super().__init__(timeout=None)
        button: discord.ui.Button = discord.ui.Button(label=label, custom_id=custom_id, style=style)
        button.callback = callback
        self.add_item(button)


class SentView(ButtonView):
    """The copy attached to messages. discord.py files a sent view under its message unless it's finished,
    and a later send overwrites the key stop() uses, so unload left older messages on a stopped view.
    Reporting finished keeps every press on the ButtonView added at load, which add_view needs unfinished."""

    def is_finished(self) -> bool:
        return True


class ForumIssues(commands.Cog):
    """Turn posts in Discord forums into GitHub issues, and tell posters when they are resolved."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x6F72756D49, force_registration=True)
        self.config.register_global(poll_interval=60, blocked_until=0.0, repos={})
        # forums: {channel_id: {repo, labels, since, scanned, confirm, close_after, relay, agents, mod_channel,
        # hold_words, cooldown, min_age, role}}; posts: {thread_id: post}; ignored, trust: [user_id]
        self.config.register_guild(forums={}, posts={}, ignored=[], trust=[])
        self.session: Optional[aiohttp.ClientSession] = None
        self.gh: Optional[GitHubApp] = None
        self.lock = asyncio.Lock()
        self.unbased: set = set()  # (repo, thread) whose baseline failed this poll; the sweep holds that repo
        self.queue: "asyncio.Queue[int]" = asyncio.Queue(maxsize=128)
        self.task: Optional[asyncio.Task] = None
        # Threads seen by discovery's archive scan. Archived threads leave the cache, but the scan
        # returns every thread re-archived since the last poll, with its last_message_id.
        self.seen: Dict[int, discord.Thread] = {}
        # Thread ID -> when it last had activity (monotonic), for quick polls while a conversation is live.
        self.hot: Dict[int, float] = {}
        self.rechecked = 0.0  # monotonic time retired posts last had their issue read
        specs = (("Resolved", "forumissues:resolve", discord.ButtonStyle.success, self.press_resolve),
                 # Offered instead of Resolved while a fix is still in review.
                 ("Close anyway", "forumissues:force", discord.ButtonStyle.danger,
                  lambda i: self.press_resolve(i, force=True)),
                 ("Still broken", "forumissues:broken", discord.ButtonStyle.secondary, self.press_broken))
        self.views = tuple(ButtonView(*s) for s in specs)  # registered at load; they answer every press
        self.view, self.force_view, self.broken_view = (SentView(*s) for s in specs)  # attached to messages

    async def cog_load(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        self.task = asyncio.create_task(self.worker())
        for view in self.views:
            self.bot.add_view(view)

    async def cog_unload(self) -> None:
        for view in self.views:
            view.stop()  # also takes it out of the bot's view store, so a reload doesn't double it
        if self.task:
            self.task.cancel()
        if self.session:
            await self.session.close()

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        # Issue text already on GitHub is outside the bot's reach; stop pinging the user from Discord.
        async with self.lock:
            for gid, data in (await self.config.all_guilds()).items():
                for tid, p in data.get("posts", {}).items():
                    posts = self.config.guild_from_id(gid).posts
                    if p.get("creator_id") == str(user_id):
                        await posts.set_raw(tid, "creator_id", value=None)
                    # A queued credential warning names its reader too, poster or not, and a queued reply
                    # pings the author of the message it answers.
                    uid, queued = str(user_id), []
                    for e in p.get("to_discord", []):
                        if isinstance(e, list):
                            e = list(e)
                            if e[1] == uid:
                                e[0], e[1] = e[0].replace(f"<@{uid}> ", ""), None
                            if len(e) > 3 and e[3] == uid:
                                e[3] = None
                        queued.append(e)
                    if queued != p.get("to_discord", []):
                        await posts.set_raw(tid, "to_discord", value=queued)
                    authors = {k: None if v == uid else v for k, v in p.get("authors", {}).items()}
                    if authors != p.get("authors", {}):
                        await posts.set_raw(tid, "authors", value=authors)
                if str(user_id) in data.get("trust", []):
                    async with self.config.guild_from_id(gid).trust() as trust:
                        trust.remove(str(user_id))

    # ---- GitHub client -------------------------------------------------------------------

    async def github(self) -> Optional[GitHubApp]:
        if self.gh is None:
            tokens = await self.bot.get_shared_api_tokens(TOKEN_SERVICE)
            if not tokens.get("app_id") or not tokens.get("private_key"):
                return None
            base = tokens.get("api_base", "https://api.github.com")
            if not base.startswith("https://") or any(c in base for c in "?#@"):
                raise ValueError("api_base must be an HTTPS URL without credentials, query, or fragment")
            self.gh = GitHubApp(self.session, tokens["app_id"], load_key(tokens["private_key"]), base)
            self.gh.blocked_until = await self.config.blocked_until()
        return self.gh

    @commands.Cog.listener()
    async def on_red_api_tokens_update(self, service_name: str, api_tokens: Dict[str, str]) -> None:
        if service_name == TOKEN_SERVICE:
            self.gh = None

    # ---- Discord events --------------------------------------------------------------------

    def enqueue(self, thread_id: int) -> None:
        self.hot[thread_id] = time.monotonic()
        try:
            self.queue.put_nowait(thread_id)
        except asyncio.QueueFull:
            pass  # the next poll recovers whatever overflowed

    async def watched(self, channel: Any) -> Optional[dict]:
        """The forum settings for a thread in a watched forum, else None."""
        if not isinstance(channel, discord.Thread) or channel.guild is None:
            return None
        if await self.bot.cog_disabled_in_guild(self, channel.guild):
            return None
        return (await self.config.guild(channel.guild).forums()).get(str(channel.parent_id))

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        if await self.watched(thread) is not None:
            self.enqueue(thread.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        # Opening messages create issues; replies are relayed when they mention the bot, or all of
        # them in a forum set to relay everything.
        me = self.bot.user
        if me is None or not isinstance(message.channel, discord.Thread):
            return
        forum = await self.watched(message.channel)
        if forum is not None and (message.id == message.channel.id or not message.author.bot and (
                me in message.mentions or forum.get("relay") in AUTO)):
            self.enqueue(message.channel.id)

    async def press_resolve(self, interaction: discord.Interaction, force: bool = False) -> None:
        thread, user = interaction.channel, interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)
        msg, view = "This post isn't waiting on a confirmation.", None
        # The lock keeps a running cycle from saving over the request with its older copy of the post.
        async with self.lock:
            forum = await self.watched(thread)
            p = (await self.config.guild(thread.guild).posts()).get(str(thread.id)) if forum else None
            if p and forum.get("confirm") and p["issue_number"] and not p.get("gave_up"):
                if not self.may_resolve(p, user, thread, await self.config.guild(thread.guild).trust()):
                    msg = "Only the person who opened this post, or a moderator, can mark it resolved."
                elif p.get("pr") and not force:
                    msg, view = f"A fix for this is still in review: <{pr_url(p)}>\nClose the issue anyway?", self.force_view
                else:
                    p["resolve"] = {"id": str(interaction.id), "url": message_url(p, interaction.message.id),
                                    "name": user.name, "user": str(user.id)}
                    await self.save(p)
                    self.enqueue(thread.id)
                    msg = "Thanks. Closing the GitHub issue now."
        await interaction.followup.send(msg, ephemeral=True, **({"view": view} if view else {}))

    async def press_broken(self, interaction: discord.Interaction) -> None:
        thread, user = interaction.channel, interaction.user
        await interaction.response.defer(ephemeral=True, thinking=True)
        msg = "This post has no closed issue to reopen."
        async with self.lock:
            forum = await self.watched(thread)
            p = (await self.config.guild(thread.guild).posts()).get(str(thread.id)) if forum else None
            last = p.get("broken", {}).get(str(interaction.message.id)) if p else None
            if last and p["issue_number"] and not p.get("gave_up"):
                if not self.may_resolve(p, user, thread, await self.config.guild(thread.guild).trust()):
                    msg = "Only the person who opened this post, or a moderator, can reopen it."
                elif p.get("broken_used") == last or time.time() - parse_time(last).timestamp() > BROKEN_WINDOW:
                    msg = f"Too late to reopen it from here. Reply in the post or on GitHub: <{p['issue_url']}>"
                else:
                    p["reopen"] = {"id": str(interaction.id), "url": message_url(p, interaction.message.id),
                                   "name": user.name, "user": str(user.id), "closed_at": last}
                    await self.save(p)
                    self.enqueue(thread.id)
                    msg = "Reopening the GitHub issue. Say what's still wrong here so it gets passed on."
        await interaction.followup.send(msg, ephemeral=True)

    async def queue_edit(self, guild_id: Optional[int], channel_id: int, key: str, deleted: bool) -> None:
        """Remembers a changed message, title or opening post so to_github updates the GitHub copy."""
        guild = self.bot.get_guild(guild_id or 0)
        if guild is None or await self.bot.cog_disabled_in_guild(self, guild):
            return
        # Most messages in a server aren't in a linked post: don't make them wait out a whole cycle for the lock.
        if await self.config.guild(guild).posts.get_raw(str(channel_id), default=None) is None:
            return
        async with self.lock:
            p = (await self.config.guild(guild).posts()).get(str(channel_id))
            if not p or not p["issue_number"] or p.get("gave_up"):
                return
            if key not in (p["thread_id"], "title") and key not in p.get("relayed", []):
                return  # never copied to GitHub
            edits = p.setdefault("edits", {})
            edits[key] = deleted or edits.get(key, False)  # a delete wins over an earlier edit
            await self.save(p)
        self.enqueue(channel_id)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if "content" in payload.data and not (payload.data.get("author") or {}).get("bot"):
            await self.queue_edit(payload.guild_id, payload.channel_id, str(payload.message_id), False)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.queue_edit(payload.guild_id, payload.channel_id, str(payload.message_id), True)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        # A moderator's purge arrives as one event, often to take something sensitive down.
        for mid in payload.message_ids:
            await self.queue_edit(payload.guild_id, payload.channel_id, str(mid), True)

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        if before.name != after.name:
            await self.queue_edit(after.guild.id, after.id, "title", False)

    # ---- worker ------------------------------------------------------------------------------

    async def worker(self) -> None:
        await self.bot.wait_until_red_ready()
        thread_id: Optional[int] = None
        discover, hot = True, False
        next_poll = next_hot = 0.0
        while True:
            start = time.monotonic()
            if discover:
                next_poll = start + await self.config.poll_interval()
            if discover or hot:
                next_hot = start + HOT_EVERY
            try:
                await self.cycle(thread_id, discover, hot)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("forum issue cycle failed; next poll will retry")
            now = time.monotonic()
            self.hot = {t: at for t, at in self.hot.items() if now - at < HOT_FOR}
            wake = min(next_poll, next_hot) if self.hot else next_poll
            thread_id = None
            # Fixed deadlines, and a due poll runs before the next event: a busy forum can't hold polls off.
            if now < wake:
                try:
                    thread_id = await asyncio.wait_for(self.queue.get(), wake - now)
                except asyncio.TimeoutError:
                    pass
            discover = thread_id is None and time.monotonic() >= next_poll
            hot = thread_id is None and not discover

    async def save(self, p: dict) -> None:
        await self.config.guild_from_id(int(p["guild_id"])).posts.set_raw(p["thread_id"], value=p)

    async def save_backoff(self) -> None:
        if self.gh and self.gh.blocked_until > await self.config.blocked_until():
            await self.config.blocked_until.set(self.gh.blocked_until)

    async def step(self, coro: Any, what: str, thread_id: str = "") -> bool:
        """Runs one unit of work; a failure is logged and retried on the next poll.

        Returns False when it failed for a reason that counts toward MAX_FAILURES."""
        ok = True
        try:
            await coro
        except (GitHubError, Pending, discord.HTTPException) as e:
            msg = discord_hint(e) if isinstance(e, discord.HTTPException) else str(e)
            log.warning("%s pending (thread %s); next poll will retry: %s", what, thread_id or "-", msg)
            ok = not isinstance(e, Gone)
        except Exception:
            log.exception("%s pending (thread %s); next poll will retry", what, thread_id or "-")
        await self.save_backoff()
        return ok

    async def cycle(self, thread_id: Optional[int], discover: bool, hot: bool = False) -> None:
        """A full poll (discover), one post's event (thread_id), or a quick poll of recently active posts (hot)."""
        async with self.lock:
            gh = await self.github()
            if gh is None:
                return
            guilds = {gid: d for gid, d in (await self.config.all_guilds()).items() if d.get("forums")}
            for gid in list(guilds):
                guild = self.bot.get_guild(gid)
                if guild is None or await self.bot.cog_disabled_in_guild(self, guild):
                    del guilds[gid]
            if thread_id is not None:
                channel = await self.channel(thread_id)
                if isinstance(channel, discord.Thread) and channel.guild.id in guilds:
                    await self.register(guilds[channel.guild.id], channel)
                if not any(str(thread_id) in d["posts"] for d in guilds.values()):
                    return  # a bot mention outside linked posts; polling covers other pending work
            if discover:
                self.unbased.clear()
                for gid, data in guilds.items():
                    await self.step(self.discover(self.bot.get_guild(gid), data), "forum discovery")
            hot_repos = set()
            recheck = discover and time.monotonic() - self.rechecked > RETIRED_RECHECK
            if recheck:
                self.rechecked = time.monotonic()
            for data in guilds.values():
                # Oldest first: a cooldown counts only earlier posts already sent, so a backlog has to run in order.
                for p in sorted(data["posts"].values(), key=lambda q: int(q["thread_id"])):
                    if hot and int(p["thread_id"]) in self.hot:
                        hot_repos.add(p["repo"])
                    elif not discover and p["thread_id"] != str(thread_id):
                        continue  # an event cycle handles only its own post; polling covers the rest
                    forum = data["forums"].get(p["forum_id"])
                    if forum is None or p.get("gave_up"):
                        continue  # a removed forum is no longer monitored
                    retired = p.pop("retired", None)
                    if retired:
                        # A message the bot missed (it was down, or the event queue was full) unarchives the
                        # post, which puts it back in the cache with a newer last message than the cursor.
                        # One archived again since is only in what the archive scan saw.
                        t = self.bot.get_channel(int(p["thread_id"])) or self.seen.get(int(p["thread_id"]))
                        missed = isinstance(t, discord.Thread) and (t.last_message_id or 0) > int(p["cursor"])
                        # A reopen or a new closure with no comment only shows on the issue, so that's read
                        # hourly. It's a conditional read, so an unchanged issue costs no rate limit.
                        # Work saved for it (an edit while the event queue was full) brings it back too.
                        if (discover and not missed and not any(p.get(k) for k in OWED)
                                and not (recheck and await self.closure_moved(gh, p, retired))):
                            p["retired"] = retired
                            continue
                        await self.save(p)  # someone wrote in or edited the post: back to polling
                    ok = await self.step(self.process(gh, p, forum), "forum post", p["thread_id"])
                    # Comment sync runs apart from process, so a deleted thread cannot hold back a
                    # resolution notice, and each direction is its own step, so a failing upload or a
                    # thread the bot can no longer post in holds back only that direction.
                    if p["announced"]:
                        ok &= await self.step(self.scan(gh, p, forum), "Discord mention scan", p["thread_id"])
                        ok &= await self.step(self.to_github(gh, p, forum), "comment sync to GitHub", p["thread_id"])
                        ok &= await self.step(self.to_discord(p, forum), "comment sync to Discord", p["thread_id"])
                        # Cosmetic, so a failure here never counts toward giving up on the post.
                        await self.step(self.seen_check(gh, p), "seen check", p["thread_id"])
                        if forum.get("status_tags"):
                            await self.step(self.set_tag(p), "status tag", p["thread_id"])
                    if p.get("retired") and any(p.get(k) for k in OWED):
                        del p["retired"]  # the sync above queued work that hasn't gone out: keep polling for it
                        await self.save(p)
                    if discover:  # counts polls, not the event cycles a mention queues
                        await self.count_failure(p, ok)
            # Sweep after the posts, so an issue recovered from a lost create response is mapped
            # before the comment cursor passes its comments.
            if discover or hot:
                await self.sweep(gh, guilds, hot_repos if hot else None)

    async def closure_moved(self, gh: GitHubApp, p: dict, retired: Any) -> bool:
        """Whether a retired post's issue was reopened, closed again or moved. A failed read says no, except a
        gone issue, which wakes the post so its failures count toward giving up."""
        try:
            issue = await gh.issue(p["repo"], p["issue_number"])
        except GitHubError as e:
            if e.status in (404, 410):
                return True
            log.debug("retired post %s: issue read failed", p["thread_id"], exc_info=True)
            return False
        except Exception:  # noqa: BLE001 - logged and retried at the next recheck
            log.debug("retired post %s: issue read failed", p["thread_id"], exc_info=True)
            return False
        # A transfer or a repo rename shows as a new identity, which process() follows.
        moved = issue["repository_url"].split("/repos/", 1)[1]
        return issue.get("closed_at") != retired or (moved.lower(), issue["number"]) != (p["repo"].lower(), p["issue_number"])

    async def count_failure(self, p: dict, ok: bool) -> None:
        if ok and not p.get("failures"):
            return
        p["failures"] = 0 if ok else p.get("failures", 0) + 1
        if p["failures"] >= MAX_FAILURES:
            # Kept with a flag, not deleted, so the thread is never registered again. Removing
            # gave_up from the post's Config data makes the cog try it again.
            p["gave_up"], p["failures"] = True, 0
            log.warning("gave up on forum post (thread %s) after %d failed polls; see the warnings above",
                        p["thread_id"], MAX_FAILURES)
        await self.save(p)

    async def post_thread(self, p: dict) -> discord.Thread:
        try:
            thread = self.bot.get_channel(int(p["thread_id"])) or await self.bot.fetch_channel(int(p["thread_id"]))
        except discord.NotFound:
            raise Gone("the forum post was deleted") from None
        except discord.HTTPException:
            thread = None  # e.g. a 403, which permissions can fix
        if not isinstance(thread, discord.Thread):
            raise Pending("the forum post is no longer visible to the bot")
        return thread

    async def channel(self, channel_id: Union[int, str]) -> Any:
        channel = self.bot.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except discord.HTTPException:
                return None
        return channel

    async def register(self, data: dict, thread: discord.Thread) -> None:
        forum = data["forums"].get(str(thread.parent_id))
        tid = str(thread.id)
        if tid in data["posts"]:
            self.seen[thread.id] = thread  # only linked posts are synced, so only they are kept
            return
        if forum is None or thread.type != discord.ChannelType.public_thread:
            return
        # ponytail: skew beyond CLOCK_SKEW can still miss posts; keep host clocks synchronized.
        if discord.utils.snowflake_time(thread.id).timestamp() < forum["since"] - CLOCK_SKEW.total_seconds():
            return
        p = {"guild_id": str(thread.guild.id), "forum_id": str(thread.parent_id), "thread_id": tid,
             "title": thread.name, "repo": forum["repo"], "labels": forum["labels"], "creator_id": None, "body": "", "loaded": False,
             "attempted": False, "issue_number": 0, "issue_url": "", "announced": False,
             "notified_closures": [], "resolution": None, "cursor": tid, "to_github": [], "to_discord": []}
        data["posts"][tid] = p
        await self.save(p)

    async def discover(self, guild: discord.Guild, data: dict) -> None:
        """Finds posts missed while offline: active threads guild-wide, then each forum's archive."""
        for thread in await guild.active_threads():
            await self.register(data, thread)
        for cid, forum in data["forums"].items():
            channel = guild.get_channel(int(cid))
            if not isinstance(channel, discord.ForumChannel):
                log.warning("configured forum %s in guild %s is missing or not a forum", cid, guild.id)
                continue
            since = max(forum["since"], forum.get("scanned", 0)) - CLOCK_SKEW.total_seconds()
            started = time.time()
            async for thread in channel.archived_threads(limit=None):
                if thread.archive_timestamp.timestamp() < since:
                    break
                await self.register(data, thread)
            forum["scanned"] = started
            await self.config.guild(guild).forums.set_raw(cid, "scanned", value=started)

    # ---- forum post -> issue -> resolution --------------------------------------------------

    async def process(self, gh: GitHubApp, p: dict, forum: dict) -> None:
        # Both are fixed at registration: changing a forum's repo must not send the new repo's
        # labels to an issue pending in the old one.
        repo, labels = p["repo"], p["labels"]
        if not p["loaded"]:
            thread = await self.post_thread(p)
            try:
                m = await thread.fetch_message(thread.id)
            except discord.NotFound:
                raise Gone("the forum post's opening message was deleted") from None
            p["creator_id"] = str(m.author.id)
            if "blocked" not in p:
                p["blocked"] = await self.refusal(p, forum, m)
                await self.save(p)
            if p["blocked"] is not None:
                return await self.refuse(p)
            p["body"] = await self.opening_body(gh, p, m)
            p["title"], found = redact(p["title"])
            self.redacted(p, m.author.id, m.id, found)
            p["loaded"] = True
            await self.save(p)
        if not p["issue_number"]:
            if p["attempted"]:
                issue = await gh.find_marked(repo, issue_marker(p))
                if issue is None:
                    raise Pending("GitHub create outcome is uncertain and no matching issue exists yet; "
                                         "automatic re-creation is paused to prevent duplicates (see README)")
            else:
                # Checked again here: an older post by the same person that failed before its first try
                # hadn't counted yet when this one was let through. A moderator's fi retry skips it.
                p["blocked"] = None if p.get("allowed") else await self.too_soon(p, forum)
                if p["blocked"]:
                    return await self.refuse(p)
                await gh.token(repo)  # a failed mint sends no POST, so it must not mark an attempt
                # Commit the intent before the POST: a crash after GitHub accepts it must never re-send.
                p["attempted"], p["attempted_at"] = True, time.time()
                await self.save(p)
                try:
                    issue = await gh.request(repo, "POST", "/issues", {
                        "title": neutralize(p["title"]), "body": neutralize(p["body"]), "labels": labels})
                except GitHubError as e:
                    if e.rejected:
                        p["attempted"] = False
                        await self.save(p)
                    raise
            if not issue or int(issue.get("number") or 0) <= 0 or not valid_url(issue.get("html_url")):
                raise GitHubError(0, "GitHub returned an invalid issue; reconcile before retrying")
            p["issue_number"], p["issue_url"] = issue["number"], issue["html_url"]
            await self.baseline(gh, p)  # tracking starts here, so a failed first refresh can't move it later
            await self.save(p)
        if "swept" not in p:
            # A post saved before this field existed starts here, ahead of the issue read, so a read that
            # fails still replays what the sweep passes meanwhile.
            await self.baseline(gh, p)
            await self.save(p)
        try:
            issue = await gh.issue(repo, p["issue_number"])
        except GitHubError as e:
            # A 404 can also be a missing install, and GitHub sends 410 for a repo with Issues off.
            # Only a repo that answers with Issues on means the issue itself is gone.
            if e.status in (404, 410) and (await gh.request(repo, "GET", "")).get("has_issues"):
                raise Gone(f"issue #{p['issue_number']} was deleted") from None
            raise
        moved = issue["repository_url"].split("/repos/", 1)[1]
        if (moved.lower(), issue["number"]) != (repo.lower(), p["issue_number"]):
            await self.relocate(gh, p, forum, moved, issue)
            repo = moved
        p["issue_state"] = issue_state(issue)
        if not p["announced"]:
            # GitHub silently drops labels the caller cannot apply; the mapping is saved first, so
            # repairing labels can never produce a second issue. Add only what is missing.
            if self.missing(issue, labels):
                await gh.request(repo, "POST", f"/issues/{p['issue_number']}/labels", {"labels": labels})
                issue = await gh.issue(repo, p["issue_number"])
                missing = self.missing(issue, labels)
                if missing:
                    raise Pending(f"issue #{issue['number']} is missing labels {missing}; check the App's Issues write access")
            content = f"{'Linked to GitHub issue' if p.get('linked') else 'GitHub issue created'}: <{p['issue_url']}>\n" + (
                "Replies in this post are added to the issue." if forum.get("relay") == "all" else
                "Your replies in this post are added to the issue. Anyone else can mention "
                f"{self.bot.user.mention} to add theirs." if forum.get("relay") == "poster" else
                f"Mention {self.bot.user.mention} in this post to add your message to the issue.")
            if forum.get("confirm"):
                content += "\nWhen it's fixed for you, press **Resolved** to close the issue."
            await self.notify(p, content, False, self.view if forum.get("confirm") else None)
            p["announced"] = True
            p["buttons_on"] = True
            await self.save(p)
        if not p.get("seen") and (issue.get("reactions") or {}).get("eyes"):
            # ponytail: the reaction summary has counts, not who, so anyone's 👀 counts. List the reactors
            # and match the forum's agents if strangers' 👀 on a public repo becomes a problem.
            await self.react(p, p["thread_id"])  # someone, usually the agent, picked up the new issue
            p["seen"] = True
            await self.save(p)
        # Only completed closures notify; not_planned, duplicate and null reasons never do.
        closed_at = issue.get("closed_at")
        if issue.get("state") == "closed" and issue.get("state_reason") == "duplicate" \
                and closed_at not in p["notified_closures"]:
            return await self.follow(gh, p, issue)
        is_open = issue.get("state") == "open"
        fresh = issue.get("state") == "closed" and issue.get("state_reason") == "completed" and closed_at \
            and closed_at not in p["notified_closures"]
        by_commit = False
        # Kept up while a PR target is set too, so switching relay to mentions can't strand replies on a closed PR.
        # Listed agents count too: their comments on a linked PR come through in any relay mode.
        # Confirm counts as well: pressing Resolved asks first while a fixing PR is still open.
        # A fresh closure needs the timeline to tell a merge from a hand close, for confirm and the test line.
        follow = forum.get("relay") in AUTO or forum.get("agents") or p.get("pr") or forum.get("confirm")
        if (is_open and follow) or (fresh and (forum.get("confirm") or forum.get("test_hint"))):
            state = (await self.config.repos()).get(repo) or {}
            swept, since = state.get("cursor", 0), state.get("since", 0)
            if p.get("swept") is None:
                # Saved before the timeline read, so a failed first refresh still replays what the sweep
                # passes meanwhile, and a PR's history from before tracking started stays out.
                await self.baseline(gh, p)
                await self.save(p)
            prs, by_commit = linked(await gh.timeline(repo, p["issue_number"]), repo, p["issue_number"])
            # Discord replies follow an open PR only while the issue is open too.
            pr = max((n for n, o in prs.items() if o), default=0) if is_open else 0
            # The sweep skipped comments on a PR linked since the last refresh; its cursor has moved past
            # them, so replay that window. All fetched before anything changes, so a failure retries whole.
            backlog = []
            for n in sorted(set(prs) - set(p.get("prs", []))):
                async for page in gh.pages(repo, f"/issues/{n}/comments"):
                    # The time bound matters when the baseline cursor was 0: the sweep never saw older comments.
                    # The baseline is on GitHub's clock, so the only slack is the second created_at rounds off.
                    backlog += [c for c in page if p["swept"] < c["id"] <= swept
                                and parse_time(c["created_at"]).timestamp() >= p.get("swept_since", 0) - 1]
            if (sorted(prs), pr) != (p.get("prs", []), p.get("pr", 0)):
                slug = await gh.app_slug()  # before p changes, so a failure here leaves the window to replay
                # A PR another post follows fixes both reports, so neither poster is pinged, as in sweep_repo.
                # ponytail: of two posts that link the same PR in one poll, the first to refresh still pings its poster.
                others = [q for g in (await self.config.all_guilds()).values() for q in g.get("posts", {}).values()
                          if q["thread_id"] != p["thread_id"] and not q.get("gave_up")
                          and q["repo"].lower() == repo.lower()] if backlog else []
                p["prs"], p["pr"], p["swept"], p["swept_since"] = sorted(prs), pr, swept, max(since, p.get("swept_since", 0))
                for c in sorted(backlog, key=lambda c: c["id"]):
                    n = int(c["issue_url"].rsplit("/", 1)[1])
                    self.from_github(slug, p, forum, c, ping=not any(n in q.get("prs", []) for q in others))
                await self.save(p)
            else:
                # Nothing to replay; written with the next save. The later time wins: the cursor's can be older
                # than the post, and comments from before tracking started stay out.
                p["swept"], p["swept_since"] = swept, max(since, p.get("swept_since", 0))
        elif p.get("pr") or p.get("swept") is not None:
            p["pr"] = 0  # Discord replies go back to the closed issue, not a PR found while it was open
            p["swept"] = None  # not following links now, so the refresh that follows them again starts fresh
            p.pop("swept_since", None)
            await self.save(p)
        if p.get("reopening"):
            # Open again, but only the timeline says who reopened it: a maintainer's reopen gets no note from us.
            events = await gh.timeline(repo, p["issue_number"]) if is_open else []
            reopens = [e for e in events if e.get("event") == "reopened"]
            by = ((reopens[-1].get("actor") or {}).get("login") or "").lower() if reopens else ""
            if by and by == f"{await gh.app_slug()}[bot]".lower():
                self.reopen_done(p)  # the PATCH landed but its answer was lost
            else:
                del p["reopening"]  # still closed (the branch below tries again if fresh), or reopened by someone else
            await self.save(p)
        if p.get("reopen_note"):
            await self.note_reopen(gh, repo, p)  # a reopen comment that failed last time
        # Resolved buttons come off while the issue is closed and go back on if it reopens.
        if p.get("buttons") and p.get("buttons_on", True) != is_open:
            await self.set_buttons(p, is_open)
        w = p.get("waiting")
        if w and w.get("closing"):
            # A timeout close whose PATCH failed is only sent again while the settings still ask for it.
            # Once it's closed, the close is ours and still gets its comment.
            drop = is_open and not (forum.get("confirm") and forum.get("close_after", 14))
        else:
            # Confirm turned off, or a maintainer closed it: a clock left running would close it on a reopen.
            drop = not (forum.get("confirm") and is_open)
        if w and drop:
            p["waiting"] = None
            await self.save(p)
        elif w and (w.get("closing") or is_open):
            await self.nudge(gh, p, forum, w, issue)
        if not fresh:
            if not is_open and closed_at and time.time() - parse_time(closed_at).timestamp() > RETIRE_AFTER \
                    and not any(p.get(k) for k in OWED):
                p["retired"] = closed_at  # the closure it retired on; any other means the issue moved
                await self.save(p)
            return
        p.pop("waiting", None)
        if forum.get("confirm") and by_commit:
            # A merged "fixes #N" closed it. Reopen and let the poster confirm; a close by hand stands.
            when = int(parse_time(closed_at).timestamp())
            ping = f"<@{p['creator_id']}> " if p["creator_id"] else ""
            how = "reply here" if forum.get("relay") in AUTO else f"mention {self.bot.user.mention} here"
            hint = f"\n{forum['test_hint']}" if forum.get("test_hint") else ""
            # ponytail: GitHub has no conditional reopen. Checking again first means a maintainer reopening
            # or reclosing meanwhile is left alone. The notices stay ahead of the PATCH: once it's open the
            # closure isn't fresh, so a crash after the PATCH would lose the prompt.
            now = await gh.issue(repo, p["issue_number"])
            if now.get("state") == "closed" and now.get("closed_at") == closed_at:
                await self.notify(p, f"{ping}A fix for this was merged <t:{when}:R>: <{p['issue_url']}>{hint}\n"
                                     f"Try it, then press **Resolved** if it works for you. If it doesn't, {how} "
                                     "and say what's still wrong.", True, self.view)
                # And once more right before the PATCH, since the notice can take a while. The comment comes
                # after it so nothing else runs between the check and the reopen.
                now = await gh.issue(repo, p["issue_number"])
                if now.get("state") == "closed" and now.get("closed_at") == closed_at:
                    # Saved first, so a PATCH whose answer is lost still gets its follow-up next cycle.
                    p["reopening"] = closed_at
                    await self.save(p)
                    await gh.request(repo, "PATCH", f"/issues/{p['issue_number']}", {"state": "open"})
                    self.reopen_done(p)
                    # Open again, so replies queued this cycle go to a still-open PR, not wait for the next refresh.
                    p["pr"] = max((n for n, o in prs.items() if o), default=0)
            p["notified_closures"].append(closed_at)
            await self.save(p)
            if p.get("reopen_note"):
                await self.note_reopen(gh, repo, p)
            return
        if not p["resolution"] or p["resolution"]["closed_at"] != closed_at:
            when = parse_time(closed_at)
            # Skip the closing comment when the App closed it for the poster: the App only posts relayed Discord text.
            closer = (issue.get("closed_by") or {}).get("login", "").lower()
            own = closer == f"{await gh.app_slug()}[bot]".lower()
            raw = "" if own else await gh.closing_comment(repo, issue, when)
            comment = "" if SKIP in raw else clean(raw)  # marked for maintainers: the notice goes without it
            if comment and held_word(comment, forum.get("hold_words", HOLD_WORDS)) is not None:
                self.deliver(p, forum, fit(quote(comment)), "a closing comment", said=comment)  # to the mods only
                comment = ""
            ping = f"<@{p['creator_id']}> " if p["creator_id"] else ""
            content = f"{ping}Your issue was resolved: <{p['issue_url']}>\nCompleted at <t:{int(when.timestamp())}:F>."
            if by_commit and forum.get("test_hint"):
                content += "\n" + forum["test_hint"]
            if comment:
                content += "\n\n" + quote(comment)
            # Frozen before sending, so an edited closing comment cannot cause a second reply.
            p["resolution"] = {"closed_at": closed_at, "content": fit(content)}
            await self.save(p)
        # The poster can reopen it with Still broken for a while after a close.
        sent = await self.notify(p, p["resolution"]["content"], True, self.broken_view if forum.get("confirm") else None)
        if forum.get("confirm"):
            p.setdefault("broken", {})[str(sent.id)] = closed_at  # each Still broken reopens its own closure
        p["notified_closures"].append(closed_at)
        p["resolution"] = None
        await self.save(p)

    async def follow(self, gh: GitHubApp, p: dict, issue: dict) -> None:
        """Points a post closed as a duplicate at the original, so the poster hears when that one is fixed."""
        canon = await gh.duplicate_of(p["repo"], p["issue_number"])
        seen = [(r.lower(), x) for r, x in p.get("followed", [])] + [(p["repo"].lower(), p["issue_number"])]
        # An original already followed means two issues closed as duplicates of each other: stop there.
        target = None
        if canon is not None and (canon[0].lower(), canon[1]) not in seen:
            try:
                target = await gh.issue(*canon)
            except GitHubError as e:
                if e.status not in (404, 410):
                    raise  # an outage: try again next poll
                log.info("forum post %s: can't read %s#%s, its duplicate's original", p["thread_id"], *canon)
        if target is None:
            p["notified_closures"].append(issue["closed_at"])  # nothing to follow; stays closed quietly
            return await self.save(p)
        ping = f"<@{p['creator_id']}> " if p["creator_id"] else ""
        await self.notify(p, f"{ping}This was closed as a duplicate of <{target['html_url']}>, so I'm following "
                             "that one now. You'll hear here when it's fixed.", True)
        log.info("forum post %s follows %s#%s, its duplicate's original", p["thread_id"], *canon)
        # The old issue stays searchable for edits to messages relayed there.
        p.setdefault("followed", []).append([p["repo"], p["issue_number"]])
        p.setdefault("origin", [p["repo"], p["issue_number"]])  # where title and opening message edits still go
        # Relayed text on the old issue's PRs stays findable for edits after the move.
        p["followed"] += [[p["repo"], x] for x in p.pop("sent_to", []) if x != p["issue_number"]]
        p.update(repo=canon[0], issue_number=canon[1], issue_url=target["html_url"], prs=[], pr=0,
                 issue_state=issue_state(target))  # the original's, so this pass tags it right
        # The confirm wait, reopen notes and pending close or reopen requests belong to the old issue; left on,
        # they'd close or reopen the original.
        for k in ("waiting", "reopening", "reopen_note", "resolve", "reopen", "offers"):
            p.pop(k, None)
        # The original's PRs start here, before the sweep moves the cursor past replies made since.
        await self.baseline(gh, p)
        await self.save(p)

    async def react(self, p: dict, message_id: Union[int, str]) -> None:
        try:
            thread = await self.post_thread(p)
            await thread.get_partial_message(int(message_id)).add_reaction("\N{EYES}")
        except Gone:
            raise  # a deleted post counts toward dropping it, like everywhere else
        except Pending as e:
            log.info("could not add 👀 in thread %s: %s", p["thread_id"], e)
        except discord.HTTPException as e:
            # Only a courtesy: a missing permission, a deleted message or an archived post mustn't hold up the rest.
            log.info("could not add 👀 in thread %s: %s", p["thread_id"], discord_hint(e))

    async def seen_check(self, gh: GitHubApp, p: dict) -> None:
        """Mirrors a 👀 on a relayed comment onto the Discord message it came from. Anyone's 👀 counts,
        the agent's or a maintainer's, since GitHub's reaction counts don't say who."""
        watch = p.get("watch") or []
        for w in list(watch):
            done = time.time() - w["at"] > SEEN_FOR
            if not done:
                try:
                    c = await gh.request(w["repo"], "GET", f"/issues/comments/{w['comment']}", cache=True)
                except GitHubError as e:
                    # Gone or moved ends the watch; anything else is tried again next poll. Either way
                    # the other entries still get checked.
                    if e.status not in (301, 308, 404, 410):
                        log.info("could not check 👀 on comment %s: %s", w["comment"], e)
                        continue
                    c, done = {}, True
                if (c.get("reactions") or {}).get("eyes"):
                    for m in w["messages"]:  # a batched comment carries every reply in it
                        await self.react(p, m)
                    done = True
            if done:
                watch.remove(w)
                await self.save(p)

    async def set_tag(self, p: dict) -> None:
        """Shows the report's status as a forum tag, swapping out the post's other status tag.
        Only tags the forum has are used, and the poster's own tags are kept up to Discord's limit of 5."""
        want = status(p)
        forum = self.bot.get_channel(int(p["forum_id"]))
        if forum is None:
            # ponytail: an uncached forum is fetched only when the status moves, so a tag it gains later waits for the cache
            if (p.get("tag") or "").startswith(f"{want}:"):
                return
            forum = await self.channel(p["forum_id"])
        if not isinstance(forum, discord.ForumChannel):
            return
        named = {squash(t.name): t for t in forum.available_tags}
        new = status_tag(want, named)
        # Keyed on the tag too, so a status tag the forum gains later still reaches posts already there.
        done = f"{want}:{new.id if new else ''}"
        if p.get("tag") == done:
            return
        thread = await self.post_thread(p)
        ours = {status_tag(k, named) for k in STATUS_TAGS} - {None}
        tags = [t for t in thread.applied_tags if t not in ours]
        if new:
            tags = tags[:4] + [new]
        if set(tags) != set(thread.applied_tags):
            if thread.archived:
                await thread.edit(archived=False, applied_tags=tags)  # an archived post can't be edited
                await thread.edit(archived=True)
            else:
                await thread.edit(applied_tags=tags)
        p["tag"] = done
        await self.save(p)

    async def refusal(self, p: dict, forum: dict, m: discord.Message) -> Optional[str]:
        """Why a new post must not become an issue, or None. An empty string means don't say why."""
        a = m.author
        if str(a.id) in await self.config.guild_from_id(int(p["guild_id"])).ignored():
            return ""
        days = forum.get("min_age", 0)
        if days and discord.utils.utcnow() - a.created_at < timedelta(days=days):
            return f"Discord accounts newer than {days} days can't open issues here"
        role = forum.get("role")
        if role:
            member = a if isinstance(a, discord.Member) else m.guild.get_member(a.id)
            if member is None:
                try:
                    member = await m.guild.fetch_member(a.id)
                except discord.NotFound:
                    pass
            if member is None or int(role) not in [r.id for r in member.roles]:
                return f"only members with the <@&{role}> role can open issues here"
        return await self.too_soon(p, forum)

    async def too_soon(self, p: dict, forum: dict) -> Optional[str]:
        """The cooldown: another post by the same person, sent to GitHub or not decided yet, opened shortly
        before this one. Undecided ones count so a delayed earlier post can't let both through."""
        minutes = forum.get("cooldown", 0)
        if minutes:
            mine = discord.utils.snowflake_time(int(p["thread_id"]))
            for q in (await self.config.guild_from_id(int(p["guild_id"])).posts()).values():
                # Only posts opened before this one: a later one processed first must not refuse it.
                counted = q.get("attempted") or not (q.get("gave_up") or q.get("blocked"))
                if (q.get("creator_id") == p["creator_id"] and q["thread_id"] != p["thread_id"] and counted
                        and mine - timedelta(minutes=minutes) < discord.utils.snowflake_time(int(q["thread_id"])) < mine):
                    return f"you opened another issue less than {minutes} minutes before this one"
        return None

    async def refuse(self, p: dict) -> None:
        """Gives up on a post a limit refused, saying why unless it's from an ignored user."""
        if p["blocked"]:
            await self.notify(p, f"<@{p['creator_id']}> This post wasn't sent to GitHub: {p['blocked']}. "
                                 "Ask a moderator if it should be; `fi retry` sends it.", True)
        log.info("not sending forum post %s to GitHub: %s", p["thread_id"], p["blocked"] or "ignored user")
        p["gave_up"] = True
        await self.save(p)

    def redacted(self, p: dict, author: Any, mid: Any, kinds: List[str]) -> None:
        """Tells the author what was left out of the GitHub copy, since it's still in their message.
        Once per kind per message: edits and batch re-renders redact again but don't repeat the notice."""
        if not kinds:
            return  # nothing to record, so a clean message adds nothing to the saved post
        told = p.setdefault("warned", {}).setdefault(str(mid), [])
        new = [k for k in dict.fromkeys(kinds) if k not in told]
        if new:
            told += new
            # With the author's ID, so they're pinged even when they aren't the poster.
            # An erased creator leaves no one to ping, and "None" would break notify's int().
            p["to_discord"].append([
                f"{f'<@{author}> ' if author else ''}That looked like it had a {' and a '.join(new)} in it, so I left "
                f"it out of the GitHub copy ({message_url(p, mid)}). It's still visible here. If it's real, revoke "
                "it and edit or delete your message.", str(author) if author else None])

    async def opening_body(self, gh: GitHubApp, p: dict, m: discord.Message) -> str:
        url = message_url(p, p["thread_id"])
        files, kinds = await self.attachments(gh, p, url, m.attachments)
        text, found = redact(m.content)
        self.redacted(p, m.author.id, m.id, found + kinds)
        return (f"{quote(text)}{files}\n\n"
                f"Posted by Discord user `{code_safe(m.author.name)}` {await self.id_note(p, m.author.id)}.\n\n"
                f"[Original Discord post]({url})\n\n{issue_marker(p)}")

    async def relocate(self, gh: GitHubApp, p: dict, forum: dict, moved: str, issue: dict) -> None:
        """Follows a transferred issue, or a renamed repository, so the post doesn't retry forever."""
        old = p["repo"]
        if moved.lower() != old.lower() and await gh.renamed(old):
            log.warning("repository %s was renamed to %s; following it", old, moved)
            if forum["repo"].lower() == old.lower():
                forum["repo"] = moved
                await self.config.guild_from_id(int(p["guild_id"])).forums.set_raw(p["forum_id"], "repo", value=moved)
            async with self.config.repos() as repos:
                if old in repos and moved not in repos:
                    repos[moved] = repos[old]  # keep the comment cursor, so nothing is relayed twice
        else:
            log.warning("issue %s#%s moved to %s#%s; following it", old, p["issue_number"], moved, issue["number"])
            # Its PRs stay in the old repo: what was relayed to them stays findable for edits there.
            p["followed"] = p.get("followed", []) + [[old, x] for x in p.pop("sent_to", []) if x != p["issue_number"]]
        p["repo"], p["issue_number"], p["issue_url"] = moved, issue["number"], issue["html_url"]
        p["prs"], p["pr"] = [], 0
        p.pop("swept", None)
        await self.save(p)

    async def set_buttons(self, p: dict, on: bool) -> None:
        thread = await self.post_thread(p)
        # A message in an archived post can't be edited (400, code 50083), which held up the post's
        # resolution notice on every poll. Open it for the edits and archive it again, as set_tag does.
        archived = thread.archived
        if archived:
            await thread.edit(archived=False)
        try:
            for mid in p["buttons"]:
                try:
                    await thread.get_partial_message(int(mid)).edit(view=self.view if on else None)
                except (discord.NotFound, discord.Forbidden):
                    pass  # deleted, or a locked post; the press handler still checks the issue
        finally:
            if archived:
                await thread.edit(archived=True)
        p["buttons_on"] = on
        await self.save(p)

    async def nudge(self, gh: GitHubApp, p: dict, forum: dict, w: dict, issue: dict) -> None:
        """A merged fix the poster hasn't confirmed: a reminder halfway, then a close at close_after days."""
        is_open = issue.get("state") == "open"
        days = forum.get("close_after", 14)
        age = time.time() - w["since"]
        repo, n = p["repo"], p["issue_number"]
        if w.get("closing") or (days and age > days * 86400):
            if is_open:  # a reply not scanned yet still stops the close, a retry's too
                await self.scan(gh, p, forum)
                if p.get("waiting") is not w:
                    return
            if not w.get("closing"):
                w["closing"] = True  # saved before the PATCH, so a retry knows the close is the cog's
                await self.save(p)
            if is_open:  # also a retry after a PATCH that never landed
                await gh.request(repo, "PATCH", f"/issues/{n}", {"state": "closed", "state_reason": "completed"})
            elif (issue.get("closed_by") or {}).get("login", "").lower() != f"{await gh.app_slug()}[bot]".lower():
                p["waiting"] = None  # a maintainer closed it before the retry; their close stands without our comment
                await self.save(p)
                return
            await gh.comment(repo, n, f"Closed because the Discord poster didn't reply within {days} days of the fix "
                                      "being merged. Reopen it if it's still broken.\n\n"
                                      f"<!-- discord-timeout:{int(w['since'])} -->")
            p["waiting"] = None
            await self.save(p)
            self.enqueue(int(p["thread_id"]))  # so the resolved notice goes out right away
        elif days and age > days * 43200 and not w.get("reminded"):
            ping = f"<@{p['creator_id']}> " if p["creator_id"] else ""
            await self.notify(p, f"{ping}Did the fix work? Press **Resolved** if it did, or say what's still wrong. "
                                 f"Without a reply, the issue closes <t:{int(w['since'] + days * 86400)}:R>.",
                              True, self.view)
            w["reminded"] = True
            await self.save(p)

    @staticmethod
    def missing(issue: dict, labels: List[str]) -> List[str]:
        have = {label["name"].lower() for label in issue.get("labels", [])}
        return [label for label in labels if label.lower() not in have]

    async def attachments(self, gh: GitHubApp, p: dict, url: str,
                          files: List[discord.Attachment]) -> Tuple[str, List[str]]:
        """Copies files into the repository: Discord's signed attachment URLs expire. Every file up to
        10 MiB is scanned for credentials first, whatever its name or type: an extension list would miss
        .npmrc or .pem, and Discord takes an image's type from its name. Small images and text go on the
        branch so they show in the browser.
        Clean binaries are streamed into a release asset. Anything bigger can't be scanned, so it's linked
        to Discord instead, media included, since Discord takes the type from the name. Each line ends with a
        hidden marker that says where the file is, for tools reading the issue. Also returns what was redacted."""
        body, kinds = "", []
        for a in files:
            fname, found = redact(a.filename)  # a name ends up in the body, the branch path and the asset name
            kinds += found
            name = md_text(fname)
            image = (a.content_type or "").startswith("image/")
            small = a.size <= MAX_ATTACHMENT_BYTES
            branch = False
            if small:
                try:
                    data = await a.read()
                except (discord.NotFound, discord.Forbidden):
                    # Gone from Discord's CDN. A retry would fail the same way and hold up every later reply.
                    body += f"\n\nAttachment (couldn't be copied from Discord): [{name}]({url})"
                    continue
                text, enc = decode(data)  # a Windows UTF-16 file would hide its tokens from a UTF-8 read
                cleaned, found = redact(text)
                try:
                    # A NUL never shows up in text but pads archives like tar, which decode as UTF-8 fine.
                    binary = "\x00" in data.decode(enc)
                except UnicodeDecodeError:
                    binary = True  # bytes that aren't text; a real U+FFFD in a text file decodes fine
                if found and binary:
                    # Not text: a redacted copy would be corrupt, and the original holds the credential.
                    kinds += found
                    body += f"\n\nAttachment (left out, it holds a credential): [{name}]({url})"
                    continue
                if found:
                    data, kinds = cleaned.encode(enc), kinds + found
                branch = image or bool(found) or not binary
            if branch:
                path = f"{p['thread_id']}/{a.id}-{safe_filename(fname)}"
                link = await gh.upload(p["repo"], path, data)
                body += f"\n\nAttachment: {'!' if image else ''}[{name}]({link}) <!-- discord-attachment:branch:{path} -->"
            elif small:  # only scanned files are copied
                # GitHub renames an asset with a trailing period, and a retry then can't find it by name.
                asset = f"{p['thread_id']}-{a.id}-{safe_filename(fname)}".rstrip(".")
                # the bytes already read for the scan, so the file isn't downloaded twice
                link, tag = await gh.upload_asset(p["repo"], asset, len(data), a.content_type or "", data)
                body += f"\n\nAttachment: [{name}]({link}) <!-- discord-attachment:release:{tag}/{asset} -->"
            else:
                body += f"\n\nAttachment (too large to copy): [{name}]({url})"
        return body, kinds

    async def notify(self, p: dict, content: str, mention: bool, view: Optional[discord.ui.View] = None,
                     user: Optional[str] = None, reply: Optional[str] = None, reply_ping: bool = True) -> discord.Message:
        """Sends content once: a lost response or restart finds the earlier copy in the history.
        reply makes it a Discord reply to that message, which pings its author when reply_ping is set.
        Messages with the Resolved button are recorded in p["buttons"]; the caller saves p."""
        me = self.bot.user
        thread = await self.post_thread(p)
        sent = None
        async for m in thread.history(limit=None):
            if m.author.id == me.id and m.content == content:
                sent = m
                break
        if sent is None:
            if thread.archived and thread.locked:
                await thread.edit(archived=False)  # sending unarchives only unlocked posts
            # Deduplicated: the poster ping names the creator as user too, and Discord rejects a repeated
            # ID in allowed_mentions.users with 400 (code 50035), which stalled every queued reply after it.
            ids = list(dict.fromkeys(u for u in (p["creator_id"], user) if u))
            users = [discord.Object(int(u)) for u in ids] if mention and ids else False
            nonce = hashlib.sha256(f"{p['thread_id']}:{content}".encode()).hexdigest()[:24]
            extra = {"view": view} if view else {}
            if reply:  # a deleted target just sends it as a plain message
                extra["reference"] = discord.MessageReference(message_id=int(reply), channel_id=thread.id,
                                                              fail_if_not_exists=False)
            # No link previews: a GitHub link would unfurl into a card naming whoever wrote it.
            sent = await thread.send(content, nonce=nonce, **extra, suppress_embeds=True,
                                     allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=users,
                                                                              replied_user=reply_ping))
        if view is self.view and str(sent.id) not in p.setdefault("buttons", []):
            p["buttons"].append(str(sent.id))
        return sent

    # ---- comment sync -----------------------------------------------------------------------

    async def scan(self, gh: GitHubApp, p: dict, forum: dict) -> None:
        """Queues new thread messages for the issue, or the poster's close request. One person's
        messages in a row go as one comment, so five short messages don't start five agent runs."""
        thread = self.bot.get_channel(int(p["thread_id"])) or self.seen.get(int(p["thread_id"]))
        last = getattr(thread, "last_message_id", None)
        if isinstance(thread, discord.Thread) and last and last > int(p["cursor"]):
            me = self.bot.user
            ignored = await self.config.guild_from_id(int(p["guild_id"])).ignored()
            trust = await self.config.guild_from_id(int(p["guild_id"])).trust()
            batch: List[discord.Message] = []
            seen = None
            # Up to here (set by catch_up), every message not on GitHub yet goes, whatever the relay mode.
            catchup, relayed = int(p.get("catchup") or 0), set(p.get("relayed", []))
            async for m in thread.history(limit=None, after=discord.Object(int(p["cursor"])), oldest_first=True):
                seen = m
                old = m.id <= catchup
                w = p.get("waiting")
                # The poster is around, so no reminder or timeout close. Only a message from after the fix
                # counts: one read late from a backlog says nothing about whether the fix works.
                if w and str(m.author.id) == p["creator_id"] and \
                        discord.utils.snowflake_time(m.id).timestamp() >= w.get("fixed", 0):
                    p["waiting"] = None
                auto = old or forum.get("relay") == "all" or (
                    forum.get("relay") == "poster" and str(m.author.id) == p["creator_id"])
                if m.author.bot or str(m.author.id) in ignored or not (me in m.mentions or auto) \
                        or (old and str(m.id) in relayed):
                    if not batch:
                        p["cursor"] = str(m.id)
                    continue
                # An old "resolved" is history: it must not close an issue a moderator just reopened.
                poster = not old and forum.get("confirm") and self.may_resolve(p, m.author, m.channel, trust)
                if poster and says_resolved(m.content, me.id):
                    await self.flush(gh, p, batch)
                    if p.get("pr"):
                        p.setdefault("offers", []).append({"view": "force", "text": (
                            f"<@{m.author.id}> A fix for this is still in review: <{pr_url(p)}>\n"
                            f"Close the issue anyway? ({message_url(p, m.id)})")})
                    else:
                        p["resolve"] = {"id": str(m.id), "url": message_url(p, m.id),
                                        "name": m.author.name, "user": str(m.author.id)}
                    p["cursor"] = str(m.id)
                    await self.save(p)
                    continue
                if batch and (batch[-1].author.id != m.author.id or len(batch) >= BATCH
                              or sum(map(quoted_size, batch + [m])) > BODY_MAX):
                    await self.flush(gh, p, batch)
                batch.append(m)
                if poster and (p.get("issue_state") or ["open"])[0] != "closed" and sounds_resolved(m.content):
                    # Close enough to "resolved" that the poster may think it closed; ask instead of guessing.
                    # A closed issue has nothing to ask about. process() reads its state just before this scan.
                    p.setdefault("offers", []).append({"view": "resolve", "text": (
                        f"<@{m.author.id}> Sounds like it's working. Want me to close the issue? "
                        f"Press **Resolved**. ({message_url(p, m.id)})")})
            await self.flush(gh, p, batch)
            if seen is not None:
                p["cursor"] = str(seen.id)
            p.pop("catchup", None)  # read to the end, so every older message was seen
            await self.save(p)

    async def flush(self, gh: GitHubApp, p: dict, batch: List[discord.Message]) -> None:
        """Queues batch as one comment and moves the cursor past it. The cursor only moves once
        messages are queued, so a crash mid-batch relays them on the next scan."""
        if batch:
            p["to_github"].append(await self.relay(gh, p, batch))
            p.setdefault("relayed", []).extend(str(m.id) for m in batch)
            # Who to ping when a GitHub comment replies to one; None once they ask for their data to be deleted.
            # A message sent again after its author's data was deleted (fi reopen, fi link) stays unpinged.
            authors = p.setdefault("authors", {})
            authors.update({str(m.id): str(m.author.id) for m in batch if authors.get(str(m.id), "") is not None})
            p["cursor"] = str(max(int(p["cursor"]), batch[-1].id))
            batch.clear()
            await self.save(p)

    @staticmethod
    def may_resolve(p: dict, user: Any, thread: discord.Thread, trust: List[str]) -> bool:
        """The poster, someone on the fi trust list, or a moderator who can manage the post."""
        if str(user.id) in (p["creator_id"], *trust):
            return True
        return isinstance(user, discord.Member) and thread.permissions_for(user).manage_threads

    async def fire(self, links: List[str]) -> None:
        """Starts the Claude Code routine set with `[p]set api forumissues fire_url ... fire_token ...`, if any.
        Best effort: a failure is logged, and the replies stay on GitHub either way."""
        tokens = await self.bot.get_shared_api_tokens(TOKEN_SERVICE)
        url, token = tokens.get("fire_url"), tokens.get("fire_token")
        if not url or not token or url == "off":  # Red's set api can't drop one key, so "off" turns it off
            return
        if self.session is None or self.session.closed:
            # ponytail: unloading mid-batch; those replies are on GitHub but start no run.
            return log.warning("Not starting the routine: the cog is unloading")
        if not url.startswith("https://"):
            return log.warning("fire_url must be an HTTPS URL; not starting the routine")
        headers = {"Authorization": f"Bearer {token}", "anthropic-beta": FIRE_BETA,
                   "anthropic-version": "2023-06-01"}
        # Links only, no Discord text: the routine reads the comments on GitHub, so nothing from chat rides in.
        text = "New Discord replies on GitHub:\n" + "\n".join(links)
        try:
            async with self.session.post(url, json={"text": text}, headers=headers) as r:
                if r.status >= 400:
                    log.warning("Routine fire returned HTTP %s: %s", r.status, (await r.text())[:200])
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.warning("Routine fire failed: %r", e)

    async def to_github(self, gh: GitHubApp, p: dict, forum: dict) -> None:
        links = []
        try:
            while p["to_github"]:
                # Once a pull request for the issue is open, everything relayed moves there in all and poster mode,
                # mentions from others in poster mode included. In mentions mode agents and confirm still read the
                # timeline, but replies stay on the issue.
                body = p["to_github"][0]
                n = (p.get("pr") if forum.get("relay") in AUTO else 0) or p["issue_number"]
                cid = await gh.comment(p["repo"], n, body)
                if n not in p.setdefault("sent_to", []):
                    p["sent_to"].append(n)  # edits find the comment here even once the PR is unlinked
                ids = re.findall(r"discord-message:(\d+)", body.rsplit("\n", 1)[-1])
                if cid and ids:
                    p.setdefault("watch", []).append({"repo": p["repo"], "comment": cid, "messages": ids, "at": time.time()})
                p["to_github"].pop(0)
                await self.save(p)
                # /issues/N redirects to /pull/N, so this works for replies that went to a pull request too.
                links.append(f"{p['issue_url'].rsplit('/', 1)[0]}/{n}" + (f"#issuecomment-{cid}" if cid else ""))
        finally:
            if links:  # one run per batch, even when a later comment in it failed
                await self.fire(links)
        for key, deleted in list(p.get("edits", {}).items()):
            await self.sync_edit(gh, p, key, deleted)
            del p["edits"][key]
            await self.save(p)
        o = p.get("reopen")
        if o:
            repo, n = p["repo"], p["issue_number"]
            issue = await gh.issue(repo, n)
            if issue.get("state") == "closed" and issue.get("closed_at") == o["closed_at"]:
                o["patched"] = True
                await self.save(p)
                await gh.request(repo, "PATCH", f"/issues/{n}", {"state": "open"})
            if o.get("patched"):
                who = (f"Discord moderator `{code_safe(o['name'])}` reopened this from the [forum post]({o['url']})."
                       if o.get("mod") else
                       f"Discord user `{code_safe(o['name'])}` [says this is still broken]({o['url']}) and reopened it.")
                await gh.comment(repo, n, f"{who}\n\n<!-- discord-broken:{o['id']} -->")
            else:
                await self.notify(p, f"<@{o['user']}> The issue changed on GitHub since then, so I left it as is: "
                                     f"<{p['issue_url']}>", False)
            p["broken_used"], p["reopen"] = o["closed_at"], None
            await self.save(p)
        r = p.get("resolve")
        if r:
            repo, n = p["repo"], p["issue_number"]
            issue = await gh.issue(repo, n)
            # Never overrides a maintainer's closure, e.g. not planned; the completed notice follows.
            # ponytail: GitHub has no conditional close, so a maintainer closing between this GET and
            # the PATCH still gets overwritten. The PATCH follows the GET directly to keep that short.
            if issue.get("state") == "open":
                r["patched"] = True  # saved first, so a retry after a lost response knows the close is ours
                await self.save(p)
                await gh.request(repo, "PATCH", f"/issues/{n}", {"state": "closed", "state_reason": "completed"})
            # A later press on an issue the App closed earlier isn't ours, so it can't add another comment.
            ours = r.get("patched") and \
                (issue.get("state") == "open" or
                 (issue.get("closed_by") or {}).get("login", "").lower() == f"{await gh.app_slug()}[bot]".lower())
            if ours:
                # After the close, so it never lands on an issue someone else closed. The marker makes retries safe.
                await gh.comment(repo, n, f"Discord user `{code_safe(r['name'])}` [confirmed this is resolved]"
                                          f"({r['url']}).\n\n<!-- discord-resolve:{r['id']} -->")
            else:
                await self.notify(p, f"<@{r['user']}> This issue is already closed on GitHub, so I left it as is: "
                                     f"<{p['issue_url']}>", False)
            p["resolve"], p["waiting"] = None, None
            await self.save(p)
            self.enqueue(int(p["thread_id"]))  # so the resolved notice goes out right away

    async def sync_edit(self, gh: GitHubApp, p: dict, key: str, deleted: bool) -> None:
        """Brings GitHub's copy in line with an edited or deleted Discord message, or a renamed post.
        A deleted reply's comment is deleted outright: an edit would keep the old text in GitHub's history."""
        repo, n = p["repo"], p["issue_number"]
        if key in ("title", p["thread_id"]) and p.get("linked") and key not in p.get("relayed", []):
            return  # fi link attached someone else's issue: the post never wrote its title or body
        # A linked post's opening message is a relayed comment, found like the others below, not the issue body.
        if (key == "title" or key == p["thread_id"] and not p.get("linked")) and p.get("origin"):
            # After a follow, the issue this post opened, not the original. Read through issue(), which follows
            # a transfer or rename; a PATCH to the old place would fail.
            o = await gh.issue(*p["origin"])
            p["origin"] = repo, n = [o["repository_url"].split("/repos/", 1)[1], o["number"]]
        thread = await self.post_thread(p)
        m = None
        if not deleted and key == p["thread_id"]:
            try:
                m = await thread.fetch_message(int(key))
            except discord.NotFound:
                deleted = True
        if key == "title":
            p["title"], found = redact(thread.name)
            self.redacted(p, p["creator_id"], p["thread_id"], found)
            await gh.request(repo, "PATCH", f"/issues/{n}", {"title": neutralize(p["title"])})
        elif key == p["thread_id"] and not p.get("linked"):  # a linked post's is a comment, handled below
            # ponytail: GitHub keeps the issue body's edit history; only a repo admin can purge it.
            p["body"] = (await self.opening_body(gh, p, m) if m else
                         f"*The opening message was deleted on Discord.*\n\n{issue_marker(p)}")
            await gh.request(repo, "PATCH", f"/issues/{n}", {"body": neutralize(p["body"])})
        else:
            marker = f"<!-- discord-message:{key} -->"
            # ponytail: pages every comment on these; store comment IDs if edits get frequent.
            numbers = list(dict.fromkeys([n] + p.get("sent_to", []) + p.get("prs", [])))
            c = await gh.find_comment(repo, numbers, marker)
            for old_repo, old_n in p.get("followed", []):
                if c is None:
                    repo, c = old_repo, await gh.find_comment(old_repo, [old_n], marker)
            if c is None:  # gone, maybe by a DELETE whose answer was lost
                held = p.get("held", {}).get(key)
                if held:
                    # Rendered before the DELETE: render it again, so a message deleted since stays out.
                    msgs = []
                    for i in re.findall(r"discord-message:(\d+)", held.rsplit("\n", 1)[-1]):
                        try:
                            msgs.append(await thread.fetch_message(int(i)))
                        except discord.NotFound:
                            pass
                    p["held"][key] = await self.relay(gh, p, msgs) if msgs else None
                return await self.release(p, key)
            # The comment may hold a batch: render it again from the messages still there.
            msgs, removed = [], deleted  # removed is key's own delete; a sibling found gone below doesn't skip it
            for i in re.findall(r"discord-message:(\d+)", c["body"].rsplit("\n", 1)[-1]):
                if i == key and removed:
                    continue
                try:
                    msgs.append(await thread.fetch_message(int(i)))
                except discord.NotFound:
                    deleted = True
            if deleted:
                # A new comment for the rest, so the deleted text isn't kept in the old one's history.
                # Rendered first: if that fails, the old comment stays and the edit is retried.
                # Held, not queued: the queue would post it before a failed DELETE is retried, and the retry
                # would post it again. Saved first, so a DELETE whose answer is lost still sends it.
                held = p.setdefault("held", {})
                if msgs:
                    held[key] = await self.relay(gh, p, msgs)
                else:
                    held.pop(key, None)
                await self.save(p)
                await gh.request(repo, "DELETE", f"/issues/comments/{c['id']}")
                await self.release(p, key)
            else:
                await gh.request(repo, "PATCH", f"/issues/comments/{c['id']}",
                                 {"body": neutralize(await self.relay(gh, p, msgs))})

    async def release(self, p: dict, key: str) -> None:
        """Queues the rest of a batch once its old comment is gone."""
        new = p.get("held", {}).pop(key, None)
        if new:
            p["to_github"].append(new)
            await self.save(p)

    async def to_discord(self, p: dict, forum: dict) -> None:
        while p.get("to_mods"):
            cid = forum.get("mod_channel")
            channel = await self.channel(cid) if cid else None  # fetched when it isn't cached
            if isinstance(channel, discord.abc.Messageable):
                try:
                    await channel.send(p["to_mods"][0], suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:  # dropped, so a mod channel the bot can't post in never stalls the post
                    log.exception("could not send a held GitHub comment for forum post %s", p["thread_id"])
            elif cid:
                log.warning("held a GitHub comment for forum post %s; mod channel %s is gone or the bot can't see it",
                            p["thread_id"], cid)
            else:
                log.warning("held a GitHub comment for forum post %s; set a mod channel with fi modchannel to see "
                            "held comments", p["thread_id"])
            p["to_mods"].pop(0)
            await self.save(p)
        while p["to_discord"]:
            e = p["to_discord"][0]
            # text, or [text, user to ping, message it replies to, that message's author ("" unknown, None: no ping)]
            e = [e] if isinstance(e, str) else e
            text, user, reply, author = (e + [None, None, ""])[:4]  # an entry without a reply has no author
            await self.notify(p, text, True, user=user, reply=reply, reply_ping=author is not None)
            p["to_discord"].pop(0)
            await self.save(p)
        while p.get("offers"):
            offer = p["offers"][0]
            await self.notify(p, offer["text"], True, self.view if offer["view"] == "resolve" else self.force_view)
            p["offers"].pop(0)
            await self.save(p)

    def reopen_done(self, p: dict) -> None:
        """The reopen is in. What's left is its comment, kept in p until it posts; the caller saves p."""
        p["reopen_note"] = p.pop("reopening")
        # Nudged, then closed, if the poster never answers; any message of theirs since the fix stops it.
        p["waiting"] = {"since": time.time(), "fixed": parse_time(p["reopen_note"]).timestamp()}

    async def note_reopen(self, gh: GitHubApp, repo: str, p: dict) -> None:
        """The issue comment saying why the cog reopened it. Kept in p until it posts."""
        await gh.comment(repo, p["issue_number"], "Reopened until the Discord poster confirms the fix. "
                         "Closing it by hand skips that.\n\n"
                         f"<!-- discord-confirm-wait:{p['reopen_note']} -->")
        del p["reopen_note"]
        await self.save(p)

    async def baseline(self, gh: GitHubApp, p: dict) -> None:
        """Where a post starts following its PRs: the repo's comment cursor, and now on GitHub's clock.

        Now and not the repo's time: with a cursor of 0 that is when the repo was added, and a PR's comments
        from before the post would replay. GitHub's clock, since it's compared with comments' created_at."""
        key = (p["repo"], p["thread_id"])
        self.unbased.add(key)  # until this lands, this poll's sweep leaves the repo's cursor alone
        if gh.skew is None:
            await gh.token(p["repo"])  # a fresh client has no offset yet: any response sets it, or this raises
        # ponytail: a missing Date header leaves skew None and falls back to the host clock; GitHub always sends one
        now = time.time() + (gh.skew or 0.0)
        state = (await self.config.repos()).get(p["repo"])
        if state is None:
            # A repo nothing watched yet (a transferred issue's, a followed original's, a linked one's): its
            # first sweep starts here, so replies made before it aren't skipped.
            state = {"cursor": 0, "since": now}
            await self.config.repos.set_raw(p["repo"], value=state)
        p["swept"], p["swept_since"] = state.get("cursor", 0), now
        self.unbased.discard(key)

    async def relay(self, gh: GitHubApp, p: dict, msgs: List[discord.Message]) -> str:
        """One comment for one person's messages, with credentials taken out. Its last line has a
        marker per message, so an edit to any of them finds it."""
        me = self.bot.user.id
        parts = []
        for m in msgs:
            m.content = m.content.replace(f"<@{me}>", "").replace(f"<@!{me}>", "")
            try:
                del m._cs_clean_content  # discord.py caches clean_content; render it from the new content
            except AttributeError:
                pass
            files, found = await self.attachments(gh, p, message_url(p, m.id), m.attachments)
            text, more = redact(m.clean_content)
            self.redacted(p, m.author.id, m.id, more + found)  # per message, so the notice links the right one
            parts.append(f"{quote(text)}{files}")
        body = "\n\n".join(parts)
        if len(neutralize(body)) > BODY_MAX:
            # ponytail: cuts to half so neutralize's doubling still fits. Only mention-heavy text or long edits get here.
            body = body[:BODY_MAX // 2] + "\n\n(Cut short. The rest is in Discord.)"
        m = msgs[-1]
        return (body + f"\n\nDiscord user `{code_safe(m.author.name)}` {await self.id_note(p, m.author.id)} "
                f"[wrote in the forum post]({message_url(p, m.id)}).\n\n"
                + "".join(f"<!-- discord-message:{x.id} -->" for x in msgs))

    async def id_note(self, p: dict, user_id: int) -> str:
        """(ID `n`), saying so when the user is on the fi trust list. Every line of Discord text above it is
        quoted and a file name can't hold "<", so the mark only ever shows on a line the bot wrote."""
        listed = str(user_id) in await self.config.guild_from_id(int(p["guild_id"])).trust()
        return f"(ID `{user_id}`, trusted {TRUST_MARK})" if listed else f"(ID `{user_id}`)"

    async def sweep(self, gh: GitHubApp, guilds: Dict[int, dict], repos: Optional[set] = None) -> None:
        """Queues issue comments that mention the App for their linked Discord posts. repos limits it."""
        by_repo: Dict[str, List[Tuple[dict, dict]]] = {}
        for data in guilds.values():
            for p in data["posts"].values():
                if p["forum_id"] in data["forums"] and not p.get("gave_up"):
                    by_repo.setdefault(p["repo"], []).append((p, data["forums"][p["forum_id"]]))
        for repo, posts in by_repo.items():
            if repos is not None and repo not in repos:
                continue
            if any(p["attempted"] and not p["issue_number"] and time.time() - p.get("attempted_at", 0) < RECOVERY_HOLD
                   for p, _ in posts):
                continue  # hold the cursor briefly so a recovered issue's comments wait, not drop
            if any(r == repo for r, _ in self.unbased):
                continue  # a post here has no baseline yet; moving the cursor now would skip its PRs' comments
            # One step per repo, so an unreachable repo cannot stop relay for the others.
            await self.step(self.sweep_repo(gh, repo, posts), f"GitHub comment sync for {repo}")

    async def sweep_repo(self, gh: GitHubApp, repo: str, posts: List[Tuple[dict, dict]]) -> None:
        slug = await gh.app_slug()
        state = (await self.config.repos()).get(repo) or {"cursor": 0, "since": time.time()}
        since = datetime.fromtimestamp(state["since"], timezone.utc)
        # since is exclusive and second-precise; overlap it, the ID cursor drops repeats.
        for c in sorted(await gh.comments_since(repo, since - timedelta(minutes=1)), key=lambda c: c["id"]):
            created = parse_time(c["created_at"])
            if c["id"] <= state["cursor"] or created < since:
                continue  # already checked, or an older comment edited since
            number = int(c["issue_url"].rsplit("/", 1)[1])
            # One PR fixing two duplicate reports: both posts get its comments, neither poster is pinged.
            shared = sum(number in p.get("prs", []) for p, _ in posts) > 1
            for p, forum in posts:
                if self.from_github(slug, p, forum, c, ping=not shared):
                    p.pop("retired", None)  # a new comment on an old issue brings its post back
                    self.hot[int(p["thread_id"])] = time.monotonic()  # someone answered; watch for the reply
                    await self.save(p)
            state["cursor"], state["since"] = c["id"], created.timestamp()
        await self.config.repos.set_raw(repo, value=state)

    @staticmethod
    def deliver(p: dict, forum: dict, content: str, source: str, said: Optional[str] = None,
                user: Optional[str] = None, reply: Optional[str] = None, author: Optional[str] = "") -> None:
        """Queues content for the post, or for the moderators when what was said (default: content) has a
        held word in it. Callers pass said so links and repo names in the header don't count. The
        commenter's shown name does count, since it's in the header the poster sees."""
        word = held_word(content if said is None else said, forum.get("hold_words", HOLD_WORDS))
        if word is None:
            p["to_discord"].append([content, user, reply, author] if user or reply else content)
            return
        log.info("held %s for forum post %s: it says %r", source, p["thread_id"], word)
        p.setdefault("to_mods", []).append(fit(
            f"Held for <#{p['thread_id']}> because it says `{word}`. Post it yourself if it's fine:\n{content}"))

    def from_github(self, slug: str, p: dict, forum: dict, c: dict, ping: bool = True) -> bool:
        """Queues comment c for p's post if it belongs there; True when it did."""
        number = int(c["issue_url"].rsplit("/", 1)[1])
        login = c["user"]["login"]
        body = c.get("body") or ""
        # The App's own comments carry Discord text and must not echo back.
        if login.lower() == f"{slug}[bot]".lower() or SKIP in body:
            return False
        # In any relay mode, only comments mentioning the App (or from a listed agent) reach Discord,
        # and only from a repo member or collaborator (checked below).
        on_pr = number in p.get("prs", []) and number != p["issue_number"]
        if p["issue_number"] != number and not on_pr:
            return False
        # Listed agents always come through, so an AI agent's replies reach the poster on a PR too.
        names = agents(forum)
        agent = login.lower() in names
        if not (mentions(slug, body) or agent):
            return False
        if not agent and c.get("author_association") not in TRUSTED:
            log.info("left out %s's comment %s: not a member or collaborator of %s", login, c["html_url"], p["repo"])
            return False
        # Poster mode only takes the poster's replies without a mention, and this is read by everyone in the post.
        hint = ("\n-# Reply in this post to answer on GitHub." if forum.get("relay") == "all" else
                f"\n-# Mention {self.bot.user.mention} in this post to reply on GitHub.")
        # A reply to the message it answers pings that message's author, so the poster isn't pinged on every
        # comment. Not on a PR shared by two posts: neither post's people asked there.
        reply = None
        if ping:
            before = discord.utils.time_snowflake(parse_time(c["created_at"]), high=True) if c.get("created_at") else 1 << 64
            relayed = p.get("relayed", [])
            # A comment answering several messages names each; the last one it names is the one it replies to.
            asked = [i for i in REPLY_RE.findall(body) if i in (*relayed, p["thread_id"])]
            reply = asked[-1] if asked else max((i for i in relayed if int(i) <= before), key=int, default=p["thread_id"])
        # Its author, to ping: None after a data deletion request, "" for a message relayed before authors were kept.
        author = p["creator_id"] if reply == p["thread_id"] else p.get("authors", {}).get(reply, "")
        poster = p["creator_id"] if ping and PING_POSTER in body else None
        who = f"<@{poster}> " if poster else ""
        # An agent shows under its display name, so its product name never reaches the post.
        name, said = names.get(login.lower()) or login, clean(strip_mention(slug, body))
        content = f"{who}**{md_text(name)}** commented on GitHub: <{c['html_url']}>\n{quote(said)}"
        self.deliver(p, forum, fit(content, hint), c["html_url"], f"{name}\n{said}", poster, reply, author)
        return True

    # ---- commands -----------------------------------------------------------------------------

    @commands.group(name="forumissues", aliases=["fi"])
    async def fi(self, ctx: commands.Context) -> None:
        """Turn forum posts into GitHub issues."""

    @fi.command(name="app")
    @commands.is_owner()
    @commands.dm_only()
    async def fi_app(self, ctx: commands.Context, app_id: str) -> None:
        """Connect the GitHub App: give its App ID (or Client ID) and attach its private key `.pem` file."""
        if not ctx.message.attachments:
            return await ctx.send("Attach the App's private key `.pem` file to this command.")
        pem = (await ctx.message.attachments[0].read()).decode(errors="replace")
        try:
            load_key(pem)
        except ValueError as e:
            return await ctx.send(str(e))
        await self.bot.set_shared_api_tokens(TOKEN_SERVICE, app_id=app_id.strip(), private_key=pem)
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass  # bots cannot delete DM messages from others; the key stays only in this DM
        await ctx.send("GitHub App credentials saved. You can delete your message with the key.")

    @fi.command(name="add")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_add(self, ctx: commands.Context, forum: discord.ForumChannel, repo: str, *labels: str) -> None:
        """Watch a forum; new posts become issues in `owner/repo` with the given labels.

        Running it again for the same forum changes its repository or labels.
        Quote labels that contain spaces: `[p]fi add #bugs owner/repo bug "needs triage"`
        """
        labels_list = list(dict.fromkeys(label.strip() for label in labels if label.strip()))
        if not REPO_RE.match(repo) or ".." in repo:
            return await ctx.send("Repository must be `owner/name`.")
        if any(len(label) > 50 for label in labels_list):
            return await ctx.send("GitHub labels are at most 50 characters.")
        if not self.bot.intents.message_content:
            return await ctx.send("The bot needs the Message Content intent to read forum posts.")
        perms = forum.permissions_for(ctx.guild.me)
        lacking = [name for name in NEEDED_PERMS if not getattr(perms, name)]
        if lacking:
            return await ctx.send(f"I need these permissions in {forum.mention}: {', '.join(lacking)}.")
        try:
            gh = await self.github()
        except ValueError as e:
            return await ctx.send(f"GitHub App credentials are invalid: {e}")
        if gh is None:
            return await ctx.send(f"Set the GitHub App credentials first; see `{ctx.clean_prefix}fi setup`.")
        async with ctx.typing():
            try:
                missing = await gh.missing_labels(repo, labels_list)
            except GitHubError as e:
                return await ctx.send(f"Could not use `{repo}`: {e}")
            finally:
                await self.save_backoff()
        if missing:
            return await ctx.send(f"These labels do not exist in `{repo}`: {', '.join(missing)}. Create them first.")
        try:
            unprotected = await gh.branch_protected(repo)
        except GitHubError:
            unprotected = ["deletion", "non_fast_forward"]  # e.g. a GitHub Enterprise without rulesets
        finally:
            await self.save_backoff()
        if unprotected:
            # The App can't make rulesets without Administration write, which it shouldn't have.
            await ctx.send(
                f"Warning: nothing stops someone from deleting or force-pushing `{ATTACHMENT_BRANCH}` in `{repo}`, "
                "which would break every image in every issue. A repository admin can protect it with:\n"
                f"```\ngh api repos/{repo}/rulesets --method POST --input - <<'EOF'\n"
                f'{{"name": "{ATTACHMENT_BRANCH}", "target": "branch", "enforcement": "active", '
                f'"conditions": {{"ref_name": {{"include": ["refs/heads/{ATTACHMENT_BRANCH}"], "exclude": []}}}}, '
                '"rules": [{"type": "deletion"}, {"type": "non_fast_forward"}]}\nEOF\n```')
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                old = forums.get(str(forum.id), {})
                forums[str(forum.id)] = {"repo": repo, "labels": labels_list, "confirm": old.get("confirm", False),
                                         "close_after": old.get("close_after", 14),
                                         "relay": old.get("relay", "mentions"), "agents": old.get("agents", {}),
                                         "mod_channel": old.get("mod_channel"), "hold_words": old.get("hold_words", HOLD_WORDS),
                                         "cooldown": old.get("cooldown", 0), "min_age": old.get("min_age", 0),
                                         "role": old.get("role"), "test_hint": old.get("test_hint"),
                                         "status_tags": old.get("status_tags", False),
                                         "since": old.get("since", time.time()), "scanned": old.get("scanned", 0)}
            async with self.config.repos() as repos:
                repos.setdefault(repo, {"cursor": 0, "since": time.time()})
        await ctx.send(f"New posts in {forum.mention} will become issues in `{repo}`"
                       + (f" labelled {', '.join(labels_list)}." if labels_list else "."))

    @fi.command(name="remove")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_remove(self, ctx: commands.Context, forum: Union[discord.ForumChannel, int]) -> None:
        """Stop watching a forum. Its existing issue links are kept."""
        cid = str(getattr(forum, "id", forum))
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                removed = forums.pop(cid, None)
        await ctx.send("Stopped watching that forum." if removed else "That forum is not watched.")

    @fi.command(name="list")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_list(self, ctx: commands.Context) -> None:
        """Show watched forums."""
        forums = await self.config.guild(ctx.guild).forums()
        if not forums:
            return await ctx.send("No forums are watched.")
        lines = [f"<#{cid}> → `{f['repo']}`" + (f" ({', '.join(f['labels'])})" if f["labels"] else "")
                 + (", relays every reply" if f.get("relay") == "all" else
                    ", relays the poster's replies" if f.get("relay") == "poster" else "")
                 + (f", {f['cooldown']} minutes between a member's issues" if f.get("cooldown") else "")
                 + (f", accounts at least {f['min_age']} days old" if f.get("min_age") else "")
                 + (f", only <@&{f['role']}>" if f.get("role") else "")
                 + (", status tags" if f.get("status_tags") else "")
                 + (", how-to-test line set" if f.get("test_hint") else "")
                 + (f", poster confirms (closes after {f.get('close_after', 14)} quiet days)" if f.get("confirm") else "")
                 + (", agents " + ", ".join(f"{a} as {n}" if n else a for a, n in agents(f).items()) if f.get("agents") else "")
                 + (f", held comments go to <#{f['mod_channel']}>" if f.get("mod_channel") else "") for cid, f in forums.items()]
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    @fi.command(name="confirm")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_confirm(self, ctx: commands.Context, forum: discord.ForumChannel, enabled: bool,
                         close_after: Optional[commands.Range[int, 0, 365]] = None) -> None:
        """Let posters decide when their issue is resolved.

        Posters get a Resolved button, and can also send `@bot resolved`. Either closes the issue as
        completed. Moderators with Manage Threads can do it too. When a merged pull request closes the
        issue with "fixes #N", the issue is reopened until the poster confirms. Closing by hand stands.
        If the poster doesn't answer after a merge, they get a reminder halfway through `close_after`
        days and the issue closes at the end. 0 waits forever. Left out, it keeps its setting (14 at first).
        """
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["confirm"] = enabled
                if close_after is not None:
                    forums[str(forum.id)]["close_after"] = close_after
                close_after = forums[str(forum.id)].get("close_after", 14)
        wait = (f" If the poster goes quiet after a fix is merged, the issue closes after {close_after} days."
                if enabled and close_after else "")
        await ctx.send(f"Issues from {forum.mention} {'now wait' if enabled else 'no longer wait'} for the poster "
                       f"to confirm they're resolved. Posts announced from now on get the Resolved button.{wait}")

    @fi.command(name="relay")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_relay(self, ctx: commands.Context, forum: discord.ForumChannel, mode: str) -> None:
        """Choose which messages cross between a post and its issue: `mentions` (default), `poster` or `all`.

        `all`: every reply in the post goes to GitHub.
        `poster`: like `all`, except only the poster's replies go without a mention.
        In every mode, a GitHub comment comes back only when it mentions the App or comes from an agent,
        and only from the repo's owners, members and collaborators.
        In `poster` and `all`, once a pull request that says it fixes the issue ("Fixes #N") is open,
        replies go to the pull request, and its comments that mention the App come back too.
        """
        mode = mode.lower()
        if mode not in ("mentions", "poster", "all"):
            return await ctx.send("Mode must be `mentions`, `poster` or `all`.")
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["relay"] = mode
        await ctx.send(f"{forum.mention} now relays " + (
            "every reply, and comments that mention the App." if mode == "all" else
            "the poster's replies, other replies that mention the bot, and comments that mention the App."
            if mode == "poster" else "only messages that mention the bot or the App."))

    @fi.command(name="agent")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_agent(self, ctx: commands.Context, forum: discord.ForumChannel, *logins: str) -> None:
        """Always relay comments from these GitHub accounts to the post, like an AI agent's App.

        They come through on the issue and on linked pull requests, mention or not. Add `=Name` to show
        the account under another name in Discord: `[p]fi agent #bugs "my-agent[bot]=Support"`.
        Give no logins to clear the list.
        """
        names: Dict[str, str] = {}
        for item in logins:
            login, _, name = item.partition("=")
            if login.strip():
                names[login.strip().lower()] = name.strip()[:80]
        bad = [n for n in names if not LOGIN_RE.match(n)]
        if bad:
            return await ctx.send(f"Not GitHub logins: {', '.join(bad)}")
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["agents"] = names
        shown = ", ".join(f"`{a}` as **{md_text(n)}**" if n else f"`{a}`" for a, n in names.items())
        await ctx.send(f"Comments by {shown} always reach posts in {forum.mention}, unless they contain `{SKIP}`."
                       if names else f"No agent accounts for {forum.mention}.", allowed_mentions=discord.AllowedMentions.none())

    @fi.command(name="modchannel")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_modchannel(self, ctx: commands.Context, forum: discord.ForumChannel,
                            channel: Optional[discord.TextChannel] = None) -> None:
        """Where GitHub comments held back from a post go, so a moderator can read them. None just logs them."""
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["mod_channel"] = str(channel.id) if channel else None
        await ctx.send(f"Held comments for {forum.mention} go to {channel.mention}." if channel else
                       f"Held comments for {forum.mention} are only logged.")

    @fi.command(name="holdwords")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_holdwords(self, ctx: commands.Context, forum: discord.ForumChannel, *words: str) -> None:
        """Words that hold a GitHub comment back from a post. No words resets to `claude anthropic`; `none` turns it off.

        Whole words, any case. A held comment goes to the mod channel instead.
        """
        words = [w.strip().lower() for w in words if w.strip()]
        if "none" in words and words != ["none"]:
            return await ctx.send("Use `none` by itself to turn holding off.")
        chosen = [] if words == ["none"] else list(dict.fromkeys(words)) or HOLD_WORDS
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["hold_words"] = chosen
        await ctx.send(f"Comments for {forum.mention} saying {', '.join(f'`{w}`' for w in chosen)} are held back."
                       if chosen else f"Nothing is held back for {forum.mention}.",
                       allowed_mentions=discord.AllowedMentions.none())

    @fi.command(name="limits")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_limits(self, ctx: commands.Context, forum: discord.ForumChannel, cooldown: commands.Range[int, 0, 10080],
                        min_age: commands.Range[int, 0, 3650], role: Optional[discord.Role] = None) -> None:
        """Limit who can turn posts into issues, since each issue can start an agent run.

        `cooldown`: minutes a member waits between posts that become issues. `min_age`: days old a
        Discord account must be. 0 turns either off. `role`: only members with it; leave out for anyone.
        A post that doesn't pass stays in Discord, and the poster is told why.
        """
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)].update(cooldown=cooldown, min_age=min_age, role=str(role.id) if role else None)
        await ctx.send(f"Limits for {forum.mention} saved.")

    @fi.command(name="ignore")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_ignore(self, ctx: commands.Context, user: discord.User) -> None:
        """Ignore someone's new posts and replies in every watched forum. Run it again to stop."""
        async with self.lock:
            async with self.config.guild(ctx.guild).ignored() as ignored:
                if str(user.id) in ignored:
                    ignored.remove(str(user.id))
                    said = f"No longer ignoring {user.mention}."
                else:
                    ignored.append(str(user.id))
                    said = f"Ignoring {user.mention}'s new posts and replies."
        await ctx.send(said, allowed_mentions=discord.AllowedMentions.none())

    @fi.command(name="trust")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_trust(self, ctx: commands.Context, user: discord.User) -> None:
        """Trust someone's word in every watched forum. Run it again to stop.

        They can mark posts resolved or still broken like the poster, and what they say reaches GitHub marked
        `<!-- discord-trusted -->`, so an agent can take it as coming from the maintainers."""
        async with self.lock:
            async with self.config.guild(ctx.guild).trust() as trust:
                if str(user.id) in trust:
                    trust.remove(str(user.id))
                    said = f"No longer trusting {user.mention}."
                else:
                    trust.append(str(user.id))
                    said = f"Trusting {user.mention}. Their replies reach GitHub marked as trusted."
        await ctx.send(said, allowed_mentions=discord.AllowedMentions.none())

    @fi.command(name="statustags")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_statustags(self, ctx: commands.Context, forum: discord.ForumChannel, enabled: bool) -> None:
        """Tag each post with where its report stands. Uses the forum's tags with these names:
        Open, Needs info, Fix in progress, Fix ready, Resolved, Won't fix. Make the ones you want first.
        Needs info comes from an issue label like "needs info" or "needs more info"."""
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["status_tags"] = enabled
        if not enabled:
            return await ctx.send(f"Status tags off for {forum.mention}. Tags already on posts stay.")
        named = {squash(t.name): t for t in forum.available_tags}
        missing = [n for k, n in STATUS_TAGS.items() if not status_tag(k, named)]
        await ctx.send(f"Status tags on for {forum.mention}."
                       + (f" The forum has no tag for: {', '.join(missing)}. Add those tags to use them." if missing else ""))

    @fi.command(name="testhint")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_testhint(self, ctx: commands.Context, forum: discord.ForumChannel, *, text: str = "") -> None:
        """A line added to the notice when a fix merges, saying how to try it. No text removes it.

        It goes on the try-it message in a confirm forum, or on the resolved notice when a merge closed it.

        For a Red cog repo, something like: Run `[p]cog update` and `[p]reload mycog` to get it."""
        async with self.lock:
            async with self.config.guild(ctx.guild).forums() as forums:
                if str(forum.id) not in forums:
                    return await ctx.send("That forum is not watched.")
                forums[str(forum.id)]["test_hint"] = text[:500] or None
        await ctx.send("Saved." if text else "Removed.")

    @fi.command(name="retry")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_retry(self, ctx: commands.Context, thread: discord.Thread) -> None:
        """Try a post again: one the cog gave up on, one a limit refused, or one stuck after an uncertain create."""
        async with self.lock:
            p = (await self.config.guild(ctx.guild).posts()).get(str(thread.id))
        if p is None:
            return await ctx.send("That post isn't tracked. `fi link` attaches it to an issue.")
        scanned, at = p["attempted"] and not p["issue_number"], p.get("attempted_at")
        if scanned:
            gh = await self.github()
            if gh is None:
                return await ctx.send("The GitHub App isn't set up.")
            try:  # pages every issue on a big repo, so outside the lock
                issue = await gh.find_marked(p["repo"], issue_marker(p))
            except GitHubError as e:
                return await ctx.send(f"Couldn't check GitHub, so nothing changed: {e}")
        async with self.lock:
            every = await self.config.all_guilds()
            ignored = await self.config.guild(ctx.guild).ignored()
            async with self.config.guild(ctx.guild).posts() as posts:
                p = posts.get(str(thread.id))
                if p is None:
                    return await ctx.send("That post isn't tracked any more.")
                if p.get("creator_id") in ignored:  # the ignore list wins over a retry
                    return await ctx.send("That post's author is ignored. Run `fi ignore` on them again to stop "
                                          "ignoring them, then retry.")
                # The same create attempt as the scan looked for: an overlapping retry may have let a new one run.
                fresh = scanned and p["attempted"] and not p["issue_number"] and p.get("attempted_at") == at
                number = (issue["number"] if issue else 0) if fresh else p["issue_number"]
                # A post that followed a duplicate to its original may share it with others, as follow() allows.
                shared = not fresh and p.get("origin")
                other = number and not shared and self.follower(every, p["repo"], number, str(thread.id))
                if other:  # checked before p changes, since leaving this block saves it
                    return await ctx.send(f"<#{other}> follows that issue now, and both would get every comment.")
                if fresh:
                    if issue:
                        p["issue_number"], p["issue_url"] = issue["number"], issue["html_url"]
                    else:
                        p["attempted"] = False  # checked: no issue carries the marker, so creating one is safe
                for key in ("gave_up", "failures", "retired"):
                    p.pop(key, None)
                if p.get("blocked") is not None:
                    p["blocked"] = None  # a moderator letting it through skips the limits
                p["allowed"] = True  # including the cooldown check again right before the create
        self.enqueue(thread.id)
        await ctx.send(f"Retrying {thread.mention}.")

    @staticmethod
    def follower(every: dict, repo: str, number: int, thread_id: str) -> Optional[str]:
        """Another live post, in any server, that follows this issue: the sweep relays its comments to each one.
        A post in a forum fi remove dropped isn't synced, so it doesn't count."""
        return next((t for g in every.values() for t, q in g.get("posts", {}).items()
                     if t != thread_id and not q.get("gave_up") and q.get("forum_id") in g.get("forums", {})
                     and q.get("repo", "").lower() == repo.lower()
                     and q.get("issue_number") == number), None)

    @fi.command(name="link")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_link(self, ctx: commands.Context, thread: discord.Thread, issue_ref: str) -> None:
        """Attach a post to an existing issue, as `owner/repo#123` or the issue's URL.

        Works for posts from before the forum was watched. Messages already in the post, the opening one
        included, are copied to the issue."""
        forum = (await self.config.guild(ctx.guild).forums()).get(str(thread.parent_id))
        if forum is None:
            return await ctx.send("That post isn't in a watched forum.")
        ref = re.fullmatch(r"(?:https://[^/]+/)?([\w.-]+/[\w.-]+)(?:#|/issues/)(\d+)/?", issue_ref.strip())
        gh = await self.github()
        if ref is None or gh is None:
            return await ctx.send("Give the issue as `owner/repo#123` or its URL." if gh else "The GitHub App isn't set up.")
        try:
            issue = await gh.issue(ref[1], int(ref[2]))
        except GitHubError as e:
            return await ctx.send(f"Couldn't read that issue: {e}")
        if issue.get("pull_request"):
            return await ctx.send("That's a pull request. Link the issue it fixes.")
        try:
            creator = str((await thread.fetch_message(thread.id)).author.id)
        except discord.NotFound:
            creator = str(thread.owner_id) if thread.owner_id else None
        p = {"guild_id": str(ctx.guild.id), "forum_id": str(thread.parent_id), "thread_id": str(thread.id),
             "title": thread.name, "repo": issue["repository_url"].split("/repos/", 1)[1], "labels": [],
             "creator_id": creator, "body": "", "loaded": True, "attempted": True, "issue_number": issue["number"],
             "issue_url": issue["html_url"], "announced": False, "linked": True, "blocked": None,
             # An issue that's already closed doesn't send a resolved notice for that closure.
             "notified_closures": [issue["closed_at"]] if issue.get("closed_at") else [], "resolution": None,
             "cursor": "", "to_github": [], "to_discord": []}
        self.catch_up(p, thread)
        # Where the post's old issue is now: one transferred while the post wasn't synced is still the same issue.
        old = (await self.config.guild(ctx.guild).posts()).get(str(thread.id)) or {}
        at = now = (old.get("repo"), old.get("issue_number"))
        renamed = False  # a renamed repo keeps its PRs, so comments sent to them are found under the new name
        if at[1] and (at[0].lower(), at[1]) != (p["repo"].lower(), p["issue_number"]):
            try:
                o = await gh.issue(*at)
                to = (o["repository_url"].split("/repos/", 1)[1], o["number"])
                renamed = to[0].lower() != at[0].lower() and await gh.renamed(at[0])
                now = to
            except GitHubError:
                pass  # can't tell, so it counts as another issue
        async with self.lock:
            posts = await self.config.guild(ctx.guild).posts()
            if str(thread.id) in posts and not posts[str(thread.id)].get("gave_up"):
                # An unlinked one is replaced whole below, so nothing of its old issue carries over.
                return await ctx.send("That post is already tracked. Use `fi unlink` first, or `fi retry` to resume it.")
            other = self.follower(await self.config.all_guilds(), p["repo"], p["issue_number"], str(thread.id))
            if other:
                return await ctx.send(f"<#{other}> already follows that issue, and both would get every comment.")
            was = posts.get(str(thread.id))
            if was and (was["repo"], was["issue_number"]) == at and \
                    (now[0].lower(), now[1]) == (p["repo"].lower(), p["issue_number"]):
                # Linked again to the same issue: what it has isn't copied twice. Pending edits to sent comments
                # carry on, with held text, which sync_edit renders again itself, and the issues it looks in.
                self.drop_stale(was)
                if (at[0].lower(), at[1]) != (p["repo"].lower(), p["issue_number"]) and not renamed:  # as relocate()
                    was["followed"] = was.get("followed", []) + [[at[0], x] for x in was.pop("sent_to", []) if x != at[1]]
                p.update({k: was[k] for k in ("relayed", "edits", "held", "authors", "followed", "sent_to", "origin")
                          if k in was})
                # A post that opened this issue has its opening message in the body already, and edits keep going there.
                p["linked"] = bool(was.get("linked"))
                self.catch_up(p, thread)
            await self.baseline(gh, p)  # sets an unwatched repo's cursor; a linked PR's comments from before stay out
            await self.config.guild(ctx.guild).posts.set_raw(str(thread.id), value=p)
        self.enqueue(thread.id)
        await ctx.send(f"{thread.mention} now follows <{issue['html_url']}>. Copying the post's messages to it.")

    @staticmethod
    def drop_stale(p: dict) -> None:
        """For a post that wasn't syncing: its queued text was rendered before, and edits and deletes since weren't
        recorded, so it isn't reused. Its messages leave relayed, and catch-up renders them again from Discord."""
        queued = {i for b in p.get("to_github", []) for i in re.findall(r"discord-message:(\d+)", b.rsplit("\n", 1)[-1])}
        p["to_github"] = []
        p["relayed"] = [i for i in p.get("relayed", []) if i not in queued]
        p["edits"] = {k: v for k, v in p.get("edits", {}).items() if k not in queued}

    @staticmethod
    def catch_up(p: dict, thread: discord.Thread) -> None:
        """Has the next scan read the post from the start and send every message not on GitHub yet, whatever the
        relay mode. A linked post's opening message too, since someone else wrote its issue."""
        p["cursor"] = str(thread.id - 1 if p.get("linked") else thread.id)
        if (thread.last_message_id or 0) > int(p["cursor"]):
            p["catchup"] = str(thread.last_message_id)
        else:  # nothing past the cursor, so no scan would run to clear the mark, and the post could never retire
            p.pop("catchup", None)

    @fi.command(name="reopen")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_reopen(self, ctx: commands.Context, thread: discord.Thread) -> None:
        """Reopen a post's issue on GitHub and resume syncing it, given up on or unlinked included.

        Messages in the post that aren't on GitHub yet are copied to the issue."""
        async with self.lock:
            every = await self.config.all_guilds()
        p = every.get(ctx.guild.id, {}).get("posts", {}).get(str(thread.id))
        if not p or not p.get("issue_number"):
            return await ctx.send("That post has no issue. `fi link` attaches one, `fi retry` sends a stuck post.")
        gh = await self.github()
        if gh is None:
            return await ctx.send("The GitHub App isn't set up.")
        try:
            issue = await gh.issue(p["repo"], p["issue_number"])
        except GitHubError as e:
            return await ctx.send(f"Couldn't read the issue, so nothing changed: {e}")
        # Where it is now: issue() follows a transfer or rename, and the next poll moves the post there too.
        repo, n = issue["repository_url"].split("/repos/", 1)[1], issue["number"]
        closed = issue.get("state") == "closed"
        async with self.lock:
            # Read again under the lock, which fi link and fi retry hold too, so two of them can't both pass.
            every = await self.config.all_guilds()
            cur = every.get(ctx.guild.id, {}).get("posts", {}).get(str(thread.id))
            if not cur:
                return await ctx.send("That post isn't tracked any more.")
            if (cur["repo"], cur.get("issue_number")) != (p["repo"], p["issue_number"]):
                return await ctx.send("That post's issue changed while I looked it up, so nothing changed. Run it again.")
            forum = every[ctx.guild.id].get("forums", {}).get(cur["forum_id"])
            if forum is None:  # the worker skips posts in a forum fi remove dropped, so the reopen would never run
                return await ctx.send("That post's forum isn't watched any more, so nothing changed. "
                                      "Add it again with `fi add`, then reopen.")
            # As in fi retry: a post following a duplicate's original may share it. Where the post still points
            # counts too: another post enabled for the same moved issue hasn't been moved by the worker yet.
            other = not cur.get("origin") and (self.follower(every, repo, n, str(thread.id)) or
                                               self.follower(every, cur["repo"], cur["issue_number"], str(thread.id)))
            if other:
                return await ctx.send(f"<#{other}> follows that issue now, and both would get every comment.")
            if (repo.lower(), n) != (cur["repo"].lower(), cur["issue_number"]):
                # Moved now, as the worker would, so a fi link meanwhile finds this post where the issue is.
                try:
                    await self.relocate(gh, cur, forum, repo, issue)
                except GitHubError as e:
                    return await ctx.send(f"Couldn't follow the issue to where it moved, so nothing changed: {e}")
            async with self.config.guild(ctx.guild).posts() as posts:
                p = posts[str(thread.id)]
                if p.get("gave_up"):
                    self.drop_stale(p)
                # A close still owed (a press whose comment failed, a timed-out wait, a confirm reopen that
                # starts a new wait) would undo the reopen, and the resolved notice is for a closure being undone.
                p["resolution"] = None  # kept as a key: process() reads it directly
                for key in ("gave_up", "failures", "retired", "resolve", "waiting", "offers", "reopening", "reopen_note"):
                    p.pop(key, None)
                if closed:  # to_github reopens it and comments, retrying until both land, as for Still broken
                    # Handled: process() runs first, and must neither follow a duplicate closure (which would drop
                    # the reopen) nor send a resolved notice for a closure being undone.
                    if issue["closed_at"] not in p["notified_closures"]:
                        p["notified_closures"].append(issue["closed_at"])
                    p["reopen"] = {"id": str(ctx.message.id), "url": message_url(p, thread.id), "mod": True,
                                   "name": ctx.author.name, "user": str(ctx.author.id), "closed_at": issue["closed_at"]}
                self.catch_up(p, thread)
        self.enqueue(thread.id)
        await ctx.send(f"{'Reopening' if closed else 'It is already open:'} <{issue['html_url']}>. Resumed "
                       f"{thread.mention}, and copying the post's messages that aren't on GitHub yet.")

    @fi.command(name="unlink")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def fi_unlink(self, ctx: commands.Context, thread: discord.Thread) -> None:
        """Stop syncing a post with its issue. Both stay as they are; `fi retry` picks it back up."""
        async with self.lock:
            async with self.config.guild(ctx.guild).posts() as posts:
                if str(thread.id) not in posts:
                    return await ctx.send("That post isn't tracked.")
                posts[str(thread.id)]["gave_up"] = True  # kept, so the post is never turned into a new issue
        await ctx.send(f"Stopped syncing {thread.mention}.")

    @fi.command(name="setup")
    async def fi_setup(self, ctx: commands.Context) -> None:
        """How to connect a GitHub App."""
        p = ctx.clean_prefix
        await ctx.send(
            "1. Register a GitHub App (no webhook) with repository permissions **Issues: read & write**, **Pull requests: read & write**, "
            "**Contents: read & write** and **Metadata: read**, and install it on each destination repository.\n"
            f"2. In a DM with the bot, the owner runs `{p}fi app <APP_ID>` with the App's private key `.pem` attached. "
            f"GitHub Enterprise: also run `{p}set api {TOKEN_SERVICE} api_base https://HOST/api/v3`.\n"
            f"3. Here, run `{p}fi add #forum owner/repo [labels...]`.")

    @fi.command(name="interval")
    @commands.is_owner()
    async def fi_interval(self, ctx: commands.Context, seconds: commands.Range[int, 10, 86400]) -> None:
        """Set how often pending work and linked issues are checked (all servers)."""
        await self.config.poll_interval.set(seconds)
        await ctx.send(f"Polling every {seconds} seconds from the next cycle.")

