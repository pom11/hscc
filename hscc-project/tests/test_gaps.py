"""`hscc project gaps`: each check on a REAL git repo (a bare origin + a clone).

Only `gh` is faked, with the JSON shape the real one prints for the fields the
code asks for. Every check gets a repo that has the gap and one that has not.
"""
import argparse
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from flightdeck.commands import gaps as cmd
from flightdeck.core import gaps, registry

T0 = 1_700_000_000
DAY = 86400


class Box:
    def __init__(self, tmp):
        self.path, self.origin = str(tmp / "clone"), str(tmp / "origin.git")
        self.clock, self.prs, self.releases, self.gh_fails = T0, [], [], False
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", self.path], check=True)
        self.git("remote", "add", "origin", self.origin)

    def git(self, *a):
        env = dict(os.environ, GIT_AUTHOR_DATE=f"{self.clock} +0000",
                   GIT_COMMITTER_DATE=f"{self.clock} +0000", GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        return subprocess.run(["git", "-C", self.path, *a], check=True, env=env,
                              capture_output=True, text=True).stdout

    def commit(self, msg, **files):
        for name, text in files.items():
            self.write(name, text)
        return self.done(msg)

    def write(self, name, text):
        full = os.path.join(self.path, name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(text)

    def done(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        self.git("push", "-q", "origin", "main")

    def tag(self, name):
        self.git("tag", name)
        self.git("push", "-q", "origin", name)

    def run(self, argv, **kw):
        if argv[0] != "gh":
            return subprocess.run(argv, **kw)
        if self.gh_fails:
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 401: Bad credentials\n")
        rows = self.prs if argv[1] == "pr" else self.releases
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    def scan(self, days=0):
        """Rows by check name, `days` after the last commit."""
        def run(argv, **kw):
            if argv[-3:] == ["remote", "get-url", "origin"]:
                return SimpleNamespace(returncode=0, stderr="",
                                       stdout="git@github.com:acme/box.git\n")
            return self.run(argv, **kw)
        rows = gaps.scan(self.path, run=run, now=self.clock + days * DAY)
        return {r["check"]: r for r in rows}


@pytest.fixture
def box(tmp_path):
    b = Box(tmp_path)
    b.write("app.py", "print(1)\n")
    b.write("README.md", "# box\n")
    b.write("tests/test_app.py", "def test(): pass\n")
    b.write(".github/workflows/ci.yml", "run: pytest\n")
    b.done("first")
    b.tag("v1.0.0")
    b.releases = [{"tagName": "v1.0.0", "isDraft": False}]
    return b


def test_a_finished_project_has_no_gap(box):
    rows = box.scan(days=100)
    assert {r["state"] for r in rows.values()} == {"ok"}
    assert len(rows) == len(gaps.CHECKS)


def test_merged_code_waits_for_a_release(box):
    box.write("app.py", "print(2)\n")
    box.done("add the export button")
    assert box.scan(days=13)["merged, not released"]["state"] == "ok"
    row = box.scan(days=14)["merged, not released"]
    assert row["state"] == "gap"
    assert row["items"] == ["add the export button"]


def test_docs_and_tests_alone_need_no_release(box):
    box.write("README.md", "# box 2\n")
    box.write("tests/test_app.py", "def test(): assert 1\n")
    box.done("docs")
    assert box.scan(days=100)["merged, not released"]["state"] == "ok"


def test_a_project_that_never_released(tmp_path):
    b = Box(tmp_path)
    b.write("app.py", "x\n")
    b.done("first")
    row = b.scan(days=1)["merged, not released"]
    assert row["state"] == "gap" and "no release ever" in row["detail"]


def test_a_tag_re_made_on_the_remote_still_counts(box):
    """Seen live: the remote's v1.0.0 was moved, the local one is the old one,
    and the report said "no release ever" about a released project."""
    old = box.git("rev-parse", "HEAD").strip()
    box.write("app.py", "print(2)\n")
    box.done("second")
    box.tag("v1.1.0")
    box.git("tag", "-f", "v1.1.0", old)       # local only
    rows = box.scan(days=100)
    assert "remote" not in rows
    assert rows["merged, not released"]["state"] == "ok"
    assert "v1.1.0" in rows["merged, not released"]["detail"]


def test_an_annotated_tag_counts(box):
    box.write("app.py", "print(2)\n")
    box.done("second")
    box.git("tag", "-a", "v1.1.0", "-m", "x")
    box.git("push", "-q", "origin", "v1.1.0")
    for fetch in (True, False):
        rows = {r["check"]: r for r in gaps.scan(box.path, now=box.clock, fetch=fetch)}
        assert "v1.1.0" in rows["merged, not released"]["detail"]


def test_tags_that_are_not_on_the_branch_are_not_no_release(box):
    box.git("checkout", "-q", "--orphan", "fresh")
    box.git("commit", "-q", "-m", "history made new")
    box.git("push", "-q", "-f", "origin", "fresh:main")
    row = [r for r in box.scan().values() if "v1.0.0" in r["detail"]]
    assert {r["state"] for r in row} == {"unchecked"}


def test_a_draft_release_is_not_published(box):
    box.releases = [{"tagName": "v1.0.0", "isDraft": True}]
    assert box.scan()["tag without a release page"]["state"] == "gap"


def test_changelog_version_without_a_tag(box):
    box.write("CHANGELOG.md", "# Changelog\n\n## Unreleased\n\n## 1.1.0 (2026-01-02)\n\n## 1.0.0 (2026-01-01)\n")
    box.done("log")
    name = "changelog names a release that does not exist"
    assert box.scan()[name]["items"] == ["1.1.0"]
    box.tag("v1.1.0")
    assert box.scan()[name]["state"] == "ok"


def test_only_old_prs_are_a_gap(box):
    box.prs = [{"number": 4, "title": "old", "createdAt": "2023-11-01T00:00:00Z"},
               {"number": 5, "title": "new", "createdAt": "2023-11-14T00:00:00Z"}]
    row = box.scan()["old open PRs"]          # the clock stands on 2023-11-14
    assert row["state"] == "gap"
    assert [i.split()[1] for i in row["items"]] == ["4"]


@pytest.mark.parametrize("name,code", [
    ("app.py", 'os.environ.get("BOX_LIMIT", 5)'),
    ("app.py", 'os.environ["BOX_LIMIT"]'),
    ("app.py", 'os.getenv("BOX_LIMIT")'),
    ("a.swift", 'ProcessInfo.processInfo.environment["BOX_LIMIT"]'),
    ("a.dart", "String.fromEnvironment('BOX_LIMIT')"),
    ("a.ts", "process.env.BOX_LIMIT"),
])
def test_an_undocumented_setting_is_found_in_each_language(box, name, code):
    box.write(name, code + "\n")
    box.done("limit")
    row = box.scan()["settings nobody can find"]
    assert row["items"] == [f"BOX_LIMIT ({name})"]
    box.write("docs/settings.md", "`BOX_LIMIT`: how many boxes (default 5)\n")
    box.done("say it")
    assert box.scan()["settings nobody can find"]["state"] == "ok"


def test_a_changelog_does_not_document_a_setting(box):
    box.write("app.py", 'os.getenv("BOX_LIMIT"); os.getenv("HOME")\n')
    box.write("CHANGELOG.md", "added BOX_LIMIT\n")
    box.write("docs/audits/a.md", "BOX_LIMIT\n")
    box.done("limit")
    assert box.scan()["settings nobody can find"]["items"] == ["BOX_LIMIT (app.py)"]


def test_a_readme_that_stood_still(box):
    for i in range(gaps.README_MAX_COMMITS):
        box.write("app.py", f"print({i})\n")
        box.done(f"change {i}")
    assert box.scan(days=1)["README behind the code"]["state"] == "ok"
    assert box.scan(days=14)["README behind the code"]["state"] == "gap"


def test_no_readme_at_all(tmp_path):
    b = Box(tmp_path)
    b.write("app.py", "x\n")
    b.done("first")
    rows = b.scan()
    assert rows["README behind the code"]["state"] == "gap"
    assert rows["README names files that are not there"]["state"] == "unchecked"


def test_readme_paths(box):
    box.write("docs/My Terms.md", "x\n")
    box.write("README.md",
              "[a](docs/My%20Terms.md) [b](docs/gone.md#x) [c](https://x.org/y.md) [d](docs)\n"
              "`tests/test_app.py` `tests/test_gone.py` `~/.config/box/a.json` `other/repo.py`\n"
              "```\n[not a link](nope.md)\n```\n")
    box.done("readme")
    row = box.scan()["README names files that are not there"]
    assert row["items"] == ["docs/gone.md", "tests/test_gone.py"]


def test_a_workflow_that_runs_no_tests(box):
    box.write(".github/workflows/ci.yml", "run: make build\n")
    box.done("ci")
    assert box.scan()["tests nobody runs"]["state"] == "gap"


def test_the_working_tree_changes_nothing(box):
    os.remove(os.path.join(box.path, "README.md"))
    assert box.scan()["README behind the code"]["state"] == "ok"


def test_no_answer_is_never_ok_and_stops_nothing(box):
    box.gh_fails = True
    rows = box.scan()
    bad = [r for r in rows.values() if r["state"] == "unchecked"]
    assert len(bad) == 2 and all("401" in r["detail"] for r in bad)
    assert rows["merged, not released"]["state"] == "ok"


def test_a_failed_fetch_is_said(box):
    os.rename(box.origin, box.origin + ".away")
    rows = box.scan()
    assert rows["remote"]["state"] == "unchecked"
    assert not any("no release ever" in r["detail"] for r in rows.values())


def test_not_a_repo(tmp_path):
    assert gaps.scan(str(tmp_path / "none"))[-1]["state"] == "unchecked"


def test_a_gap_kept_on_purpose_needs_a_reason(box):
    box.write(".github/workflows/ci.yml", "run: make build\n")
    box.write(".hscc-gaps", "tests nobody runs:\n")
    box.done("no reason")
    assert box.scan()["tests nobody runs"]["state"] == "gap"
    box.write(".hscc-gaps", "# ours\ntests nobody runs: the compiler runs on one machine only\n")
    box.done("reason")
    row = box.scan()["tests nobody runs"]
    assert row["state"] == "accepted" and "one machine" in row["detail"]


# --- the command ----------------------------------------------------------- #

ROWS = [{"check": "old open PRs", "state": "gap", "detail": "7 open", "items": [f"PR {i}" for i in range(7)]},
        {"check": "tests nobody runs", "state": "accepted", "detail": "none; kept: reason", "items": []},
        {"check": "README behind the code", "state": "ok", "detail": "fine", "items": []}]


@pytest.fixture
def reg(tmp_path):
    path = str(tmp_path / "registry.yaml")
    registry.save_registry([registry.Project(name="one", repo="/r/shared"),
                            registry.Project(name="two", repo="/r/shared"),
                            registry.Project(name="three", repo="/r/other")], path)
    return path


def _run(reg, **kw):
    seen = []

    def scan(repo, fetch):
        seen.append((os.path.basename(repo), fetch))
        return ROWS
    args = argparse.Namespace(**{"name": None, "all": False, "no_fetch": False,
                                 "json": False, "scan": scan, **kw})
    return cmd.run(args, reg), seen


def test_command_asks_each_repo_once_and_shows_only_gaps(reg, capsys):
    rc, seen = _run(reg)
    out = capsys.readouterr().out
    assert rc == 0 and seen == [("shared", True), ("other", True)]
    assert "one + two" in out and "PR 4" in out and "PR 5" not in out and "2 more" in out
    assert "README behind" not in out and "kept: reason" not in out


def test_command_flags(reg, capsys):
    rc, seen = _run(reg, name="three", all=True, no_fetch=True)
    out = capsys.readouterr().out
    assert rc == 0 and seen == [("other", False)]
    assert "README behind" in out and "kept: reason" in out


def test_command_json_has_every_item(reg, capsys):
    _run(reg, name="three", json=True)
    data = json.loads(capsys.readouterr().out)
    assert data[0]["project"] == "three" and len(data[0]["rows"][0]["items"]) == 7


def test_command_unknown_project(reg, capsys):
    rc, seen = _run(reg, name="nope")
    assert rc == 2 and seen == [] and "nope" in capsys.readouterr().err


def test_command_is_reachable_from_the_real_parser():
    from flightdeck import cli
    args = cli.build_parser().parse_args(["gaps", "x", "--no-fetch"])
    assert args._command_modules["gaps"] is cmd
