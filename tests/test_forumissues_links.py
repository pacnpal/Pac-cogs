"""Self-check for ForumIssues' issue-timeline reading (linked PRs, closed by a merge) and neutralize.

Run from the repo root: python tests/test_forumissues_links.py
"""
import importlib.util
from pathlib import Path

# Load github.py alone: the package __init__ needs Red, this module does not.
_spec = importlib.util.spec_from_file_location(
    "forumissues_github", Path(__file__).resolve().parents[1] / "forumissues" / "github.py")
_github = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_github)
linked, neutralize = _github.linked, _github.neutralize


def ref(number, state, repo="o/r", pr=True, body="Fixes #3"):
    issue = {"number": number, "state": state, "title": "t", "body": body,
             "html_url": f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{number}"}
    if pr:
        issue["pull_request"] = {}
    return {"event": "cross-referenced", "source": {"type": "issue", "issue": issue}}


events = [ref(5, "closed"), ref(7, "open", body="closes: o/r#3"), ref(8, "open", pr=False),
          ref(9, "open", repo="o/other"), ref(10, "open", body="Related to #3"), ref(11, "open", body="fixes #30"),
          ref(12, "open", body="Resolves https://github.com/o/r/issues/3."),
          {"event": "closed", "commit_id": None}, {"event": "reopened"}, {"event": "closed", "commit_id": "abc"}]
assert linked(events, "O/R", 3) == ({5: False, 7: True, 12: True}, True), linked(events, "O/R", 3)
assert linked(events[:8], "o/r", 3)[1] is False  # closed by hand
assert linked([], "o/r", 3) == ({}, False)
assert neutralize("@x see #40, https://a.b/c#1 and o/r#2") == "@\u200bx see #\u200b40, https://a.b/c#1 and o/r#2"
print("ok")
