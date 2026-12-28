"""`symbion init` creates the store and links the agent-facing skill once per
user, from package data. Per-project copies drifted within the hour
(2026-09-04), and went stale on every edit (2026-09-23/24); a link into the
install cannot drift."""
import json
import os
import re
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest
from symbion import cli, store

REPO = Path(__file__).resolve().parents[1]
DATA = resources.files("symbion") / "data"


def run(*args, store_dir):
    return cli.main(["--dir", str(store_dir), *args])


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "p"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "f").write_text("x")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c0")
    monkeypatch.chdir(r)
    return r


SKILL_DIR = DATA / "skill"


def _home() -> Path:
    return Path(os.environ["HOME"])       # conftest isolates it per test


def _summary(tmp_path, capsys):
    run("summary", store_dir=tmp_path / "store")
    text = capsys.readouterr().out
    run("summary", "--json", store_dir=tmp_path / "store")
    return text, json.loads(capsys.readouterr().out)


def test_init_on_claude_code_links_and_registers_nothing(repo, tmp_path, capsys):
    """On Claude Code the plugin carries the skill and the hooks (spec
    2026-10-30), so init makes the store and wires nothing by hand: no skill
    link, no settings.json, and nothing in the project."""
    assert run("init", "--yes", store_dir=tmp_path / "store") == 0
    assert not (_home() / ".claude").exists()
    assert not (_home() / ".agents").exists() and not (_home() / ".codex").exists()
    assert not (repo / ".claude").exists() and not (repo / "hooks").exists()
    assert cli.PLUGIN_INSTALL == "/plugin install symbion --marketplace phreakocious/symbion"
    out = capsys.readouterr().out
    assert (f"note: on Claude Code the symbion plugin carries the skill and the hooks: "
            f"{cli.PLUGIN_INSTALL}, then /symbion:setup") in out, out


def test_init_leaves_out_the_install_note_where_the_plugin_is_enabled(repo, tmp_path, capsys):
    """A machine with the plugin enabled was told to install it (2026-10-30).
    The user's settings.json enables it as `symbion@<marketplace>`."""
    settings = _home() / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    for on, told in ((True, False), (False, True)):
        settings.write_text(json.dumps({"enabledPlugins": {"symbion@symbion": on}}))
        assert run("init", "--yes", store_dir=tmp_path / "store") == 0
        assert (cli.PLUGIN_INSTALL in capsys.readouterr().out) is told, (on, told)


AUTO_UPDATE = ("note: turn on auto-update for the symbion marketplace, so plugin updates arrive "
               "on their own and each brings the matching symbion: /plugin, Marketplaces, symbion, "
               "Enable auto-update")


def test_init_with_the_plugin_enabled_names_auto_update(repo, tmp_path, capsys,
                                                        monkeypatch):
    """Auto-update is what makes a plugin update bring the package (spec 2026-11-11).
    A CLI run from a git checkout is upgraded by hand, so the note is noise there:
    setup had to explain it away on each run (2026-11-13). The checkout
    is pinned both ways: this suite runs from a checkout and from an sdist."""
    settings = _home() / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    for on, sha, told in ((True, None, True), (False, None, False),
                          (True, "abc1234", False)):
        monkeypatch.setattr(cli.gitref, "own_commit", lambda *a, sha=sha: sha)
        settings.write_text(json.dumps({"enabledPlugins": {"symbion@symbion": on}}))
        assert run("init", "--yes", store_dir=tmp_path / "store") == 0
        assert (AUTO_UPDATE in capsys.readouterr().out) is told, (on, sha)


OLD_START ={"matcher": "startup|resume|clear|compact", "hooks": [
    {"type": "command", "command": 'sh "$HOME/.claude/skills/symbion/session_start.sh"'}]}
OLD_GOTCHA = {"matcher": "Read|Edit|Write|NotebookEdit|Bash", "hooks": [
    {"type": "command", "command": 'sh "$HOME/.claude/skills/symbion/gotchas.sh"'}]}


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs Developer Mode on Windows")
def test_init_names_an_old_claude_link_and_hook_beside_the_plugin(repo, tmp_path, capsys):
    """An install from before the plugin keeps working beside it, doubled: two
    skills, two summaries, two lines per gotcha. init names each old piece and
    how to remove it, and removes none: settings.json is the user's."""
    link = _home() / ".claude/skills/symbion"
    link.parent.mkdir(parents=True)
    link.symlink_to(Path(str(SKILL_DIR)), target_is_directory=True)
    settings = _home() / ".claude/settings.json"
    text = json.dumps({"hooks": {"SessionStart": [OLD_START], "PostToolUse": [OLD_GOTCHA],
                                 "PostToolUseFailure": [OLD_GOTCHA]}})
    settings.write_text(text)
    assert run("init", "--yes", store_dir=tmp_path / "store") == 0
    out = capsys.readouterr().out
    assert (f"note: the plugin replaces {link}; with both, the agent gets the skill twice: "
            f"remove the link with `rm {link}`") in out, out
    assert (f"note: the plugin replaces the symbion SessionStart hook in {settings}; with "
            f"both, each session shows the summary twice: delete that entry from "
            f"hooks.SessionStart") in out, out
    for event in ("PostToolUse", "PostToolUseFailure"):
        assert (f"note: the plugin replaces the symbion {event} hook in {settings}; with "
                f"both, each session shows each gotcha twice: delete that entry from "
                f"hooks.{event}") in out, out
    assert link.is_symlink() and settings.read_text() == text


def test_init_names_a_skill_dir_that_is_not_its_link(repo, tmp_path, capsys):
    mine = _home() / ".claude/skills/symbion"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("mine")
    assert run("init", "--yes", store_dir=tmp_path / "store") == 0
    assert (mine / "SKILL.md").read_text() == "mine" and not mine.is_symlink()
    assert (f"note: the plugin replaces {mine}; with both, the agent gets the skill twice: "
            f"it is a directory, not symbion's link, so move it aside if it holds an old "
            f"copy of the skill") in capsys.readouterr().out


def test_merge_hook_merges_nothing_for_claude_code(repo, tmp_path, capsys):
    settings = _home() / ".claude/settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    store_dir = tmp_path / "store"
    assert run("init", "--yes", store_dir=store_dir) == 0
    capsys.readouterr()
    assert run("init", "--merge-hook", store_dir=store_dir) == 0
    assert ("note: --merge-hook merges nothing for Claude Code, whose hooks come with the "
            "plugin") in capsys.readouterr().out
    assert settings.read_text() == "{}"


def test_init_rerun_keeps_the_link_the_registration_and_the_toml(repo, tmp_path, capsys):
    """Codex's: on Claude Code init makes no link or hook, so nothing could relink."""
    store = tmp_path / "store"
    assert run("init", "--yes", "--agent", "codex", store_dir=store) == 0
    toml = store / "symbion.toml"
    toml.write_text(toml.read_text() + "\n# customized\n")
    capsys.readouterr()
    assert run("init", "--yes", "--agent", "codex", store_dir=store) == 0
    out = capsys.readouterr().out
    assert "kept hook in" in out and "linked" not in out and "wrote" not in out, out
    link = os.path.join("skills", "symbion") + " -> "
    assert any(ln.startswith("kept ") and link in ln for ln in out.splitlines()), out
    assert "# customized" in toml.read_text()


@pytest.mark.skipif(os.name != "nt", reason="a junction is Windows'")
def test_init_links_by_junction_where_windows_refuses_a_symlink(repo, tmp_path, capsys,
                                                               monkeypatch):
    """A symlink on Windows needs Developer Mode or an elevated shell; a
    person's own terminal has neither. An elevated ssh session never sees the
    refusal, so it is forced here, as WinError 1314."""
    def refuse(*a, **kw):
        raise OSError(22, "A required privilege is not held by the client", None, 1314)
    monkeypatch.setattr(Path, "symlink_to", refuse)
    store = tmp_path / "store"
    assert run("init", "--yes", "--agent", "codex", store_dir=store) == 0
    link = _home() / ".agents/skills/symbion"
    assert not link.is_symlink() and link.resolve() == Path(str(SKILL_DIR)).resolve()
    assert (link / "SKILL.md").read_text() == (SKILL_DIR / "SKILL.md").read_text()
    capsys.readouterr()
    assert run("init", "--yes", "--agent", "codex", store_dir=store) == 0
    out = capsys.readouterr().out
    assert "kept" in out and "linked" not in out and "left alone" not in out, out


def test_init_writes_the_repos_own_default_branch(repo, tmp_path):
    """init wrote `default_branch = "main"` whatever the repo's was, and on
    a `master` repo `context --branch topic` read `git cannot list
    main..topic` (audit 2026-10-28). origin's HEAD first, else the branch
    checked out."""
    _git(repo, "branch", "-m", "master")
    _git(repo, "checkout", "-q", "-b", "topic")       # adopting on a branch
    assert run("init", "--yes", store_dir=tmp_path / "a") == 0
    assert 'default_branch = "master"' in (tmp_path / "a" / "symbion.toml").read_text()
    _git(repo, "checkout", "-q", "master")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(origin))
    _git(origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
    _git(origin, "branch", "trunk", "master")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "fetch", "-q", "origin")
    _git(repo, "remote", "set-head", "origin", "-a")
    assert run("init", "--yes", store_dir=tmp_path / "b") == 0
    assert 'default_branch = "trunk"' in (tmp_path / "b" / "symbion.toml").read_text()


def test_init_writes_a_store_readme_once(repo, tmp_path, capsys):
    """The user, 2026-10-05: a store should say what it is. A person who
    opens the store's repo, on a forge or a disk, met bare JSONL. A re-run
    keeps the file, edited or not."""
    s = tmp_path / "store"
    assert run("init", "--yes", store_dir=s) == 0
    text = (s / "README.md").read_text()
    assert "https://github.com/phreakocious/symbion" in text
    # Written once, so it stays true when a second repo shares the store
    # (an adoption report, 2026-10-13): `the store of app` did not.
    flat = " ".join(text.split())
    assert f"first set up for `{repo.name}`" in flat and "store of" not in flat, text
    assert "banner.png" in text and "notes.jsonl" in text and "symbion summary" in text
    assert "`docs/`" in text and (s / "docs").is_dir()
    (s / "README.md").write_text("ours\n")
    capsys.readouterr()
    assert run("init", "--yes", store_dir=s) == 0
    assert (s / "README.md").read_text() == "ours\n"
    assert f"wrote {s / 'README.md'}" not in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs Developer Mode on Windows")
def test_init_relinks_a_dangling_skill_link(repo, tmp_path, capsys):
    """After a reinstall moved the package, the link dangled: `exists()` is
    False for it, so init named it "not a link" and left it, and the hook
    failed at every session start (audit 2026-10-28)."""
    link = _home() / ".agents/skills/symbion"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "gone", target_is_directory=True)
    assert run("init", "--agent", "codex", store_dir=tmp_path / "store") == 1   # changes pending
    assert f"will relink {link} -> " in capsys.readouterr().out
    assert run("init", "--yes", "--agent", "codex", store_dir=tmp_path / "store") == 0
    assert "left alone" not in capsys.readouterr().out
    assert link.resolve() == Path(str(SKILL_DIR)).resolve()


def test_init_prints_the_hook_block_instead_of_merging_user_settings(repo, tmp_path, capsys):
    settings = _home() / ".codex/hooks.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"permissions": {"allow": []}}\n')
    assert run("init", "--yes", "--agent", "codex", store_dir=tmp_path / "store") == 0
    assert settings.read_text() == '{"permissions": {"allow": []}}\n'
    out = capsys.readouterr().out
    assert "SessionStart" in out and "session_start.sh" in out
    assert "by typing `! symbion init --merge-hook --agent codex` at the prompt" in out, out


OTHER = {"matcher": "startup", "hooks": [{"type": "command", "command": "other-status"}]}


@pytest.mark.parametrize("before", [
    {"theme": "dark", "hooks": {"SessionStart": [OTHER]}, "note": "café"},
    {"permissions": {"allow": []}},
    {"hooks": None},
])
def test_merge_hook_appends_the_entry_and_keeps_the_rest(repo, tmp_path, capsys, before):
    """An agent's merge was allowed in one run and denied as self-modification
    in the next (2026-10-10). The person types --merge-hook instead: it merges
    without --yes, since the flag asks for that one change."""
    store_dir = tmp_path / "store"
    codex = ("--agent", "codex")
    assert run("init", "--yes", *codex, store_dir=store_dir) == 0      # everything but the hook
    settings = _home() / ".codex/hooks.json"
    settings.write_text(json.dumps(before, ensure_ascii=False), encoding="utf-8")
    settings.chmod(0o600)
    capsys.readouterr()
    assert run("init", "--merge-hook", *codex, store_dir=store_dir) == 0
    out = capsys.readouterr().out
    assert f"merged the symbion SessionStart hook into {settings}" in out
    assert out.splitlines()[-1] == "nothing else to change", out
    after = json.loads(settings.read_text(encoding="utf-8"))
    assert after["hooks"]["SessionStart"][-1] == cli._codex_hook_entry(_home() / ".agents/skills/symbion")
    assert {k: v for k, v in after.items() if k != "hooks"} == \
        {k: v for k, v in before.items() if k != "hooks"}
    assert after["hooks"]["SessionStart"][:-1] == ((before.get("hooks") or {})
                                                   .get("SessionStart") or [])
    if os.name != "nt":
        assert settings.stat().st_mode & 0o777 == 0o600
    raw = settings.read_bytes()
    assert run("init", "--merge-hook", *codex, store_dir=store_dir) == 0
    assert f"kept hook in {settings}" in capsys.readouterr().out
    assert settings.read_bytes() == raw, "registered already: written again"


@pytest.mark.parametrize("text", ["{ not json", '{"hooks": {"SessionStart": {}}}'])
def test_merge_hook_refuses_a_file_it_cannot_read_and_leaves_it(repo, tmp_path, capsys, text):
    settings = _home() / ".codex/hooks.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(text)
    assert run("init", "--merge-hook", "--agent", "codex", store_dir=tmp_path / "store") == 1
    err = capsys.readouterr().err
    assert f"{settings} cannot be read" in err and "left it unchanged" in err, err
    assert settings.read_text() == text


def test_merge_hook_waits_for_the_skill_link_the_hook_runs(repo, tmp_path, capsys):
    """The hook runs session_start.sh through the skill link: merged before
    the link exists, it fails at every session start in every project."""
    settings = _home() / ".codex/hooks.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    store_dir = tmp_path / "store"
    assert run("init", "--merge-hook", "--agent", "codex", store_dir=store_dir) == 1
    assert "run `symbion init --yes --merge-hook --agent codex`" in capsys.readouterr().err
    assert settings.read_text() == "{}"
    assert run("init", "--yes", "--merge-hook", "--agent", "codex", store_dir=store_dir) == 0
    assert cli._hook_registered(settings)


def test_init_labels_the_pointer_by_what_git_will_take(repo, tmp_path, capsys):
    """`(git: not ignored)` said nothing of what to do (an adoption report,
    2026-10-13). A tracked pointer is a real mode, so the note offers both
    ways, and a pointer git already tracks gets neither."""
    (repo / ".gitignore").write_text(".claude/\n")
    assert run("init", "--yes", store_dir=repo.parent / "other-notes") == 0
    out = capsys.readouterr().out
    assert "-> ../other-notes (git: not ignored)" in out
    assert ("note: commit .symbion so each clone reads this store, or keep it out of "
            "git: echo .symbion >> .git/info/exclude") in out, out
    subprocess.run(["git", "-C", str(repo), "add", ".symbion"], check=True)
    assert run("init", "--yes", "--repoint", store_dir=repo.parent / "third-notes") == 0
    out = capsys.readouterr().out
    assert "-> ../third-notes (was " in out and "(git: tracked)" in out, out
    assert "keep it out of git" not in out


def test_summary_points_at_the_user_skill_before_a_write(repo, tmp_path, capsys, monkeypatch):
    """After bootstrap, agents learned symbion from `--help` and guesses:
    later sessions rarely loaded SKILL.md or ran `schema` (2026-09-24). The
    hook prints summary, so the pointer reaches every session. Under the
    plugin's hook (CLAUDE_PLUGIN_ROOT, measured in its environment by the
    spike) it names the plugin's skill, which fills the schema in; else a
    linked skill; with neither, nothing."""
    store.ensure_store(tmp_path / "store")
    assert run("add", "note", "--target", "project", "--body", "b", store_dir=tmp_path / "store") == 0
    text, d = _summary(tmp_path, capsys)        # an empty store has FIRST_CONTACT instead
    assert "SKILL.md" not in text and d["skill"] is None
    run("init", "--yes", "--agent", "codex", store_dir=tmp_path / "store")
    capsys.readouterr()
    text, d = _summary(tmp_path, capsys)
    assert d["skill"] == "~/.agents/skills/symbion/SKILL.md"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "plugin"))
    text, d = _summary(tmp_path, capsys)
    assert d["skill"] == "symbion:symbion"
    assert text.splitlines()[-1] == ("  before a write: load the symbion skill "
                                     "(symbion:symbion); "
                                     "`symbion schema` lists this store's kinds"), text


def test_summary_in_a_claude_shell_names_the_plugin_skill(repo, tmp_path, capsys, monkeypatch):
    """With the plugin on and the old link gone, a bare `summary` in Claude
    Code's shell named the Codex link, the first link that exists (2026-10-30)."""
    store.ensure_store(tmp_path / "store")
    assert run("add", "note", "--target", "project", "--body", "b", store_dir=tmp_path / "store") == 0
    run("init", "--yes", "--agent", "codex", store_dir=tmp_path / "store")
    settings = _home() / ".claude/settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps({"enabledPlugins": {"symbion@symbion": True}}))
    monkeypatch.setenv("CLAUDECODE", "1")
    capsys.readouterr()
    assert _summary(tmp_path, capsys)[1]["skill"] == "symbion:symbion"
    # Codex's hook names its reader; a Codex started from Claude Code inherits CLAUDECODE.
    monkeypatch.setenv("SYMBION_AUTHOR", "codex")
    assert _summary(tmp_path, capsys)[1]["skill"] == "~/.agents/skills/symbion/SKILL.md"


import tomllib

from symbion import kinds as K


def test_init_writes_the_default_kinds_table_that_round_trips(repo, tmp_path):
    store = tmp_path / "store"
    assert run("init", "--yes", store_dir=store) == 0
    d = tomllib.loads((store / "symbion.toml").read_text())
    assert K.parse_kinds(d["kinds"]) == K.DEFAULT_KINDS
    assert K.is_declared(store) is True


def test_skill_embeds_the_schema_command_and_carries_no_kinds_table():
    text = (SKILL_DIR / "SKILL.md").read_text()
    assert "!`symbion schema`" in text
    assert "| `check` |" not in text, "the static kinds table is gone; the command is the table"
    assert "resolve <id> [--result" in text or "--result" in text


def test_init_starter_toml_carries_a_resolvers_block_that_parses(repo, tmp_path):
    store = tmp_path / "store"
    assert run("init", "--yes", store_dir=store) == 0
    text = (store / "symbion.toml").read_text()
    assert "[resolvers]" in text.splitlines() and "out=$(" in text and "fragment" in text
    assert tomllib.loads(text)["resolvers"] == {}     # the header itself, its entries commented


def test_init_starter_toml_offers_shared_above_its_first_table(repo, tmp_path):
    """The setting was findable only in the docs; uncommented in place, it reads."""
    d = tmp_path / "store"
    assert run("init", "--yes", store_dir=d) == 0
    toml = d / "symbion.toml"
    text = toml.read_text()
    assert "\n# shared = true" in text
    toml.write_text(text.replace("\n# shared = true", "\nshared = true", 1))
    assert store.shared(d)


def test_a_new_store_takes_file_targets_and_an_older_one_names_its_lines(repo, tmp_path, capsys):
    """`init` writes the `file` catalog on: every /symbion:setup turned it on in
    adoption, an edit outside the repo that Claude Code asked about, and the user
    reversed the 2026-10-09 call that kept it commented (2026-11-04). A store
    from before still refuses `--target file:…`, naming the commented lines;
    uncommenting exactly those makes a note on any file land, not only a `.py` one."""
    store = tmp_path / "store"
    assert run("init", "--yes", store_dir=store) == 0
    (repo / "main.rs").write_text("x")
    capsys.readouterr()
    assert run("add", "note", "--target", "file:main.rs", "--body", "a new store",
               store_dir=store) == 0
    assert "taken as typed" not in capsys.readouterr().err
    toml = store / "symbion.toml"
    text = toml.read_text()
    for line in ('file = "git ls-files --cached --others --exclude-standard"', 'file = "git"'):
        assert f"\n{line}" in text, line
        text = text.replace(f"\n{line}", f"\n# {line}", 1)
    toml.write_text(text)                       # the starter as init wrote it before
    assert run("add", "note", "--target", "file:main.rs", "--body", "an older store",
               store_dir=store) == 2
    err = capsys.readouterr().err
    m = re.search(r"uncomment `file =` in \S+: line (\d+) under \[catalogs\], "
                  r"line (\d+) under \[renames\]", err)
    assert m, err
    lines = toml.read_text().splitlines()
    for n in m.groups():
        lines[int(n) - 1] = lines[int(n) - 1].removeprefix("# ")
    toml.write_text("\n".join(lines) + "\n")
    assert run("add", "note", "--target", "file:main.rs", "--body", "an older store",
               store_dir=store) == 0
    assert "taken as typed" not in capsys.readouterr().err


@pytest.mark.parametrize("term, tty, says", [
    pytest.param("xterm", True, True, marks=pytest.mark.skipif(
        os.name == "nt", reason="rich reads a piped Windows console as legacy, which "
                                "takes no ANSI codes, so term prints no colour")),
    ("xterm-256color", True, False), ("xterm", False, False)])
def test_init_at_a_16_colour_terminal_names_the_fix(repo, tmp_path, term, tty, says):
    """At 16 colours the palette falls back to plainer colours, and the
    terminal usually does more than its TERM says: init, run by a person,
    names the fix. An agent has no tty, so it hears nothing (the user,
    2026-10-06)."""
    env = {k: v for k, v in os.environ.items() if k not in ("COLORTERM", "NO_COLOR")}
    env.update(TERM=term, FORCE_COLOR="1", HOME=str(tmp_path))
    script = ("import sys; sys.stdout.isatty = lambda: True\n" if tty else "") + \
        "from symbion import cli; cli.main(['init'])"
    r = subprocess.run([sys.executable, "-c", script], cwd=repo, env=env,
                       capture_output=True, text=True, encoding="utf-8")
    assert ("set COLORTERM=truecolor, or a TERM ending in -256color" in r.stdout) is says, \
        r.stdout + r.stderr


def test_skill_documents_resolvers_next_to_catalogs():
    assert "`catalogs.md`" in (SKILL_DIR / "SKILL.md").read_text(), "the pointer an agent follows"
    text = (SKILL_DIR / "catalogs.md").read_text()
    assert "[resolvers]" in text
    assert "exit 2" in text.lower(), "the ambiguity contract is the part an agent has to know"
    assert "fragment" in text, "the numeric-catalog warning"


# ---- .symbion: init records a non-default store ----

def test_init_writes_no_pointer_for_the_default_store(repo, tmp_path):
    """The must-not-change direction: every project adopted before the
    pointer existed keeps a clean tree and needs no migration."""
    default = repo.parent / f"{repo.name}-notes"
    assert run("init", "--yes", store_dir=default) == 0
    assert not (repo / ".symbion").exists()


def test_init_records_a_non_default_store_as_a_relative_pointer(repo, tmp_path, capsys):
    """`symbion --dir ../other-notes init` is otherwise forgotten the moment
    the process exits: nothing in the repo remembers which store it used, so
    the next bare command silently starts a second one."""
    assert run("init", "--yes", store_dir=repo.parent / "other-notes") == 0
    assert (repo / ".symbion").read_text().strip() == "../other-notes"
    assert ".symbion" in capsys.readouterr().out
    from symbion import config
    assert config.store_dir(repo) == (repo.parent / "other-notes").resolve()


def test_init_records_a_store_outside_the_parent_as_an_absolute_pointer(repo, tmp_path):
    far = tmp_path / "far" / "away-notes"
    far.parent.mkdir()
    assert run("init", "--yes", store_dir=far) == 0
    assert (repo / ".symbion").read_text().strip() == far.resolve().as_posix()


def test_init_rerun_keeps_an_unchanged_pointer_quiet(repo, tmp_path, capsys):
    assert run("init", "--yes", store_dir=repo.parent / "other-notes") == 0
    capsys.readouterr()
    assert run("init", "--yes", store_dir=repo.parent / "other-notes") == 0
    assert ".symbion" not in capsys.readouterr().out
    assert (repo / ".symbion").read_text().strip() == "../other-notes"


def test_init_on_the_default_store_reports_a_pointer_that_disagrees(repo, tmp_path, capsys):
    """Reached with --dir or SYMBION_DIR naming the default while the tree
    points elsewhere. Deleting someone's pointer is not init's call, so it
    says so and changes nothing -- silence here would leave two stores and
    no clue which the next command uses."""
    (repo / ".symbion").write_text("../other-notes\n")
    assert run("init", "--yes", store_dir=repo.parent / f"{repo.name}-notes") == 0
    out = capsys.readouterr().out
    assert ".symbion" in out and "other-notes" in out
    assert (repo / ".symbion").read_text().strip() == "../other-notes"


@pytest.mark.parametrize("form", ["relative", "absolute"])
def test_init_on_the_default_store_is_quiet_about_a_pointer_that_names_it(repo, tmp_path, capsys, form):
    """The pointer is compared by where it RESOLVES, not by existing.
    Measured 2026-09-22 in two adopting projects: `.symbion` read
    `../<name>-notes`, the default store itself, and a re-run of init told
    the user to delete it as stale."""
    default = repo.parent / f"{repo.name}-notes"
    value = f"../{default.name}" if form == "relative" else str(default.resolve())
    (repo / ".symbion").write_text(value + "\n")
    assert run("init", "--yes", store_dir=default) == 0
    assert ".symbion" not in capsys.readouterr().out
    assert (repo / ".symbion").read_text().strip() == value


def test_init_under_symbion_dir_does_not_repoint_the_project(repo, tmp_path, monkeypatch, capsys):
    """SYMBION_DIR is per-invocation and often set by a wrapper; a pointer is
    durable. Measured 2026-09-11: `SYMBION_DIR=<scratch> symbion init`, run
    with cwd in a real project to test something unrelated, pointed that
    project at the scratch store -- and a bare command there then reads an
    empty store, which prints nothing and reads as "no store here".

    The contrast is the point: the SAME store named with `--dir` still writes
    the pointer, because that is typed on purpose."""
    scratch = tmp_path / "scratch-notes"
    monkeypatch.setenv("SYMBION_DIR", str(scratch))
    assert cli.main(["init", "--yes"]) == 0
    assert not (repo / ".symbion").exists(), "the env var must not become durable"
    out = capsys.readouterr().out
    assert "SYMBION_DIR" in out, "silent in effect is how this went unnoticed; say why no pointer"

    assert run("init", "--yes", store_dir=scratch) == 0
    assert (repo / ".symbion").read_text().strip() == "../scratch-notes"


@pytest.mark.parametrize("how", ["pointer", "default"])
def test_init_leaves_a_project_that_reads_a_store_on_it(repo, tmp_path, capsys, how):
    """From an adopter, 2026-10-02: `--dir <scratch> init`, run inside a
    project to try a `[kinds]` change, repointed the project's tracked
    `.symbion` at the scratch store. Deleting the scratch store then broke
    every command there. `--dir` means "that store, leave mine alone" for
    every other verb. So init creates the store it names, and changes which
    store the project reads only with --repoint. Both ways a project reads
    a store: a pointer, and the default sibling with no pointer."""
    if how == "pointer":
        current = repo.parent / "shared-notes"
        (repo / ".symbion").write_text("../shared-notes\n# why: shared with a sibling\n")
    else:
        current = repo.parent / f"{repo.name}-notes"
    store.ensure_store(current)
    before = (repo / ".symbion").read_text() if how == "pointer" else None
    scratch = tmp_path / "scratch-notes"
    assert run("init", "--yes", store_dir=scratch) == 0
    assert store.exists(scratch), "the store it names is what was asked for"
    assert ((repo / ".symbion").read_text() if (repo / ".symbion").exists() else None) == before
    out = capsys.readouterr().out
    assert f"this project reads {current}" in out and "--repoint" in out, out

    assert run("init", "--yes", "--repoint", store_dir=scratch) == 0
    assert (repo / ".symbion").read_text().strip() == "../scratch-notes"
    assert "no longer read from here" in capsys.readouterr().out


def test_init_leaves_a_tracked_pointer_whose_store_is_missing_here(repo, tmp_path, capsys):
    """A shared-store trial, 2026-10-27: a person in another folder layout ran
    `--dir <their store> init --yes`, and init rewrote the repo's committed
    `.symbion` to an absolute path. Missing here is not broken: it names the
    store for every clone in the team's layout, and the next `git commit -a`
    would break theirs. So a tracked pointer changes only with --repoint."""
    (repo / ".symbion").write_text("../team-notes\n")
    _git(repo, "add", ".symbion")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "pointer")
    mine = tmp_path / "elsewhere" / "team-notes"
    assert run("init", "--yes", store_dir=mine) == 0
    assert store.exists(mine), "the store it names is what was asked for"
    assert (repo / ".symbion").read_text() == "../team-notes\n"
    out = capsys.readouterr().out
    assert f"not writing {repo / '.symbion'}: git tracks it" in out and "--repoint" in out, out

    assert run("init", "--yes", "--repoint", store_dir=mine) == 0
    assert (repo / ".symbion").read_text().strip() == mine.resolve().as_posix()


def test_init_without_yes_lists_each_change_and_makes_none(repo, tmp_path, capsys):
    """The user's call, 2026-10-01: init is installed from pipx, so whoever
    runs it has not read its source, and two of its writes are instruction
    surfaces every Claude Code session reads. A run without --yes names each
    path and what it would do to it, writes nothing, and exits 1, so a run
    whose output was thrown away still fails."""
    s = repo.parent / "other-notes"
    assert run("init", store_dir=s) == 1
    out = capsys.readouterr().out
    for line in (f"will create {s}", f"will write {s / 'symbion.toml'}",
                 f"will write {s / 'README.md'}",
                 f"will write {repo / '.symbion'} -> ../other-notes"):
        assert line in out, out
    assert out.splitlines()[-1] == "nothing written: re-run with --yes to make these changes"
    assert not s.exists() and not (_home() / ".claude").exists()
    assert not (repo / ".symbion").exists()


def test_init_without_yes_on_a_set_up_project_has_nothing_to_change(repo, tmp_path, capsys):
    """A re-run checks the setup. When every line is a keep, there is nothing
    for --yes to do, so it says so and exits 0."""
    s = tmp_path / "store"
    assert run("init", "--yes", store_dir=s) == 0
    capsys.readouterr()
    assert run("init", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "will keep" in out and out.splitlines()[-1] == "nothing to change", out
    assert not [ln for ln in out.splitlines() if ln.startswith("will ")
                and not ln.startswith("will keep")], out


_IGNORES = ".lock\n.tmp.*\n__pycache__/\n.DS_Store\n"


@pytest.mark.parametrize("ignore, added, after", [
    ("cache/\n", ".lock, .tmp.*, __pycache__/, .DS_Store", "cache/\n" + _IGNORES),
    ("cache/", ".lock, .tmp.*, __pycache__/, .DS_Store", "cache/\n" + _IGNORES),   # no final newline: cache/ stays whole
    (".lock\n__pycache__/\n", ".tmp.*, .DS_Store", ".lock\n__pycache__/\n.tmp.*\n.DS_Store\n"),
    (None, ".lock, .tmp.*, __pycache__/, .DS_Store", _IGNORES),   # none: the file init writes is named too
])
def test_init_makes_an_existing_repo_a_store_and_says_so(repo, tmp_path, capsys, ignore, added,
                                                         after):
    """A user adopting a repo that holds files and commits (a notes vault) read
    `created DIR (the store: a git repo)`: init created neither, and kept the
    history. Its `.gitignore`, which init wrote only when absent, lacked the
    lock, so the next `commit` took `.lock` (2026-11-26). init says it makes
    the repo a store, adds each missing line, and leaves files and history. With
    no `.gitignore`, the list named none, and `--yes` wrote one (audit, 2026-11-28)."""
    s = tmp_path / "vault"
    s.mkdir()
    _git(s, "init", "-q", "-b", "main")
    (s / "a.md").write_text("mine\n")
    if ignore is not None:
        (s / ".gitignore").write_text(ignore)
    _git(s, "add", "-A")
    _git(s, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "v0")
    head = subprocess.run(["git", "-C", str(s), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout
    adopt = f"{s} a store: its git repo, files and history stay"
    add = f"{added} to {s / '.gitignore'}"
    assert run("init", store_dir=s) == 1
    out = capsys.readouterr().out
    assert f"will make {adopt}" in out and f"will add {add}" in out, out
    assert "will create" not in out
    assert (s / ".gitignore").read_text() == ignore if ignore else not (s / ".gitignore").exists()
    assert run("init", "--yes", store_dir=s) == 0
    out = capsys.readouterr().out
    assert f"made {adopt}" in out and f"added {add}" in out, out
    assert (s / ".gitignore").read_text() == after and (s / "a.md").read_text() == "mine\n"
    assert subprocess.run(["git", "-C", str(s), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout == head
    for name in (".lock", ".tmp.notes.jsonl"):
        assert subprocess.run(["git", "-C", str(s), "check-ignore", "-q", name]).returncode == 0
    assert run("init", store_dir=s) == 0
    assert "will add" not in capsys.readouterr().out
    # HEAD holds no notes.jsonl, and diff-index reads no diff for it: the
    # write read as committed, and commit --dry-run listed no entry.
    assert run("add", "note", "--target", "project", "--body", "first", store_dir=s) == 0
    assert "1 entry not committed" in capsys.readouterr().err
    assert [r["body"] for r in store.pending_rows(s)] == ["first"]
    assert store._committed_lines(s) == set()


def test_init_makes_a_dir_with_files_a_store_and_says_so(repo, tmp_path, capsys):
    s = tmp_path / "vault"
    s.mkdir()
    (s / "a.md").write_text("mine\n")
    assert run("init", store_dir=s) == 1
    out = capsys.readouterr().out
    assert f"will make {s} a store: git init there, and its files stay" in out, out
    assert f"will add .lock, .tmp.*, __pycache__/, .DS_Store to {s / '.gitignore'}" in out, out
    assert "will create" not in out


def test_a_write_adds_the_lines_a_store_gitignore_lacks(tmp_path):
    """Every write runs ensure_store, so a store made before init appended
    them gets the lock and temp lines at its next write, and only once. It gets
    no line it can do without: two clones of a shared store that each add one
    refuse the next pull, so those wait for `init`."""
    store.ensure_store(tmp_path)
    assert (tmp_path / ".gitignore").read_text() == _IGNORES
    (tmp_path / ".gitignore").write_text("cache/\n")
    assert store.ensure_store(tmp_path) is True
    assert (tmp_path / ".gitignore").read_text() == "cache/\n.lock\n.tmp.*\n"
    assert store.ensure_store(tmp_path) is False


def _bare_push(store_dir):
    return subprocess.run(["git", "-C", str(store_dir), "push"],
                          capture_output=True, text=True)


def test_init_sets_the_upstream_so_a_bare_push_works(repo, tmp_path, capsys):
    """`git push origin --all` sets no upstream, so a later bare `git push`
    did nothing and its error was invisible in a `| tail -1` (2026-09-22).
    Both directions: the bare push fails BEFORE init, or this proves
    nothing; it succeeds after, and the unpushed count reads 0."""
    from symbion import gitref, store
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    _git(store_dir, "remote", "add", "origin", str(bare))
    (store_dir / "notes.jsonl").write_text("")
    _git(store_dir, "add", "-A")
    _git(store_dir, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c0")
    assert _bare_push(store_dir).returncode != 0, "no upstream yet: a bare push must fail here"
    assert gitref.unpushed(store_dir) == 1

    assert run("init", store_dir=store_dir) == 1
    assert "will set upstream origin/" in capsys.readouterr().out
    assert _bare_push(store_dir).returncode != 0, "a run without --yes sets nothing"
    assert run("init", "--yes", store_dir=store_dir) == 0
    r = _bare_push(store_dir)
    assert r.returncode == 0, r.stderr
    assert gitref.unpushed(store_dir) == 0


def test_init_leaves_a_store_without_a_remote_alone(repo, tmp_path):
    from symbion import gitref
    store_dir = tmp_path / "store"
    assert run("init", "--yes", store_dir=store_dir) == 0
    assert gitref.unpushed(store_dir) is None
    cfg = subprocess.run(["git", "-C", str(store_dir), "config", "--get-regexp", r"branch\..*\.remote"],
                         capture_output=True, text=True)
    assert cfg.stdout == "", cfg.stdout
