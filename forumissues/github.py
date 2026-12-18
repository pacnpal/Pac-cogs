"""Minimal GitHub App REST client: installation tokens, issues, comments, attachment uploads."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import email.utils
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import urlsplit

import logging

import aiohttp
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

log = logging.getLogger("red.pac-cogs.forumissues")

API_VERSION = "2022-11-28"  # supported by GitHub until March 10, 2028
ATTACHMENT_BRANCH = "discord-attachments"
ATTACHMENT_README = "Attachments copied from Discord forum posts by the ForumIssues cog.\n"
# READMEs of branches this cog adopts: its own, and the one its predecessor (the ThrillWiki bot) wrote
# with the same path layout. Renaming such a branch would break every image link in existing issues.
OWN_READMES = (ATTACHMENT_README, "Attachments copied from Discord forum posts by the ThrillWiki bot.\n")
# Images up to this size go on the branch, where they render inline in issues. The Contents API
# base64s the whole file into one JSON body, so anything bigger, and every other file, goes to a
# release asset instead, streamed from Discord.
MAX_ATTACHMENT_BYTES = 10 << 20
MAX_RELEASE_ASSETS = 1000  # per release; the cog rolls over to discord-attachments-2 and so on
MAX_CACHE_BYTES = 32 << 20  # conditional-read cache, by response size on the wire
MAX_CACHE_ENTRIES = 2000
RELEASE_BODY = "Attachments copied from Discord forum posts by the ForumIssues cog. Don't delete these assets: issues link to them.\n"

_HINTS = {
    0: "transport failed; the request outcome may be unknown",
    -1: "requests paused by a GitHub rate-limit backoff",
    401: "check the GitHub App ID and private key",
    403: "check the App's Issues, Pull requests and Contents write permissions and rate limits",
    404: "check the repository name and that the GitHub App is installed on it",
    301: "the issue or repository moved",
    409: "the repository is empty; push an initial commit so attachments can be stored",
    410: "check repository Issues are enabled",
    422: "check configured labels and issue validation limits",
    429: "rate limited; waiting for Retry-After or rate-limit reset",
}


class GitHubError(Exception):
    """status 0: sent, outcome unknown. -1: never sent. Otherwise the HTTP status.
    location: where a 301 points, for a transferred issue or a renamed repository."""

    def __init__(self, status: int, detail: str = "", location: str = "", where: str = ""):
        self.status = status
        self.location = location
        hint = _HINTS.get(status, "request failed; retrying on the next poll")
        # where is the method and API path (no query, headers or body), so a log says which call failed.
        on = f" on {where}" if where else ""
        super().__init__(detail or (f"GitHub HTTP {status}{on}: {hint}" if status > 0 else f"GitHub {hint}"))

    @property
    def rejected(self) -> bool:
        """True when GitHub definitely did not act on the request, so retrying cannot duplicate it."""
        return self.status == -1 or (400 <= self.status < 500 and self.status != 408)


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_key(text: str) -> rsa.RSAPrivateKey:
    """The App's PEM key; settings that cannot hold newlines may carry them as a literal \\n."""
    try:
        key = serialization.load_pem_private_key(text.replace("\\n", "\n").encode(), None)
    except (ValueError, TypeError):
        key = None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("private_key is not the GitHub App's PEM RSA private key")
    return key


def neutralize(text: str) -> str:
    """Break GitHub @mention and #N reference syntax in copied Discord text, so it never pings
    anyone or puts a cross-reference on some other issue's timeline. URL anchors stay intact."""
    return re.sub(r"(?<![\w/&#])#(?=\d)", "#\u200b", text.replace("@", "@\u200b"))


def valid_url(url: Any) -> bool:
    return isinstance(url, str) and url.startswith("https://") and "@" not in url.split("/")[2]


def closes(text: str, repo: str, number: int) -> bool:
    """Whether text uses one of GitHub's closing keywords on this issue: "fixes #N", "closes owner/repo#N"
    or a full issue link."""
    target = rf"(?:#|{re.escape(repo)}#|https?://\S+?/{re.escape(repo)}/issues/){number}(?!\d)"
    return re.search(rf"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+{target}", text or "", re.I) is not None


def linked(events: List[dict], repo: str, number: int) -> Tuple[Dict[int, bool], bool]:
    """From an issue's timeline: {number: is_open} for pull requests in repo that say they fix it, and
    whether its latest close came from a commit or merged PR using "fixes #N" syntax. A PR that only
    mentions the issue ("related to #N") doesn't count, so it can't take over the conversation."""
    prs: Dict[int, bool] = {}
    by_commit = False
    for e in events:
        if e.get("event") == "cross-referenced":
            src = (e.get("source") or {}).get("issue") or {}
            if "pull_request" in src and f"/{repo.lower()}/pull/" in (src.get("html_url") or "").lower() \
                    and closes(f"{src.get('title') or ''}\n{src.get('body') or ''}", repo, number):
                prs[int(src["number"])] = src.get("state") == "open"
        elif e.get("event") == "closed":
            by_commit = bool(e.get("commit_id"))
    return prs, by_commit


class GitHubApp:
    def __init__(self, session: aiohttp.ClientSession, app_id: str, key: rsa.RSAPrivateKey, base: str):
        self.session = session
        self.app_id = app_id
        self.key = key
        self.base = base.rstrip("/")
        self.blocked_until = 0.0
        self.slug: Optional[str] = None
        self._installations: Dict[str, int] = {}
        self._tokens: Dict[str, Tuple[str, float]] = {}
        self._branch_ready: Set[str] = set()
        self._releases: Dict[str, dict] = {}
        # Last ETag and body per URL, for issue and timeline reads. A 304 doesn't count against the rate limit.
        self._etags: Dict[str, Tuple[str, Any, int]] = {}
        self._cache_bytes = 0
        # GitHub's clock minus ours, from the last response's Date header. Date is stamped before the response
        # leaves, so this runs a little behind GitHub, never ahead. None until the first response.
        self.skew: Optional[float] = None

    def _jwt(self) -> str:
        now = int(time.time())
        # iss is the App ID or Client ID; GitHub accepts either as a string.
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.app_id}, self.key, algorithm="RS256")

    def _uncache(self, key: str) -> None:
        old = self._etags.pop(key, None)
        if old:
            self._cache_bytes -= old[2]

    async def _do(self, method: str, path: str, bearer: str, body: Any = None,
                  params: Optional[dict] = None, repo: str = "", url: str = "", data: Any = None,
                  extra: Optional[Dict[str, str]] = None, cache: bool = False) -> Any:
        """One API call. url replaces base + path; data is a raw body (an upload) instead of JSON.
        cache makes a GET conditional on the last response's ETag, and answers a 304 from that copy."""
        if time.time() < self.blocked_until:
            raise GitHubError(-1)
        headers = {
            "Authorization": "Bearer " + bearer,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "pac-cogs-forumissues",
            **(extra or {}),
        }
        key = f"{url or self.base + path}?{sorted((params or {}).items())}" if cache and method == "GET" else ""
        cached = self._etags.get(key) if key else None  # held, so an eviction mid-request can't lose the 304's copy
        if cached:
            headers["If-None-Match"] = cached[0]
        try:
            # A 10 MiB upload is ~13 MB of base64, too much for the session's 15s on a slow uplink.
            # A streamed asset only has to keep moving.
            timeout = (aiohttp.ClientTimeout(total=None, sock_read=300) if data is not None else
                       aiohttp.ClientTimeout(total=300) if method == "PUT" else self.session.timeout)
            async with self.session.request(method, url or self.base + path, json=body, data=data, params=params,
                                            headers=headers, allow_redirects=False, timeout=timeout) as r:
                try:
                    self.skew = email.utils.parsedate_to_datetime(r.headers["Date"]).timestamp() - time.time()
                except (KeyError, TypeError, ValueError):
                    pass
                if r.status == 304 and cached:
                    return copy.deepcopy(cached[1])
                # Never log response bodies: they can hold user content or credentials.
                if not 200 <= r.status < 300:
                    if r.status == 401:
                        self._tokens.pop(repo, None)
                    # A 403 is a rate limit only when GitHub says so; otherwise it's a permission
                    # problem in one repo and must not pause requests for the others. A secondary
                    # limit can come with neither header, so the message is checked too (not logged).
                    limited = r.headers.get("Retry-After") or r.headers.get("X-RateLimit-Remaining") == "0"
                    if r.status == 403 and not limited:
                        limited = "rate limit" in (await r.text(errors="replace")).lower()
                    if r.status == 429 or r.status >= 500 or (r.status == 403 and limited):
                        self._backoff(r.headers)
                    where = f"{method} {urlsplit(url).path if url else path}" if (url or path) else method
                    raise GitHubError(r.status, location=r.headers.get("Location", "") if r.status in (301, 308) else "",
                                      where=where)
                if r.status == 204:
                    return None
                out = await r.json(content_type=None)
                if key and r.headers.get("ETag"):
                    # aiohttp keeps the body, so this doesn't read it again. It can still suspend, so it runs
                    # before the uncache: an overlapping GET's store in between would go uncounted.
                    size = len(await r.read())
                    self._uncache(key)
                    # ponytail: copies on store and hit, since callers may change what they get. Drop the
                    # copies if a profile shows them; it means every caller treating responses as read-only.
                    self._etags[key] =(r.headers["ETag"], copy.deepcopy(out), size)
                    self._cache_bytes += size
                    # The wire size stands in for memory, which runs a few times higher once parsed.
                    # Evicts at random. Every poll reads the same keys in the same order, so past the cap, oldest
                    # first (or LRU) drops each entry just before its next read and nothing hits. Random keeps
                    # about cap / working set of them hitting.
                    # ponytail: raise the caps if hit rates matter past a few thousand open posts.
                    while len(self._etags) > MAX_CACHE_ENTRIES or self._cache_bytes > MAX_CACHE_BYTES:
                        self._uncache(random.choice([k for k in self._etags if k != key] or [key]))
                return out
        except GitHubError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise GitHubError(0) from None

    def _backoff(self, headers: Any) -> None:
        until = time.time() + 60
        retry = headers.get("Retry-After", "")
        try:
            until = time.time() + max(float(retry), 0)
        except ValueError:
            try:
                until = email.utils.parsedate_to_datetime(retry).timestamp()
            except (TypeError, ValueError):
                pass
        reset = headers.get("X-RateLimit-Reset", "")
        if headers.get("X-RateLimit-Remaining") == "0" and reset.isdigit():
            until = max(until, float(reset))
        self.blocked_until = max(self.blocked_until, until)

    async def app_slug(self) -> str:
        """The App's handle: people mention it as @slug, its comments are by slug[bot]."""
        if not self.slug:
            app = await self._do("GET", "/app", self._jwt())
            if not app or not app.get("slug"):
                raise GitHubError(0, "GitHub returned no App slug")
            self.slug = app["slug"]
        return self.slug

    async def token(self, repo: str) -> str:
        """A token scoped to one repository, reused until shortly before its one-hour expiry."""
        cached = self._tokens.get(repo)
        if cached and cached[1] - time.time() > 300:
            return cached[0]
        bearer = self._jwt()
        if repo not in self._installations:
            inst = await self._do("GET", f"/repos/{repo}/installation", bearer)
            self._installations[repo] = int(inst["id"])
        try:
            t = await self._do("POST", f"/app/installations/{self._installations[repo]}/access_tokens",
                               bearer, {"repositories": [repo.split("/", 1)[1]]})
        except GitHubError as e:
            if e.status == 404:
                self._installations.pop(repo, None)  # the App was reinstalled; look it up again
            raise
        if not t or not t.get("token"):
            raise GitHubError(0, "GitHub returned no installation token")
        self._tokens[repo] = (t["token"], parse_time(t["expires_at"]).timestamp())
        return t["token"]

    async def request(self, repo: str, method: str, path: str, body: Any = None,
                      params: Optional[dict] = None, cache: bool = False) -> Any:
        return await self._do(method, f"/repos/{repo}{path}", await self.token(repo), body, params, repo, cache=cache)

    async def pages(self, repo: str, path: str, params: Optional[dict] = None,
                    cache: bool = False) -> AsyncIterator[List[dict]]:
        page = 1
        while True:
            items = await self.request(repo, "GET", path, params={**(params or {}), "per_page": 100, "page": page},
                                       cache=cache)
            yield items
            if len(items) < 100:
                return
            page += 1

    async def missing_labels(self, repo: str, labels: List[str]) -> List[str]:
        """Checks App access and Issues; returns configured labels the repository lacks."""
        await self.app_slug()
        info = await self.request(repo, "GET", "")
        if not info.get("has_issues"):
            raise GitHubError(410, f"{repo} has Issues disabled")
        available: Set[str] = set()
        async for page in self.pages(repo, "/labels"):
            available.update(label["name"].lower() for label in page)
        return [label for label in labels if label.lower() not in available]

    async def find_marked(self, repo: str, marker: str) -> Optional[dict]:
        """Scans issues directly rather than GitHub search's eventually consistent index."""
        found = None
        async for page in self.pages(repo, "/issues", {"state": "all", "sort": "created", "direction": "desc"}):
            for issue in page:
                if not issue.get("pull_request") and (issue.get("body") or "").endswith("\n\n" + marker):
                    if found:
                        raise GitHubError(0, f"multiple issues in {repo} carry {marker}; repair the mapping manually")
                    found = issue
        return found

    async def issue(self, repo: str, number: int) -> dict:
        """The issue, followed to wherever it went if it was transferred or its repository renamed.
        A moved issue's repository_url and number differ from what was asked for."""
        try:
            issue = await self.request(repo, "GET", f"/issues/{number}", cache=True)
        except GitHubError as e:
            if e.status not in (301, 308):
                raise
            issue = await self.moved(repo, f"/repos/{repo}/issues/{number}")
        if int(issue.get("number") or 0) <= 0 or not valid_url(issue.get("html_url")) \
                or "/repos/" not in (issue.get("repository_url") or ""):
            raise GitHubError(0, "GitHub returned an invalid issue")
        return issue

    async def _follow(self, path: str, bearer: str) -> Any:
        """GET, following up to three redirects that stay on this GitHub's API host."""
        url = self.base + path
        for _ in range(3):
            try:
                return await self._do("GET", "", bearer, url=url)
            except GitHubError as e:
                if not e.location:
                    raise
                if urlsplit(e.location).scheme != "https" or urlsplit(e.location).netloc != urlsplit(self.base).netloc:
                    raise GitHubError(301, "GitHub redirected off its API host; not following") from None
                url = e.location
        raise GitHubError(301, "GitHub redirected too many times")

    async def moved(self, repo: str, path: str) -> Any:
        """Reads path after repo was renamed or the issue transferred within the same installation. The
        per-repo token can't reach another repository, so this mints a one-off one for the installation."""
        return await self._follow(path, await self.wide_token(repo))

    async def wide_token(self, repo: str) -> str:
        """A one-off token for repo's whole installation, for reads that reach into its other repositories."""
        bearer = self._jwt()
        inst = await self._follow(f"/repos/{repo}/installation", bearer)
        t = await self._do("POST", f"/app/installations/{int(inst['id'])}/access_tokens", bearer)
        if not t or not t.get("token"):
            raise GitHubError(0, "GitHub returned no installation token")
        return t["token"]

    async def renamed(self, repo: str) -> bool:
        """True when repo now redirects, which a rename does and an issue transfer doesn't."""
        try:
            await self.request(repo, "GET", "")
        except GitHubError as e:
            if e.status in (301, 308):
                return True
            raise
        return False

    async def find_comment(self, repo: str, numbers: List[int], marker: str) -> Optional[dict]:
        """The App's own comment on any of these issues or PRs whose last line holds marker. A batch of Discord
        messages relayed as one comment carries all of their markers there. Markers are public, so anyone
        could copy one onto a comment to have edits and deletes go there."""
        me = f"{await self.app_slug()}[bot]".lower()
        for n in numbers:
            async for page in self.pages(repo, f"/issues/{n}/comments"):
                for c in page:
                    if ((c.get("user") or {}).get("login") or "").lower() == me \
                            and marker in (c.get("body") or "").rsplit("\n", 1)[-1]:
                        return c
        return None

    async def _ensure_branch(self, repo: str) -> None:
        """Attachments live on an orphan branch: no default-branch history, no workflows to run."""
        if repo in self._branch_ready:
            return
        try:
            await self.request(repo, "GET", f"/git/ref/heads/{ATTACHMENT_BRANCH}")
        except GitHubError as e:
            if e.status != 404:
                raise
            tree = await self.request(repo, "POST", "/git/trees", {"tree": [
                {"path": "README.md", "mode": "100644", "type": "blob", "content": ATTACHMENT_README}]})
            commit = await self.request(repo, "POST", "/git/commits", {
                "message": "Store Discord forum attachments", "tree": tree["sha"], "parents": []})
            await self.request(repo, "POST", "/git/refs", {"ref": "refs/heads/" + ATTACHMENT_BRANCH, "sha": commit["sha"]})
            # Expected once per repo. Any later time means someone deleted the branch and every image
            # link in older issues is broken; `fi add` warns when the branch isn't protected.
            log.warning("created the %s branch in %s", ATTACHMENT_BRANCH, repo)
        else:
            # Never commit onto someone else's branch: it could carry workflows that uploads would run.
            try:
                readme = await self.request(repo, "GET", "/contents/README.md", params={"ref": ATTACHMENT_BRANCH})
                content = base64.b64decode(readme.get("content", "")).decode(errors="replace")
            except GitHubError as e:
                if e.status != 404:
                    raise
                content = ""
            if content not in OWN_READMES:
                raise GitHubError(0, f"{repo} branch {ATTACHMENT_BRANCH} exists but was not created by this cog; rename it")
        self._branch_ready.add(repo)

    async def upload(self, repo: str, path: str, data: bytes) -> str:
        """Stores a file at a deterministic path, so a retry after a lost response reuses it."""
        await self._ensure_branch(repo)
        try:
            url = (await self.request(repo, "GET", "/contents/" + path, params={"ref": ATTACHMENT_BRANCH}))["html_url"]
        except GitHubError as e:
            if e.status != 404:
                raise
            created = await self.request(repo, "PUT", "/contents/" + path, {
                "message": "Store Discord attachment " + path,
                "content": base64.b64encode(data).decode(), "branch": ATTACHMENT_BRANCH})
            url = created["content"]["html_url"]
        if not valid_url(url):
            raise GitHubError(0, "GitHub returned an invalid attachment URL")
        return url + "?raw=true"

    async def _release(self, repo: str, refresh: bool = False) -> dict:
        """The release that holds this repo's attachment assets, with its asset names and links.
        Rolls over to discord-attachments-2 and on when one fills up."""
        rel = self._releases.get(repo)
        if rel and rel["count"] < MAX_RELEASE_ASSETS and not refresh:
            return rel
        await self._ensure_branch(repo)
        i = rel["index"] + (0 if refresh else 1) if rel else 1
        while True:
            tag = ATTACHMENT_BRANCH if i == 1 else f"{ATTACHMENT_BRANCH}-{i}"
            try:
                found = await self.request(repo, "GET", f"/releases/tags/{tag}")
            except GitHubError as e:
                if e.status != 404:
                    raise
                # The tag points at the orphan branch, which has no workflows for the tag push to run.
                found = await self.request(repo, "POST", "/releases", {
                    "tag_name": tag, "target_commitish": ATTACHMENT_BRANCH, "name": "Discord attachments",
                    "body": RELEASE_BODY, "make_latest": "false"})
                assets: Dict[str, Tuple[str, int, int]] = {}
            else:
                if (found.get("body") or "").replace("\r\n", "\n") != RELEASE_BODY:
                    raise GitHubError(0, f"{repo} has a release tagged {tag} that this cog didn't make; rename it")
                assets = {}
                async for page in self.pages(repo, f"/releases/{found['id']}/assets"):
                    for a in page:
                        # A failed upload can leave an empty asset in state "starter"; it's no copy, so its
                        # size is kept as -1 and upload_asset replaces it.
                        done = a.get("state", "uploaded") == "uploaded"
                        assets[a["name"]] = (a.get("browser_download_url"), a.get("size", 0) if done else -1, a["id"])
            count = len(assets)
            if count < MAX_RELEASE_ASSETS or refresh:
                upload = (found.get("upload_url") or "").split("{", 1)[0]
                # The upload carries the repo token, so it only goes to this GitHub's own hosts.
                api = urlsplit(self.base).hostname or ""
                if not valid_url(upload) or urlsplit(upload).hostname not in (api, api.replace("api.", "uploads.", 1)):
                    raise GitHubError(0, "GitHub returned an unexpected release upload URL")
                rel = {"index": i, "tag": tag, "upload": upload, "assets": assets, "count": count}
                self._releases[repo] = rel
                return rel
            i += 1

    async def upload_asset(self, repo: str, name: str, size: int, content_type: str,
                           src: Union[str, bytes]) -> Tuple[str, str]:
        """Uploads src into a release asset: bytes as they are, or the file at a Discord attachment URL
        streamed without holding it in memory. Returns the asset's link and its release tag. A retry finds
        the earlier upload by name.
        ponytail: a retry that lands after a rollover can upload once more into the new release."""
        rel = await self._release(repo)
        link, got, stale = rel["assets"].get(name, (None, None, None))
        if got == size:
            return link, rel["tag"]
        if stale:  # a failed or short upload; GitHub wants it gone before the name is used again
            try:
                await self.request(repo, "DELETE", f"/releases/assets/{stale}")
            except GitHubError as e:
                if e.status != 404:  # 404: an earlier delete went through and only its answer was lost
                    raise
            del rel["assets"][name]
            rel["count"] -= 1
        token = await self.token(repo)
        try:
            async with contextlib.AsyncExitStack() as stack:
                body = src
                if isinstance(src, str):
                    d = await stack.enter_async_context(
                        self.session.get(src, timeout=aiohttp.ClientTimeout(total=None, sock_read=300)))
                    if d.status != 200:
                        raise GitHubError(0, f"could not download the Discord attachment (HTTP {d.status})")
                    body = d.content
                asset = await self._do("POST", "", token, params={"name": name}, repo=repo, url=rel["upload"],
                                       data=body, extra={"Content-Type": content_type or "application/octet-stream",
                                                         "Content-Length": str(size)})
        except aiohttp.ClientError:
            raise GitHubError(0, "could not download the Discord attachment") from None
        except GitHubError as e:
            if e.status != 422:  # 422: the name is taken, most likely by an upload whose response was lost
                raise
            rel = await self._release(repo, refresh=True)
            link, got, _ = rel["assets"].get(name, (None, None, None))
            if got != size:
                raise  # whatever holds the name is in rel["assets"] now; the retry replaces it
            return link, rel["tag"]
        link = (asset or {}).get("browser_download_url")
        if not valid_url(link):
            raise GitHubError(0, "GitHub returned an invalid asset URL")
        rel["assets"][name] = (link, size, asset.get("id"))
        rel["count"] += 1
        return link, rel["tag"]

    async def branch_protected(self, repo: str) -> List[str]:
        """Which of the rules that keep attachment links alive are missing on the branch."""
        rules = {rule.get("type") for rule in await self.request(repo, "GET", f"/rules/branches/{ATTACHMENT_BRANCH}")}
        return [t for t in ("deletion", "non_fast_forward") if t not in rules]

    async def closing_comment(self, repo: str, issue: dict, closed_at: datetime) -> str:
        """The comment the closer posted with the closure, as "Close with comment" does."""
        closer = (issue.get("closed_by") or {}).get("login")
        if not closer:
            return ""
        found = ""
        # since filters by update time, so older comments edited recently can fill several pages.
        async for page in self.pages(repo, f"/issues/{issue['number']}/comments",
                                     {"since": iso(closed_at - timedelta(minutes=1))}):
            for c in page:
                # ponytail: closer + one-minute window; read the timeline API if this ever misattributes.
                if c["user"]["login"] == closer and abs(parse_time(c["created_at"]) - closed_at) <= timedelta(minutes=1):
                    found = c.get("body") or ""
        return found

    async def timeline(self, repo: str, number: int) -> List[dict]:
        out: List[dict] = []
        async for page in self.pages(repo, f"/issues/{number}/timeline", cache=True):
            out.extend(page)
        return out

    async def comments_since(self, repo: str, since: datetime) -> List[dict]:
        out: List[dict] = []
        # Cached: since only moves when a comment arrives, so a quiet repo's quick polls get free 304s.
        async for page in self.pages(repo, "/issues/comments", {"sort": "created", "direction": "asc", "since": iso(since)},
                                     cache=True):
            out.extend(page)
        return out

    async def comment(self, repo: str, number: int, body: str) -> int:
        """Posts body, whose last line is a unique marker, unless a lost earlier attempt already did:
        comment creation has no idempotency key. Returns the comment's ID either way."""
        marker = body.rsplit("\n", 1)[-1]
        async for page in self.pages(repo, f"/issues/{number}/comments"):
            for c in page:
                if (c.get("body") or "").endswith(marker):
                    return int(c["id"])
        return int((await self.request(repo, "POST", f"/issues/{number}/comments", {"body": neutralize(body)}))["id"])

    async def duplicate_of(self, repo: str, number: int) -> Optional[Tuple[str, int]]:
        """The issue this one was closed as a duplicate of, as (repo, number). REST's marked_as_duplicate
        timeline event doesn't name it, so this asks GraphQL. None when GitHub doesn't say or can't show it.
        Raises when the query fails, so a hiccup doesn't count as "no original"."""
        owner, name = repo.split("/", 1)
        query = ("query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){"
                 "timelineItems(itemTypes:[MARKED_AS_DUPLICATE_EVENT],last:1){nodes{...on MarkedAsDuplicateEvent{"
                 "canonical{...on Issue{number repository{nameWithOwner}}}}}}}}}")
        # GitHub Enterprise serves GraphQL at /api/graphql next to the REST /api/v3.
        url = self.base[:-len("/v3")] + "/graphql" if self.base.endswith("/api/v3") else self.base + "/graphql"
        # The original can sit in another repository: a token scoped to this one would hide it.
        out = await self._do("POST", "", await self.wide_token(repo), {"query": query, "variables": {"o": owner, "n": name, "i": number}},
                             repo=repo, url=url)
        if not isinstance(out, dict) or not out.get("data"):
            # A failed query isn't an answer: retry next poll rather than close quietly for good. Errors beside
            # data mean a field GitHub won't show, like an original the App can't read; that is an answer.
            err = ((out or {}).get("errors") or [{}])[0] if isinstance(out, dict) else {}
            raise GitHubError(0, f"GitHub GraphQL: {err.get('message') or 'no data'}")
        node = out["data"]
        for key in ("repository", "issue", "timelineItems"):
            node = node.get(key) or {}
        nodes = node.get("nodes") or [{}]
        canon = (nodes[-1] or {}).get("canonical") or {}
        if not canon.get("number") or not (canon.get("repository") or {}).get("nameWithOwner"):
            return None
        return canon["repository"]["nameWithOwner"], int(canon["number"])
