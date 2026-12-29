"""gaps.py — what did we build and forget to finish? (read-only)

A feature that is merged but in no release, a setting no document names, a
README that points at a file that is not there: nobody notices these, because
every single card was done. This module looks for them from the OUTSIDE, in
git and on GitHub, so finding them does not depend on an agent remembering.

Every check answers with one of four states:

  * ``ok``        looked, nothing missing
  * ``gap``       looked, something is missing (``detail`` + ``items`` say what)
  * ``unchecked`` could not look (no git remote, ``gh`` failed); never ``ok``
  * ``accepted``  a gap the project decided to keep, with the reason, in its own
                  ``.hscc-gaps`` file (one ``check name: reason`` per line)

Everything is read at ``origin/<default branch>``, not in the checkout, so a
dirty or old working tree changes nothing. No check writes to the repo, the
board or GitHub.
"""

from __future__ import annotations

import calendar
import json
import posixpath
import re
import subprocess
import time
from urllib.parse import unquote

DAY = 86400
RELEASE_MAX_DAYS = 14        # merged work may wait this long for a release
PR_MAX_DAYS = 7              # an open PR older than this is probably forgotten
README_MAX_COMMITS = 25      # code commits since the README last changed
README_MAX_DAYS = 14

_CODE_EXT = (".py", ".sh", ".zsh", ".swift", ".dart", ".js", ".ts", ".al",
             ".go", ".rs", ".java", ".kt")
_TEST_PART = re.compile(r"(^|/)(tests?|Tests|spec|fixtures|testdata|integration_test)(/|$)"
                        r"|(^|/)(test_[^/]*|conftest)\.py$|_test\.(dart|go|py)$")
_VENDORED = re.compile(r"(^|/)(node_modules|vendor|third_party|\.venv|venv|build|dist)/")
# History describes the past on purpose: it documents nothing for a user.
_HISTORY = re.compile(r"(?i)(^|/)(changelog[^/]*|archive|audits?|plans?|research|"
                      r"specs?|evidence|incidents[^/]*|investigation[^/]*)(/|$|\.)")

# A setting is a variable the code READS from the environment, by name.
# Read only by CI, by a one-off check program or by a document's own script.
_NOT_PRODUCT = re.compile(r"(^|/)(\.github|docs|evidence|[^/]*_check)/")
ACCEPT_FILE = ".hscc-gaps"

_ENV_READ = re.compile(
    r"""(?:environ(?:\.get|\.setdefault)?\s*[\[(]|getenv\s*\(|fromEnvironment\s*\(|"""
    r"""\.environment\s*\[|process\.env\s*\[)\s*["']([A-Z][A-Z0-9_]{2,})["']"""
    r"""|process\.env\.([A-Z][A-Z0-9_]{2,})""")
# Not ours: set by the system, a CI runner, a test tool or a cloud host.
_FOREIGN_ENV = re.compile(
    r"^(HOME|PATH|USER|SHELL|LANG|LC_.*|TERM.*|TMP(DIR)?|TEMP|PWD|EDITOR|PAGER|COLUMNS|LINES|"
    r"NO_COLOR|FORCE_COLOR|COLORTERM|CI|DISPLAY|HOSTNAME|TZ|EUID|UID|GITHUB_.*|RUNNER_.*|PYTEST_.*|PYTHON.*|"
    r"XDG_.*|SSH_.*|TMUX.*|XPC_.*|VIRTUAL_ENV|GCLOUD_PROJECT|GOOGLE_.*|GCP_.*|K_SERVICE|"
    r"FUNCTION_.*|FIREBASE_.*|FIRESTORE_.*|DEVELOPER_DIR|SSL_CERT_.*|REQUESTS_CA_BUNDLE|"
    r"HTTPS?_PROXY|NO_PROXY|CUDA_.*|NCCL_.*|HF_.*|VLLM_.*)$")

_MD_LINK = re.compile(r"\]\(([^)\s#]+)(?:#[^)]*)?\)")
_MD_PATH = re.compile(r"`((?:\./)?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,5})`")
_FENCE = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)


class Unreadable(Exception):
    """A question git or gh could not answer. Becomes an ``unchecked`` row."""


def _call(argv, _run=None, timeout=60) -> str:
    run = _run or subprocess.run
    try:
        out = run(argv, capture_output=True, text=True, timeout=timeout,
                  errors="replace")
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unreadable(f"{argv[0]}: {type(exc).__name__}") from None
    if out.returncode != 0:
        lines = (out.stderr or "").strip().splitlines()
        raise Unreadable(f"{argv[0]}: {lines[-1][:160] if lines else 'failed'}")
    return out.stdout


class Repo:
    """One repository, read at its remote default branch."""

    def __init__(self, path: str, *, run=None, now=None, remote=True):
        self.path = path
        self.remote = remote
        self._run = run
        self.now = time.time() if now is None else now
        self.ref = self._default_ref()
        self._files = None

    def git(self, *args, timeout=60) -> str:
        return _call(["git", "-C", self.path, *args], self._run, timeout)

    def gh(self, *args):
        slug = self.slug()
        return json.loads(_call(["gh", *args, "-R", slug], self._run) or "[]")

    def slug(self) -> str:
        url = self.git("remote", "get-url", "origin").strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
        if not m:
            raise Unreadable("origin is not on GitHub")
        return m.group(1)

    def _default_ref(self) -> str:
        try:
            ref = self.git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
            if ref:
                return ref
        except Unreadable:
            pass
        for name in ("origin/main", "origin/master"):
            try:
                self.git("rev-parse", "--verify", "--quiet", name + "^{commit}")
                return name
            except Unreadable:
                continue
        raise Unreadable("no origin/main or origin/master")

    def files(self) -> list[str]:
        if self._files is None:
            self._files = self.git("ls-tree", "-r", "--name-only", "-z",
                                   self.ref).split("\0")[:-1]
        return self._files

    def tags(self) -> dict[str, str]:
        """{commit: tag}, asked from the remote: a local tag can be missing or
        point somewhere else (fetch refuses to move one that was re-made)."""
        out = {}
        if self.remote:
            raw = self.git("ls-remote", "--tags", "origin")
        else:
            raw = self.git("for-each-ref", "refs/tags",
                           "--format=%(objectname) %(refname)%0a%(*objectname) %(refname)")
        for line in raw.splitlines():
            sha, _, ref = line.strip().replace("\t", " ").partition(" ")
            if ref.startswith("refs/tags/"):
                out[sha] = ref[len("refs/tags/"):].removesuffix("^{}")
        return out

    def newest_tag(self) -> tuple[str, str] | None:
        """(commit, name) of the last tag on the branch. None when the repo has no tag at all."""
        tags = self.tags()
        if not tags:
            return None
        for sha in self.git("rev-list", self.ref).split():
            if sha in tags:
                return sha, tags[sha]
        raise Unreadable(f"the tags ({', '.join(sorted(set(tags.values()))[-3:])}) "
                         f"are not on {self.ref}")

    def show(self, path: str) -> str:
        return self.git("show", f"{self.ref}:{path}")

    def readmes(self) -> list[str]:
        """The root README first; without one, nothing stands in for it."""
        return [f for f in self.files() if re.fullmatch(r"(?i)readme(\.\w+)?", f)]


def _row(check, state, detail, items=()):
    return {"check": check, "state": state, "detail": detail, "items": list(items)}


def _is_code(path: str) -> bool:
    return (path.endswith(_CODE_EXT) and not _TEST_PART.search(path)
            and not _VENDORED.search(path))


def _days(seconds) -> int:
    return max(0, int(seconds // DAY))


def _code_commits(repo: Repo, since: str | None) -> list[tuple[int, str]]:
    """(commit time, subject), newest first, for commits that changed code."""
    span = f"{since}..{repo.ref}" if since else repo.ref
    raw = repo.git("log", "--no-merges", "--format=%x01%ct%x02%s", "--name-only", span)
    out = []
    for block in raw.split("\x01")[1:]:
        head, _, names = block.partition("\n")
        stamp, _, subject = head.partition("\x02")
        if any(_is_code(n) for n in names.split("\n") if n):
            out.append((int(stamp), subject))
    return out


# --------------------------------------------------------------------------- #
# the checks
# --------------------------------------------------------------------------- #

def check_unreleased(repo: Repo) -> dict:
    """Merged code that no release carries."""
    name = "merged, not released"
    found = repo.newest_tag()
    since, tag = found or (None, None)
    commits = _code_commits(repo, since)
    if not commits:
        return _row(name, "ok", f"nothing since {tag}" if tag else "no code yet")
    age = _days(repo.now - commits[-1][0])
    subjects = [s for _, s in commits]
    if tag is None:
        return _row(name, "gap", f"no release ever, {len(commits)} code commits, "
                                 f"the first {age} days ago", subjects[:5])
    text = f"{len(commits)} code commits since {tag}, the oldest {age} days ago"
    return _row(name, "gap" if age >= RELEASE_MAX_DAYS else "ok", text,
                subjects if age >= RELEASE_MAX_DAYS else ())


def check_release_page(repo: Repo) -> dict:
    """The newest tag has a published release page."""
    name = "tag without a release page"
    found = repo.newest_tag()
    if not found:
        return _row(name, "ok", "no tag yet")
    tag = found[1]
    rows = repo.gh("release", "list", "--limit", "50", "--json", "tagName,isDraft")
    if any(r["tagName"] == tag and not r["isDraft"] for r in rows):
        return _row(name, "ok", f"{tag} is published")
    return _row(name, "gap", f"{tag} has no published release", [tag])


def check_changelog_tags(repo: Repo) -> dict:
    """The newest version the changelog calls released has a tag."""
    name = "changelog names a release that does not exist"
    logs = [f for f in repo.files() if re.fullmatch(r"(?i)changelog(\.\w+)?", f)]
    if not logs:
        return _row(name, "ok", "no changelog")
    tags = {t.lstrip("v") for t in repo.tags().values()}
    found = re.findall(r"(?m)^#+\s*\[?v?(\d+\.\d+(?:\.\d+)*)\]?[^\n]*\d{4}-\d{2}-\d{2}",
                       repo.show(logs[0]))
    if found and found[0] not in tags:
        return _row(name, "gap", f"{logs[0]}: {found[0]} has a date but no tag", [found[0]])
    return _row(name, "ok", f"{found[0]} is tagged" if found else "no dated version")


def check_open_prs(repo: Repo) -> dict:
    """Finished work that sits in an old open PR."""
    name = "old open PRs"
    rows = repo.gh("pr", "list", "--state", "open", "--limit", "200",
                   "--json", "number,title,createdAt")
    old = []
    for r in rows:
        made = time.strptime(r["createdAt"], "%Y-%m-%dT%H:%M:%SZ")
        age = _days(repo.now - calendar.timegm(made))
        if age >= PR_MAX_DAYS:
            old.append((age, f"PR {r['number']} ({age} days) {r['title']}"))
    if old:
        old.sort(reverse=True)
        return _row(name, "gap", f"{len(old)} open for {PR_MAX_DAYS} days or more",
                    [t for _, t in old])
    return _row(name, "ok", f"{len(rows)} open, none old")


def check_settings(repo: Repo) -> dict:
    """Settings the code reads and no document names."""
    name = "settings nobody can find"
    names: dict[str, str] = {}
    for path in repo.files():
        # A shell script hands variables to the Python it embeds: not settings.
        if (not _is_code(path) or _NOT_PRODUCT.search(path)
                or path.endswith((".sh", ".zsh"))):
            continue
        for m in _ENV_READ.finditer(repo.show(path)):
            var = m.group(1) or m.group(2)
            if not _FOREIGN_ENV.match(var):
                names.setdefault(var, path)
    if not names:
        return _row(name, "ok", "the code reads none")
    docs = [f for f in repo.files()
            if f.lower().endswith((".md", ".example")) and not _HISTORY.search(f)
            and not _VENDORED.search(f)]
    words = set(re.findall(r"[A-Z][A-Z0-9_]{2,}", "\n".join(repo.show(f) for f in docs)))
    # The product's own settings first, the ones of helper scripts after them.
    missing = sorted((v for v in names if v not in words),
                     key=lambda v: (names[v].startswith("scripts/"), v))
    if missing:
        return _row(name, "gap", f"{len(missing)} of {len(names)} in no document",
                    [f"{v} ({names[v]})" for v in missing])
    return _row(name, "ok", f"all {len(names)} are documented")


def check_readme(repo: Repo) -> dict:
    """The README is there and moves with the code."""
    name = "README behind the code"
    readmes = repo.readmes()
    if not readmes:
        return _row(name, "gap", "no README", ["README.md"])
    last = repo.git("log", "-1", "--format=%H %ct", repo.ref, "--", readmes[0]).split()
    behind = _code_commits(repo, last[0])
    age = _days(repo.now - int(last[1]))
    text = f"{len(behind)} code commits since it changed, {age} days ago"
    stale = len(behind) >= README_MAX_COMMITS and age >= README_MAX_DAYS
    return _row(name, "gap" if stale else "ok", text,
                [s for _, s in behind] if stale else ())


def check_readme_paths(repo: Repo) -> dict:
    """Every file the README links to or names is in the repo."""
    name = "README names files that are not there"
    readmes = repo.readmes()
    if not readmes:
        return _row(name, "unchecked", "no README")
    have = set(repo.files())
    dirs = {posixpath.dirname(f) for f in have}
    dirs |= {p for d in list(dirs) for p in _parents(d)}
    tops = {f.split("/", 1)[0] for f in have}
    text = repo.show(readmes[0])
    wanted = [(m, True) for m in _MD_LINK.findall(_FENCE.sub("", text))]
    # A path in backticks counts only when it starts in a folder of this repo:
    # `~/.config/x.json` or `org/image:tag` are not ours.
    wanted += [(m, False) for m in _MD_PATH.findall(text)]
    missing = []
    for path, is_link in wanted:
        if re.match(r"[a-z][a-z0-9+.-]*:|/|\.\./", path):
            continue
        clean = posixpath.normpath(unquote(path))
        if clean in have or clean in dirs or clean == ".":
            continue
        if is_link or clean.split("/", 1)[0] in tops:
            missing.append(clean)
    missing = sorted(set(missing))
    if missing:
        return _row(name, "gap", f"{len(missing)} missing", missing)
    return _row(name, "ok", "every named file exists")


def _parents(path: str):
    while path:
        path = posixpath.dirname(path)
        yield path


def check_ci(repo: Repo) -> dict:
    """Some workflow runs the tests the repo has."""
    name = "tests nobody runs"
    tests = [f for f in repo.files() if f.endswith(_CODE_EXT) and _TEST_PART.search(f)]
    if not tests:
        return _row(name, "gap", "the repo has no tests", ())
    flows = [f for f in repo.files()
             if re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", f)]
    if not flows:
        return _row(name, "gap", f"{len(tests)} test files, no workflow", ())
    if not re.search(r"(?i)test", "\n".join(repo.show(f) for f in flows)):
        return _row(name, "gap", f"{len(tests)} test files, no workflow runs tests", ())
    return _row(name, "ok", f"{len(tests)} test files, {len(flows)} workflows")


CHECKS = (check_unreleased, check_release_page, check_changelog_tags, check_open_prs,
          check_settings, check_readme, check_readme_paths, check_ci)


def _accepted(repo: Repo) -> dict[str, str]:
    """{check name: reason}. A line without a reason accepts nothing."""
    if ACCEPT_FILE not in repo.files():
        return {}
    out = {}
    for line in repo.show(ACCEPT_FILE).splitlines():
        name, _, reason = line.partition(":")
        if reason.strip() and not line.startswith("#"):
            out[name.strip()] = reason.strip()
    return out


def scan(path: str, *, run=None, now=None, fetch=True) -> list[dict]:
    """All checks for one repo. Never raises: a question without an answer is
    an ``unchecked`` row, and one failed check does not stop the others."""
    rows = []
    if fetch:
        try:
            _call(["git", "-C", path, "fetch", "--quiet", "--no-tags", "origin"], run, 120)
        except Unreadable as exc:
            rows.append(_row("remote", "unchecked",
                             f"could not fetch, the rest is as of the last fetch ({exc})"))
    try:
        repo = Repo(path, run=run, now=now, remote=fetch)
    except Unreadable as exc:
        return rows + [_row("repository", "unchecked", str(exc))]
    for check in CHECKS:
        try:
            rows.append(check(repo))
        except (Unreadable, ValueError, KeyError, IndexError) as exc:
            label = (check.__doc__ or check.__name__).strip().splitlines()[0]
            rows.append(_row(label, "unchecked", str(exc) or type(exc).__name__))
    try:
        kept = _accepted(repo)
    except Unreadable as exc:
        return rows + [_row(ACCEPT_FILE, "unchecked", str(exc))]
    for row in rows:
        if row["state"] == "gap" and row["check"] in kept:
            row.update(state="accepted", detail=f"{row['detail']}; kept: {kept[row['check']]}")
    return rows
