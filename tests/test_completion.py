import os
import re
import subprocess
import sysconfig
import tempfile
from pathlib import Path

from symbion import cli, store

# The console script this suite runs under (test_hook.py says why not `which`).
SYMBION = str(Path(sysconfig.get_path("scripts")) / "symbion")


def tab(line, cwd, **extra):
    """{completion: description} for a TAB press at the end of `line`, as
    zsh asks for it: the shell runs `symbion` bare with the line in the
    environment, and argcomplete answers `value:description` per line. A
    colon inside a value comes back escaped."""
    fd, out = tempfile.mkstemp()
    os.close(fd)
    env = {**os.environ, "_ARGCOMPLETE": "1", "_ARGCOMPLETE_SHELL": "zsh",
           "_ARGCOMPLETE_SUPPRESS_SPACE": "1", "_ARGCOMPLETE_IFS": "\n",
           "COMP_LINE": line, "COMP_POINT": str(len(line)),
           "_ARGCOMPLETE_STDOUT_FILENAME": out, **extra}
    try:
        r = subprocess.run([SYMBION], cwd=cwd, env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        text = Path(out).read_text()
    finally:
        os.unlink(out)
    pairs = (re.fullmatch(r"((?:\\.|[^\\:])*):(.*)", x).groups() for x in text.split("\n") if x)
    return {re.sub(r"\\(.)", r"\1", v): d for v, d in pairs}


def _store(tmp_path):
    d = tmp_path / "store"
    store.ensure_store(d)
    return d


def _main(d, *argv):
    assert cli.main(["--dir", str(d), *argv]) == 0


def _ids(d):
    return {n.body.split("\n")[0]: n.id for n in store.heads(store.load(d))}


def test_completion_prints_shell_code_outside_a_repo(tmp_path, monkeypatch, capsys):
    """An rc file runs it wherever the shell starts, which is rarely a repo."""
    monkeypatch.chdir(tmp_path)
    assert cli.main(["completion", "zsh"]) == 0
    assert capsys.readouterr().out.startswith("#compdef symbion")


def test_verbs_complete_outside_a_repo(tmp_path):
    assert tab("symbion ar", tmp_path) == {"arc": "campaigns: a checklist of entries across objects"}


def test_kinds_are_the_store_s_own_with_their_when(tmp_path):
    d = _store(tmp_path)
    (d / "symbion.toml").write_text(
        '[kinds]\nanomaly = { status = true, when = "off the curve" }\nnote = {}\n')
    assert tab(f"symbion --dir {d.as_posix()} add ", tmp_path) == {"anomaly": "off the curve", "note": ""}


def test_resolve_offers_open_rows_and_show_every_head(tmp_path):
    d = _store(tmp_path)
    for kind, body in (("bug", "open bug"), ("bug", "fixed bug"), ("note", "a note")):
        _main(d, "add", kind, "--target", "item:x", "--body", body)
    fixed = _ids(d)["fixed bug"]
    _main(d, "resolve", fixed, "--body", "done")
    ids = _ids(d)

    got = tab(f"symbion --dir {d.as_posix()} resolve ", tmp_path)
    assert got == {ids["open bug"]: "[bug] item:x  open bug"}
    assert set(tab(f"symbion --dir {d.as_posix()} show ", tmp_path)) == set(ids.values())
    assert ids["fixed bug"] == fixed                 # a resolve keeps the row's id


def test_a_target_completes_its_type_then_names_from_targets_and_refs(tmp_path):
    d = _store(tmp_path)
    _main(d, "add", "note", "--target", "item:a b", "--ref", "item:c", "--body", "n")
    assert {"item:", "project"} <= set(tab(f"symbion --dir {d.as_posix()} context --target ", tmp_path))
    assert set(tab(f"symbion --dir {d.as_posix()} context --target item:", tmp_path)) == {"item:a b", "item:c"}


def test_tags_complete_with_their_counts(tmp_path):
    d = _store(tmp_path)
    for tags in (["ux"], ["ux", "cli"]):
        _main(d, "add", "note", "--target", "item:x", "--body", "n",
              *(a for t in tags for a in ("--tag", t)))
    assert tab(f"symbion --dir {d.as_posix()} list --tag ", tmp_path) == {"ux": "2 entries", "cli": "1 entry"}
    for flag in ("--tag", "--not-tag"):
        assert tab(f"symbion --dir {d.as_posix()} commit {flag} ", tmp_path) == \
            tab(f"symbion --dir {d.as_posix()} list --tag ", tmp_path), flag


def test_dir_on_the_line_names_the_store_for_arcs(tmp_path):
    d = _store(tmp_path)
    _main(d, "arc", "create", "--name", "Tidy docs")
    assert tab(f"symbion --dir {d.as_posix()} arc todo ", tmp_path) == {"tidy-docs": "Tidy docs"}


def test_a_flag_that_reads_a_file_completes_paths(tmp_path):
    """--result-file and the rest read a file as --body-file does, and TAB
    after them gave nothing (2026-12-20)."""
    d = _store(tmp_path)
    (tmp_path / "verdict.md").write_text("x")
    for verb in ("add check --body-file", "add check --checked-file", "resolve x --result-file",
                 "supersede x --append-file", "supersede x --prepend-file"):
        assert "verdict.md" in tab(f"symbion --dir {d.as_posix()} {verb} ver", tmp_path), verb


def test_paths_complete_without_a_working_bash(tmp_path):
    """argcomplete's own file completer asks `bash`, and an answer of nothing is
    all it gives when that fails. On Windows `bash` can be WSL's launcher with no
    Linux behind it, where TAB gave no path (windows-latest, 2026-12-28)."""
    d = _store(tmp_path)
    (tmp_path / "sub").mkdir()
    for f in ("verdict.md", "sub/very.md", ".hidden.md"):
        (tmp_path / f).write_text("x")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "bash").write_text("#!/bin/sh\nexit 1\n")
    (fake / "bash").chmod(0o755)
    path = f"{fake}{os.pathsep}{os.environ['PATH']}"
    for typed, want in (("ver", {"verdict.md"}), ("sub", {"sub/"}), ("sub/v", {"sub/very.md"}),
                        ("./ver", {"./verdict.md"}), (".h", {".hidden.md"}), ("none/x", set())):
        got = tab(f"symbion --dir {d.as_posix()} add check --body-file {typed}", tmp_path, PATH=path)
        assert set(got) == want, typed
