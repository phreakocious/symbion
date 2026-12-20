import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

# This tree's src/, ahead of the editable install's .pth entry. In a git
# worktree that shares the main checkout's venv, the install points at the
# MAIN checkout's src/, and the suite tested that tree and said nothing.
# PYTHONPATH carries it into subprocesses that inherit the environment;
# test_hook.py adds it to the environments it builds.
SRC = str(Path(__file__).resolve().parents[1] / "src")
sys.path.insert(0, SRC)
os.environ["PYTHONPATH"] = os.pathsep.join(
    p for p in (SRC, os.environ.get("PYTHONPATH")) if p)

# NiceGUI's `user` fixture lives in a plugin that is not auto-registered.
# Conditional so a checkout without the [gui] extra still collects: the gui
# tests importorskip themselves, but a missing pytest_plugins entry is a
# collection error no importorskip can reach.
pytest_plugins = (["nicegui.testing.user_plugin"]
                  if importlib.util.find_spec("nicegui") else [])


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path_factory, monkeypatch):
    """`init` links the skill under ~/.claude and `summary` reads it there:
    without this every init test would write into the real home, and every
    summary test would read whatever that home holds. Git identity is pinned
    for the same reason: a fresh HOME has no ~/.gitconfig. The ceiling stops
    git's repo search at pytest's temp root: with TMPDIR inside a repo, an
    "outside any git repo" test otherwise found that repo, and `init` wrote a
    `.symbion` into its root. The cache goes with HOME: `summary` and a
    terminal's ids read the running serves' records from it."""
    home = str(tmp_path_factory.mktemp("home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)     # Path.home() on Windows
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path_factory.getbasetemp()))
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@t")
    # The agent running pytest must not be the author a test reads.
    for k in ("SYMBION_AUTHOR", "CLAUDECODE", "CODEX_THREAD_ID", "HERMES_AGENT",
              "CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_AGENT",
              "SYMBION_HOST", "AI_AGENT", "PI_SESSION_ID", "HERMES_SESSION_ID",
              "SYMBION_HERMES_SESSION"):
        monkeypatch.delenv(k, raising=False)
    # Nor a serve run in-process before it: its flag is the process's.
    from symbion import store
    monkeypatch.setattr(store, "_GUI", False)


@pytest.fixture(autouse=True)
def _pinned_terminal(monkeypatch):
    """The same terminal for every test, whatever launched pytest. rich keeps
    a style's codes from its first render on the style itself, and theme
    styles are shared, so a test that faked a tty under an unset TERM (as
    over ssh) rendered 16 colours, and a later truecolor test read those
    codes back. It passed only where the launching shell set COLORTERM."""
    for k, v in (("TERM", "xterm-256color"), ("COLORTERM", "truecolor"), ("COLUMNS", "80")):
        monkeypatch.setenv(k, v)
    # On Windows rich asks the console API for colour depth and ignores
    # COLORTERM, and a faked tty has no console: it rendered 8-bit.
    monkeypatch.setattr("rich.console.WINDOWS", False)
    # symbion prints UTC unless TZ is set: a developer's TZ must not change
    # what a test reads.
    monkeypatch.delenv("TZ", raising=False)
    for k in ("NO_COLOR", "FORCE_COLOR", "TTY_COMPATIBLE", "TTY_INTERACTIVE"):
        monkeypatch.delenv(k, raising=False)


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)


@pytest.fixture(scope="session")
def _neutral_repo(tmp_path_factory):
    r = tmp_path_factory.mktemp("cwd")
    _git(r, "init", "-q", "-b", "main")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
         "--allow-empty", "-m", "c0")
    return r


@pytest.fixture(autouse=True)
def _isolated_cwd(_neutral_repo, monkeypatch):
    """A store named by --dir resolves its catalogs and provenance in the cwd's
    repo. Without this, every test that does not ask for `repo` ran them in
    whatever checkout pytest was launched from, and from an unpacked sdist,
    which is no repo, 14 of them failed. One empty repo shared by the session:
    a test that writes into its cwd or commits asks for `repo` instead."""
    monkeypatch.chdir(_neutral_repo)
    yield
    # `init --dir X --yes` writes a .symbion here, and every later init on the
    # worker then named X's path: a Codex test's path failed a Pi test (2026-11-03).
    (_neutral_repo / ".symbion").unlink(missing_ok=True)


@pytest.fixture
def east_of_utc(monkeypatch):
    """The process's zone pinned 9 hours east of UTC, no DST. A stamp with no
    offset reads as local time, and on a UTC host (CI) local and UTC agree,
    so a test of that reading could not fail there. TZ set also makes
    symbion print local time. Windows has no tzset: the host's zone stays."""
    if not hasattr(time, "tzset"):
        yield
        return
    monkeypatch.setenv("TZ", "JST-9")
    time.tzset()
    yield
    os.environ.pop("TZ", None)
    time.tzset()


@pytest.fixture
def tmp_store(tmp_path):
    """tmp_path as a store `symbion init` made. A write refuses any other,
    and most tests write to tmp_path as their store; a test of the refusal,
    or one that needs tmp_path outside any repo, leaves this out."""
    from symbion import store
    store.ensure_store(tmp_path)
    return tmp_path


@pytest.fixture
def symlink():
    """Exercise actual symlinks when the Windows account can create them.
    Junction-based skill installation is tested independently of this privilege."""
    def create(link, target, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                pytest.skip("Windows account lacks symlink privilege (Developer Mode or elevation)")
            raise
    return create


@pytest.fixture
def refusing_hook():
    """Installs a pre-commit hook in a store that refuses every commit and
    says why on stderr, the way a secret scanner does. Returns what it says."""
    def install(store_dir, words="hook: 1 secret found"):
        hook = Path(store_dir) / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho '{words}' >&2\nexit 1\n")
        hook.chmod(0o755)
        return words
    return install


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A real git repo, chdir'd into so config.project_root() resolves here
    (it shells to `git worktree list --porcelain` in the real cwd)."""
    r = tmp_path / "p"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "f").write_text("x")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c0")
    monkeypatch.chdir(r)
    return r
