"""Self-check for ForumIssues' issue-timeline reading (linked PRs, closed by a merge).

Run from the repo root: python tests/test_forumissues_links.py
"""
import importlib.util
from pathlib import Path

# Load github.py alone: the package __init__ needs Red, this module does not.
_spec = importlib.util.spec_from_file_location(
    "forumissues_github", Path(__file__).resolve().parents[1] / "forumissues" / "github.py")
_github = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_github)
linked = _github.linked


def ref(number, state, repo="o/r", pr=True):
    issue = {"number": number, "state": state, "html_url": f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{number}"}
    if pr:
        issue["pull_request"] = {}
    return {"event": "cross-referenced", "source": {"type": "issue", "issue": issue}}


events = [ref(5, "closed"), ref(7, "open"), ref(8, "open", pr=False), ref(9, "open", repo="o/other"),
          {"event": "closed", "commit_id": None}, {"event": "reopened"}, {"event": "closed", "commit_id": "abc"}]
assert linked(events, "O/R") == ({5: False, 7: True}, True), linked(events, "O/R")
assert linked(events[:5], "o/r")[1] is False  # closed by hand
assert linked([], "o/r") == ({}, False)
print("ok")
