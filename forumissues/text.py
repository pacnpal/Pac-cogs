"""Pure text helpers for ForumIssues. No Red imports, so `python text.py` runs the self-check."""
import codecs
import re

DISCORD_LIMIT = 2000


def quote(text: str) -> str:
    # A lone \r ends a line on GitHub too, and would start one outside the quote.
    return "> " + text.replace("\r\n", "\n").replace("\r", "\n").strip().replace("\n", "\n> ")


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def fit(content: str, suffix: str = "") -> str:
    """Trim content so content+suffix fits Discord's 2,000 UTF-16 unit limit, keeping suffix whole.
    A cut inside a code block closes it, so the suffix doesn't render as code."""
    limit = DISCORD_LIMIT - utf16_len(suffix)
    if utf16_len(content) <= limit:
        return content + suffix
    units, cut = 0, content
    for i, ch in enumerate(content):
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > limit - 7:  # room for the ellipsis and "\n> ```"
            cut = content[:i].rstrip("\n")  # a cut after a newline keeps the ellipsis and fence on the quoted line
            break
    close = ""
    if cut.count("```") % 2:
        close = "\n" + ("> " if cut.rsplit("\n", 1)[-1].startswith(">") else "") + "```"
    return cut + "…" + close + suffix


# Only footer-shaped lines: a line that starts with the phrase and links a tool, a trailer, or a bare link.
# Matched one stripped line at a time, so no two repeats can split the same run of spaces between them.
_FOOTER = re.compile(r"[\W_]*(?:generated (?:with|by) (?:\[[^\]]*\]\([^)]*\)[\W_]*|claude\b.*)|co-authored-by:.*"
                     r"|<?https?://claude\.(?:ai/code|com/claude-code)\S*>?)", re.I)


def clean(text: str) -> str:
    """GitHub Markdown that Discord shows raw: HTML comments go, <details> flattens, images become links.
    Tool footers ("Generated with ...", Co-Authored-By trailers) are dropped, with the rule above them."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = "\n".join(line for line in text.split("\n") if not _FOOTER.fullmatch(line.strip())).rstrip()
    # Trailing rules go one line at a time: a regex repeating (\n\s*-{3,}\s*)+ backtracks exponentially.
    head, nl, last = text.rpartition("\n")
    while nl and re.fullmatch(r"\s*-{3,}\s*", last):
        text = head.rstrip()
        head, nl, last = text.rpartition("\n")
    text = re.sub(r"<summary>(.*?)</summary>\s*", r"**\1**\n", text, flags=re.S | re.I)
    text = re.sub(r"</?details[^>]*>", "", text, flags=re.I)
    text = re.sub(r"!\[([^\]]*)\]\((\S+?)\)", lambda m: f"{m.group(1) or 'image'}: <{m.group(2)}>", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# Credentials people paste with tracebacks and configs. Order matters: specific prefixes first.
SECRETS = [
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("Discord bot token", re.compile(r"\b[MNO][A-Za-z\d_-]{23,27}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,40}\b")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
]


# Named by byte order: the text keeps the BOM as U+FEFF, so encoding it back writes the same BOM in the same order.
_BOMS = ((codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"), (codecs.BOM_UTF16_LE, "utf-16-le"),
         (codecs.BOM_UTF16_BE, "utf-16-be"), (codecs.BOM_UTF8, "utf-8-sig"))


def decode(data: bytes) -> "tuple[str, str]":
    """A file's text and the encoding to write it back in: what its byte order mark says, else UTF-8.
    ponytail: UTF-16 without a BOM reads as UTF-8 with NULs between letters, so a token in it isn't found."""
    enc = next((e for bom, e in _BOMS if data.startswith(bom)), "utf-8")
    return data.decode(enc, "replace"), enc


def redact(text: str) -> "tuple[str, list[str]]":
    """text with credentials replaced by [redacted], and the kinds found."""
    found = []
    for kind, pattern in SECRETS:
        text, n = pattern.subn("[redacted]", text)
        if n:
            found.append(kind)
    return text, found


def held_word(text: str, words: "list[str]") -> "str | None":
    """The first of words that text contains as a whole word, any case."""
    for w in words:
        # Lookarounds, not \b: \b needs a word character at the edge, so "c++" could never match.
        # [^\W_] is \w without "_", so Markdown emphasis like _claude_ still counts as an edge.
        if re.search(rf"(?<![^\W_]){re.escape(w)}(?![^\W_])", text, re.I):
            return w
    return None


def safe_filename(name: str) -> str:
    """One plain repository path segment."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


_MD = str.maketrans({"\\": "\\\\", "[": "\\[", "]": "\\]", "`": "\\`", "*": "\\*", "_": "\\_",
                     "<": "&lt;", ">": "&gt;", "\n": " ", "\r": " "})


def md_text(name: str) -> str:
    """Escape text for a Markdown link label."""
    return name.translate(_MD)


def code_safe(name: str) -> str:
    """Text safe to place inside a single-backtick code span."""
    return name.replace("`", "").replace("\n", " ").replace("\r", " ")


def strip_mention(slug: str, text: str) -> str:
    """Remove each @slug (or @slug[bot]) mention plus a trailing comma/colon and space.
    A longer handle such as @slug-two is someone else and stays."""
    pattern = re.compile(r"(?<![\w-])@" + re.escape(slug) + r"(?:\[bot\])?([,:]?[ \t]?)",
                         re.IGNORECASE | re.ASCII)

    def repl(m: "re.Match[str]") -> str:
        nxt = m.string[m.end():m.end() + 1]
        if not m.group(1) and nxt and (nxt.isascii() and (nxt.isalnum() or nxt in "-_")):
            return m.group(0)
        return ""

    return pattern.sub(repl, text)


def mentions(slug: str, text: str) -> bool:
    return strip_mention(slug, text) != text


def says_resolved(content: str, bot_id: int) -> bool:
    """True for a Discord message that is just the word "resolved", with or without a bot mention."""
    text = content.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "")
    return re.fullmatch(r"\s*resolved[.!]*\s*", text, re.IGNORECASE) is not None


# What may stand before "fixed" or "works" when the poster is reporting on the fix: "ah this is", "all seem to be".
# Any other word there means the sentence is about something else, like "the resolved button" or "bro is working".
LEAD = frozenset("""ah all and appear appears are awesome be been both can confirm confirmed cool everything finally got great
    has have hey is issue it like look looks nice now oh ok okay one perfect seem seems sweet thank thanks that
    these they this those to yay yeah yep yes you yup""".split())
CAVEAT = re.compile(r"\b(?:although|but|except|if|only|though|unless|until|would)\b")
UNRESOLVED = re.compile(r"\b(?:never|no longer|not|still)\b|n't\b")


def sounds_resolved(content: str) -> bool:
    """A short message that reports the fix works, without being the exact command. Too loose to act on, so
    the cog asks instead. The word alone isn't enough: a clause has to open with the report itself."""
    # Phones type a curly apostrophe, which would hide "isn't". Mentions say nothing about the fix.
    text = re.sub(r"<@!?\d+>", " ", content.lower().replace("\u2019", "'"))
    if len(text) > 200 or UNRESOLVED.search(text):
        return False
    for sentence in re.findall(r"[^.!?\n]+[.!?]*", text):
        if sentence.endswith("?") or CAVEAT.search(sentence):
            continue
        for clause in re.split(r"[,;:]|\band\b", sentence):
            m = re.search(r"\b(?:resolved|fixed|works|working(?! (?:(?:on )?(?:it|that|them)|on this|this out)\b))\b", clause)
            if m is None:
                continue
            lead = re.sub(r"'(?:s|re|ve)\b|\bi (?=can confirm\b|confirm\b)", "", clause[:m.start()])
            words = re.findall(r"[\w']+", lead)
            # "is it fixed" asks, even without a question mark.
            asks = re.match(r"\s*(?:is|are|has|have) (?:it|this|that|these|those|they|all|everything|both)\b", lead)
            if not asks and LEAD.issuperset(words):
                return True
    return False


if __name__ == "__main__":
    import time
    assert quote("a\r\nb\n") == "> a\n> b"
    assert fit("x" * 1990, "y" * 5) == "x" * 1990 + "y" * 5
    long = fit("😀" * 1500, "!")
    assert utf16_len(long) <= DISCORD_LIMIT and long.endswith("…!"), utf16_len(long)
    assert safe_filename("../a b.png") == ".._a_b.png"
    assert md_text("a_[b]") == "a\\_\\[b\\]"
    assert strip_mention("bot", "Thanks @bot, can you") == "Thanks can you"
    assert strip_mention("bot", "@Bot[bot]: hi") == "hi"
    assert strip_mention("bot", "@bot @bot hi") == "hi"
    assert not mentions("bot", "ping @bot-two please")
    assert strip_mention("bot", "x@bot") == "x@bot"
    assert mentions("bot", "(@bot)")
    assert says_resolved("<@42> resolved", 42) and says_resolved("Resolved! <@!42>", 42)
    assert not says_resolved("<@42> not resolved yet", 42) and not says_resolved("<@42>", 42)
    assert says_resolved("resolved", 42)
    assert sounds_resolved("resolved, thanks!") and sounds_resolved("works now 🎉")
    assert not sounds_resolved("still not fixed") and not sounds_resolved("it doesn't work")
    for said in (  # posters reporting a fix
            "It's resolved", "<@42> This is resolved, please close it", "Ah is fixed", "seems fixed now", "Works for me now", "Has been fixed",
            "This works very well thank you, i like this", "Tested and this works. Resolved, please close this one",
            "Tried it and it\u2019s working much better now, we can close this", "Use pc with Firefox and works great",
            "I can confirm it works", "Looks like it\u2019s fixed", "it's working this time", "it's working this morning",
            "All seem to be working, so should be good for now. Will report back with anything else. Thanks!",
            "it's fixed now. but I had refreshed the page and everything and got nothing for a minute"):
        assert sounds_resolved(said), said
    for said in (  # the word is there, the report isn't
            '"no date" bro is working on it now', "The resolved button disappeared lol", "it isn\u2019t working",
            "so it would be nice if this were fixed, this website has insane potential", "is this fixed", "is it working?",
            "<@42> stop suggesting resolved things just because someone has positive sentiment in their message",
            "although I thought we fixed the bug where they could get stuck", "I think that all works. Let's do it",
            "so either it got resolved super quickly", "it's working on that now", "Working it out.", "this works if I refresh",
            "working this out", "working on this", "I fixed the typo in my post",
            "seems to be working a lot better yea, although the element subtexts are a little disorganized"):
        assert not sounds_resolved(said), said
    cut = fit(quote("```\n" + "x\n" * 1500), "\n-# hint")
    assert utf16_len(cut) <= DISCORD_LIMIT and cut.endswith("…\n> ```\n-# hint"), cut[-30:]
    assert clean("Fixed it.\n\n---\n_Generated by [Claude Code](https://claude.ai/code)_") == "Fixed it."
    assert clean("ok\n\n🤖 Generated with [x](y)\nCo-Authored-By: A <a@b>") == "ok"
    assert clean("ok\n\nhttps://claude.ai/code/session_1") == "ok"
    fenced = "Try this:\n```sh\npip install foo\n```"
    assert clean(fenced + "\n\n_Generated by [Claude Code](https://claude.ai/code)_") == fenced
    slow = "Generated by [x](y)" + " " * 20000 + "x"  # the old footer regex took seconds on this
    t = time.monotonic()
    assert clean(slow) == slow.rstrip() and time.monotonic() - t < 0.1
    many = "---\n\n" * 200 + "x"  # rules then text: the old trailing-rule regex took exponential time here
    assert clean(many) == many and clean("a\n\n---\n  ---\n") == "a" and clean("---") == "---"
    human = "This was generated by our nightly script.\nSee claude.ai/code docs for more."
    assert clean(human) == human
    assert held_word("**claude[bot]** said", ["claude"]) == "claude" and held_word("claudette", ["claude"]) is None
    assert held_word("ran claude-code", ["claude"]) == "claude"
    fake_bot = "M" + "T" * 25 + ".Gabcde." + "x" * 38
    out, kinds = redact(f"token={fake_bot} gh=ghp_{'a' * 36} aws AKIA{'B' * 16} key sk-ant-{'c' * 30} ok")
    assert out == "token=[redacted] gh=[redacted] aws [redacted] key [redacted] ok", out
    assert kinds == ["GitHub token", "Discord bot token", "AWS access key", "API key"], kinds
    assert redact("just a normal message.with.dots") == ("just a normal message.with.dots", [])
    assert held_word("use c++ now", ["c++"]) == "c++" and held_word("c++x", ["c++"]) is None
    assert held_word("Asked _Claude_ and __anthropic__", ["claude"]) == "claude"
    for pad in range(4):  # every place the cut can land on a "> x" line, right after its newline included
        cut = fit(quote("```\n" + "a" * pad + "\n" + "x\n" * 1500), "\n-# hint")
        assert cut.endswith("…\n> ```\n-# hint"), (pad, cut[-30:])
    assert clean("a<!-- m -->\n<details><summary>Why</summary>\nb</details>\n![s](https://x/y.png)") == \
        "a\n**Why**\nb\ns: <https://x/y.png>"
    token = "ghp_" + "a" * 36
    for enc in ("utf-16", "utf-16-be", "utf-32", "utf-8-sig"):
        raw = (codecs.BOM_UTF16_BE if enc == "utf-16-be" else b"") + ("k=" + token).encode(enc)
        text, back = decode(raw)
        assert redact(text)[1] == ["GitHub token"] and decode(redact(text)[0].encode(back))[0].lstrip("\ufeff") == "k=[redacted]", enc
        assert redact(text)[0].encode(back)[:4] == raw[:4], enc  # same BOM, same byte order
    assert decode(b"plain")[1] == "utf-8"
    print("ok")
