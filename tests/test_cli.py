import argparse
import collections
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from symbion import api, cli, gitref, store
from symbion import summary as summ


_WRITES = {"add", "resolve", "supersede", "commit", "rename"}
_ARC_WRITES = {("arc", v) for v in ("create", "seed", "rename", "archive", "unarchive", "describe", "phases", "move")}


def _commit(store_dir, capsys):
    """Commit the store, every writer's rows."""
    assert run("commit", "--all", store_dir=store_dir) == 0
    capsys.readouterr()


def _earlier(store_dir, capsys, nid):
    """The id an edit gave the version it replaced: the row keeps `nid`."""
    assert run("show", nid, "--json", store_dir=store_dir) == 0
    return json.loads(capsys.readouterr().out)[0]["supersedes"]


def run(*args, store_dir):
    """A write refuses a store `init` never made, so a write verb here first
    makes `store_dir` one, as the first write itself once did: a read of a
    fresh dir still finds no store. A test of the refusal calls cli.main."""
    if set(args[:1]) & _WRITES or tuple(args[:2]) in _ARC_WRITES:
        store.ensure_store(store_dir)
    return cli.main(["--dir", str(store_dir), *args])


def _sans_pending(err: str) -> str:
    """stderr without the `N rows not committed` line every write ends with,
    or an arc write's `arcs.jsonl not committed`."""
    return re.sub(r"(?m)^note: (?:\d+ (?:entry|entries)|arcs\.jsonl) not committed\b.*\n", "",
                  err)


def _pipe_has_no_id() -> bool:
    """Windows and OpenBSD give a pipe no file id, so there no two streams read as one."""
    r, w = os.pipe()
    try:
        return not os.fstat(w).st_ino
    finally:
        os.close(r)
        os.close(w)


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True)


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


def _seeded_reconcile_arc(tmp_path):
    """An arc with one live task (thing:live1) and one stale
    task (thing:stale1) -- 'thing' catalogs to exactly ["live1"], and
    [renames] is left unconfigured so stale1 has no rename evidence."""
    (tmp_path / "symbion.toml").write_text('[catalogs]\nthing = "echo live1"\n')
    run("arc", "create", "--name", "x", "--scope", "thing", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "thing", "--name", "live1", "--name", "stale1",
        store_dir=tmp_path)
    return aid


def test_author_default_precedence_chain(monkeypatch):
    """Four branches -- --author > SYMBION_AUTHOR > "claude" if CLAUDECODE >
    git user.name > "user" -- with no regression lock before this; it cost
    two commits and a spec amendment to get right."""
    monkeypatch.delenv("SYMBION_AUTHOR", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)

    # 1: --author wins outright, consulting nothing else.
    assert cli._resolved_author(argparse.Namespace(author="explicit")) == "explicit"

    # 2: SYMBION_AUTHOR wins over CLAUDECODE when both are set.
    monkeypatch.setenv("SYMBION_AUTHOR", "envperson")
    monkeypatch.setenv("CLAUDECODE", "1")
    assert api.author_default() == "envperson"
    monkeypatch.delenv("SYMBION_AUTHOR")

    # 3: CLAUDECODE, with SYMBION_AUTHOR absent, over a git user.name.
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="gitperson\n"))
    assert api.author_default() == "claude"
    monkeypatch.delenv("CLAUDECODE")

    # 4: neither set -- falls through to `git config user.name`.
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="gitperson\n"))
    assert api.author_default() == "gitperson"

    # 5: git config empty too -- the final fallback.
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=""))
    assert api.author_default() == "user"


def test_the_users_words_sign_with_the_stores_git_name(tmp_path, capsys, monkeypatch):
    """A project that commits as its agent sets its own user.name to the
    agent's, so `--author "$(git config user.name)"`, read in the project,
    signed the user's words with the agent's name (the 0.16.0 docs review,
    2026-11-13). `--author @user` reads the store's, as the GUI signs, and so
    does the default a terminal's write falls back to."""
    proj, notes = tmp_path / "proj", tmp_path / "proj-notes"
    _git(tmp_path, "init", "-q", str(proj))
    _git(proj, "config", "user.name", "Agent")
    store.ensure_store(notes)
    _git(notes, "config", "user.name", "Person")
    monkeypatch.chdir(proj)
    assert run("add", "note", "--target", "project", "--author", "@user", "--body",
               "the user's own words", store_dir=notes) == 0
    assert run("add", "note", "--target", "project", "--body", "typed at a terminal",
               store_dir=notes) == 0
    rows = notes / "rows.jsonl"
    rows.write_text(json.dumps({"kind": "note", "target": "project", "author": "@user",
                                "body": "a batch row in the user's words"}) + "\n")
    assert run("add", "--from-json", str(rows), store_dir=notes) == 0
    assert [n.author for n in store.load(notes)] == ["Person"] * 3
    capsys.readouterr()
    assert run("list", "--author", "@user", store_dir=notes) == 0
    assert capsys.readouterr().out.startswith("3 of 3 match --author Person\n")
    assert api.author_default(tmp_path / "not-made-yet") == "Agent", "no store yet: the caller's"
    # An exported SYMBION_AUTHOR=@user reads as the flag does: `add` resolved
    # it and the other verbs stored `@user` (audit, 2026-12-16).
    monkeypatch.setenv("SYMBION_AUTHOR", "@user")
    nid = store.load(notes)[0].id
    assert run("supersede", nid, "--append", "--body", "more of the same", store_dir=notes) == 0
    assert run("arc", "create", "--name", "camp", store_dir=notes) == 0
    assert store.chain_tip(store.load(notes), nid).author == "Person"
    assert store.load_arcs(notes)[0].author == "Person"
    assert api.gui_author(notes) == "Person", "the GUI's rule reads it too"


def test_add_echoes_the_new_id(tmp_path, capsys):
    assert run("add", "--kind", "decision", "--type", "project",
               "--body", "b", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == store.load(tmp_path)[0].id


def test_list_json_is_parseable(tmp_path, capsys):
    run("add", "--kind", "note", "--type", "item", "--name", "a b c", "--body", "stub",
        store_dir=tmp_path)
    capsys.readouterr()  # discard the `add` id; capsys accumulates across
                         # calls in one test, and it would otherwise leak
                         # into the --json output as leading non-JSON text
    run("list", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["target"]["name"] == "a b c", \
        "--json is what removes whitespace-token parsing"


def test_add_takes_the_kind_positionally_and_the_target_as_context_spells_it(tmp_path, capsys):
    """`add decision --target file:CLAUDE.md` was the shape agents guessed
    for add; `context --target` spells a target that way, so the guess was
    reasonable. Both spellings
    reach the same row, and a project target needs no name."""
    assert run("add", "decision", "--target", "item:a b", "--body", "x", store_dir=tmp_path) == 0
    assert run("add", "note", "--target", "project:", "--body", "1", store_dir=tmp_path) == 0
    assert run("add", "note", "--target", "project", "--body", "2", store_dir=tmp_path) == 0
    capsys.readouterr()
    run("list", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert sorted((r["kind"], r["target"]["type"], r["target"]["name"]) for r in rows) == [
        ("decision", "item", "a b"), ("note", "project", None), ("note", "project", None)]


@pytest.mark.parametrize("argv", [
    ("add", "note", "--kind", "task", "--type", "project"),
    # a --type that agrees with the target's is one spelling (2026-11-28); one that differs is two
    ("add", "--kind", "note", "--target", "item:a", "--type", "project"),
    ("add", "--kind", "note", "--target", "item:a", "--name", "a"),
])
def test_add_refuses_two_spellings_of_one_field(tmp_path, capsys, argv):
    assert run(*argv, store_dir=tmp_path) == 2
    assert "not both" in capsys.readouterr().err
    assert not store.load(tmp_path)


@pytest.mark.parametrize("kind,argv,fix", [
    # Each of these refusals was followed by `resolve --help` and a retry;
    # the message named the rule, not the fix.
    ("task", ("--result", "r"), "--body"),
    ("prediction", (), '--result "'),
    # `supersede <id>` alone sent a newcomer to `supersede --status resolved`,
    # which printed the same error (2026-09-26): name the plain row's exit.
    ("note", (), "`supersede <id> --add-tag retired`"),
])
def test_a_resolve_refusal_names_the_command_that_works(tmp_path, capsys, kind, argv, fix):
    store.ensure_store(tmp_path)
    (tmp_path / "symbion.toml").write_text(
        '[kinds]\ntask = { status = true }\nnote = {}\n'
        'prediction = { status = true, verdict = true }\n')
    run("add", kind, "--target", "project", "--body", "stub",
        *(["--checked", "c"] if kind == "prediction" else []), store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("resolve", nid, *argv, store_dir=tmp_path) != 0
    assert fix in capsys.readouterr().err


def test_list_grep_searches_whole_bodies_and_names_what_it_hid(tmp_path, capsys):
    """`list --all | grep X` read the 25-row text page, dropped its header,
    returned nothing, and the next row claimed the store held nothing on X,
    beside a prediction about exactly that.
    --grep reads every head's body, target name, checked and result, takes
    `a|b`, ignores case, and keeps the `N of M match` header."""
    run("add", "note", "--target", "project", "--body", "cache_hits will sit EMPTY", store_dir=tmp_path)
    run("add", "note", "--target", "item:config.ini parse line", "--body", "stub", store_dir=tmp_path)
    old = capsys.readouterr().out.split()[-1]
    run("add", "note", "--target", "project", "--body", "SMTP host in a body", store_dir=tmp_path)
    hid = capsys.readouterr().out.strip()
    for i in range(30):          # newer than the hits: a grep over a 25-row page misses them
        run("add", "note", "--target", f"item:filler{i}", "--body", "nothing here", store_dir=tmp_path)
    capsys.readouterr()
    _commit(tmp_path, capsys)
    run("supersede", hid, "--body", "gone", store_dir=tmp_path)
    capsys.readouterr()

    run("list", "--grep", "cache|parse", "--json", store_dir=tmp_path)
    got = json.loads(capsys.readouterr().out)
    assert sorted(r["target"]["name"] or r["body"] for r in got) == [
        "cache_hits will sit EMPTY", "config.ini parse line"], got
    assert old in {r["id"] for r in got}

    run("list", "--grep", "smtp", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head.startswith("0 of 33 match --grep smtp") and "+1 superseded (--all)" in head, head

    assert run("list", "--grep", "(", store_dir=tmp_path) == 2
    assert "--grep" in capsys.readouterr().err
    # a check's run and result: words its body and target lack
    assert run("add", "check", "--target", "item:k", "--checked", "zqx-runner", "--result",
               "qzx-verdict", store_dir=tmp_path) == 0
    capsys.readouterr()
    for word in ("zqx-runner", "qzx-verdict"):
        run("list", "--grep", word, "--json", store_dir=tmp_path)
        assert [r["target"]["name"] for r in json.loads(capsys.readouterr().out)] == ["k"], word


def test_list_grep_reads_tags(tmp_path, capsys):
    """`--grep gui` missed a row tagged gui whose text never said gui (the
    user, 2026-10-02): a writer tags a subject the text does not name."""
    run("add", "note", "--target", "project", "--body", "the drawer slides over",
        "--tag", "gui", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "nothing", store_dir=tmp_path)
    capsys.readouterr()
    for pattern in (["gui"], ["#gui", "-F"]):
        run("list", "--grep", *pattern, "--json", store_dir=tmp_path)
        got = json.loads(capsys.readouterr().out)
        assert [r["body"] for r in got] == ["the drawer slides over"], pattern


def test_list_grep_reads_measurements(tmp_path, capsys):
    """A measurement one day wrong was found only by accident: `--grep` over
    its name and its value read 0 entries (2026-10-14). Each one is searched
    as `name=value`, the way `list` prints it."""
    run("add", "measurement", "--target", "project", "--body", "deploy",
        "--measure", "t_epoch=1700000000", "--measure", "ratio=0.25", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "nothing", store_dir=tmp_path)
    capsys.readouterr()
    for pattern in (["t_epoch"], ["1700000000"], ["^ratio=0.25$"], ["t_epoch=17", "-F"]):
        run("list", "--grep", *pattern, "--json", store_dir=tmp_path)
        got = json.loads(capsys.readouterr().out)
        assert [r["body"] for r in got] == ["deploy"], pattern


def test_list_grep_prints_a_hidden_match_from_just_before_it(tmp_path, capsys):
    """A search before a write printed entries with no sign of why each was
    there: of the entries real patterns found, more than half matched only
    past a clipped line, and the reader guessed, ran `show`, or took `--json`
    through a script (2026-11-09). An entry whose match no printed line shows
    prints the line that holds it from just before the match; any other
    prints as it did."""
    def add(*a):
        assert run("add", *a, store_dir=tmp_path) == 0
        return capsys.readouterr().out.strip()

    def rows(*a):
        """{id: the lines a piped listing prints below its first line}"""
        assert run("list", *a, store_dir=tmp_path) == 0
        out, cur = {}, None
        for ln in capsys.readouterr().out.splitlines():
            if m := re.search(r"(\d{8}-\d{6}-\d{6}-[0-9a-f]{3})$", ln):
                cur = out.setdefault(m.group(1), [])
            elif cur is not None and ln.startswith("    "):
                cur.append(ln.strip())
        return out
    lead, pad = "The cache is cut at start. ", "filler words "
    deep = add("note", "--target", "item:a", "--body",
               lead + pad * 60 + "the needle sits here, far past the lead. " + "after " * 40)
    near = add("note", "--target", "item:a", "--body", "A needle in the lead. " + pad * 60)
    tagged = add("note", "--target", "item:a", "--tag", "needle", "--body",
                 lead + pad * 61 + "a needle past the lead too")
    check = add("check", "--target", "item:a", "--external", "--result", "it passed",
                "--checked", "ran the suite " + "again " * 60 + "with the needle flag",
                "--body", "A check of the cache.")
    got = rows("--grep", "needle")
    (line,) = got[deep]
    assert line.startswith("…") and "the needle sits here" in line and lead.strip() not in line, line
    assert len(line) <= summ.LIST_BODY_CHARS, len(line)
    assert got[near] == [summ.clip("A needle in the lead. " + pad * 60, summ.LIST_BODY_CHARS)]
    assert got[tagged][0].startswith(lead.strip()), "its tag on the first line shows the match"
    checked, result, body = got[check]
    assert checked.startswith("checked: …") and checked.endswith("with the needle flag"), checked
    assert (result, body) == ("result: it passed", "A check of the cache."), got[check]
    assert rows("--grep", "sits here,", "-F")[deep][0].startswith("…"), "a literal too"
    # A match the added line shows is shown: the body keeps its clip (audit, 2026-11-12)
    answered = add("note", "--target", "item:b", "--author", "claude", "--body", lead + pad * 30)
    assert run("supersede", answered, "--append", "--body", "the needle answer", "--author",
               "human", store_dir=tmp_path) == 0
    answered = capsys.readouterr().out.strip()
    clipped, said = rows("--grep", "needle answer")[answered]
    assert clipped.startswith(lead.strip()) and said.endswith(": the needle answer"), (clipped, said)
    assert rows()[deep][0].startswith(lead.strip()), "no --grep: the lead, as before"
    assert rows("--grep", "needle", "--full")[deep][-1].startswith(lead.strip()), "--full: whole"


def test_supersede_target_moves_one_entry(tmp_path, capsys):
    """`--target` moves one entry and keeps its id; `rename` moves every
    entry on a name. Beside `--add-tag`, it is not dropped by the tag-only
    fast path, which takes no field but the tags."""
    run("add", "note", "--target", "item:a", "--body", "one", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("add", "note", "--target", "item:a", "--body", "two", store_dir=tmp_path)
    capsys.readouterr()
    assert run("supersede", nid, "--target", "item:b", "--add-tag", "t", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == nid
    heads = {n.body: n for n in store.heads(store.load(tmp_path))}
    assert (heads["one"].target.name, list(heads["one"].tags)) == ("b", ["t"])
    assert heads["two"].target.name == "a"


def test_list_grep_takes_greps_dash_i_as_a_no_op(tmp_path, capsys):
    """Agents carried grep's `-i` over, and `--grep -i PATTERN` refused with
    `expected one argument` (repeatedly, 2026-10-14)."""
    run("add", "note", "--target", "project", "--body", "Drawer", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "nothing", store_dir=tmp_path)
    capsys.readouterr()
    for argv in (["--grep", "-i", "drawer"], ["-i", "--grep", "drawer"], ["--grep", "drawer", "-i"]):
        assert run("list", *argv, "--json", store_dir=tmp_path) == 0, argv
        got = json.loads(capsys.readouterr().out)
        assert [r["body"] for r in got] == ["Drawer"], argv


def test_list_grep_finds_a_pasted_id_as_the_gui_search_does(tmp_path, capsys):
    """`--grep 412907-3be`, a row's id tail as handoffs cite it, read `0 of
    N match` while `show` found the row (2026-10-07): the pattern reads
    text, not ids. A pasted id or tail joins the hits by the GUI search's
    rule, and a superseded one brings its current row. Digits inside an id
    are no tail: `307` would hit unrelated ids. Each branch of an
    alternation is tested as a tail: `tailA|tailB` returned neither row,
    only a row whose body cited one, and read as a hit (2026-10-11)."""
    run("add", "task", "--target", "project", "--body", "x", store_dir=tmp_path)
    old = capsys.readouterr().out.strip()
    run("add", "note", "--target", "project", "--body", "y", store_dir=tmp_path)
    other = capsys.readouterr().out.strip()
    run("resolve", old, store_dir=tmp_path)
    new = capsys.readouterr().out.strip()
    assert new == old, "a resolve keeps the entry's id"
    old = _earlier(tmp_path, capsys, new)

    def ids(*argv):
        run("list", *argv, "--json", store_dir=tmp_path)
        return sorted(r["id"] for r in json.loads(capsys.readouterr().out))

    assert ids("--grep", new[-10:]) == [new]
    assert ids("--grep", new, "-F") == [new]
    assert ids("--grep", old[-10:]) == [new], "a superseded id brings its current entry"
    assert ids("--grep", old[-10:], "--all") == sorted([old, new])
    assert ids("--grep", new[-10:], "--kind", "note") == [], "the other filters still apply"
    assert ids("--grep", new[-10:-4]) == []
    both = f"{new[-10:]}|{other[-10:]}"
    assert ids("--grep", both) == sorted([new, other])
    assert ids("--grep", both, "-F") == [], "-F reads the | as a character"


def test_list_grep_takes_a_literal_and_names_a_regex_zero(tmp_path, capsys):
    """`--grep '$HOME'` read 0 against 1: `$` is an anchor, so a literal
    pasted from a row could never match, and the 0 read as absence. -F takes
    the pattern literally. A regex holding operators that matches nothing
    says so on stderr when the literal would match; a plain word that
    matches nothing, a regex that matches, and a deliberate regex that
    matches nothing either way stay quiet. ^ and $ anchor a line, as in grep."""
    run("add", "note", "--target", "project", "--body", "set $HOME first\nthen [x]",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("add", "note", "--target", "project", "--body", "unrelated", store_dir=tmp_path)
    capsys.readouterr()

    def ids(*argv):
        run("list", *argv, "--json", store_dir=tmp_path)
        c = capsys.readouterr()
        return [r["id"] for r in json.loads(c.out)], c.err

    got, err = ids("--grep", "$HOME")
    assert got == [] and "as a literal (-F) it matches 1" in err and "$" in err, err
    assert ids("--grep", "absent|gone") == ([], ""), "a deliberate regex's miss is a miss"
    assert ids("--grep", "$HOME", "-F") == ([nid], "")
    assert ids("-F", "--grep", "then [x]") == ([nid], "")
    assert ids("--grep", "^then") == ([nid], "")
    assert ids("--grep", "absent") == ([], "")

    run("list", "--grep", "$HOME", "-F", store_dir=tmp_path)
    assert capsys.readouterr().out.startswith("1 of 2 match --grep '$HOME' -F")
    assert run("list", "-F", store_dir=tmp_path) == 2
    assert "--grep" in capsys.readouterr().err


def test_list_fixed_strings_names_a_regex_that_would_match(tmp_path, capsys):
    """The reverse of the hint above, and the one -F direction it missed.
    `-F` takes `|` literally too, so an alternation given to it read 0 and
    looked like "nothing filed yet", while the same pattern as a regex
    matched 17 (an adopter, 2026-09-28). Only `|` earns the hint: `.`, `$`
    and `(` are what -F exists FOR, so a hint on them would fire on the
    ordinary reads. Quiet when the literal matches, quiet when the regex
    matches nothing either, quiet with no `|`."""
    run("add", "note", "--target", "project", "--body", "set $HOME first\nthen [x]",
        store_dir=tmp_path)
    capsys.readouterr()
    run("add", "note", "--target", "project", "--body", "a|b stays literal",
        store_dir=tmp_path)
    pipe = capsys.readouterr().out.strip()

    def ids(*argv):
        run("list", *argv, "--json", store_dir=tmp_path)
        c = capsys.readouterr()
        return [r["id"] for r in json.loads(c.out)], c.err

    got, err = ids("--grep", "set|then", "-F")
    assert got == [] and "as a regex it matches 1" in err and "'|'" in err, err
    assert ids("--grep", "a|b", "-F") == ([pipe], ""), "a literal that matches is quiet"
    assert ids("--grep", "absent|gone", "-F") == ([], ""), "0 either way is a plain miss"
    assert ids("--grep", "nowhere", "-F") == ([], ""), "no | in the pattern, no hint"


def test_list_grep_shows_a_match_past_a_long_word_or_in_an_unpicked_option(tmp_path, capsys):
    """A word longer than the excerpt's lead filled it before the match, and a
    picked question printed its pick in place of its options: neither match
    had a line (audit, 2026-11-12)."""
    path = "/" + "seg/" * 60
    assert run("add", "task", "--target", "project", "--body",
               f"See {path} then needle2 after the path.", store_dir=tmp_path) == 0
    assert run("add", "question", "--target", "project", "--body", "Which?",
               "--option", "alpha needle3", "--option", "beta", store_dir=tmp_path) == 0
    q = capsys.readouterr().out.split()[-1]
    assert run("resolve", q, "--body", "Picked.\nbeta", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert run("list", "--grep", "needle2", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "needle2" in out.splitlines()[-1], out          # the first line names the pattern
    assert run("list", "--status", "resolved", "--grep", "needle3", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "answered: beta" in out and "options: alpha needle3" in out, out
    assert run("list", "--status", "resolved", store_dir=tmp_path) == 0
    assert "options:" not in capsys.readouterr().out, "no --grep: the pick alone"


def test_a_list_line_shows_three_refs_and_counts_the_rest(tmp_path, capsys):
    """An entry of many doc refs ran its list line past 1,000 columns, and a
    cut line lost the id (2026-12-13). Outside --full a line shows three, as
    the terminal counts them; --full shows them all."""
    refs = [f"item:r{i}" for i in range(5)]
    run("add", "note", "--target", "project", "--body", "many refs",
        *(a for r in refs for a in ("--ref", r)), store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("list", store_dir=tmp_path)
    head = next(ln for ln in capsys.readouterr().out.splitlines() if ln.endswith(nid))
    assert " refs=item:r0,item:r1,item:r2,+2 more " in head, head
    run("list", "--full", store_dir=tmp_path)
    assert " refs=" + ",".join(refs) + " " in capsys.readouterr().out


def test_a_grep_match_in_a_ref_past_the_third_shows_on_the_line(tmp_path, capsys):
    """With the refs cut at three, a `list --grep` match in the fourth or a
    later ref showed on no line, and the entry read as a false hit (audit,
    2026-12-16). With no match in the first three, the line adds the first ref
    that matches, and only that one."""
    refs = ["item:aa", "item:bb", "item:cc", "item:dd", "item:zebra", "item:zed"]
    run("add", "note", "--target", "project", "--body", "six refs",
        *(a for r in refs for a in ("--ref", r)), store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("list", "--grep", "zebra", store_dir=tmp_path)
    head = next(ln for ln in capsys.readouterr().out.splitlines() if ln.endswith(nid))
    assert " refs=item:aa,item:bb,item:cc,item:zebra,+2 more " in head, head
    run("list", "--grep", "z", store_dir=tmp_path)          # two match past the third: one shows
    head = next(ln for ln in capsys.readouterr().out.splitlines() if ln.endswith(nid))
    assert " refs=item:aa,item:bb,item:cc,item:zebra,+2 more " in head, head
    run("list", "--grep", "item:", store_dir=tmp_path)      # the first three show it
    head = next(ln for ln in capsys.readouterr().out.splitlines() if ln.endswith(nid))
    assert " refs=item:aa,item:bb,item:cc,+3 more " in head, head


def test_a_terminal_list_grep_shows_a_matching_ref(tmp_path, capsys, monkeypatch):
    """A terminal's list line counts an entry's refs, so a `--grep` match in
    one showed on no line (audit, 2026-12-16). The line names the ref that
    matched in place of the count, and the body keeps its line."""
    run("add", "note", "--target", "project", "--body", "two refs",
        "--ref", "item:aa", "--ref", "item:zebra", store_dir=tmp_path)
    capsys.readouterr()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("list", "--grep", "zebra", store_dir=tmp_path)
    *_, head, teaser = re.sub(r"\x1b\[[\d;]*m|\x1b\]8;[^\x1b]*\x1b\\", "",
                              capsys.readouterr().out).rstrip("\n").splitlines()
    assert head.endswith("  item:zebra +1 ref") and teaser.strip() == "two refs", (head, teaser)
    run("list", store_dir=tmp_path)
    assert "  2 refs" in capsys.readouterr().out, "no --grep: the count"
    monkeypatch.setenv("COLUMNS", "60")                  # a name too long for the line: the count
    run("add", "note", "--target", "project", "--body", "a long one",
        "--ref", "item:zebra " + "x" * 40, store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--grep", "zebra x", store_dir=tmp_path)
    assert re.search(r"  1 ref\S*\n", capsys.readouterr().out), "the count, as before"


def test_list_grep_names_a_search_engine_or(tmp_path, capsys):
    """`search 'a OR b'` read 0 of N with no word that OR is text in a
    regex, while `a|b` found both (2026-12-05). Quiet when OR matches as
    text, and on a plain miss."""
    run("add", "note", "--target", "project", "--body", "the cache budget", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "pick x OR y at boot", store_dir=tmp_path)
    capsys.readouterr()
    assert run("search", "cache OR queue", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "OR is literal text; as 'cache|queue' it matches 1" in err, err
    run("list", "--grep", "x OR y", store_dir=tmp_path)
    assert "OR is literal" not in capsys.readouterr().err, "OR that matches as text is quiet"
    run("list", "--grep", "absent OR gone", store_dir=tmp_path)
    assert "OR is literal" not in capsys.readouterr().err, "0 either way is a plain miss"


def test_list_grep_names_a_grep_style_alternation(tmp_path, capsys):
    """GNU grep's `a\\|b` is a literal pipe in a Python regex: it read 0 of N
    with no hint while `a|b` matched (2026-10-26, twice). Quiet when the
    pipe reading matches, or when `|` would match nothing either."""
    run("add", "note", "--target", "project", "--body", "ruff and lint", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "a|b stays literal", store_dir=tmp_path)
    pipe = capsys.readouterr().out.strip().split("\n")[-1]

    def ids(*argv):
        run("list", *argv, "--json", store_dir=tmp_path)
        c = capsys.readouterr()
        return [r["id"] for r in json.loads(c.out)], c.err

    got, err = ids("--grep", "ruff\\|mypy")
    assert got == [] and "as 'ruff|mypy' it matches 1" in err, err
    assert ids("--grep", "a\\|b") == ([pipe], ""), "a literal pipe that matches is quiet"
    assert ids("--grep", "absent\\|gone") == ([], ""), "0 either way is a plain miss"
    # A note quotes the pattern as the header does: repr doubled each backslash,
    # and `'x\\|y'` pasted back is another pattern.
    run("add", "note", "--target", "project", "--body", "pasted: x\\|y", store_dir=tmp_path)
    capsys.readouterr()
    assert "and 'x\\|y' holds operators" in ids("--grep", "x\\|y")[1]


def test_list_grep_counts_the_docs_that_hold_the_pattern(tmp_path, capsys):
    """`0 of N match` read as "the store does not hold it" while files under
    its docs/ held the words, and an entry then said so (2026-12-24)."""
    run("add", "note", "--target", "project", "--body", "no match", store_dir=tmp_path)
    docs = tmp_path / "docs"
    (docs / "old").mkdir()
    capsys.readouterr()
    assert run("list", "--grep", r"\u005aanzibar", store_dir=tmp_path) == 0
    assert "docs/" not in capsys.readouterr().out, "no file there: nothing went unsearched"
    for name in ("a.md", "old/b.md", "c d.md", "e.md"):
        (docs / name).write_text("the Zanzibar ledger\n")
    (docs / "other.md").write_text("nothing\n")
    (docs / "x.bin").write_bytes(b"\0Zanzibar")
    (docs / "hid.md").write_text("Zanzibar\n")
    with open(tmp_path / ".gitignore", "a") as f:
        f.write("hid.md\n")
    _git(tmp_path, "add", "docs/a.md")
    _git(tmp_path, "config", "color.ui", "always")
    capsys.readouterr()

    def head(*argv):
        assert run("list", *argv, store_dir=tmp_path) == 0
        c = capsys.readouterr()
        return c.out.splitlines()[0], c.err
    found = "4 files in docs/ match too: a.md, c d.md, e.md, +1 more"
    assert head("--grep", "zanzibar") == (f"0 of 1 match --grep zanzibar; {found}", "")
    assert head("--grep", "zanzibar l", "-F")[0].endswith(f"; {found}")
    assert head("--grep", "nothing") == (
        "0 of 1 match --grep nothing; 1 file in docs/ matches too: other.md", "")
    assert head("--grep", "absent") == ("0 of 1 match --grep absent", "")
    assert head("--kind", "task") == ("0 of 1 match --kind task", "")
    out, err = head("--grep", "zanzibar", "--json")
    assert (out, err) == ("[]", f"note: not in this array: {found}\n")
    # A pattern Python reads and git does not is no 0.
    refused = "docs/ not searched: this git cannot run the pattern (git grep -P)"
    assert head("--grep", r"\u005aanzibar")[0].endswith(f"; {refused}")
    regex = head("--grep", "zan(z|s)ibar")[0]
    if regex.endswith(refused):
        pytest.skip("this git is built without PCRE")
    assert regex.endswith(f"; {found}")


def test_list_grep_names_the_arcs_it_matches(tmp_path, capsys):
    """`list` lists entries, so a search for an arc's words read as nothing
    filed on them (the user chose a note, 2026-10-29). Its name, its
    description, and an archived one marked."""
    run("arc", "create", "--name", "Treemap view", "--scope", "item", store_dir=tmp_path)
    run("arc", "create", "--name", "Other", "--desc", "the treemap's colours", "--scope", "item",
        store_dir=tmp_path)
    run("arc", "create", "--name", "Unrelated", "--scope", "item", store_dir=tmp_path)
    run("arc", "archive", "other", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "no match", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--grep", "TREEMAP", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert ("note: 2 arcs match too: treemap-view (Treemap view), other (Other, archived) "
            "(list --arc ID lists its entries)") in err, err
    run("list", "--grep", "nothing", "--json", store_dir=tmp_path)
    assert "arcs match" not in capsys.readouterr().err


def test_list_grep_searches_refs(tmp_path, capsys):
    """SKILL.md sends the second object to `--ref` "instead of naming it in
    prose", then sends readers to `--grep` before they say the store holds
    nothing on it. A ref the grep could not see made those two rules a false
    "no row about this". One case per ref shape: a named ref, and a project
    ref, whose name is None."""
    run("add", "note", "--target", "item:x", "--ref", "item:lib/widget.ts",
        "--body", "the body never names it", store_dir=tmp_path)
    named = capsys.readouterr().out.strip()
    run("add", "note", "--target", "item:y", "--ref", "project", "--body", "stub", store_dir=tmp_path)
    proj = capsys.readouterr().out.strip()
    run("add", "note", "--target", "item:z", "--body", "no ref", store_dir=tmp_path)
    capsys.readouterr()

    for pat, want in (("widget", [named]), ("item:lib/", [named]),
                      ("^project:$", [proj])):
        run("list", "--grep", pat, "--json", store_dir=tmp_path)
        assert [r["id"] for r in json.loads(capsys.readouterr().out)] == want, pat


def test_add_names_the_open_heads_already_on_its_target(tmp_path, capsys):
    """Revisions landed as new rows beside the head they revised, and the
    revised head stayed open. add names what is already open there, so the
    choice is made knowingly. project is everyone's target and says nothing;
    a parked row is not open work; a resolved one is done."""
    run("add", "task", "--target", "item:x", "--body", "stub", store_dir=tmp_path)
    task = capsys.readouterr().out.strip()
    run("add", "idea", "--target", "item:x", "--body", "stub", store_dir=tmp_path)
    run("add", "bug", "--target", "item:x", "--body", "stub", store_dir=tmp_path)
    bug = capsys.readouterr().out.split()[-1]
    run("resolve", bug, store_dir=tmp_path)
    run("add", "task", "--target", "project", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()

    run("add", "note", "--target", "item:x", "--body", "stub", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert "1 open on item:x; " in err and "supersede" in err and f"\nnote:   {task}  stub\n" in err, err
    for target in ("item:fresh", "project"):     # a body of its own: a twin writes nothing
        assert run("add", "task", "--target", target, "--body", f"stub on {target}",
                   store_dir=tmp_path) == 0
        out, err = capsys.readouterr()
        assert out.strip() and "open on" not in err, (target, err)


def test_the_open_rows_note_lists_the_entries_the_body_cites_first(tmp_path, capsys):
    """A check citing the open task it revised got a note that showed three
    other entries and hid that one under `+1 more` (dogfood, 2026-11-12). A
    filter that drops the note's lines drops its rows too: each starts
    `note:` (dogfood, 2026-11-15)."""
    ids = []
    for i in range(4):
        run("add", "task", "--target", "item:x", "--body", f"stub {i}", store_dir=tmp_path)
        ids.append(capsys.readouterr().out.strip())
    run("add", "check", "--target", "item:x", "--checked", "c", "--result", "r", "--external",
        "--body", f"revises {ids[0][-10:]}", store_dir=tmp_path)
    rows = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("note:   ")]
    assert rows == [f"note:   {ids[0]}  stub 0", f"note:   {ids[3]}  stub 3",
                    f"note:   {ids[2]}  stub 2", "note:   +1 more"], rows


def test_the_open_rows_note_lists_a_target_once_a_session(tmp_path, capsys, monkeypatch):
    """On a busy file every add listed the same unrelated rows (2026-10-15).
    In an agent session a target's rows are listed
    at its first add there, and a later add says nothing of them: no session
    acted on the count-only line it printed until 2026-11-09. Session start
    lists them again: a compacted session has lost them."""
    bodies = (f"b{i}" for i in range(20))

    def add(target):
        run("add", "task", "--target", target, "--body", next(bodies), store_dir=tmp_path)
        c = capsys.readouterr()
        return c.out.strip(), c.err
    first, _ = add("item:x")
    for _ in range(2):
        assert "if this entry settles or revises one" in add("item:x")[1], "no session: each time"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert f"\nnote:   {first}  b0" in add("item:x")[1]
    out, err = add("item:x")
    assert out and "open on item:x" not in err and first not in err, err
    add("item:y")
    assert "if this entry settles" in add("item:y")[1], "each target its own list"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=tmp_path)
    capsys.readouterr()
    assert "if this entry settles" in add("item:x")[1], "session start lists them again"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    assert "if this entry settles" in add("item:y")[1], "another session gets its own list"


def test_the_clip_note_skips_a_pre_registration(tmp_path, capsys):
    """An adopter's pre-registrations open with their registration stamp by
    convention, the fact that makes them pre-registrations, and the clip
    note fired on all four in a session and never helped (dogfood,
    2026-09-27). Session start names the registration date itself."""
    _declare(tmp_path, PREREG)
    long = "PRE-REGISTERED 2026-09-27T13:30Z, BEFORE any contact. " + "detail " * 20
    # exit 0 first: a refused write is quiet too, and would pass the first check
    assert run("add", "prediction", "--target", "item:p", "--checked", "c", "--body", long,
               store_dir=tmp_path) == 0
    assert "first 100 chars" not in capsys.readouterr().err
    assert run("add", "task", "--target", "item:t", "--body", long, store_dir=tmp_path) == 0
    assert "first 100 chars" in capsys.readouterr().err, "a status-only kind still gets it"


def test_the_clip_note_comes_once_a_session_then_for_a_dated_opening(tmp_path, capsys,
                                                                     monkeypatch):
    """Each `add` is its own process, so one session's batches printed the
    clip note 23 times, each echoing text just written (2026-10-11). In an
    agent session it prints once; after that, only for a lead whose short
    opening clause holds a date, which is provenance, not the claim."""
    def err(body, target):
        assert run("add", "task", "--target", target, "--body", body, store_dir=tmp_path) == 0
        return capsys.readouterr().err
    plain, dated = ("Cut the cache. " + "context " * 20,
                    "IDEA (user, 2026-09-26): cut the cache. " + "context " * 20)
    for i in range(2):
        assert "first 100 chars" in err(plain, f"item:none{i}"), "no session: every time"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert "check that they carry" in err(plain, "item:a")
    assert "first 100 chars" not in err(plain, "item:b"), "once a session"
    said = err(dated, "item:c")
    assert "opens on a date" in said and "IDEA (user" in said, said
    # each row opens `note:`, so a filter on the note drops its rows too (dogfood, 2026-11-15)
    assert any(ln.startswith("note:   ") and "IDEA (user" in ln for ln in said.splitlines()), said
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    assert "check that they carry" in err(plain, "item:d"), "another session hears it"


@pytest.mark.parametrize("session_env", ["CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"])
def test_a_compaction_lets_the_once_a_session_notes_speak_again(
        tmp_path, capsys, monkeypatch, session_env):
    """A note a session hears once leaves its context at a compaction, and
    the agent no longer holds a target's listed entries (the user,
    2026-10-30). Session start clears those marks
    under the session id used by either harness's CLI commands."""
    monkeypatch.setenv(session_env, "s1")
    n = iter(range(9))
    # the session's first start, so the compaction below is not its first too;
    # an empty store's summary returns before it marks one
    assert run("add", "note", "--target", "item:z", "--body", "first row", store_dir=tmp_path) == 0
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(
        b'{"session_id": "s1", "hook_event_name": "SessionStart", "source": "startup"}')))
    assert run("summary", "--hook", store_dir=tmp_path) == 0
    capsys.readouterr()

    def err(*args):
        assert run(*args, store_dir=tmp_path) == 0
        return capsys.readouterr().err

    def add():
        return err("add", "task", "--target", "item:a", "--body",
                   f"Cut cache {next(n)}. " + "context " * 20)

    clip, listed, opening = ("first 100 chars", "if this entry settles or revises one",
                             "open on item:a")
    alt = "read `list --open` as `list --status open`"
    long = "an entry, or an addition to one, is about 500"
    assert clip in add()
    said = add()
    assert clip not in said and listed in said, said
    assert opening not in add()
    assert alt in err("list", "--open") and alt not in err("list", "--open")
    assert long in err("add", "note", "--target", "item:b", "--body", "x" * 600)
    assert long not in err("add", "note", "--target", "item:b", "--body", "y" * 600), \
        "a session that heard it on every long write read past it"
    whole = "note: resolve --result closes a prediction whole"
    assert whole in err("add", "prediction", "--target", "project", "--checked", "c", "--body", "p1")
    assert whole not in err("add", "prediction", "--target", "project", "--checked", "c", "--body", "p2"), \
        "a loop heard it at each of its predictions and acted on none"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(
        b'{"session_id": "s1", "hook_event_name": "SessionStart", "source": "compact"}')))
    run("summary", "--hook", store_dir=tmp_path)
    capsys.readouterr()
    said = add()
    assert clip in said and listed in said, said
    assert alt in err("list", "--open")
    assert long in err("add", "note", "--target", "item:b", "--body", "z" * 600)
    assert whole in err("add", "prediction", "--target", "project", "--checked", "c", "--body", "p3")


def test_session_start_clears_the_gotcha_hooks_marks(tmp_path, monkeypatch):
    """A compacted session no longer holds what the gotcha hook printed, nor
    the ids a wide read listed: session start clears each mark (2026-11-20)."""
    run("add", "note", "--target", "project", "--body", "stub", store_dir=tmp_path)
    d = cli._session_cache()
    d.mkdir(parents=True, exist_ok=True)
    for m in ("seen", "edit", "listed"):
        (d / f"s1.{m}").write_text("x\n")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    assert run("summary", "--hook", store_dir=tmp_path) == 0
    assert [m for m in ("seen", "edit", "listed") if (d / f"s1.{m}").exists()] == []


def test_session_start_clears_every_note_a_session_hears_once():
    """A heard-once mark left off the list session start clears stays silent
    after a compaction, when the agent no longer holds the note."""
    src = Path(cli.__file__).read_text(encoding="utf-8")
    used = set(re.findall(r'(?:_first_in_session|_session_mark)\("(\w+)"', src))
    assert used and used <= set(cli._HEARD_ONCE), used - set(cli._HEARD_ONCE)


def test_a_write_whose_text_runs_past_500_chars_says_so(tmp_path, capsys, monkeypatch):
    """SKILL.md asks each write to an entry, a new one or an addition, for
    about 500 characters; per write, not per entry (the user, 2026-10-14)."""
    def err(*args):
        assert run(*args, store_dir=tmp_path) == 0
        return capsys.readouterr().err
    long, short = "x" * 501, "y" * 500
    said = "an entry, or an addition to one, is about 500"
    assert "this write's text runs 501 chars; " + said in err(
        "add", "note", "--target", "item:a", "--body", long)
    nid = store.load(tmp_path)[0].id
    assert said not in err("add", "note", "--target", "item:b", "--body", short)
    assert said not in err("add", "prediction", "--target", "item:p", "--checked", "the run",
                           "--body", "p" * 900), \
        "a registration's body is the contract its resolve is scored on: it cannot move to docs/"
    pid = next(n.id for n in store.load(tmp_path) if n.kind == "prediction")
    assert said not in err("supersede", pid, "--append", "--body", "q" * 700), \
        "an amendment to a registration states the rule it binds, as the registration does"
    assert said in err("supersede", nid, "--append", "--body", "z" * 600)
    assert said not in err("supersede", nid, "--append", "--body", "a short addition")
    assert said not in err("supersede", nid, "--add-tag", "t"), "no text, however long the body"
    body = "word " * 200
    assert said in err("supersede", nid, "--drop-added", "--body", body), "a rewrite in new words"
    fixed = body[:500] + "a fixed phrase " + body[500:]
    assert said not in err("supersede", nid, "--body", fixed), \
        "a phrase fixed inside a long body is a short write (2026-10-16: a 60-char fix read 1256)"
    run("add", "task", "--target", "item:c", "--body", "c", store_dir=tmp_path)
    task = capsys.readouterr().out.strip()
    assert said in err("resolve", task, "--body", "w" * 700)
    rows = "".join(json.dumps({"kind": "note", "target": {"type": "item", "name": f"i{k}"},
                               "body": b}) + "\n" for k, b in enumerate(["s", "l" * 900, "m"]))
    monkeypatch.setattr("sys.stdin", io.StringIO(rows))
    got = err("add", "--from-json", "-")
    assert re.search(r"note: 1 of 3 entries run long: \d{6}-[0-9a-f]{3} \(900 chars\); " + said,
                     got), got


def test_a_status_write_shows_the_head_session_start_will_print(tmp_path, capsys):
    """Session start clips an open row to HEAD_CHARS, and the first 100 chars
    of a status row were usually context, not the claim or the ask
    (2026-09-26). add, and supersede with a body, show the writer that cut on
    stderr. Quiet when the body fits, on a plain or parked kind, in an active
    arc, on a tags-only supersede, and on a resolve."""
    long = "From elsewhere, 2026-09-26. " + "context " * 20 + "THE ASK"
    head = summ.clip(long, summ.HEAD_CHARS)
    run("arc", "create", "--name", "a", "--scope", "item", store_dir=tmp_path)
    capsys.readouterr()

    run("add", "question", "--target", "item:x", "--body", long, store_dir=tmp_path)
    c = capsys.readouterr()
    nid = c.out.strip()
    assert f"{nid}  {head}" in c.err and "claim" in c.err, c.err
    assert "THE ASK" not in c.err

    run("add", "question", "--target", "item:y", "--body", "short ask", store_dir=tmp_path)
    short = capsys.readouterr().out.strip()
    assert run("supersede", short, "--body", long, store_dir=tmp_path) == 0
    c = capsys.readouterr()
    assert f"{c.out.strip()}  {head}" in c.err, c.err
    quiet = (("add", "question", "--target", "item:z", "--body", "short ask"),
             ("add", "note", "--target", "item:z", "--body", long),
             ("add", "idea", "--target", "item:z", "--body", long),
             ("add", "task", "--target", "item:z", "--arc-id", "a", "--body", long),
             ("supersede", c.out.strip(), "--add-tag", "t"),
             # --append never moves a lead it keeps (fired 3 times, 2026-10-01)
             ("supersede", c.out.strip(), "--append", "--body", long),
             ("resolve", nid, "--body", long))
    for argv in quiet:
        assert run(*argv, store_dir=tmp_path) == 0, argv
        assert "session start shows" not in capsys.readouterr().err, argv
    bare = store.add(tmp_path, kind="task", target={"type": "item", "name": "bare"}).id
    assert run("supersede", bare, "--append", "--body", long, store_dir=tmp_path) == 0
    assert head in capsys.readouterr().err, "appended to no body, the text is the lead"

    rows = tmp_path / "entries.jsonl"
    rows.write_text("".join(json.dumps({"kind": "task", "body": long,
                                        "target": {"type": "item", "name": f"b{i}"}}) + "\n"
                            for i in range(5)))
    run("add", "--from-json", str(rows), store_dir=tmp_path)
    err = capsys.readouterr().err
    assert err.count(head) == 5 and "more" not in err, err


def test_a_gotcha_write_shows_the_cut_the_hook_will_print(tmp_path, capsys):
    """The gotcha hook gives a session a row's first GOTCHA_CHARS, and every
    gotcha written in its first days ran longer, the median three times as
    long (2026-10-14). The trap and its fix go in a first paragraph that fits;
    evidence may follow below it (the user, 2026-10-14). add and supersede
    show the writer the cut whenever a write leaves a gotcha the hook prints
    with a longer first paragraph."""
    long = "The trap and its fix. " + "evidence " * 30 + "SECOND TRAP"
    cut = summ.clip(long, summ.GOTCHA_CHARS)
    _declare(tmp_path, '[catalogs]\nfile = "echo a.py; echo b.py; echo c.py"\n')

    def write(*argv):
        assert run(*argv, store_dir=tmp_path) == 0, argv
        c = capsys.readouterr()
        return c.out.strip(), c.err

    nid, err = write("add", "note", "--target", "file:a.py", "--tag", "gotcha", "--body", long)
    assert f"{nid}  first paragraph {len(long)} chars: {cut}" in err and "SECOND TRAP" not in err, err
    short, err = write("add", "note", "--target", "file:b.py", "--tag", "gotcha",
                       "--body", "The trap and its fix.\n\n" + "evidence " * 30)
    assert "gotcha hook shows" not in err, "evidence below a first paragraph that fits"
    assert "gotcha hook shows" not in write("supersede", short, "--append", "--body", long)[1], \
        "an append goes below the first paragraph"
    assert "gotcha hook shows" in write("supersede", short, "--prepend", "--body", long)[1], \
        "a prepend is the new first paragraph"
    plain, err = write("add", "note", "--target", "file:c.py", "--body", long)
    assert "gotcha hook shows" not in err, "no tag"
    assert "gotcha hook shows" in write("supersede", plain, "--add-tag", "gotcha")[1], \
        "tagged, it is one"
    for argv in (("supersede", plain, "--add-tag", "retired"),
                 ("add", "note", "--target", "item:x", "--tag", "gotcha", "--body", long)):
        assert "gotcha hook shows" not in write(*argv)[1], "the hook prints neither"


def test_a_long_gotcha_lead_is_refused_once_in_an_agent_session(tmp_path, capsys, monkeypatch):
    """The note after the write cost a second version each time it was taken,
    in session after session (2026-11-26 to 12-19). In an agent session the
    first try of a write that leaves a gotcha's first paragraph past
    GOTCHA_CHARS is refused, and the same command again writes it. An append
    below a long one, a lead that fits, a write with no session and a cache
    it cannot mark keep the note after the write."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    _declare(tmp_path, '[catalogs]\nfile = "echo a.py; echo b.py; echo c.py; echo d.py"\n')
    long = "The trap and its fix. " + "evidence " * 30
    head = "a gotcha's first paragraph runs"

    def write(*argv):
        rc = run(*argv, store_dir=tmp_path)
        c = capsys.readouterr()
        return rc, c.out.strip(), c.err

    gotcha = ("add", "note", "--target", "file:a.py", "--tag", "gotcha", "--body", long)
    rc, first, err = write(*gotcha)
    assert rc == 0 and head not in err and "gotcha hook shows" in err, "no session: the note"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    n = len(store.load(tmp_path))
    rc, _, err = write(*gotcha[:-1], long + "again")
    assert rc == 1 and f"add: nothing was written: {head} {len(long) + 5} chars on file:a.py (past" \
        in err, err
    assert "run the same command again" in err and len(store.load(tmp_path)) == n
    rc, nid, err = write(*gotcha[:-1], long + "again")
    assert rc == 0 and "gotcha hook shows" in err and len(store.load(tmp_path)) == n + 1, err
    assert write(*gotcha[:-1], "The trap.\n\n" + long)[0] == 0, "a lead that fits"
    assert write("supersede", first, "--append", "--body", long + " below")[0] == 0, \
        "an append below a long one moves no lead"
    rows = tmp_path / "rows.jsonl"
    rows.write_text("".join(json.dumps({"kind": "note", "body": long + str(i), "tags": ["gotcha"],
                                        "target": {"type": "file", "name": "b.py"}}) + "\n"
                            for i in range(2)))
    rc, _, err = write("add", "--from-json", str(rows))
    assert rc == 1 and "2 gotchas' first paragraphs run" in err \
        and err.count(f"{len(long) + 1} chars on file:b.py (past the cut: ") == 2, err
    assert write("add", "--from-json", str(rows))[0] == 0
    _, plain, _ = write("add", "note", "--target", "file:c.py", "--body", long + "plain")
    for argv in (("supersede", plain, "--add-tag", "gotcha"),
                 ("supersede", plain, "--tag", "gotcha", "--body", long + "replaced")):
        rc, _, err = write(*argv)
        assert rc == 1 and f"supersede: nothing was written: {head}" in err, (argv, err)
        assert write(*argv)[0] == 0, argv
    for i, how in enumerate((("--prepend", "--body", long + "prepended"),
                             ("--replace", "Fits 1.", long + "swapped"))):
        _, short, _ = write("add", "note", "--target", "file:d.py", "--tag", "gotcha",
                            "--body", f"Fits {i}.")
        assert write("supersede", short, *how)[0] == 1, how
        assert write("supersede", short, *how)[0] == 0, how
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "file"))      # a cache it cannot mark
    rc, _, err = write(*gotcha[:-1], long + "unmarked")
    assert rc == 0 and "gotcha hook shows" in err, err


def test_a_write_that_puts_a_long_gotcha_before_the_hook_is_refused(tmp_path, capsys, monkeypatch):
    """The refusal read the entry's target and refs from before the write: a
    `--ref file:PATH` beside `--add-tag gotcha` went through at 392
    characters, and the next edit, at 203, was refused (dogfood, 2026-12-22).
    Any supersede that gives the hook a gotcha it did not print is refused
    once: a path, the tag, a reopen, a kind with no status."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    s = tmp_path / "s-notes"
    _declare(s, '[catalogs]\nfile = "echo a.py; echo b.py"\n')

    def long(k):
        return f"Trap {k} and its fix. " + "evidence " * 30

    def write(*argv):
        rc = run(*argv, store_dir=s)
        c = capsys.readouterr()
        return rc, c.out.strip(), c.err

    def row(k, kind, target, *flags):
        rc, nid, err = write("add", kind, "--target", target, "--body", long(k), *flags)
        assert rc == 0, err
        return nid

    tag, ref, ready = ("--add-tag", "gotcha"), ("--ref", "file:a.py"), ("--tag", "gotcha")
    refused = [(row(1, "note", "item:x"), *tag, *ref),
               (row(2, "note", "item:x", *ready), *ref),
               (row(3, "note", "item:x", *ready), "--target", "file:a.py"),
               (row(4, "note", "file:a.py", *ready, "--tag", "retired"), "--rm-tag", "retired"),
               (row(5, "bug", "file:a.py", *ready), "--status", "open"),
               (row(6, "bug", "file:a.py", *ready), "--kind", "note"),
               (row(7, "note", "item:x", *ready), "--ref", "", *ref)]
    passed = [(row(11, "note", "item:x"), *tag, "--ref", "item:y"),
              (row(12, "note", "file:a.py", *ready), "--ref", "file:b.py"),
              (row(13, "note", "file:a.py", *ready), "--target", "item:x", "--body", long("13b")),
              (row(14, "note", "item:x", *ready, *ref), "--rm-ref", "file:a.py", "--body", long("14b")),
              (row(15, "note", "item:x", *ready, *ref), "--ref", "", "--body", long("15b")),
              (row(16, "bug", "file:a.py", *ready), "--status", "resolved", "--body", long("16b"))]
    for nid in (refused[4][0], refused[5][0]):
        assert write("resolve", nid)[0] == 0
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    said = "supersede: nothing was written: a gotcha's first paragraph runs"
    for argv in refused:
        before = store.load(s)
        rc, _, err = write("supersede", *argv)
        assert rc == 1 and said in err, (argv, err)
        assert store.load(s) == before, argv
        rc, _, err = write("supersede", *argv)
        assert rc == 0 and "gotcha hook shows" in err, (argv, err)
    for argv in passed:
        rc, _, err = write("supersede", *argv)
        assert rc == 0, (argv, err)
    nid = refused[0][0]
    for bad, why in ((("--ref", "file"), "needs a name: file:NAME"),
                     (("--ref", "nope:a"), "unknown ref type 'nope'"),
                     (("--target", "nope:a"), "unknown target type 'nope'")):
        rc, _, err = write("supersede", nid, *bad, "--body", long(bad))
        assert rc == 1 and why in err and said not in err, (bad, err)


def test_a_refused_gotcha_shows_the_words_past_the_cut(tmp_path, capsys, monkeypatch):
    """The refusal gave the length and not where the cut falls, and one
    gotcha took three tries (519, 206 and 201 characters) before it fitted
    (dogfood, 2026-12-23). The words are cut from the text the hook prints,
    markdown emphasis and line breaks gone, and a far miss shows their start."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    s = tmp_path / "s-notes"
    _declare(s, '[catalogs]\nfile = "echo a.py"\n')

    def refusal(lead):
        assert run("add", "note", "--target", "file:a.py", "--tag", "gotcha", "--body",
                   lead + "\n\nEvidence below.", store_dir=s) == 1
        err = capsys.readouterr().err
        n, past = re.search(r'runs (\d+) chars on file:a\.py \(past the cut: "(.*?)"\), and the '
                            r"hook shows a session its first 200\.", err).groups()
        return int(n), past

    assert refusal("**Stop** the\nserver, " + "wait " * 36 + "then go on") == (207, "then go on")
    assert refusal("Stop it. " + "wait " * 37 + "then on") == (201, "on"), "one over"
    n, past = refusal("Stop it. " + "wait " * 37 + "then " + "word " * 60 + "end")
    assert n > 400 and past.startswith("word word") and past.endswith("…") and len(past) <= 100, past


def test_resolving_a_gotcha_says_the_hook_drops_it(tmp_path, capsys):
    """The hook prints no resolved entry, and the resolve of a tagged bug said
    nothing: a trap that still holds never reached the hook (2026-12-24). The
    write that silences it says so once, a tag on a resolved entry too, and the
    note's command puts it before the hook."""
    s = tmp_path / "s-notes"
    _declare(s, '[catalogs]\nfile = "echo a.py"\n')
    drops = "is a gotcha, and the hook prints no resolved entry"

    def write(*argv):
        assert run(*argv, store_dir=s) == 0, argv
        c = capsys.readouterr()
        return c.out.strip(), c.err

    def bug(body, *flags, target="file:a.py"):
        return write("add", "bug", "--target", target, "--body", body, *flags)[0]

    def hooked(nid):
        return bool(cli._hook_targets(store.chain_tip(store.load(s), nid), {"file"}))

    tagged, tag = ("--tag", "gotcha"), ("--add-tag", "gotcha")
    for i, (flags, target, before, how) in enumerate((
            (tagged, "file:a.py", None, ("resolve",)),
            (tagged, "file:a.py", None, ("resolve", "--body", "Fixed.")),
            (tagged, "file:a.py", None, ("supersede", "--status", "resolved")),
            ((), "file:a.py", "resolve", ("supersede", *tag)),
            ((), "item:x", "resolve", ("supersede", *tag, "--ref", "file:a.py")))):
        nid = bug(f"trap {i}", *flags, target=target)
        if before:
            assert drops not in write(before, nid)[1]
        err = write(how[0], nid, *how[1:])[1]
        assert f"{nid} {drops}" in err and not hooked(nid), (how, err)
        cmd = shlex.split(re.search(r"`symbion (.*?)` puts it back", err)[1])
        assert drops not in write(*cmd[cmd.index("supersede"):])[1]
        assert hooked(nid), "the command it names puts the trap back"
    quiet = [(bug("t1", "--tag", "gotcha"), "resolve", "--add-tag", "retired"),
             (bug("t2", "--tag", "gotcha"), "supersede", "--status", "resolved", "--rm-tag", "gotcha"),
             (bug("t3", "--tag", "gotcha", target="item:x"), "resolve"),
             (bug("t4"), "resolve"),
             (bug("t7", "--tag", "gotcha"), "supersede", "--append", "--body", "still open")]
    for nid, verb, *flags in quiet:
        assert drops not in write(verb, nid, *flags)[1], (verb, flags)
    judged, _ = write("add", "prediction", "--target", "file:a.py", "--tag", "gotcha",
                      "--body", "t6", "--checked", "a run")
    err = write("resolve", judged, "--result", "held")[1]
    assert f"{judged} {drops}" in err and "give it an entry of its own" in err, err
    assert "puts it back" not in err, "a prediction changes to no plain kind"
    done = bug("t5", "--tag", "gotcha")
    assert drops in write("resolve", done)[1]
    assert drops not in write("supersede", done, "--append", "--body", "more")[1], "said once"


def test_a_gotcha_no_hook_can_print_says_so(tmp_path, capsys):
    """`add --tag gotcha` on an item or the project wrote a row no hook ever
    prints, and said nothing (dogfood, 2026-10-14). The
    write says so and names the ref that puts it in reach."""
    _declare(tmp_path, '[catalogs]\nfile = "echo deploy.sh"\nservice = "echo lynx"\n')
    never = "is tagged gotcha, but the hook never prints it"
    for target in ("item:deploy", "project"):
        assert run("add", "note", "--target", target, "--tag", "gotcha", "--body", "t",
                   store_dir=tmp_path) == 0
        out, err = capsys.readouterr()
        assert f"{out.strip()} {never}" in err and "`--ref file:PATH` gives it one" in err, err
    nid = _add(tmp_path, capsys, "note", "--target", "item:deploy", "--body", "t")
    assert run("supersede", nid, "--add-tag", "gotcha", store_dir=tmp_path) == 0
    assert never in capsys.readouterr().err, "a tag added later"
    assert run("add", "note", "--target", "item:deploy", "--ref", "service:lynx",
               "--tag", "gotcha", "--body", "t2", store_dir=tmp_path) == 0
    assert never in capsys.readouterr().err, "a name is no path: the hook never matches it"
    assert run("add", "note", "--target", "item:deploy", "--ref", "file:deploy.sh",
               "--tag", "gotcha", "--body", "t3", store_dir=tmp_path) == 0
    assert never not in capsys.readouterr().err, "a file ref puts it in reach"


def test_the_gotcha_hint_offers_only_a_path_type(tmp_path, capsys):
    """In a store with no `file` type, the `--ref file:PATH` the hint named
    was refused (2026-10-25). The hook matches paths only (2026-11-06), so the
    hint names `file`, which a store with [repos] takes too, never a name type, or
    says the store has none."""
    _declare(tmp_path / "a-notes", '[catalogs]\ndevice = "echo dev1"\n')
    assert run("add", "note", "--target", "item:x", "--tag", "gotcha", "--body", "t",
               store_dir=tmp_path / "a-notes") == 0
    err = capsys.readouterr().err
    assert "--ref" not in err and "this store has no file type" in err, err
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "net")], check=True)
    _declare(tmp_path / "work-notes", '[repos]\nnet = "../net"\n')
    assert run("add", "note", "--target", "item:x", "--tag", "gotcha", "--body", "t",
               store_dir=tmp_path / "work-notes") == 0
    err = capsys.readouterr().err
    assert "`--ref file:PATH` gives it one" in err, err


def test_list_shows_no_status_the_kind_no_longer_holds(tmp_path, capsys):
    """An agent filters `list --json` with `jq 'select(.status == "open")'`,
    so the JSON must carry the status the kind's bits allow, not the raw
    field; the text row must not print `[open]` either."""
    store.ensure_store(tmp_path)
    toml = tmp_path / "symbion.toml"
    toml.write_text('[kinds]\nmeasurement = { status = true, verdict = true }\n')
    run("add", "--kind", "measurement", "--type", "project", "--body", "b", "--checked", "c", store_dir=tmp_path)
    toml.write_text('[kinds]\nmeasurement = { verdict = true }\n')
    capsys.readouterr()

    run("list", "--json", store_dir=tmp_path)
    row, = json.loads(capsys.readouterr().out)
    assert row["kind"] == "measurement" and row["status"] is None
    run("list", "--status", "open", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out) == []
    run("list", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "measurement" in out and "[open]" not in out


def test_rename_matching_nothing_exits_1(tmp_path):
    """Printing 're-targeted 0 entries' and exiting 0 reads as done."""
    assert run("rename", "old", "new", "--type", "item", store_dir=tmp_path) == 1


def test_rename_matching_something_exits_0(tmp_path):
    run("add", "--kind", "note", "--type", "item", "--name", "old", "--body", "stub",
        store_dir=tmp_path)
    assert run("rename", "old", "new", "--type", "item", store_dir=tmp_path) == 0


def test_rename_reports_refs_and_a_ref_only_name_exits_0(tmp_path, capsys):
    """The old line was a count with no second half: the ref it skipped never
    showed. A name only refs carry is a real rename, not the typo exit 1 is for."""
    run("add", "--kind", "note", "--type", "project", "--ref", "item:old", "--body", "stub",
        store_dir=tmp_path)
    capsys.readouterr()
    assert run("rename", "old", "new", "--type", "item", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == \
        "re-targeted 0 entries, re-pointed 1 ref: item:old -> item:new\n"


def test_rename_miss_names_the_stored_names_it_nearly_matched(tmp_path, capsys):
    """`rename <short sha> <new> --type commit` read `re-targeted 0` beside
    a row stored on the full sha. `old` stays exact: a live-catalog match would
    redirect a departed name. A STORED name is not a live match, so a miss
    names the stored names holding `old` (targets and refs, in full), else
    the close ones, else nothing more."""
    run("add", "note", "--target", "item:src/parser.py", "--body", "stub", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--ref", "item:lib/parser_util.py", "--body", "stub",
        store_dir=tmp_path)
    run("add", "note", "--target", "commit:parser1", "--body", "stub", store_dir=tmp_path)   # other type
    capsys.readouterr()

    assert run("rename", "parser", "new", "--type", "item", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "item:lib/parser_util.py, item:src/parser.py" in err, err
    assert "commit:" not in err
    assert run("rename", "src/parsr.py", "new", "--type", "item", store_dir=tmp_path) == 1
    assert "item:src/parser.py" in capsys.readouterr().err
    for miss in ("zzz", ""):
        assert run("rename", miss, "new", "--type", "item", store_dir=tmp_path) == 1
        assert capsys.readouterr().err == "", miss


def test_rename_resolves_the_new_name_the_way_add_does(repo, tmp_path, capsys):
    """rename wrote `new` as typed, where add resolves it: a short sha stayed
    short, and `context --commit` on that sha missed the moved row. The
    target and the re-pointed ref both land on the full sha."""
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
         "--allow-empty", "-m", "c1")
    old, new = (subprocess.run(["git", "rev-parse", r], cwd=repo, check=True,
                               capture_output=True, text=True).stdout.strip()
                for r in ("HEAD~1", "HEAD"))
    s = tmp_path / "s"
    run("add", "--kind", "note", "--type", "commit", "--name", old, "--body", "stub", store_dir=s)
    run("add", "--kind", "note", "--type", "project", "--ref", f"commit:{old}", "--body", "stub",
        store_dir=s)
    capsys.readouterr()
    assert run("rename", old, new[:7], "--type", "commit", store_dir=s) == 0
    assert capsys.readouterr().out.endswith(f" -> commit:{new}\n")
    hs = store.heads(store.load(s))
    assert [n.target.name for n in hs if n.target.type == "commit"] == [new]
    assert [r.name for n in hs for r in n.refs] == [new]


def test_rename_resolves_a_short_old_sha_against_the_stored_ones(repo, tmp_path, capsys):
    """A row stores a commit's full sha, and `rename SHORT NEW --type commit`
    re-targeted nothing after a history rewrite (2026-10-15). OLD resolves
    against the stored names, never git: the rewrite took the old commit
    away. A prefix of two stored shas refuses; one stored as typed wins."""
    s = tmp_path / "s"
    full = "0a1b2c3" + "a" * 33
    run("add", "note", "--target", f"commit:{full}", "--body", "stub", store_dir=s)
    run("add", "note", "--target", "project", "--ref", f"commit:{full}", "--body", "stub", store_dir=s)
    capsys.readouterr()
    assert run("rename", full[:7], "b" * 40, "--type", "commit", store_dir=s) == 0
    assert capsys.readouterr().out.startswith("re-targeted 1 entry, re-pointed 1 ref:")
    hs = store.heads(store.load(s))
    assert {o.name for n in hs for o in (n.target, *n.refs) if o.type == "commit"} == {"b" * 40}
    run("add", "note", "--target", "commit:" + "c" * 40, "--body", "stub", store_dir=s)
    run("add", "note", "--target", "commit:" + "c" * 7, "--body", "stub", store_dir=s)
    capsys.readouterr()
    assert run("rename", "bbbb", "d" * 40, "--type", "commit", store_dir=s) == 0
    assert run("rename", "c" * 7, "e" * 40, "--type", "commit", store_dir=s) == 0
    run("add", "note", "--target", "commit:" + "f" * 40, "--body", "stub", store_dir=s)
    run("add", "note", "--target", "commit:" + "f" * 39 + "0", "--body", "stub", store_dir=s)
    capsys.readouterr()
    assert run("rename", "fffff", "1" * 40, "--type", "commit", store_dir=s) == 1
    assert "\nerror: commit:fffff begins 2 stored commits: " in capsys.readouterr().err
    names = {n.target.name for n in store.heads(store.load(s))}
    assert {"c" * 40, "d" * 40, "e" * 40, "f" * 40} <= names


def test_rename_names_the_rows_whose_body_still_names_the_old_name(repo, tmp_path, capsys):
    """An --amend moved a check and a resolve's ref to the new sha, and the
    resolve still read "Fixed in <old>." until a hand supersede (2026-10-02).
    A commit is matched by the 7-character prefix a body cites."""
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
         "--allow-empty", "-m", "c1")
    old, new = (subprocess.run(["git", "rev-parse", r], cwd=repo, check=True,
                               capture_output=True, text=True).stdout.strip()
                for r in ("HEAD~1", "HEAD"))
    s = tmp_path / "s"
    run("add", "--kind", "note", "--type", "commit", "--name", old, "--body", "ran", store_dir=s)
    run("add", "--kind", "note", "--type", "project", "--ref", f"commit:{old}",
        "--body", f"Fixed in {old[:7]}.", store_dir=s)
    run("add", "--kind", "note", "--type", "item", "--name", "x", "--body", f"see {old[:7]}",
        store_dir=s)
    run("add", "--kind", "note", "--type", "item", "--name", "y", "--body", "unrelated", store_dir=s)
    capsys.readouterr()
    assert run("rename", old, new, "--type", "commit", store_dir=s) == 0
    named = [n.id for n in store.newest_first(store.heads(store.load(s))) if old[:7] in n.body]
    assert len(named) == 2
    assert _sans_pending(capsys.readouterr().err) == (
        f"note: {old[:7]} is still in the body of 2 entries: {', '.join(named)}; "
        f"supersede each to update it (list --grep '\\b{old[:7]}')\n")
    assert run("rename", "y", "z", "--type", "item", store_dir=s) == 0
    assert _sans_pending(capsys.readouterr().err) == "", "no body names y"
    # A name is matched as a word: a one-letter item named three unrelated
    # rows (the 0.3.0 review, 2026-10-05).
    for body in ("banana", "plan on a", "nothing"):
        run("add", "note", "--target", "item:q", "--body", body, store_dir=s)
    run("add", "note", "--target", "item:a", "--body", "on itself", store_dir=s)
    capsys.readouterr()
    assert run("rename", "a", "b", "--type", "item", store_dir=s) == 0
    err = capsys.readouterr().err
    assert "a is still in the body of 1 entry:" in err and r"(list --grep '(?-i:\ba\b)')" in err, err


def test_rename_names_a_body_that_names_the_old_files_last_part(tmp_path, capsys):
    """Bodies cite a file by its last part: a rename named the bodies with the
    whole path and missed those that named the file alone, a gotcha among
    them (2026-12-04). They get a line of their own, since another file may
    share that part."""
    s = tmp_path / "s"
    full = _add(s, capsys, "note", "--target", "item:a", "--body", "see lib/old-parse.py")
    short = _add(s, capsys, "note", "--target", "item:b", "--body", "old-parse.py traps")
    _add(s, capsys, "note", "--target", "item:lib/old-parse.py", "--body", "on it")
    _add(s, capsys, "note", "--target", "item:c", "--body", "y-old-parse.pyc is other")
    assert run("rename", "lib/old-parse.py", "lib/old_parse.py", "--type", "item", store_dir=s) == 0
    err = _sans_pending(capsys.readouterr().err)
    assert f"note: lib/old-parse.py is still in the body of 1 entry: {full}; " in err, err
    assert (f"note: old-parse.py, the old name's last part, is in the body of 1 more entry: "
            f"{short}; another file may share it, so check each") in err, err
    assert run("rename", "a", "a2", "--type", "item", store_dir=s) == 0
    assert "last part" not in capsys.readouterr().err, "a name with no / has no last part"


def test_rename_names_a_body_that_names_the_old_name_in_its_case(tmp_path, capsys):
    """An item named in plain words named the rows that used those words
    capitalized, about something else (2026-10-22). The grep it prints finds
    the same rows."""
    s = tmp_path / "s"
    run("add", "note", "--target", "item:x", "--body", "the Release Notes page", store_dir=s)
    run("add", "note", "--target", "item:x", "--body", "on the release notes item", store_dir=s)
    run("add", "note", "--target", "item:release notes", "--body", "b", store_dir=s)
    capsys.readouterr()
    assert run("rename", "release notes", "rn", "--type", "item", store_dir=s) == 0
    err = _sans_pending(capsys.readouterr().err)
    hit = [n.id for n in store.heads(store.load(s)) if "release notes" in n.body]
    assert f"still in the body of 1 entry: {hit[0]};" in err, err
    pat = shlex.split(err.split("(list --grep ")[1].rstrip(")\n"))[0]
    assert run("list", "--grep", pat, "--json", store_dir=s) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)] == hit


def test_seed_dry_run_creates_nothing(tmp_path, capsys):
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "item", "--name", "a", "--name", "b",
        "--dry-run", store_dir=tmp_path)
    assert "2" in capsys.readouterr().out
    assert store.load(tmp_path) == []


def test_seed_takes_type_as_scope(tmp_path):
    """`arc seed ID --type file` failed `unrecognized arguments`: add, list
    and context call the target's type --type (2026-11-28)."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    assert run("arc", "seed", aid, "--type", "item", "--name", "a", store_dir=tmp_path) == 0
    assert [(n.target.type, n.target.name) for n in store.load(tmp_path)] == [("item", "a")]


def test_seed_item_scope_needs_explicit_names(tmp_path):
    """`item` has no catalog; seeding it without --name must fail loudly rather
    than run a catalog command that does not exist."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    assert run("arc", "seed", aid, "--scope", "item", store_dir=tmp_path) == 1


def test_add_tag_preserves_existing_tags(tmp_path, capsys):
    """`--tag` replaces inherited tags; `--add-tag` must keep them."""
    run("add", "--kind", "bug", "--type", "project", "--tag", "keepme", "--body", "stub",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("supersede", nid, "--add-tag", "priority", store_dir=tmp_path)
    head = store.heads(store.load(tmp_path))[0]
    assert set(head.tags) == {"keepme", "priority"}


def test_arc_todo_unknown_id_exits_1(tmp_path, capsys):
    store.ensure_store(tmp_path)        # with no store, the refusal is the store's
    assert run("arc", "todo", "nope", store_dir=tmp_path) == 1
    assert capsys.readouterr().err == "no arc 'nope'; no arcs yet (arc create)\n"


def test_an_unknown_arc_names_the_arcs_or_the_near_miss(tmp_path, capsys):
    """`no arc 'nope'` stopped at the miss (2026-09-22). Now: candidates
    when one is near (difflib), else the legal values, and always the
    command that lists them. One helper serves every site,
    so `list --arc` and `arc todo` say the same thing."""
    for name in ("alpha", "beta"):
        run("arc", "create", "--name", name, "--scope", "item", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "todo", "nope", store_dir=tmp_path) == 1
    assert capsys.readouterr().err == "no arc 'nope'; arcs: alpha, beta (arc list)\n"
    assert run("list", "--arc", "alpah", store_dir=tmp_path) == 1
    assert capsys.readouterr().err == "no arc 'alpah'; did you mean alpha? (arc list)\n"
    store.ensure_store(tmp_path / "empty")
    assert run("arc", "todo", "nope", store_dir=tmp_path / "empty") == 1
    assert capsys.readouterr().err == "no arc 'nope'; no arcs yet (arc create)\n"


def test_a_miss_by_a_renamed_arcs_name_names_its_id(tmp_path, capsys):
    """A rename keeps the id (the design spec, 2026-09-04), and a GitHub
    issue (2026-12-15) found agents and users reaching for the new name: the
    miss printed `arcs: alpha`, no name. A miss is matched against each name
    as its slug, and a shown id whose name no longer slugs to it says it."""
    for name in ("alpha", "beta"):
        run("arc", "create", "--name", name, "--scope", "item", store_dir=tmp_path)
    run("arc", "rename", "alpha", "Field kit", store_dir=tmp_path)
    capsys.readouterr()
    for verb in (("list", "--arc"), ("arc", "todo")):
        assert run(*verb, "field-kit", store_dir=tmp_path) == 1
        assert capsys.readouterr().err == \
            "no arc 'field-kit'; did you mean alpha (named 'Field kit')? (arc list)\n"
    assert run("add", "task", "--target", "project:", "--arc-id", "Field Kit", "--body", "a box",
               store_dir=tmp_path) == 1
    assert "did you mean alpha (named 'Field kit')?" in capsys.readouterr().err
    run("arc", "archive", "alpha", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "todo", "nope", store_dir=tmp_path) == 1
    assert capsys.readouterr().err == \
        "no arc 'nope'; arcs: alpha (archived, named 'Field kit'), beta (arc list)\n"


def test_arc_todo_omits_a_null_status_task_which_summary_then_names(tmp_path, capsys):
    """The trade, both halves in one place. A row carrying status: null drops
    out of the checklist, because `arc todo` is the OPEN list and the row
    never said it was open. It does not vanish: summary counts it, so the
    store says how many such rows it holds on every run."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    capsys.readouterr()
    row = {
        "id": "legacy-1", "kind": "task",
        "target": {"type": "item", "name": "thing1"},
        "created_at": "2020-01-01T00:00:00", "author": "claude",
        "body": "", "status": None, "arc_id": aid,
    }
    with open(store.notes_path(tmp_path), "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert rows == []
    from symbion import summary as summ
    from symbion.config import Config
    assert summ.summary(tmp_path, Config(project_root=tmp_path))["no_status"] == 1


def test_arc_todo_excludes_a_resolved_item(tmp_path, capsys):
    """The exclusion direction for an explicit status: resolve the only item
    and assert it's gone, so a filter deleted outright fails here even though
    the null-status sibling above would still pass."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "item", "--name", "thing1", store_dir=tmp_path)
    capsys.readouterr()
    nid = store.arc_items(store.load(tmp_path), aid)[0].id
    run("resolve", nid, store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert rows == []


def test_reconcile_apply_leaves_stale_open(tmp_path):
    """The safety property the tool is built around: --apply must never
    close a stale item on its own, or unconfigured [renames] would silently
    close real open work."""
    aid = _seeded_reconcile_arc(tmp_path)
    assert run("arc", "reconcile", aid, "--apply", store_dir=tmp_path) == 0
    items = {n.target.name: n.status for n in store.arc_items(store.load(tmp_path), aid)}
    assert items["stale1"] == "open"


def test_reconcile_resolve_stale_closes_it(tmp_path, capsys):
    """The reason goes below the task's body, as `resolve --body` puts it:
    replacing lost the claim the row was about (2026-09-26 audit)."""
    aid = _seeded_reconcile_arc(tmp_path)
    stale, = [n for n in store.load(tmp_path) if n.target.name == "stale1"]
    run("supersede", stale.id, "--body", "the claim", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "reconcile", aid, "--resolve-stale", store_dir=tmp_path) == 0
    assert re.search(r"(?m)^note: \d+ entr(y|ies) not committed", capsys.readouterr().err), \
        "a sweep's write ends as add does"
    items = {n.target.name: n for n in store.arc_items(store.load(tmp_path), aid)}
    assert items["stale1"].status == "resolved"
    assert items["stale1"].body == ("the claim\n\nreconcile: target 'stale1' disappeared "
                                    "from the thing catalog; no rename evidence.")


def test_reconcile_leads_with_how_much_it_could_check(tmp_path, capsys):
    """On an arc of items reconcile printed `9 open task(s): 9 uncheckable`,
    which read as a clean pass while it checked nothing; the drift that
    mattered was found by hand (an adopter, 2026-09-26). The header leads
    with how many targets it could check, and why the rest could not be."""
    aid = _seeded_reconcile_arc(tmp_path)
    run("add", "task", "--target", "item:free", "--arc", aid, store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "reconcile", aid, store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head == ("3 open tasks; 2 of 3 checkable: 1 live, 1 stale; "
                    "1 uncheckable (item: no catalog)"), head
    run("arc", "create", "--name", "Items", store_dir=tmp_path)
    iid = capsys.readouterr().out.strip()
    run("arc", "seed", iid, "--name", "a", "--name", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "reconcile", iid, store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[0] == \
        "2 open tasks; 0 of 2 checkable (item: no catalog)"


def test_a_name_that_matches_no_target_names_the_ones_containing_it(tmp_path, capsys):
    """`list --name` given the start of a longer item name read `0 of N`
    beside a dozen rows on that item (an adopter, 2026-09-26): --name matches
    exactly, while add takes a unique substring. The miss names the targets
    that contain the string."""
    long = "upload retry: backoff that ignores the retry-after hint"
    for i in range(2):
        run("add", "note", "--target", f"item:{long}", "--body", f"b{i}", store_dir=tmp_path)
    run("add", "note", "--target", "item:unrelated", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    for argv in (["--name", "upload retry"],
                 ["--type", "item", "--name", "Upload Retry"]):
        assert run("list", *argv, "--json", store_dir=tmp_path) == 0
        out = capsys.readouterr()
        assert json.loads(out.out) == []
        assert f"item:{long} (2 entries)" in out.err and "unrelated" not in out.err, out.err
    run("list", "--name", f"{long}", store_dir=tmp_path)
    assert "contain" not in capsys.readouterr().err, "an exact name that matches says nothing"


def test_a_name_that_another_filter_empties_is_not_called_missing(tmp_path, capsys):
    """`list --target item:zed --status open` on a target whose only row was
    resolved printed `no target is named 'zed'; these contain it: item:zed`
    (2026-10-06): the hint fired on any empty result, and its substring scan
    counted the exact name. The footer already names the filter that hid it."""
    rid = _add(tmp_path, capsys, "bug", "--target", "item:zed", "--body", "b")
    run("resolve", rid, store_dir=tmp_path)
    run("add", "task", "--target", "item:zed two", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--target", "item:zed", "--status", "open", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert "+1 resolved (--status resolved)" in out
    assert "no target is named" not in err, err


def test_a_partial_page_ends_with_what_it_left_out(tmp_path, capsys):
    """A session read a 10-of-33 page as the whole answer and minted a
    second item for one subject (an adopter, 2026-09-26). The header said
    so; the eye stops at the last row. A partial page ends with the count."""
    for i in range(27):
        run("add", "note", "--target", f"item:n{i}", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("list", store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[-1] == "  +2 more not shown (--limit 0 for all)"
    run("list", "--limit", "0", store_dir=tmp_path)
    assert "more not shown" not in capsys.readouterr().out


def test_a_partial_page_into_a_pipe_says_so_on_stderr(tmp_path, capsys, monkeypatch):
    """`symbion list --status open --full | grep -i -E 'etag|cache'` read
    only the first page of open rows, and grep deleted the header that said
    so (dogfood, 2026-10-11): a miss on the page read as absence. Not at a
    terminal."""
    for i in range(26):
        run("add", "note", "--target", f"item:n{i}", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--grep", "b", store_dir=tmp_path)
    assert capsys.readouterr().err == \
        "note: 26 of 26 match --grep b, showing 25 newest (--limit N, 0 for all)\n"
    run("list", "--limit", "0", store_dir=tmp_path)
    assert capsys.readouterr().err == ""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("list", store_dir=tmp_path)
    assert capsys.readouterr().err == "", "a person sees the header"
    # Claude Code's shell gives both streams one file, where the copy printed
    # the header twice. Real processes, so the streams are real files.
    code = "import sys; from symbion import cli; sys.exit(cli.main(sys.argv[1:]))"
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])}

    def lst(stderr):
        return subprocess.run([sys.executable, "-c", code, "--dir", str(tmp_path), "list"],
                              stdout=subprocess.PIPE, stderr=stderr, text=True, env=env)
    one = lst(subprocess.STDOUT).stdout
    # Windows and OpenBSD give a pipe no file id, so there the copy stays.
    assert one.count("26 entries, showing 25 newest") == (2 if _pipe_has_no_id() else 1), one
    two = lst(subprocess.PIPE)
    assert two.stderr.startswith("note: 26 entries, showing 25 newest"), two.stderr


@pytest.mark.parametrize("bad", ["-1", "x"])
def test_list_limit_takes_a_count(tmp_path, capsys, bad):
    """`--limit -1` sliced the oldest row off the page."""
    run("add", "note", "--target", "item:x", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--limit", bad, store_dir=tmp_path) == 2
    assert f"{bad!r} is not an entry count: give N, or 0 for all" in capsys.readouterr().err


def test_a_batch_add_ends_with_its_catalog_misses(tmp_path, capsys, monkeypatch):
    """Each catalog miss prints its own note, in line order among the rows
    that hit: in a 23-row batch one typo scrolled past and minted a second
    head (2026-09-23). A batch ends with one line naming every miss."""
    _declare(tmp_path, '[catalogs]\nfile = "printf \'a.py\\\\nb.py\\\\n\'"\n')
    rows = "".join(json.dumps({"kind": "note", "target": {"type": "file", "name": nm},
                               "body": "b"}) + "\n" for nm in ("a.py", "typo.py", "b.py"))
    monkeypatch.setattr("sys.stdin", io.StringIO(rows))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    last = _sans_pending(capsys.readouterr().err).splitlines()[-1]
    assert last == "note: 1 of 3 names not in their catalog, stored as typed: file:typo.py", last
    assert run("add", "note", "--target", "file:other.py", "--body", "b", store_dir=tmp_path) == 0
    assert "not in their catalog" not in capsys.readouterr().err, "one entry: its own note suffices"


def test_a_batch_on_a_resolver_type_names_no_misses(repo, tmp_path, capsys, monkeypatch):
    """A resolver mints a new name on purpose (a first sighting), so its
    type is left out of the batch's miss line."""
    # A FIXED catalog: a store-derived one lists the rows just written, so
    # nothing would ever be a miss and the check could not fail.
    (tmp_path / "mint.py").write_text("import sys; print(sys.stdin.readline().strip())\n")
    _declare(tmp_path, f'[catalogs]\nnum = "printf 1.00"\n'
                       f'[resolvers]\nnum = "{shlex.quote(Path(sys.executable).as_posix())} '
                       f'{(tmp_path / "mint.py").as_posix()}"\n')
    rows = "".join(json.dumps({"kind": "note", "target": {"type": "num", "name": v},
                               "body": "b"}) + "\n" for v in ("5.00", "7.00"))
    monkeypatch.setattr("sys.stdin", io.StringIO(rows))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    assert {n.target.name for n in store.load(tmp_path)} == {"5.00", "7.00"}, "both new"
    assert "not in their catalog" not in capsys.readouterr().err


def test_a_closed_catalog_takes_only_the_names_it_lists(repo, tmp_path, capsys):
    """The user, 2026-10-14: an opt-in catalog that refuses a name it does
    not list. `[resolvers] TYPE = "closed"` keeps the built-in match and
    refuses its miss, with the near names, on a write and on a read. A name
    the store already holds still reads after the catalog drops it; a path
    typed as `file:./x` meets the closed catalog too. An open catalog still
    takes a miss as typed."""
    hosts = "[catalogs]\nhost = \"printf 'frontend-one\\\\nbackend-two\\\\n'\"\n"
    files = 'file = "git ls-files"\n'
    _declare(tmp_path, hosts + files + '[resolvers]\nhost = "closed"\nfile = "closed"\n')

    def add(target):
        rc = run("add", "note", "--target", target, "--body", target, store_dir=tmp_path)
        return rc, capsys.readouterr()
    rc, c = add("host:backend")
    assert rc == 0 and "resolved to 'backend-two' (unique substring" in c.err, c.err
    rc, c = add("host:frontend-onee")
    assert rc == 1 and c.out == "", c.out
    assert ("'frontend-onee' matches nothing in the host catalog, which is closed: it takes "
            "only the names it lists; did you mean 'frontend-one'? ([resolvers] host = "
            "\"closed\" in symbion.toml)") in c.err, c.err
    assert run("list", "--target", "host:frontend-onee", store_dir=tmp_path) == 1
    assert "which is closed" in capsys.readouterr().err, "a read's typo is refused too"
    rc, c = add("file:./new.py")
    assert rc == 1 and "file:./new.py is file:new.py, which it does not list, and the file " \
        "catalog is closed" in c.err, c.err
    assert add("file:./f")[0] == 0, "a listed path"
    assert {n.target.name for n in store.load(tmp_path)} == {"backend-two", "f"}

    _declare(tmp_path, "[catalogs]\nhost = \"printf 'frontend-one\\\\n'\"\n" + files
             + '[resolvers]\nhost = "closed"\n')
    run("list", "--target", "host:backend-two", store_dir=tmp_path)
    assert "host:backend-two" in capsys.readouterr().out, "a stored name still reads"
    _declare(tmp_path, hosts + files)
    rc, c = add("host:frontend-onee")
    assert rc == 0 and "taken as typed; did you mean 'frontend-one'?" in c.err, c.err
    rc, c = add("host:edge")
    assert rc == 0 and "'edge' matches nothing in the host catalog; taken as typed" in c.err
    _declare(tmp_path, "[catalogs]\nhost = \"printf 'edge-three\\\\n'\"\n" + files
             + '[resolvers]\nhost = "closed"\n')
    run("list", "--target", "host:edge", store_dir=tmp_path)
    c = capsys.readouterr()
    assert "host:edge " in c.out and "'edge' is a stored host name, read as typed; the " \
        "catalog resolves it to 'edge-three'" in c.err, c


def test_an_empty_closed_catalog_says_it_listed_nothing(repo, tmp_path, capsys):
    """A closed catalog whose command printed nothing at exit 0 refused each
    name as a typo, "'alpha' matches nothing", and sent the reader to doubt a
    real name (2026-10-25). A resolver can mint a first name; closed never does."""
    _declare(tmp_path, '[catalogs]\nhost = "true"\n[resolvers]\nhost = "closed"\n')
    rc = run("add", "note", "--target", "host:alpha", "--body", "x", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert rc == 1 and "catalog 'host' produced no names, and it is closed, so it takes " \
        "none: true" in err, err
    assert "matches nothing" not in err


def test_a_catalog_name_with_a_dot_segment_its_catalog_lacks_is_refused(repo, tmp_path,
                                                                         capsys):
    """`--ref doc:../archive/x.py` stored a junk doc target at exit 0; its
    note went to a stderr the agent had piped away (the user, 2026-10-19:
    refuse it). No name a catalog lists has a `.` or `..` segment, unless
    the catalog says so; `file:` reads such a name as a path."""
    _declare(tmp_path, "[catalogs]\nlib = \"printf '../shared/x\\\\n'\"\n")
    (tmp_path / "docs" / "x.md").write_text("x")

    def add(*a):
        rc = run("add", "note", *a, "--body", "b", store_dir=tmp_path)
        return rc, capsys.readouterr().err
    rc, err = add("--target", "doc:../archive/x.py")
    assert rc == 1 and ("doc:../archive/x.py has a '..' segment, which no name the doc "
                        "catalog lists has; a doc: name is its path within the store's "
                        "docs/") in err, err
    rc, err = add("--target", "project", "--ref", "doc:./x.md")
    assert rc == 1 and "doc:./x.md has a '.' segment" in err, err
    assert add("--target", "lib:../shared/x")[0] == 0, "a name the catalog lists"
    assert [n.target.name for n in store.load(tmp_path)] == ["../shared/x"]


def test_reconcile_without_flags_mutates_nothing(tmp_path, capsys):
    """With rename evidence, so a plain run that applied it would show."""
    aid = _seeded_reconcile_arc(tmp_path)
    (tmp_path / "symbion.toml").write_text(
        '[catalogs]\nthing = "printf \'live1\\\\nrenamed1\\\\n\'"\n'
        '[renames]\nthing = "printf \'stale1\\\\trenamed1\\\\n\'"\n')
    before = store.load(tmp_path)
    capsys.readouterr()
    assert run("arc", "reconcile", aid, "--json", store_dir=tmp_path) == 0
    assert "renamed" in {r["status"] for r in json.loads(capsys.readouterr().out)}
    assert store.load(tmp_path) == before


def test_init_writes_symbion_toml(repo, tmp_path):
    assert run("init", "--yes", store_dir=tmp_path) == 0
    assert (tmp_path / "symbion.toml").exists()


def test_init_that_git_cannot_init_fails_and_leaves_no_partial_git(repo, tmp_path,
                                                                   monkeypatch, capsys):
    """A failed `git init` (here a bad init.defaultBranch) exited 0 beside git's
    own `fatal:` line, and the partial `.git` it left made every later `init`
    skip git: the store could never commit (2026-09-29)."""
    s = tmp_path / "s"
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "init.defaultBranch",
           "GIT_CONFIG_VALUE_0": "a..b"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert run("init", "--yes", store_dir=s) == 1
    assert "invalid branch name" in capsys.readouterr().err
    assert not (s / ".git").exists()
    for k in env:
        monkeypatch.delenv(k)
    assert run("init", "--yes", store_dir=s) == 0                       # a re-run recovers
    assert subprocess.run(["git", "-C", str(s), "rev-parse", "--git-dir"],
                          capture_output=True, text=True).stdout.strip() == ".git"

def test_commit_leaves_no_uncommitted_rows(tmp_path):
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    assert run("commit", "-m", "test commit", store_dir=tmp_path) == 0
    assert gitref.uncommitted(tmp_path) == (0, False)


def test_resolve_marks_the_head_resolved(tmp_path, capsys):
    run("add", "--kind", "bug", "--type", "project", "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("resolve", nid, store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert head.status == "resolved"


def test_arc_rename_keeps_id_and_checkboxes(tmp_path):
    run("arc", "create", "--name", "old-name", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "item", "--name", "thing1", store_dir=tmp_path)
    assert run("arc", "rename", aid, "new-name", store_dir=tmp_path) == 0
    acts = store.load_arcs(tmp_path)
    assert acts[0].id == aid
    assert acts[0].name == "new-name"
    assert len(store.arc_items(store.load(tmp_path), aid)) == 1


def test_arc_archive_hides_from_list_but_keeps_checkboxes(tmp_path, capsys):
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "item", "--name", "thing1", store_dir=tmp_path)
    assert run("arc", "archive", aid, store_dir=tmp_path) == 0
    capsys.readouterr()
    run("arc", "list", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert aid not in [r["id"] for r in rows]
    assert len(store.arc_items(store.load(tmp_path), aid)) == 1
    # An archived campaign's done/total was unreachable from the CLI
    # (2026-10-03): --all shows it, and the plain view says it hides one.
    run("arc", "list", store_dir=tmp_path)
    assert "+1 archived (arc list --all)" in capsys.readouterr().out
    run("arc", "list", "--all", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert [(r["id"], r["archived"], r["done"], r["total"]) for r in rows] == [(aid, True, 0, 1)]
    # The arc whole, as arcs.jsonl holds it: --json dropped when it was made
    # and archived, its scope and its author (2026-10-28).
    assert {k: v for k, v in rows[0].items() if k not in ("done", "total")} == \
        store.arc_to_dict(store.load_arcs(tmp_path)[0])
    run("arc", "list", "--all", store_dir=tmp_path)
    assert "0/1  x  (archived 20" in capsys.readouterr().out


def test_an_arc_id_that_names_no_arc_is_refused_on_write(tmp_path, capsys):
    """`add --arc-id nosuch` stored the row at exit 0, and summary, which
    counts a row with an arc_id on that arc's line, showed it nowhere. An
    archived arc is still an arc: a closing note may be filed there."""
    run("arc", "create", "--name", "probe", "--scope", "item", store_dir=tmp_path)
    run("arc", "create", "--name", "old", "--scope", "item", store_dir=tmp_path)
    run("arc", "archive", "old", store_dir=tmp_path)
    run("add", "task", "--target", "item:x", "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.split()[-1]

    assert run("add", "task", "--target", "item:y", "--arc-id", "prob",
               store_dir=tmp_path) == 1
    assert "no arc 'prob'; did you mean probe?" in capsys.readouterr().err
    assert run("supersede", nid, "--arc-id", "prob", store_dir=tmp_path) == 1
    assert "no arc 'prob'" in capsys.readouterr().err
    rows = tmp_path / "entries.jsonl"
    rows.write_text(json.dumps({"kind": "task", "target": {"type": "item", "name": "y"},
                                "arc_id": "prob"}) + "\n")
    assert run("add", "--from-json", str(rows), store_dir=tmp_path) == 1
    assert "line 1: no arc 'prob'" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 1

    for argv in (("add", "note", "--target", "item:y", "--arc-id", "old"),
                 ("add", "task", "--target", "item:y", "--arc-id", "probe"),
                 ("supersede", nid, "--arc-id", "probe"),
                 ("supersede", nid, "--arc-id", "")):
        assert run(*argv, store_dir=tmp_path) == 0, argv


def test_arc_archive_says_where_its_open_rows_go(tmp_path, capsys):
    """Archiving an arc that still held open rows printed only its id, and
    the rows left every summary block. They now list outside arcs; the
    archive says so, and says nothing when the arc is done."""
    for name in ("busy", "done"):
        run("arc", "create", "--name", name, "--scope", "item", store_dir=tmp_path)
    run("add", "task", "--target", "item:a", "--arc-id", "busy", store_dir=tmp_path)
    run("add", "task", "--target", "item:b", "--arc-id", "busy", store_dir=tmp_path)
    run("add", "task", "--target", "item:c", "--arc-id", "done", store_dir=tmp_path)
    run("resolve", capsys.readouterr().out.split()[-1], store_dir=tmp_path)
    capsys.readouterr()

    assert run("arc", "archive", "busy", store_dir=tmp_path) == 0
    c = capsys.readouterr()
    assert c.out == "busy\n"
    assert "2 open entries in busy, now listed outside arcs" in c.err, c.err
    assert run("arc", "archive", "done", store_dir=tmp_path) == 0
    assert _sans_pending(capsys.readouterr().err) == ""


def test_cli_resolve_records_the_resolver_not_the_original_author(tmp_path, capsys):
    """The resolver is recorded, not the original author, end to end through the CLI."""
    run("add", "--kind", "bug", "--type", "project", "--author", "claude", "--body", "stub",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("resolve", nid, "--author", "ada", store_dir=tmp_path)
    head = store.heads(store.load(tmp_path))[0]
    assert head.author == "ada"
    assert head.status == "resolved"


def test_list_json_carries_check_state_and_distance(repo, tmp_path, capsys):
    """`list --kind check` renders the state; `--json` carries it
    as a field. Was dead code -- check_state had no non-test caller."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "check", "--type", "project", "--checked", "pytest -q",
        "--result", "412 passed", store_dir=store_dir)
    capsys.readouterr()
    run("list", "--kind", "check", "--json", store_dir=store_dir)
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["state"] == "current"
    assert rows[0]["distance"] == 0


def test_list_text_renders_the_check_state(repo, tmp_path, capsys):
    store_dir = tmp_path / "store"
    run("add", "--kind", "check", "--type", "project", "--checked", "pytest -q",
        "--result", "412 passed", store_dir=store_dir)
    capsys.readouterr()
    run("list", "--kind", "check", store_dir=store_dir)
    assert "state=current" in capsys.readouterr().out


def test_an_open_pre_registration_reads_pending_until_its_result(repo, tmp_path, capsys):
    """A pre-registration is stamped at `add`, before its run, so it listed
    `checked at <sha>` and `state=current` as if the run had happened
    there (a fresh agent read its own unrun prediction that way,
    2026-09-29). Open, it says what will be checked and where it was
    registered; resolved, the restamped row reads as any check does."""
    store_dir = tmp_path / "store"
    _declare(store_dir, PREREG)
    run("add", "prediction", "--target", "item:p", "--checked", "the sweep",
        "--body", "falsified if X", store_dir=store_dir)
    pid = capsys.readouterr().out.strip()
    sha = store.load(store_dir)[0].provenance["sha"][:7]
    run("list", "--kind", "prediction", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "state=pending" in out and f"to check, registered at {sha}: the sweep" in out, out
    assert "checked at" not in out and "state=current" not in out, out
    run("list", "--kind", "prediction", "--json", store_dir=store_dir)
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["state"], row["distance"]) == ("pending", None)

    # A result cleared with `--result ''` is no result: still pending.
    run("supersede", pid, "--result", "HELD", store_dir=store_dir)
    run("supersede", capsys.readouterr().out.strip(), "--result", "", store_dir=store_dir)
    pid = capsys.readouterr().out.strip()
    run("list", "--kind", "prediction", store_dir=store_dir)
    assert "state=pending" in capsys.readouterr().out

    run("resolve", pid, "--result", "HELD", store_dir=store_dir)
    capsys.readouterr()
    run("list", "--kind", "prediction", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "state=current" in out and f"checked at {sha}: the sweep" in out, out
    assert "pending" not in out and "to check" not in out, out


def test_an_open_two_bit_row_with_a_result_reads_as_the_check_it_is(repo, tmp_path, capsys):
    """The other shape of an open status+verdict row: a kind declared with
    both bits for finished verifications (two adopter stores do), added
    with its result. It ran at its stamp, so `pending` would be false; the
    result, not the open status, says a run happened."""
    store_dir = tmp_path / "store"
    _declare(store_dir, '[kinds]\naudit = { status = true, verdict = true }\n')
    run("add", "audit", "--target", "item:a", "--checked", "the harness", "--result", "30/30",
        store_dir=store_dir)
    capsys.readouterr()
    sha = store.load(store_dir)[0].provenance["sha"][:7]
    run("list", "--kind", "audit", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "[open] state=current" in out and f"checked at {sha}: the harness" in out, out
    assert "pending" not in out and "to check" not in out, out


def test_an_open_external_pre_registration_reads_pending_without_a_sha(repo, tmp_path, capsys):
    """An `--external` stamp has no sha to be registered at."""
    store_dir = tmp_path / "store"
    _declare(store_dir, PREREG)
    run("add", "prediction", "--target", "item:p", "--external", "--checked", "the probe",
        store_dir=store_dir)
    capsys.readouterr()
    assert run("list", "--kind", "prediction", store_dir=store_dir) == 0
    out = capsys.readouterr().out
    assert "state=pending" in out and "to check, registered: the probe" in out, out


def test_a_tty_shows_an_open_pre_registration_as_pending(repo, tmp_path, capsys, tty):
    store_dir = tmp_path / "store"
    _declare(store_dir, PREREG)
    tty()
    pid = _add(store_dir, capsys, "prediction", "--target", "item:p", "--checked", "the sweep",
               "--body", "falsified if X")
    sha = store.load(store_dir)[0].provenance["sha"][:7]
    run("show", pid, store_dir=store_dir)
    lines = _screen(capsys.readouterr().out)
    assert "pending" in lines[0] and "current" not in lines[0], lines
    assert any(ln.strip() == f"to check, registered at {sha}: the sweep" for ln in lines), lines
    assert not any("checked at" in ln for ln in lines), lines


def test_a_check_reads_as_labelled_lines_not_python_reprs(repo, tmp_path, capsys):
    """A check's head line carried `checked='…' result='…'` as Python reprs,
    `prov={'sha': '<40 hex>', 'dirty': False}` as a raw dict, and each commit
    ref as 40 hex, all on one wrapped line. The verdict gets its own lines,
    the provenance a short sha."""
    store_dir = tmp_path / "store"
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                         text=True, check=True).stdout.strip()
    run("add", "--kind", "check", "--type", "project", "--checked", "pytest -q",
        "--result", "412 passed", "--ref", f"commit:{sha}", "--body", "why",
        store_dir=store_dir)
    capsys.readouterr()
    run("list", "--kind", "check", store_dir=store_dir)
    lines = capsys.readouterr().out.splitlines()
    assert f"refs=commit:{sha[:7]}  " in lines[1], lines[1]
    assert "prov=" not in lines[1] and sha not in lines[1] and "checked=" not in lines[1]
    assert lines[2:] == [f"    checked at {sha[:7]}: pytest -q", "    result: 412 passed",
                         "    why"], lines


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_MD_BODY = "**shipped** at HEAD\n\n```\nraw stays\n```"


def test_list_on_a_tty_renders_the_markdown_body(repo, tmp_path, capsys, monkeypatch):
    """A body is markdown by contract. On a terminal the markers render; the
    words survive. A sibling pins the pipe, which prints the body as written.
    Both pass --full: the default is one clipped line, which never reaches
    the body printer (test_list_clips_bodies_to_one_line_unless_full)."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "project", "--body", _MD_BODY,
        store_dir=store_dir)
    capsys.readouterr()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("list", "--full", store_dir=store_dir)
    out = _ANSI.sub("", capsys.readouterr().out)
    assert "**" not in out, "bold markers must render, not print"
    assert "shipped" in out and "raw stays" in out, "the words must survive rendering"


def test_a_tag_in_a_body_prints_on_a_tty(repo, tmp_path, capsys, monkeypatch):
    """rich's parser reads `<pre>` as inline HTML and drops it, so a body
    that names a tag lost the word; the pipe prints it."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "project",
        "--body", "wrap it in <pre> tags; ../<repo>-notes", store_dir=store_dir)
    capsys.readouterr()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("list", "--full", store_dir=store_dir)
    out = _ANSI.sub("", capsys.readouterr().out)
    assert "wrap it in <pre> tags" in out and "../<repo>-notes" in out, out


def test_underscores_in_a_body_stay_on_a_tty(repo, tmp_path, capsys, monkeypatch):
    """CommonMark bolds `init` in `__init__.py`, and bodies name files and
    dunders: `_` makes no emphasis, at a terminal as in the GUI. `*` does."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "project",
        "--body", "edit __init__.py and *really* __main__", store_dir=store_dir)
    capsys.readouterr()
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("list", "--full", store_dir=store_dir)
    out = _ANSI.sub("", capsys.readouterr().out)
    assert "edit __init__.py and really __main__" in out, out


_RICH_PROBE = """
import io, sys
from symbion import cli
def loaded():
    return any(m.split(".")[0] == "rich" for m in sys.modules)
cli.main(["--dir", sys.argv[1], "list", "--full"])
cli.main(["--dir", sys.argv[1], "summary"])
cli.main(["--dir", sys.argv[1], "schema"])
for argv in (["--help"], ["arc", "seed", "--help"], ["list", "--kind"]):
    try:
        cli.main(["--dir", sys.argv[1], *argv])
    except SystemExit:
        pass
piped = loaded()
class Tty(io.StringIO):
    def isatty(self):
        return True
sys.stdout = Tty()
cli.main(["--dir", sys.argv[1], "list"])
print(piped, loaded(), file=sys.stderr)
"""


def test_only_a_terminal_loads_rich(repo, tmp_path, capsys):
    """rich is a core dependency, but only a terminal uses it. Agents,
    scripts and the session-start hook read through a pipe, and loading rich
    costs about 50 ms a call: an import hoisted to the top of cli.py would
    charge every one of them. A fresh interpreter, since this one may have
    loaded rich already; the second value is the control."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "project", "--body", "b", store_dir=store_dir)
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])}
    r = subprocess.run([sys.executable, "-c", _RICH_PROBE, str(store_dir)],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert r.stderr.splitlines()[-1] == "False True", r.stderr


def test_list_on_a_pipe_prints_the_body_as_written(repo, tmp_path, capsys):
    """The agent path: capsys is not a tty, so the markdown reaches the
    reader exactly as it was written."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "project", "--body", _MD_BODY,
        store_dir=store_dir)
    capsys.readouterr()
    assert not sys.stdout.isatty()
    run("list", "--full", store_dir=store_dir)
    assert "**shipped** at HEAD" in capsys.readouterr().out
    # The default is the summary's one-liner: words kept, emphasis dropped.
    run("list", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "shipped at HEAD" in out and "**" not in out


@pytest.fixture
def tty(monkeypatch):
    """An 80-column truecolor terminal, the way rich reads one. Call it in
    the test body: during fixture setup sys.stdout is not yet capsys's
    stream, and a patch there never reaches the test."""
    for k, v in (("COLUMNS", "80"), ("TERM", "xterm-256color"), ("COLORTERM", "truecolor")):
        monkeypatch.setenv(k, v)
    for k in ("NO_COLOR", "FORCE_COLOR", "TTY_COMPATIBLE"):
        monkeypatch.delenv(k, raising=False)
    return lambda: monkeypatch.setattr(sys.stdout, "isatty", lambda: True)


def _screen(out):
    """What the terminal shows: one entry per line, colour codes dropped."""
    return [_ANSI.sub("", ln) for ln in out.splitlines()]


@pytest.mark.skipif(os.name == "nt", reason="rich reads a piped Windows console as "
                    "legacy, which takes no ANSI codes, so term prints no colour")
def test_a_16_colour_terminal_tells_kinds_and_states_apart(tmp_path):
    """At 16 colours rich's nearest match printed bug, task, question,
    decision and note, and a check's current and dangling, all as white
    (measured 2026-10-06, TERM=xterm). Each prints in its own ANSI colour
    there, and the palette the GUI's CSS reads stays hex."""
    store.ensure_store(tmp_path)
    for kind in ("bug", "task", "question", "decision", "note"):
        store.add(tmp_path, kind=kind, target={"type": "item", "name": kind}, status=None
                  if kind in ("decision", "note") else "open")
    env = {k: v for k, v in os.environ.items() if k not in ("COLORTERM", "NO_COLOR")}
    env.update(TERM="xterm", FORCE_COLOR="1", COLUMNS="80")
    script = (f"import sys; sys.stdout.isatty = lambda: True\n"
              f"from symbion import cli, term\n"
              f"assert all(c.startswith('#') for c in (term.TEXT, term.GOOD, *term.KIND.values()))\n"
              f"cli.main(['--dir', {str(tmp_path)!r}, 'list'])\n"
              f"p = term.painter()\n"
              f"print(repr(p('x', 'good')), repr(p('x', 'bad')))\n")
    r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True,
                       text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    kind_code = dict(m.groups()[::-1] for m in re.finditer(
        r"\x1b\[(\d+)m(bug|task|question|decision|note) ", r.stdout))
    assert len(kind_code) == len(set(kind_code.values())) == 5, (kind_code, r.stdout)
    assert "'\\x1b[32mx\\x1b[0m' '\\x1b[91mx\\x1b[0m'" in r.stdout, r.stdout


def test_list_on_a_tty_lines_up_columns_inside_the_width(repo, tmp_path, capsys, tty):
    """A person at a terminal read the pipe line as a wall: heads past 120
    characters, 160-character bodies soft-wrapped to column 0, and status
    and id wherever the target happened to end (2026-09-29). On a terminal
    with rich, every line fits the width, the id's tail leads, a mark
    carries the status, refs are a count, and the body sits under the
    target."""
    store_dir = tmp_path / "store"
    tty()
    tid = _add(store_dir, capsys, "task", "--target", "item:flaky upload", "--tag", "ci",
               "--tag", "flaky", "--ref", "item:upload service",
               "--body", "fails about one run in twenty on CI and never locally; " * 5)
    _add(store_dir, capsys, "note", "--target", "project", "--body", "short")
    run("list", store_dir=store_dir)
    raw = capsys.readouterr().out
    lines = _screen(raw)
    assert lines[0] == "2 entries", lines
    assert max(len(ln) for ln in lines) <= 80, lines
    head = next(ln for ln in lines if ln.startswith(tid[-10:]))
    assert "○ task" in head and head.endswith("item:flaky upload  #ci #flaky  1 ref"), head
    assert "[open]" not in raw and "refs=" not in raw and tid not in raw, raw
    body = lines[lines.index(head) + 1]
    assert body.lstrip().startswith("fails about one run in twenty"), body
    assert len(body) - len(body.lstrip()) == head.index("item:"), (head, body)
    assert "\x1b[38;2;" in raw, "the entries carry colour"


@pytest.mark.skipif(os.name == "nt", reason="rich reads a piped Windows console as "
                    "legacy, which takes no ANSI codes, so term prints no colour")
def test_list_grep_on_a_tty_shows_a_hidden_match_under_the_target(repo, tmp_path, capsys, tty):
    """A person's listing has one line under the target, and a match past it
    read as a false hit there too. Under `--grep` that line is the field
    that holds the match, from just before it, inside the width."""
    store_dir = tmp_path / "store"
    tty()
    lead = "The cache is cut at start. "
    nid = _add(store_dir, capsys, "note", "--target", "item:a", "--body",
               lead + "filler words " * 40 + "the needle sits here. " + "after " * 30)
    cid = _add(store_dir, capsys, "check", "--target", "item:b", "--external",
               "--result", "it passed", "--checked", "ran " + "again " * 40 + "with the needle flag")

    def under(i, *a):
        run("list", *a, store_dir=store_dir)
        lines = _screen(capsys.readouterr().out)
        assert max(len(ln) for ln in lines) <= 80, lines
        return lines[next(k for k, ln in enumerate(lines) if ln.startswith(i[-10:])) + 1].strip()
    assert under(nid).startswith(lead.strip())
    got = under(nid, "--grep", "needle")
    assert got.startswith("…") and "the needle sits here" in got, got
    assert under(cid, "--grep", "needle").startswith("checked: …"), "not the result, which has none"
    assert under(cid, "--grep", "passed") == "result: it passed", "a match that shows: as before"


def test_a_long_tty_row_gives_up_refs_then_tags_before_its_target(repo, tmp_path, capsys, tty):
    store_dir = tmp_path / "store"
    tty()
    name = "the nightly runner upload test"
    tid = _add(store_dir, capsys, "task", "--target", f"item:{name}", "--ref", "item:x",
               *[a for t in ("alpha-tag", "bravo-tag", "charlie-tag", "delta-tag")
                 for a in ("--tag", t)], "--body", "stub")
    long_id = _add(store_dir, capsys, "task", "--target", "item:" + "a very long item name " * 4,
                   "--tag", "ci", "--body", "stub")
    # Target and tags fit in 80 columns, and the refs count would not: the
    # count goes whole, rather than cutting it to `1 r…`.
    fits = _add(store_dir, capsys, "task", "--target", "item:the nightly upload runner test",
                "--tag", "ci", "--tag", "flaky", "--ref", "item:x", "--body", "stub")
    run("list", store_dir=store_dir)
    lines = _screen(capsys.readouterr().out)
    head = next(ln for ln in lines if ln.startswith(fits[-10:]))
    assert head.endswith("item:the nightly upload runner test  #ci #flaky"), head
    head = next(ln for ln in lines if ln.startswith(tid[-10:]))
    assert f"item:{name}  #alpha-tag" in head and "#delta-tag" not in head, head
    assert head.endswith("…") and " ref" not in head and len(head) <= 80, head
    head = next(ln for ln in lines if ln.startswith(long_id[-10:]))
    assert "#ci" not in head and head.endswith("…") and len(head) <= 80, head


def test_a_tty_row_marks_what_is_resolved_and_what_was_revised(repo, tmp_path, capsys, tty):
    store_dir = tmp_path / "store"
    tty()
    tid = _add(store_dir, capsys, "task", "--target", "item:x", "--body", "do it")
    run("resolve", tid, store_dir=store_dir)
    rid = capsys.readouterr().out.strip()
    assert rid == tid, "a resolve keeps the entry's id"
    tid = _earlier(store_dir, capsys, rid)
    run("list", "--all", store_dir=store_dir)
    raw = capsys.readouterr().out
    lines = _screen(raw)
    new = next(ln for ln in lines if ln.startswith(rid[-10:]))
    old = next(ln for ln in lines if ln.startswith(tid[-10:]))
    assert "✓ task" in new and "○" not in new, new
    assert "✓ task" in old and old.endswith(f"superseded → {rid[-10:]}"), old
    # Resolved rows fade: the open-row text colour never appears on them.
    text = "38;2;205;214;244"
    assert text not in "".join(ln for ln in raw.splitlines() if rid[-10:] in ln), raw
    _add(store_dir, capsys, "task", "--target", "item:y", "--body", "stub")
    run("list", store_dir=store_dir)
    assert text in capsys.readouterr().out, "the control: an open entry does print it"


def test_a_tty_check_row_leads_with_its_result(repo, tmp_path, capsys, tty):
    store_dir = tmp_path / "store"
    tty()
    cid = _add(store_dir, capsys, "check", "--target", "item:dns", "--external",
               "--checked", "dig +short example.org", "--result", "one A record")
    run("list", store_dir=store_dir)
    lines = _screen(capsys.readouterr().out)
    head = next(ln for ln in lines if ln.startswith(cid[-10:]))
    assert "item:dns  external (<1d ago)" in head, head
    assert lines[lines.index(head) + 1].lstrip() == "result: one A record", lines
    # The age column is the ROW's; a supersede inherits the check's `at`, so
    # only the state says how old the run is (2026-09-29: `now … external`
    # for a check run 30 days before).
    old = store.add(store_dir, kind="check", target={"type": "item", "name": "old"},
                    author="t", checked="x", result="y",
                    provenance={"external": True, "at": "2026-01-01T00:00:00+00:00"})
    run("list", "--name", "old", store_dir=store_dir)
    days = summ.age_days("2026-01-01T00:00:00+00:00")
    head = next(ln for ln in _screen(capsys.readouterr().out) if ln.startswith(old.id[-10:]))
    assert f"item:old  external ({days}d ago)" in head, head


def test_a_check_stamped_with_a_non_string_sha_prints(repo, tmp_path, capsys, tty):
    """A provenance command's object is stored as printed, and `{"sha": 123}`
    crashed `check_state`, then each reader that sliced the sha: `list`
    printed a traceback (review, 2026-10-02)."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    n = store.add(store_dir, kind="check", target={"type": "item", "name": "x"},
                  checked="c", result="r", provenance={"sha": 123})
    for argv in (("list",), ("show", n.id)):
        assert run(*argv, store_dir=store_dir) == 0, argv
        assert "unverifiable" in capsys.readouterr().out, argv
    tty()
    for argv in (("list",), ("show", n.id)):
        assert run(*argv, store_dir=store_dir) == 0, argv
        assert "unverifiable" in capsys.readouterr().out, argv


def test_show_on_a_tty_prints_the_whole_id_and_every_ref(repo, tmp_path, capsys, tty):
    store_dir = tmp_path / "store"
    tty()
    tid = _add(store_dir, capsys, "task", "--target", "item:x", "--ref", "item:upload service",
               "--ref", "item:runner", "--body", "the whole body")
    run("show", tid, store_dir=store_dir)
    lines = _screen(capsys.readouterr().out)
    assert lines[0].startswith(tid[-10:]) and " ref" not in lines[0], lines
    assert any(tid in ln and "by " in ln for ln in lines), lines
    assert any(ln.strip() == "refs  item:upload service, item:runner" for ln in lines), lines
    assert any("the whole body" in ln for ln in lines), lines


def _sgr(hex_colour):
    """The truecolor escape that opens `hex_colour`, as rich writes it."""
    return "\x1b[38;2;" + ";".join(str(int(hex_colour[i:i + 2], 16)) for i in (1, 3, 5)) + "m"


def test_text_views_on_a_tty_are_the_pipe_text_in_colour(tmp_path, capsys, tty):
    """summary, schema, tags and the arc views print the same words at a
    terminal as through a pipe, coloured as a `list` row is: a kind in its
    colour, an overdue phrase red, an id and a count muted. Each view names
    a colour it must carry, so a view that stops painting fails here. The
    arc holds a `project` row, which has no name: reconcile skips it, and
    painting it would join a str to None."""
    from symbion import term
    aid = _seeded_reconcile_arc(tmp_path)
    run("add", "task", "--target", "project", "--arc", aid, store_dir=tmp_path)
    run("add", "bug", "--target", "item:upload", "--due", "2000-01-01", "--tag", "ci",
        "--body", "fails on **CI**", store_dir=tmp_path)
    capsys.readouterr()
    views = {("summary",): term.BAD, ("schema",): term.KIND["bug"], ("tags",): term.META,
             ("arc", "list"): term.TEXT, ("arc", "todo", aid): term.KIND["task"],
             ("arc", "reconcile", aid): term.BAD}
    piped = {}
    for argv in views:
        assert run(*argv, store_dir=tmp_path) == 0, argv
        piped[argv] = capsys.readouterr().out
    assert "STALE    thing:stale1" in piped["arc", "reconcile", aid], piped
    tty()
    for argv, colour in views.items():
        assert run(*argv, store_dir=tmp_path) == 0, argv
        shown = capsys.readouterr().out
        assert _ANSI.sub("", shown) == piped[argv], argv
        assert _sgr(colour) in shown, (argv, shown)


def test_a_kinds_picked_colour_paints_its_rows_and_its_schema_line(tmp_path, capsys, tty):
    """A store's own kinds all printed in one lavender, so several of them read
    alike (2026-10-06). `color` names a palette colour per kind."""
    from symbion import kinds as K
    store.ensure_store(tmp_path)
    (tmp_path / "symbion.toml").write_text(
        '[kinds]\nanomaly = { status = true, color = "flamingo" }\nnote = {}\n')
    run("add", "anomaly", "--target", "item:x", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    tty()
    for argv in (("list",), ("schema",), ("summary",)):
        assert run(*argv, store_dir=tmp_path) == 0, argv
        assert _sgr(K.COLORS["flamingo"]) in capsys.readouterr().out, argv


def _parsers(p):
    """A parser and every verb's under it, `arc seed` included."""
    yield p
    if p._subparsers is not None:
        for sub in p._subparsers._group_actions[0].choices.values():
            yield from _parsers(sub)


def _words(text):
    """Help text without its layout. argparse's wrap breaks a line after a
    hyphen (`near-` / `synonyms`); rich's keeps the word whole."""
    return " ".join(re.sub(r"(?<=\w-)\s+", "", _ANSI.sub("", text)).split())


def test_help_on_a_tty_is_the_pipe_text_in_colour(tmp_path, tty):
    """--help at a terminal prints through rich_argparse: argparse's words
    in argparse's order, in the palette, wrapped by rich. Its markup is off,
    or serve's `'symbion[gui]'` loses its brackets; its section names keep
    argparse's spelling, not `Options:`. A usage error's usage line is
    coloured too."""
    from symbion import term
    p = cli._build_parser(frozenset({"item"}), frozenset(), frozenset(), tmp_path,
                          K.DEFAULT_KINDS)
    parsers = list(_parsers(p))
    piped = [(q.format_help(), q.format_usage()) for q in parsers]
    assert "'symbion[gui]'" in piped[0][0] and "\x1b" not in piped[0][0]
    tty()
    for q, (help_, usage) in zip(parsers, piped):
        shown = q.format_help()
        assert _words(shown) == _words(help_), q.prog
        assert _sgr(term.HUE["cyan"]) in shown, q.prog          # every verb has -h
        assert _words(q.format_usage()) == _words(usage), q.prog
    assert len(parsers) > 15, [q.prog for q in parsers]


def test_a_tty_body_renders_in_the_palette(repo, tmp_path, capsys, tty):
    """A full body's prose is the body colour, as under a `list` row, and
    code is the code colour: rich's defaults drew inline code bold cyan on a
    black box and a fenced block on monokai's olive one."""
    from symbion import term
    store_dir = tmp_path / "store"
    run("add", "note", "--target", "project", "--body",
        "run `make test` first\n\n```\nmake test\n```", store_dir=store_dir)
    capsys.readouterr()
    tty()
    run("list", "--full", store_dir=store_dir)
    raw = capsys.readouterr().out
    assert _sgr(term.BODY) in raw and _sgr(term.HUE["cyan"]) in raw, raw
    assert "48;" not in raw and ";40m" not in raw, "no background box: " + raw


@pytest.mark.parametrize("ago, want", [
    ({"seconds": 5}, "now"), ({"minutes": 40}, "40m"), ({"hours": 8}, "8h"),
    ({"days": 3}, "3d"), ({"days": 20}, "2w"), ({"days": 100}, "3mo"), ({"days": 800}, "2y")])
def test_a_tty_age_is_one_short_unit(ago, want):
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 9, 29, 12, tzinfo=timezone.utc)
    assert summ.age((now - timedelta(**ago)).isoformat(), now) == want


def test_list_resolves_a_commit_target_to_its_subject_line(repo, tmp_path, capsys):
    """`list` shows a subject line for a commit target, degrading
    to the bare sha only when the subject can't be resolved."""
    store_dir = tmp_path / "store"
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    run("add", "--kind", "note", "--type", "commit", "--name", "HEAD",
        "--body", "x", store_dir=store_dir)
    capsys.readouterr()
    run("list", "--type", "commit", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "c0" in out, "the commit's subject line ('c0') must render"
    assert head not in out, "must not fall back to the bare sha when the subject resolves"


def test_list_degrades_to_the_bare_sha_when_the_subject_is_unresolvable(repo, tmp_path, capsys):
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    bogus = "0" * 40
    store.add(store_dir, kind="note", target={"type": "commit", "name": bogus})
    run("list", "--type", "commit", store_dir=store_dir)
    assert bogus in capsys.readouterr().out


def test_main_reports_a_clean_error_when_cwd_is_not_a_git_repo(tmp_path, monkeypatch, capsys):
    """config.project_root()'s `git worktree list --porcelain, check=True`
    raises CalledProcessError outside a repo. That must become an actionable
    message and exit 1, not a traceback -- the same requirement as
    CatalogError/AmbiguousName."""
    monkeypatch.chdir(tmp_path)
    assert cli.main(["summary"]) == 1
    err = capsys.readouterr().err
    assert "not a git repository" in err
    assert "Traceback" not in err


def test_a_pointer_outside_a_git_repo_names_the_store_as_dir_does(tmp_path, monkeypatch, capsys):
    """A folder in no repo with a `.symbion` refused every command as `not a
    git repository` (the user, 2026-10-27). The nearest pointer above the
    cwd names the store, and the summary names no `--dir`: this is the store
    standing here reads."""
    store.ensure_store(tmp_path / "notes")
    (tmp_path / "folder" / "sub").mkdir(parents=True)
    (tmp_path / "folder" / ".symbion").write_text("../notes\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path / "folder" / "sub")
    assert cli.main(["add", "task", "--target", "project", "--body", "x"]) == 0
    assert [r.body for r in store.load(tmp_path / "notes")] == ["x"]
    capsys.readouterr()
    assert cli.main(["summary"]) == 0
    assert "--dir" not in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot remove a process's cwd")
@pytest.mark.parametrize("argv", [["summary"], ["completion", "bash"]])
def test_a_cwd_removed_under_the_shell_is_named_not_a_traceback(argv, tmp_path, monkeypatch,
                                                                capsys):
    """A shell sat in a directory that was then removed and made again: git
    exits 128 there, and os.getcwd() raises, so the not-a-repo message and
    each verb that reads the cwd printed a FileNotFoundError traceback."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert "no longer exists" in err and "`cd .`" in err


@pytest.mark.parametrize("argv", [["schema"], ["list", "--json"]])
def test_a_reader_that_closes_the_pipe_early_gets_no_python_error(argv, tmp_path):
    """`symbion list | head -1`. A short output fails at the interpreter's
    last flush ("Exception ignored", exit 120); one past stdout's buffer
    fails inside print (a traceback, exit 1). Either way the reader asked
    for less, so stderr stays empty and the exit is SIGPIPE's 141, as for
    any Unix tool. A real process: the last flush happens after main()."""
    run("add", "note", "--target", "project", "--body", "x" * 200_000, store_dir=tmp_path)
    r, w = os.pipe()
    os.close(r)
    p = subprocess.run([str(Path(sysconfig.get_path("scripts")) / "symbion"), "--dir", str(tmp_path),
                        *argv], stdout=w, stderr=subprocess.PIPE, text=True)
    os.close(w)
    assert (p.returncode, p.stderr) == (141, "")


def test_a_pipe_in_the_windows_code_page_carries_utf8_both_ways(tmp_path):
    """On Windows a pipe's encoding is cp1252: `list` exited 1 on a row holding
    `→`, and a body piped to --body-file - was stored garbled. PYTHONIOENCODING
    gives any platform that pipe."""
    sym = str(Path(sysconfig.get_path("scripts")) / "symbion")
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    store.ensure_store(tmp_path)
    add = subprocess.run([sym, "--dir", str(tmp_path), "add", "note", "--target", "project",
                          "--body-file", "-"], input="arrow →\n".encode(), env=env,
                         capture_output=True)
    assert add.returncode == 0, add.stderr
    assert store.load(tmp_path)[0].body.strip() == "arrow →"
    ls = subprocess.run([sym, "--dir", str(tmp_path), "list"], env=env, capture_output=True)
    assert ls.returncode == 0 and "arrow →" in ls.stdout.decode(), ls.stderr


@pytest.mark.parametrize("argv", [["--help"], ["init", "--help"], ["add", "-h"]])
def test_help_answers_outside_a_git_repo(argv, tmp_path, monkeypatch, capsys):
    """Help needs no store, but argparse reaches `-h` only after the store
    resolves, so every `--help` outside a repo exited 1 with no usage --
    including `init --help`, which is what a newcomer reads from the parent
    directory BEFORE creating the store (measured 2026-09-28)."""
    monkeypatch.chdir(tmp_path)
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: symbion")
    assert "not a git repository" not in out


def test_a_literal_dash_h_outside_a_repo_still_reports_no_repo(tmp_path, monkeypatch,
                                                               capsys):
    """The fallback above stands the cwd in as a named store, and `-h` after
    `--` is a positional value, not a help request: argparse then returns
    normally and the command would run against a phantom store in the cwd.
    Deleting the post-parse re-raise makes this rename succeed."""
    monkeypatch.chdir(tmp_path)
    assert cli.main(["rename", "--type", "item", "--", "-h", "zzz"]) == 1
    assert "not a git repository" in capsys.readouterr().err
    assert not (tmp_path / "notes.jsonl").exists()


def test_add_commit_target_stores_full_sha_not_a_symbolic_ref(repo, tmp_path, capsys):
    """CRITICAL: `add --type commit --name HEAD` must store the peeled full
    object id, or the note can never match `context --commit HEAD`'s
    canonicalized query as HEAD moves (symbolic refs are frozen at
    write time for exactly this reason)."""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    store_dir = tmp_path / "store"
    assert run("add", "--kind", "note", "--type", "commit", "--name", "HEAD",
               "--body", "x", store_dir=store_dir) == 0
    capsys.readouterr()
    note = store.load(store_dir)[0]
    assert note.target.name == head, \
        f"stored {note.target.name!r} unexpanded instead of the full sha"


def test_add_commit_target_expands_a_short_sha(repo, tmp_path, capsys):
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "commit", "--name", head[:7], "--body", "stub",
        store_dir=store_dir)
    capsys.readouterr()
    note = store.load(store_dir)[0]
    assert note.target.name == head


def test_context_commit_HEAD_finds_a_note_added_against_HEAD(repo, tmp_path, capsys):
    """The write side (add --name HEAD) and the read side (context --commit
    HEAD) must land on the same stored sha. A decoy note on a different
    commit proves the query actually filters rather than returning
    everything."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "commit", "--name", "HEAD",
        "--body", "reviewed", store_dir=store_dir)
    capsys.readouterr()
    (repo / "g").write_text("y")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c1")
    run("add", "--kind", "note", "--type", "commit", "--name", "HEAD",
        "--body", "decoy", store_dir=store_dir)
    capsys.readouterr()
    run("context", "--commit", "HEAD~1", "--json", store_dir=store_dir)
    rows = json.loads(capsys.readouterr().out)["notes"]
    assert [r["body"] for r in rows] == ["reviewed"], \
        "must return only the queried commit's note, not every commit note"


def test_list_name_resolves_the_same_abbreviation_used_on_write(tmp_path, capsys):
    """`add --type file --name parser` stores the catalog-resolved
    `src/parser.py`; `list --type file --name parser` must resolve the same
    abbreviation on read, or the query silently returns nothing."""
    (tmp_path / "symbion.toml").write_text(
        '[catalogs]\nfile = "echo src/parser.py; echo src/cli.py"\n')
    run("add", "--kind", "note", "--type", "file", "--name", "parser",
        "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--type", "file", "--name", "parser", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1, "abbreviation used on write must also match on read"
    assert rows[0]["target"]["name"] == "src/parser.py"


def test_list_name_reads_the_type_prefix_its_own_miss_hint_prints(tmp_path, capsys):
    """The miss hint prints `item:NAME`, and pasting that back read a silent
    `0 of N` with no hint, since no target NAME carries the prefix (an adopter
    hit it twice, 2026-09-28). It is an input now, as `add --target` and
    `context --target` take it, and the split is announced."""
    run("add", "--kind", "note", "--type", "item", "--name", "dns audit",
        "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--name", "item:dns audit", "--json", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 1, "the hint's own form must match"
    assert "read 'item:dns audit' as --type item --name 'dns audit'" in err


def test_list_takes_target_as_add_and_context_do(tmp_path, capsys):
    """An agent typed `list --target file:src/x.py` by analogy with `add`
    and `context`, and got argparse's usage error (2026-10-02)."""
    run("add", "note", "--target", "item:dns audit", "--body", "x", store_dir=tmp_path)
    run("add", "note", "--target", "item:other", "--body", "y", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "z", store_dir=tmp_path)
    capsys.readouterr()
    for target, bodies in (("item:dns audit", ["x"]), ("project", ["z"])):
        assert run("list", "--target", target, "--json", store_dir=tmp_path) == 0
        assert [r["body"] for r in json.loads(capsys.readouterr().out)] == bodies
    assert run("list", "--target", "item:x", "--name", "x", store_dir=tmp_path) == 2
    assert "--target or --type/--name, not both" in capsys.readouterr().err


def test_list_name_prefers_a_target_literally_named_with_a_colon(tmp_path, capsys):
    """The split is a fallback, not a rewrite: a row whose target name really
    is `item:x` must still win, and --type given means --name was literal."""
    run("add", "--kind", "note", "--type", "item", "--name", "item:x",
        "--body", "literal", store_dir=tmp_path)
    run("add", "--kind", "note", "--type", "item", "--name", "x",
        "--body", "split", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--name", "item:x", "--json", store_dir=tmp_path)
    out, err = capsys.readouterr()
    rows = json.loads(out)
    assert [r["body"] for r in rows] == ["literal"], rows
    assert "read 'item:x'" not in err


def test_list_name_leaves_an_unknown_type_prefix_alone(tmp_path, capsys):
    """An unknown TYPE can hold no rows, so splitting on it would turn a
    miss into a different miss and blame the wrong half of the name."""
    run("add", "--kind", "note", "--type", "item", "--name", "nope",
        "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--name", "zz:nope", "--json", store_dir=tmp_path)
    out, err = capsys.readouterr()
    assert json.loads(out) == []
    assert "read 'zz:nope'" not in err


def test_context_target_resolves_the_same_abbreviation_used_on_write(tmp_path, capsys):
    (tmp_path / "symbion.toml").write_text('[catalogs]\nfile = "echo src/parser.py"\n')
    run("add", "--kind", "note", "--type", "file", "--name", "parser",
        "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    run("context", "--target", "file:parser", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)["notes"]
    assert len(rows) == 1
    assert rows[0]["target"]["name"] == "src/parser.py"


def test_a_read_finds_a_deleted_file_by_its_stored_name(tmp_path, capsys):
    """A row on `index.html` became unreadable by its own target once the
    file was deleted: the live catalog no longer held the exact name, and two
    deeper `index.html` paths made it ambiguous (2026-10-07). With one deeper
    path, the read resolved there and read 0. A name the store holds verbatim,
    as a target or a ref, is that object on a read, and where the catalog
    would send it is said: a write of that name lands there. A write still
    runs the catalog: a new row on a deleted path is the misfile it stops."""
    _declare(tmp_path, '[catalogs]\nfile = "echo index.html; echo a/index.html; echo x.css"\n')
    run("add", "note", "--target", "file:index.html", "--body", "target", store_dir=tmp_path)
    run("add", "note", "--target", "item:x", "--ref", "file:index.html", "--body", "ref",
        store_dir=tmp_path)
    run("add", "note", "--target", "item:y", "--ref", "file:x.css", "--body", "css",
        store_dir=tmp_path)
    capsys.readouterr()

    def context(name):
        assert run("context", "--target", f"file:{name}", "--json", store_dir=tmp_path) == 0
        return sorted(r["body"] for r in json.loads(capsys.readouterr().out)["notes"])

    said = "note: 'index.html' is a stored file name, read as typed; the catalog resolves it to "
    one = '[catalogs]\nfile = "echo a/index.html; echo a/x.css"\n'
    for toml, note in (
            ('[catalogs]\nfile = "echo a/index.html; echo b/index.html; echo a/x.css; echo b/x.css"\n', ""),
            (one, said + "'a/index.html'\n"),
            (one + '[resolvers]\nfile = "cat >/dev/null; echo z/index.html"\n', said + "'z/index.html'\n")):
        _declare(tmp_path, toml)
        assert run("list", "--target", "file:index.html", "--json", store_dir=tmp_path) == 0, toml
        out, err = capsys.readouterr()
        assert [r["body"] for r in json.loads(out)] == ["target"], toml
        assert err == note, err
        assert context("index.html") == ["ref", "target"], toml
        assert context("x.css") == ["css"], "a name held only as a ref"
    _declare(tmp_path, '[catalogs]\nfile = "echo a/index.html; echo b/index.html"\n')
    assert run("add", "note", "--target", "file:index.html", "--body", "z", store_dir=tmp_path) != 0
    assert "matches 2" in capsys.readouterr().err


def test_main_reports_a_clean_error_on_broken_toml(tmp_path, capsys):
    (tmp_path / "symbion.toml").write_text("= invalid\n")
    assert run("summary", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "could not parse" in err
    assert "Traceback" not in err


def test_add_status_on_a_stateless_kind_is_a_clean_error_not_a_traceback(tmp_path, capsys):
    assert run("add", "--kind", "decision", "--type", "project", "--body", "b",
               "--status", "resolved", store_dir=tmp_path) == 1
    assert "status is not valid" in capsys.readouterr().err


def test_cli_resolve_on_a_stateless_kind_is_a_clean_error_not_a_traceback(tmp_path, capsys):
    """`resolve`'s help text says "mark a bug/task resolved", but
    it calls `supersede(status="resolved")` unconditionally -- before the
    guard was extended to `supersede`, `resolve <id-of-a-note>` silently
    succeeded, contradicting both the help text and add's own refusal of
    `--status` on stateless kinds."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("resolve", nid, store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err


def test_summary_json_on_an_absent_store_is_a_valid_empty_object(repo, tmp_path, capsys):
    """A programmatic `--json` consumer needs valid JSON against an absent
    store, not an empty string. Measured before the fix: rc=0, stdout=''.
    (The text path names the missing store since 2026-09-20; see the test
    below.)"""
    store_dir = tmp_path / "store"
    assert not store_dir.exists()
    assert run("summary", "--json", store_dir=store_dir) == 0
    data = json.loads(capsys.readouterr().out)
    assert data == summ.empty_summary()
    # The same keys as a store's: `named_store` was a KeyError on `store: null`
    # (2026-10-09 review).
    store.ensure_store(store_dir)
    assert run("summary", "--json", store_dir=store_dir) == 0
    assert set(json.loads(capsys.readouterr().out)) == set(data)


def test_summary_reads_the_pending_rows_once(repo, tmp_path, capsys, monkeypatch):
    """Its count and its commit hint each ran a `git diff-index -p` over
    notes.jsonl, at every session start with rows pending (audit 2026-11-02)."""
    run("add", "--kind", "task", "--type", "project", "--body", "a pending task",
        store_dir=tmp_path)
    capsys.readouterr()
    calls, real = [], store.pending_rows
    monkeypatch.setattr(store, "pending_rows", lambda d: calls.append(d) or real(d))
    assert run("summary", "--json", store_dir=tmp_path) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["uncommitted_notes"] == 1 and data["commit_hint"].endswith(" commit")
    assert len(calls) == 1


# ---- THE BLOCKER: cli.main must resolve HEAD/dirty against the worktree the
# caller is actually standing in (cfg.work_root), never the main worktree used
# only to derive the store path (cfg.project_root). Every other linked-
# worktree test (test_gitref.py) builds `Config` by hand and never exercises
# `cli.main` -- so `cli.main` dropping `work_root=wroot` (which makes
# `config.load` silently fall back to `work_root=project_root`) sailed through
# the whole suite. This reuses test_gitref.py's `linked`-fixture shape,
# end to end through the CLI, so that specific line is falsifiable. Verified
# 2026-09-04: with `work_root=wroot` deleted from cli.py, this test fails --
# `note.target.name` comes back as the MAIN checkout's HEAD and `dirty` reads
# False against a linked tree that is actually dirty.
def test_cli_add_commit_resolves_against_the_linked_worktree_not_main(tmp_path, monkeypatch):
    r = tmp_path / "p"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "f").write_text("x")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c0")

    wt = tmp_path / "wt1"
    _git(r, "worktree", "add", "-q", "-b", "topic", str(wt), "HEAD")
    (wt / "topic_only").write_text("z")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "topic-commit")

    main_head = subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"],
                               capture_output=True, text=True, check=True).stdout.strip()
    linked_head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                                 capture_output=True, text=True, check=True).stdout.strip()
    assert linked_head != main_head, "fixture must diverge, or this proves nothing"

    monkeypatch.chdir(wt)
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    assert cli.main(["--dir", str(store_dir), "add", "--kind", "check",
                     "--type", "commit", "--name", "HEAD", "--body", "stub"]) == 0

    note = store.heads(store.load(store_dir))[0]
    assert note.target.name == linked_head, \
        f"stored {note.target.name!r} -- resolved against the main checkout, not the linked one"
    assert note.provenance["sha"] == linked_head

    # Dirty ONLY the linked tree; the main checkout must stay clean, so this
    # assertion fails if `dirty` is read from the wrong tree.
    (wt / "scratch").write_text("uncommitted")
    assert cli.main(["--dir", str(store_dir), "add", "--kind", "check",
                     "--type", "commit", "--name", "HEAD", "--body", "stub"]) == 0
    main_status = subprocess.run(["git", "-C", str(r), "status", "--porcelain"],
                                 capture_output=True, text=True, check=True).stdout
    assert main_status == "", \
        "main checkout must stay clean -- otherwise this isn't testing the linked tree"

    notes = store.heads(store.load(store_dir))
    second = [n for n in notes if n.id != note.id][0]
    assert second.provenance["dirty"] is True


def test_arc_create_prints_the_bare_id(tmp_path, capsys):
    """`add`/`resolve`/`supersede` print a bare id an agent can capture with
    `$(...)`; `arc create` printed a sentence around its id, so the one
    write that mints an arc was the one an agent had to parse."""
    run("arc", "create", "--name", "Adoption", "--scope", "item", store_dir=tmp_path)
    assert capsys.readouterr().out.strip() == store.load_arcs(tmp_path)[0].id


def test_arc_list_carries_the_description(tmp_path, capsys):
    """--desc was write-only: stored, never rendered by any command."""
    run("arc", "create", "--name", "x", "--scope", "item", "--desc", "the why",
        store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "list", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)[0]["description"] == "the why"
    run("arc", "list", store_dir=tmp_path)
    assert "the why" in capsys.readouterr().out


def test_arc_todo_json_carries_the_body(tmp_path, capsys):
    """The body IS the ticket text; without it an agent working the list
    needs one extra `context --target` call per item."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("add", "--kind", "task", "--type", "item", "--name", "thing1",
        "--arc-id", aid, "--body", "do the thing", store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)[0]["body"] == "do the thing"


def test_a_check_with_no_stamp_reads_unstamped_with_its_age(repo, tmp_path, capsys, tty):
    """Rows migrated from a store that predates stamping read `unverifiable
    (no provenance)`, as a dirty or squashed stamp does: an alarm on every
    such row, none of them news. JSON names the state; text gives the age."""
    from datetime import datetime, timedelta
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    five = (datetime.now().astimezone() - timedelta(days=5, hours=1)).isoformat(timespec="seconds")
    store.add(store_dir, kind="check", target={"type": "item", "name": "x"},
              checked="c", result="r", created_at=five)
    run("list", "--kind", "check", "--json", store_dir=store_dir)
    assert [r["state"] for r in json.loads(capsys.readouterr().out)] == ["unstamped"]
    run("list", "--kind", "check", store_dir=store_dir)
    assert "state=unstamped (5d ago)" in capsys.readouterr().out
    tty()
    run("list", "--kind", "check", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "unstamped (5d ago)" in out and "unverifiable" not in out


def test_list_text_names_why_a_check_is_unverifiable(repo, tmp_path, capsys):
    """A dirty check renders `unverifiable (dirty tree)`. Both
    directions: the clean check on the same HEAD must still read `current`,
    and `--json` keeps the bare state so the field contract does not move."""
    store_dir = tmp_path / "store"
    run("add", "--kind", "check", "--type", "project", "--checked", "x",
        "--result", "y", store_dir=store_dir)
    (repo / "scratch").write_text("uncommitted")
    run("add", "--kind", "check", "--type", "project", "--checked", "x",
        "--result", "y", store_dir=store_dir)
    capsys.readouterr()
    run("list", "--kind", "check", store_dir=store_dir)
    out = capsys.readouterr().out
    assert "state=unverifiable (dirty tree)" in out
    assert "state=current distance=0" in out
    run("list", "--kind", "check", "--json", store_dir=store_dir)
    states = {r["state"] for r in json.loads(capsys.readouterr().out)}
    assert states == {"unverifiable", "current"}


def test_a_dirty_stamp_names_what_was_dirty(repo, tmp_path, capsys):
    """26% of 536 stamped rows across adopter stores are dirty, and three of
    nine trees were dirty at one look, each with an uncommitted CLAUDE.md,
    which no verdict depends on (measured 2026-09-27). A bare boolean cannot
    say what made a stamp dirty, so whether such files should count cannot
    be measured. The stamp names the paths; a clean one carries none."""
    store_dir = tmp_path / "store"
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
        store_dir=store_dir)
    (repo / "scratch").write_text("uncommitted")
    (repo / "CLAUDE.md").write_text("x")
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
        store_dir=store_dir)
    clean, dirty = [n.provenance for n in store.load(store_dir)]
    assert set(clean) == {"sha", "dirty", "author_date", "subject", "tree"}
    assert clean["dirty"] is False
    assert dirty["dirty"] is True and dirty["dirty_count"] == 2
    assert sorted(dirty["dirty_paths"]) == ["CLAUDE.md", "scratch"], dirty


def _amend_later(r):
    """`commit --amend --no-edit` a minute on: within one second, an amend
    that changes no file makes the same sha."""
    ct = int(subprocess.run(["git", "-C", str(r), "show", "-s", "--format=%ct"],
                            capture_output=True, text=True, check=True).stdout)
    subprocess.run(["git", "-C", str(r), "commit", "-q", "--amend", "--no-edit"], check=True,
                   capture_output=True, env={**os.environ, "GIT_COMMITTER_DATE": f"{ct + 60} +0000"})
    return _head(r)


def test_list_prints_a_rewritten_check_for_agents_and_json(repo, tmp_path, capsys):
    """After a rewrite, agents typed old-to-new sha maps into their checks by
    hand. The line names the new commit, its state and the tree test."""
    s = tmp_path / "store"
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y", store_dir=s)
    new = _amend_later(repo)
    capsys.readouterr()
    assert run("list", "--kind", "check", store_dir=s) == 0
    out = capsys.readouterr().out
    assert (f" state=rewritten distance=0 successor={new[:7]} successor_reads=current "
            f"same_tree=yes") in out, out
    assert out.count("state=") == 1, "a grep for state=current must miss this row"
    assert run("list", "--kind", "check", "--json", store_dir=s) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["state"], row["distance"], row["successor"], row["successor_state"],
            row["same_tree"]) == ("rewritten", 0, new, "current", True)


def test_a_successor_on_another_branch_prints_no_distance(repo, tmp_path, capsys):
    s = tmp_path / "store"
    (repo / "g").write_text("g")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c1")
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y", store_dir=s)
    new = _amend_later(repo)
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "side")
    capsys.readouterr()
    assert run("list", "--kind", "check", store_dir=s) == 0
    out = capsys.readouterr().out
    assert f" state=rewritten successor={new[:7]} successor_reads=diverged " in out, out
    assert "distance=" not in out
    assert run("list", "--kind", "check", "--json", store_dir=s) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["state"], row["distance"], row["successor_state"]) == ("rewritten", None, "diverged")


def test_term_words_a_rewritten_state():
    from symbion import term
    s = gitref.Successor("4e1a9c2" + "0" * 33, "behind", 3, False)
    assert term._state(None, ("rewritten", 3), successor=s) == (
        "rewritten as 4e1a9c2, tree differs, behind 3", term.WARN)


def test_a_dirty_write_says_its_row_reads_unverifiable_for_good(repo, tmp_path, capsys,
                                                                monkeypatch):
    """A check written on a dirty tree, with no tree hash to follow (one
    refused or failed), reads `unverifiable (dirty tree)` from then on, and
    the write said nothing (2026-10-14). The write names the paths; a clean
    one stays quiet. A pre-registration's resolve is stamped anew, so it
    says so too, and names --external as add does; its add stays quiet, and
    a resolve of a resolved row restamps nothing."""
    monkeypatch.setattr(gitref, "_dirty_tree", lambda cfg: None)
    store_dir = tmp_path / "store"
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
        store_dir=store_dir)
    assert "unverifiable" not in capsys.readouterr().err
    pid = _add(store_dir, capsys, "prediction", "--target", "item:p", "--checked", "the sweep",
               "--body", "x rises")
    (repo / "scratch").write_text("uncommitted")
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
        store_dir=store_dir)
    out, err = capsys.readouterr()
    assert ("note: the tree has 1 uncommitted path (scratch), so this check entry reads "
            "`unverifiable (dirty tree)` for good") in err, err
    assert "--external" in err
    # The note said to undo after a re-run, and a store commit between them
    # ends the undo level (2026-11-12): it names the undo and its bound.
    assert (f" undo {out.strip()[-10:]}` takes this write back until another write or a "
            "store commit; then commit, re-run and write again. Once undo refuses, a clean re-run "
            "is a new entry") in err, err
    assert run("undo", out.strip(), store_dir=store_dir) == 0, "the undo it names works"
    capsys.readouterr()
    # An open pre-registration reads `pending` until its resolve, which is
    # stamped anew: the note sent an agent to undo a sound registration.
    run("add", "prediction", "--target", "item:q", "--checked", "the sweep", "--body", "y rises",
        store_dir=store_dir)
    assert "note: the tree has" not in capsys.readouterr().err
    run("resolve", pid, "--result", "rose", store_dir=store_dir)
    err = capsys.readouterr().err
    assert "so this prediction entry reads `unverifiable (dirty tree)`" in err, err
    assert "--external" in err
    run("resolve", pid, "--body", "and more", store_dir=store_dir)
    assert "note: the tree has" not in capsys.readouterr().err


def test_a_dirty_write_says_its_row_follows_the_commit_of_its_tree(repo, tmp_path, capsys):
    """A dirty write's note sent the agent to undo, commit, re-run and write
    again, and so taught it to commit before it wrote: a check took a
    commit its run never saw (2026-11-26). With the tree hashed, the note
    says the row follows the commit that holds that tree. Once one does,
    the agent line names it, and a grep for `state=current` misses it."""
    s = tmp_path / "store"
    (repo / "scratch").write_text("uncommitted")
    assert run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
               store_dir=s) == 0
    out, err = capsys.readouterr()
    assert ("note: the tree has 1 uncommitted path (scratch), so this check entry reads "
            "`unverifiable (dirty tree)` until one commit holds this exact tree, each of "
            "those paths as it is now and no other path changed or added, and then "
            "`committed as SHA`. A run outside the repo, or one that read only git history, "
            "takes --external") in err, err
    assert " undo " not in err and "re-run" not in err
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fix")
    c = _head(repo)
    assert run("list", "--kind", "check", store_dir=s) == 0
    line = capsys.readouterr().out
    assert f" state=committed distance=0 successor={c[:7]} successor_reads=current " in line
    assert "same_tree" not in line and line.count("state=") == 1, line
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
         "--allow-empty", "-m", "later")
    assert run("list", "--kind", "check", "--json", store_dir=s) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["id"], row["state"], row["distance"], row["successor"],
            row["successor_state"]) == (out.strip(), "committed", 1, c, "behind")
    assert "same_tree" not in row


def test_term_words_a_committed_state_in_its_commits_colour():
    from symbion import term
    c = "9f2c1ab" + "0" * 33
    assert term._state(None, ("committed", 0), successor=gitref.Successor(c, "current", 0, None)) \
        == ("committed as 9f2c1ab, current", term.GOOD)
    assert term._state(None, ("committed", 3), successor=gitref.Successor(c, "behind", 3, None)) \
        == ("committed as 9f2c1ab, behind 3", term.WARN)


def test_resolve_external_stamps_a_pre_registration_judged_outside_the_repo(
        repo, tmp_path, capsys):
    """A prediction on a host's log, registered at HEAD and resolved beside an
    unrelated uncommitted file, read `unverifiable (dirty tree)` for good: a
    pre-registration's resolve is stamped anew, and took no --external
    (2026-10-31). With it, the resolve is stamped with its time, as add
    --external is, and the registration keeps its commit. On an entry that
    is no open pre-registration it refuses, already resolved included."""
    store_dir = tmp_path / "store"
    pid = _add(store_dir, capsys, "prediction", "--target", "item:p",
               "--checked", "a host's log", "--body", "x rises")
    (repo / "scratch").write_text("uncommitted")
    assert run("resolve", pid, "--result", "rose", "--external", store_dir=store_dir) == 0
    assert "note: the tree has" not in capsys.readouterr().err
    rows = [r for r in store.load(store_dir) if r.kind == "prediction"]
    assert "sha" in rows[0].provenance, "the registration keeps its commit"
    assert rows[-1].provenance["external"] is True and "sha" not in rows[-1].provenance
    for nid in (pid, _add(store_dir, capsys, "task", "--target", "item:t", "--body", "do")):
        assert run("resolve", nid, "--external", store_dir=store_dir) == 1
        assert "error: --external stamps the resolve of an open pre-registration" in \
            capsys.readouterr().err
    assert len(store.load(store_dir)) == len(rows) + 1, "neither refusal wrote"


def test_a_dirty_stamp_with_no_paths_says_the_tree_has_changes(repo, tmp_path, capsys):
    """A `[provenance] command` written before the stamp named its paths
    prints `dirty` alone, and the note said "0 uncommitted paths ()"
    (2026-10-25)."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    with open(store_dir / "symbion.toml", "a", encoding="utf-8") as f:
        f.write("""[provenance]\ncommand = '''printf '{"sha": "%s", "dirty": true}' "$(git rev-parse HEAD)"'''\n""")
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
        store_dir=store_dir)
    err = capsys.readouterr().err
    assert ("note: the tree has uncommitted changes, so this check entry reads "
            "`unverifiable (dirty tree)` for good") in err, err



def test_a_dirty_stamp_keeps_each_path_as_itself(repo, tmp_path):
    """git quotes a path with a space or a non-ASCII byte in its line form,
    and the stamp kept `"caf\\303\\251.txt"`, quotes and all (2026-10-09
    review). A rename is stamped by its new name."""
    store_dir = tmp_path / "store"
    for name in ("café.txt", "has space.txt", "old.txt"):
        (repo / name).write_text("x")
    _git(repo, "add", "old.txt")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "old")
    _git(repo, "mv", "old.txt", "new name.txt")
    run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
        store_dir=store_dir)
    stamp = store.load(store_dir)[0].provenance
    assert sorted(stamp["dirty_paths"]) == ["café.txt", "has space.txt", "new name.txt"], stamp


def test_catalog_choice_error_names_where_a_catalog_is_declared(repo, tmp_path, capsys):
    """A store with no catalogs rejects `--type file`; argparse's bare
    'invalid choice' told nobody that [catalogs] in symbion.toml is the fix.
    The legal value on the same parser must still pass."""
    store_dir = tmp_path / "store"
    assert run("add", "--kind", "note", "--type", "file", "--name", "x",
               "--body", "b", store_dir=store_dir) == 2
    err = capsys.readouterr().err
    assert str(store_dir / "symbion.toml") in err and "[catalogs]" in err
    assert run("add", "--kind", "note", "--type", "item", "--name", "x",
               "--body", "b", store_dir=store_dir) == 0


def test_seed_dry_run_needs_no_arc(tmp_path, capsys):
    """A catalog's first dry-run happens before any arc exists for it;
    requiring the id forced a write to the real store just to look. The real
    seed on the same unknown id must still refuse."""
    assert run("arc", "seed", "nope", "--scope", "item", "--name", "a",
               "--name", "b", "--dry-run", store_dir=tmp_path) == 0
    assert "would seed 2" in capsys.readouterr().out
    assert run("arc", "seed", "nope", "--scope", "item", "--name", "a",
               store_dir=tmp_path) == 1


def test_seed_dry_run_takes_no_id_at_all(tmp_path, capsys):
    """The id above was still required and still documented, so a reader
    could not tell it was ignored: an adopter created and archived a probe
    arc just to count its catalog.
    Without --dry-run the id is still required, and nothing is written."""
    assert run("arc", "seed", "--scope", "item", "--name", "a", "--dry-run",
               store_dir=tmp_path) == 0
    assert "would seed 1" in capsys.readouterr().out
    assert run("arc", "seed", "--scope", "item", "--name", "a", store_dir=tmp_path) == 1
    assert "arc id" in capsys.readouterr().err
    assert store.load(tmp_path) == [] and store.load_arcs(tmp_path) == []


def test_seed_dry_run_prints_one_name_per_line(tmp_path, capsys):
    """400 names on one line is a 30KB line the docs tell you to read."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("arc", "seed", aid, "--scope", "item", "--name", "alpha",
        "--name", "beta", "--dry-run", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "would seed 2:"
    assert lines[1:] == ["alpha", "beta"]


def test_list_shows_a_short_sha_and_a_bounded_subject(repo, tmp_path, capsys):
    """Paragraph-long subjects made every commit-target row unreadable, and
    the sha the row is about was nowhere in the text output."""
    long = "s" * 200
    (repo / "g").write_text("y")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", long)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    store_dir = tmp_path / "store"
    run("add", "--kind", "note", "--type", "commit", "--name", "HEAD",
        "--body", "x", store_dir=store_dir)
    capsys.readouterr()
    run("list", "--type", "commit", store_dir=store_dir)
    line = capsys.readouterr().out.splitlines()[1]      # line 0 is the count header
    assert head[:7] in line and head not in line
    assert "s" * 60 in line and "s" * 61 not in line


def test_arc_todo_json_is_the_same_shape_as_list_json(tmp_path, capsys):
    """One CLI, one note shape: a consumer written against `list --json`
    must not KeyError on `arc todo --json`."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "--kind", "task", "--type", "item", "--name", "t",
        "--arc-id", aid, "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    todo = json.loads(capsys.readouterr().out)
    run("list", "--json", store_dir=tmp_path)
    listed = json.loads(capsys.readouterr().out)
    extra = ("phase", "position", "by", "at")        # todo's own place-on-the-board keys
    assert [{k: v for k, v in r.items() if k not in extra} for r in todo] == listed
    assert all(k in todo[0] for k in extra)
    assert todo[0]["target"] == {"type": "item", "name": "t"}
    assert "target_type" not in todo[0]


def test_arc_todo_keeps_insertion_order(tmp_path, capsys):
    """Numbered adoption steps printed alphabetically; the order a checklist
    was written in is the order it is meant to be done in."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    for name in ("step two", "step one"):
        run("add", "--kind", "task", "--type", "item", "--name", name,
            "--arc-id", aid, store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    names = [r["target"]["name"] for r in json.loads(capsys.readouterr().out)]
    assert names == ["step two", "step one"]


def test_add_from_json_writes_one_note_per_line_and_prints_each_id(tmp_path, capsys):
    """Bootstrap writes were one `symbion add` per row (dozens per bootstrap,
    each a process with a shell-quoted markdown body). One command, one row
    per line, the `list --json` shape in."""
    src = tmp_path / "entries.jsonl"
    src.write_text(
        '{"kind": "decision", "target": {"type": "project"}, "body": "b1", "tags": ["x"]}\n'
        '\n'
        '{"kind": "task", "target": {"type": "item", "name": "t"}, "body": "b2", '
        '"refs": [{"type": "item", "name": "other"}], "author": "someone"}\n')
    assert run("add", "--from-json", str(src), store_dir=tmp_path) == 0
    ids = capsys.readouterr().out.split()
    assert len(ids) == 2 and len(set(ids)) == 2
    run("list", "--json", store_dir=tmp_path)
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert set(rows) == set(ids)
    fu = next(r for r in rows.values() if r["kind"] == "task")
    assert fu["target"] == {"type": "item", "name": "t"}
    assert fu["status"] == "open", "status is defaulted per kind, as the flag path does"
    assert fu["refs"] == [{"type": "item", "name": "other"}]
    assert fu["author"] == "someone"
    dec = next(r for r in rows.values() if r["kind"] == "decision")
    assert dec["tags"] == ["x"] and dec["body"] == "b1"


def test_add_from_json_reads_stdin_and_a_bad_row_writes_nothing(tmp_path, capsys, monkeypatch):
    """Validate every row before appending any: a bad row 30 of 45 must not
    leave 29 rows behind to supersede by hand. Both directions: the good row
    on line 1 is NOT written, and the error names line 2."""
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": {"type": "project"}, "body": "good"}\n'
        '{"kind": "note", "target": {"type": "project"}, "body": "b", "id": "minted-by-hand"}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "line 2" in err and "'id'" in err, err
    assert store.load(tmp_path) == []


def test_add_from_json_names_every_failing_line_in_order(tmp_path, capsys, monkeypatch):
    """Keys were checked over every line before kinds, so a bad kind on
    line 2 and a bad key on line 3 named line 3, and line 2 only on the
    re-run (2026-10-09 review)."""
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": {"type": "project"}, "body": "b"}\n'
        '{"kind": "nope", "target": {"type": "project"}}\n'
        '{"kind": "note", "target": {"type": "project"}, "title": "x"}\n'
        '[1]\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    *err, last = capsys.readouterr().err.splitlines()
    assert [re.match(r"add: --from-json line (\d)", e)[1] for e in err] == ["2", "3", "4"], err
    assert last == "add: nothing was written"
    assert store.load(tmp_path) == []


@pytest.mark.parametrize("piped", ["", " \n\n"])
def test_add_from_json_that_reads_no_rows_is_refused(tmp_path, capsys, monkeypatch, piped):
    """`jq … | symbion add --from-json -` with a jq that failed (no pipefail)
    read nothing and exited 0, a bootstrap that wrote nothing reading as one
    that worked. The twin of the --body-file guard."""
    monkeypatch.setattr("sys.stdin", io.StringIO(piped))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "--from-json -: read no entries, so nothing was written" in err
    assert store.load(tmp_path) == []


def test_add_from_json_gives_each_class_of_refusal_in_one_run(tmp_path, capsys, monkeypatch):
    """A 38-line batch met the option limit in one run and the gotcha limit in
    the next (2026-12-21). One run names both, and the retry that fixes the
    first writes: it has heard the second."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    store.ensure_store(tmp_path)
    (tmp_path / "symbion.toml").write_text("[catalogs]\nfile = \"echo a.py\"\n")
    monkeypatch.setenv("SYMBION_NOW", "2026-12-21T17:00:00Z")
    trap = "never run it " * 20
    def batch(option):
        rows = [{"kind": "question", "target": {"type": "project"}, "body": "which?",
                 "options": [option]},
                {"kind": "note", "target": {"type": "file", "name": "a.py"}, "body": trap,
                 "tags": ["gotcha"]},
                {"kind": "prediction", "target": {"type": "project"}, "body": "at 17:05Z it rises",
                 "checked": "the sweep"}]
        monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(map(json.dumps, rows))))
        return run("add", "--from-json", "-", store_dir=tmp_path), capsys.readouterr().err
    rc, err = batch("x" * 61)
    assert rc == 1 and store.load(tmp_path) == []
    assert "--from-json line 1: " in err, err
    assert "a gotcha's first paragraph runs " in err, err
    assert "17:05Z is later than the clock" in err, err
    rc, err = batch("yes")
    assert rc == 0, err
    assert len(store.load(tmp_path)) == 3


def test_add_from_json_reads_a_line_separator_inside_a_string(tmp_path, capsys, monkeypatch):
    """jq and json.dumps(ensure_ascii=False) leave U+2028, U+2029 and U+0085
    raw, and the line split refused the row as two halves."""
    body = "a b c\x85d"
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"kind": "note", "target": {"type": "project"}, "body": body}, ensure_ascii=False)))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0, capsys.readouterr().err
    assert [n.body for n in store.load(tmp_path)] == [body]


@pytest.mark.parametrize("key,bad,said", [
    ("kind", [1], "kind must be a string"), ("body", 5, "body must be a string"),
    ("status", 5, "status must be a string"), ("status", "done", "status is open or resolved"),
    ("checked", 5, "checked must be a string"), ("result", 5, "result must be a string"),
    ("arc_id", 5, "arc_id must be a string"), ("due", 5, "due must be a string"),
    ("author", 5, "author must be a string"), ("tags", "pri", "tags must be a list"),
    ("tags", [1], "tags must be strings"), ("refs", "item:y", "refs must be a list"),
    ("refs", [5], "each ref is {type, name} or TYPE:NAME"),
    ("target", ["item", "x"], "target is {type, name} or TYPE:NAME")])
def test_from_json_refuses_a_key_of_the_wrong_type_before_it_writes(
        tmp_path, capsys, monkeypatch, key, bad, said):
    """A key of the wrong type crashed into api.py (a ref spelled TYPE:NAME),
    stored garbage at exit 0 (`"tags": "pri"` as three one-letter tags, a
    number as a status), or wrote the row and then crashed (2026-10-06)."""
    row = {"kind": "check" if key in ("checked", "result") else "task",
           "target": {"type": "item", "name": "x"}, "body": "b", key: bad}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(row) + "\n"))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert f"line 1: {said}" in err and "Traceback" not in err, err
    assert store.load(tmp_path) == []


def test_measure_stores_numbers_as_numbers_and_shows_them(tmp_path, capsys):
    """Counts in `--result` prose cannot be compared across rows; as
    measurements they can, through `list --json | jq`. Every reader lists
    them by name, any case, so two rows' numbers line up (the user,
    2026-10-09)."""
    assert run("add", "note", "--target", "item:x", "--measure", "passed=412",
               "--measure", "seconds=3.2", "--measure", "host=a.example",
               "--measure", "big=1e3", "--measure", "Mb=5", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    assert list(store.load(tmp_path)[0].measurements.items()) == [
        ("big", 1000.0), ("host", "a.example"), ("Mb", 5), ("passed", 412), ("seconds", 3.2)]
    assert run("show", nid, store_dir=tmp_path) == 0
    assert "    measured: big=1000.0, host=a.example, Mb=5, passed=412, seconds=3.2\n" in \
        capsys.readouterr().out
    with pytest.MonkeyPatch.context() as mp:                  # and at a terminal
        mp.setattr(sys.stdout, "isatty", lambda: True)
        assert run("show", nid, store_dir=tmp_path) == 0
    assert "measured: big=1000.0, host=a.example, Mb=5" in \
        _ANSI.sub("", capsys.readouterr().out)
    assert run("show", nid, "--json", store_dir=tmp_path) == 0
    assert list(json.loads(capsys.readouterr().out)[0]["measurements"]) == [
        "big", "host", "Mb", "passed", "seconds"]
    _commit(tmp_path, capsys)
    assert run("supersede", nid, "--add-tag", "t", store_dir=tmp_path) == 0
    assert store.heads(store.load(tmp_path))[0].measurements["passed"] == 412


def test_measure_says_when_a_number_will_not_print_back_as_typed(tmp_path, capsys):
    """`python=3.10` was stored as 3.1 and `code=0042` as 42, silently. A
    number stays the default, since
    text breaks the comparison (`"1.50" > 2` is true in jq): the note names
    the quoted form that keeps it as typed."""
    assert run("add", "note", "--target", "item:x", "--measure", "python=3.10",
               "--measure", "code=0042", "--measure", 'tag="3.10"', "--measure", "n=412",
               store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert store.load(tmp_path)[0].measurements == {
        "python": 3.1, "code": 42, "tag": "3.10", "n": 412}
    assert "--measure python=3.10 is stored as the number 3.1" in err, err
    assert """--measure 'python="3.10"'""" in err and "code=0042" in err, err
    assert "tag" not in err and "n=412" not in err, err


def test_measure_takes_spaces_around_its_name_and_value(tmp_path, capsys):
    """`--measure "n = 5"` stored the name `'n '`, and its note said to write
    `--measure 'n =" 5"'`."""
    assert run("add", "note", "--target", "item:x", "--measure", "n = 5",
               "--measure", 'label = " a "', store_dir=tmp_path) == 0
    assert store.load(tmp_path)[0].measurements == {"n": 5, "label": " a "}
    assert _sans_pending(capsys.readouterr().err) == ""


@pytest.mark.parametrize("flags,said", [
    (["n"], "KEY=VALUE"), (["=5"], "KEY=VALUE"), (["n="], "empty"), (['n=""'], "empty"),
    (["n=nan"], "finite"), (["n=inf"], "finite"), (["n=-Infinity"], "finite"),
    (["n=1", "n=2"], "twice"), (["n = 1", "n=2"], "twice")])
def test_measure_refuses_what_cannot_be_compared(tmp_path, capsys, flags, said):
    """`--measure n=$count` with count unset stored "" at exit 0, and NaN is
    a float that equals nothing, itself included."""
    args = [a for f in flags for a in ("--measure", f)]
    assert run("add", "note", "--target", "item:x", *args, store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert said in err and "Traceback" not in err, err
    assert "stored as the number" not in err, err     # no note before a refusal
    assert store.load(tmp_path) == []


def test_resolve_and_supersede_measure_merge_onto_the_inherited_ones(repo, tmp_path, capsys):
    """A prediction's numbers exist only once it is judged, and `resolve`
    took no `--measure`; a wrong number from `add` could not be corrected,
    so its row kept a figure the body had to define away (2026-10-08). A
    key given replaces that key; the others are inherited."""
    _declare(tmp_path, PREREG)
    run("add", "prediction", "--target", "item:p", "--checked", "run x",
        "--body", "x rises", store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    assert run("resolve", pid, "--result", "x rose", "--measure", "x=7",
               store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.status, head.measurements) == ("resolved", {"x": 7})
    capsys.readouterr()
    run("add", "note", "--target", "item:n", "--measure", "a=1", "--measure", "b=8",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("supersede", nid, "--measure", "b=9", "--measure", "c=2",
               store_dir=tmp_path) == 0
    # --add-tag alone takes a tags-only path; a measure beside it must not drop there
    assert run("supersede", nid, "--add-tag", "t", "--measure", "d=4", store_dir=tmp_path) == 0
    head = next(n for n in store.heads(store.load(tmp_path)) if n.target.name == "n")
    assert head.measurements == {"a": 1, "b": 9, "c": 2, "d": 4}
    assert set(head.tags) == {"t"}


def test_supersede_rm_measure_drops_a_name_and_refuses_one_it_lacks(tmp_path, capsys):
    """A corrected count needed new names, and the old name stayed with its
    old meaning: `--measure` could set a name, never drop one (2026-11-12).
    An empty value stays refused, as an unset shell variable."""
    run("add", "note", "--target", "item:n", "--measure", "a=1", "--measure", "b=8",
        "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    # --add-tag alone takes a tags-only path; --rm-measure beside it must not drop there
    assert run("supersede", nid, "--rm-measure", "a", "--add-tag", "t", store_dir=tmp_path) == 0
    capsys.readouterr()
    head = store.heads(store.load(tmp_path))[0]
    assert (head.measurements, head.tags) == ({"b": 8}, ("t",))
    n = len(store.load(tmp_path))
    assert run("supersede", nid, "--rm-measure", "z", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "--rm-measure z: not one of its measurements (b); nothing was written" in err, err
    assert len(store.load(tmp_path)) == n


@pytest.mark.parametrize("verb", ["resolve", "supersede"])
def test_resolve_and_supersede_refuse_the_measures_add_refuses(tmp_path, capsys, verb):
    run("add", "task", "--target", "item:x", "--measure", "n=1", store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    before = store.load(tmp_path)
    for bad, said in (("n=", "empty"), ("n=nan", "finite"), ("n", "KEY=VALUE")):
        assert run(verb, tid, "--measure", bad, store_dir=tmp_path) == 1
        err = capsys.readouterr().err
        assert said in err and "Traceback" not in err, err
    assert store.load(tmp_path) == before


@pytest.mark.parametrize("bad", ['{}', '[]', '{"n": true}', '{"n": [1]}', '{"n": null}',
                                 '{"n": NaN}', '{"": 1}', '{"n": ""}'])
def test_from_json_measurements_are_flat_finite_and_named(tmp_path, capsys, monkeypatch, bad):
    """json.loads reads NaN and Infinity, and True is an int to Python."""
    monkeypatch.setattr("sys.stdin", io.StringIO(
        f'{{"kind": "note", "target": "item:x", "body": "b", "measurements": {bad}}}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "line 1: measurement" in err and "Traceback" not in err, err
    assert store.load(tmp_path) == []
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": "item:x", "measurements": {"n": 3, "s": "x"}}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    assert store.load(tmp_path)[0].measurements == {"n": 3, "s": "x"}


def test_from_json_takes_type_name_as_every_flag_spells_it(tmp_path, capsys, monkeypatch):
    """`--target`, `--ref` and `summary --json` spell an object TYPE:NAME, so
    a row writer guesses it; `refs: ["commit:abc1234"]` was a traceback."""
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": "item:x", "body": "b", "refs": ["item:y", "project", '
        '{"type": "item", "name": "z"}]}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    n = store.load(tmp_path)[0]
    assert summ.ref_label(n.target) == "item:x"
    assert [summ.ref_label(r) for r in n.refs] == ["item:y", "project:", "item:z"]


def test_add_from_json_fed_list_json_says_what_it_reads(tmp_path, capsys, monkeypatch):
    """The help said 'in the `list --json` shape', and a reader took the line
    format from it. `list --json` prints one array, and its rows carry keys
    symbion mints. Fed either, the error names the difference."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--json", store_dir=tmp_path)
    listed = capsys.readouterr().out
    monkeypatch.setattr("sys.stdin", io.StringIO(listed))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    assert "line 1 is a JSON array" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(json.loads(listed)[0]) + "\n"))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "'created_at'" in err and "an entry takes only kind, target, body" in err, err
    assert len(store.load(tmp_path)) == 1


def test_add_from_json_names_the_line_of_a_bad_status(tmp_path, capsys):
    src = tmp_path / "entries.jsonl"
    src.write_text('{"kind": "decision", "target": {"type": "project"}, "body": "b", '
                   '"status": "open"}\n')
    assert run("add", "--from-json", str(src), store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "line 1" in err and "status is not valid" in err, err


def test_add_without_kind_and_type_or_from_json_is_a_usage_error(tmp_path, capsys):
    assert run("add", "--body", "b", store_dir=tmp_path) == 2
    assert "--kind" in capsys.readouterr().err
    assert run("add", "--from-json", "-", "--kind", "note", store_dir=tmp_path) == 2


def test_add_from_json_author_flag_is_the_default_for_rows_without_one(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": {"type": "project"}, "body": "b1"}\n'
        '{"kind": "note", "target": {"type": "project"}, "body": "b2", "author": "row"}\n'))
    assert run("add", "--from-json", "-", "--author", "flag", store_dir=tmp_path) == 0
    capsys.readouterr()
    run("list", "--json", store_dir=tmp_path)
    assert sorted(r["author"] for r in json.loads(capsys.readouterr().out)) == ["flag", "row"]


def test_list_arc_shows_resolved_items_that_todo_hides(tmp_path, capsys):
    """`arc todo` is the open list; reading a finished campaign's tickets
    had no CLI path at all (grep the JSONL). The filter is the store's own
    arc_id column."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "--kind", "task", "--type", "item", "--name", "t",
        "--arc-id", aid, store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("add", "--kind", "task", "--type", "item", "--name", "elsewhere",
               "--body", "not in the arc", store_dir=tmp_path) == 0
    run("resolve", nid, store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out) == []
    run("list", "--arc", aid, "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert [(r["target"]["name"], r["status"]) for r in rows] == [("t", "resolved")]


def test_list_arc_unknown_id_exits_1(tmp_path, capsys):
    assert run("add", "--kind", "note", "--type", "project", "--body", "b", store_dir=tmp_path) == 0
    assert run("list", "--arc", "nope", store_dir=tmp_path) == 1
    assert "nope" in capsys.readouterr().err


def test_add_ref_with_an_unknown_type_is_refused_on_both_paths(tmp_path, capsys, monkeypatch):
    """`--ref TYPE:NAME` never checked TYPE, so a typo minted a ref of a type
    that does not exist -- silently, since refs are only ever read back by
    `context --target` on that type. One check in the shared row builder."""
    assert run("add", "--kind", "note", "--type", "project", "--ref", "fil:x", "--body", "stub", store_dir=tmp_path) == 1
    assert "fil" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": {"type": "project"}, "body": "b", '
        '"refs": [{"type": "fil", "name": "x"}]}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "line 1" in err and "unknown ref type 'fil'" in err, err
    assert store.load(tmp_path) == []
    assert run("add", "--kind", "note", "--type", "project", "--ref", "item:x", "--body", "stub", store_dir=tmp_path) == 0


@pytest.mark.parametrize("argv, stdin, says", [
    (["add", "--kind", "task", "--type", "project", "--name", "foo"], None, "item:foo"),
    (["add", "task", "--target", "project:foo"], None, "item:foo"),
    (["add", "--kind", "task", "--type", "item"], None, "needs a name"),
    (["add", "--kind", "task", "--type", "item", "--name", ""], None, "needs a name"),
    (["add", "--kind", "task", "--type", "item", "--name", "  "], None, "needs a name"),
    (["add", "--kind", "task", "--type", "commit"], None, "needs a name"),
    (["add", "--kind", "task", "--type", "project", "--ref", "item:"], None, "needs a name"),
    (["add", "--kind", "task", "--type", "project", "--ref", "project:foo"], None, "item:foo"),
    (["add", "--from-json", "-"], '{"kind": "task", "target": {"type": "item"}}\n', "needs a name"),
    (["add", "--from-json", "-"], '{"kind": "task", "target": {"type": "project", "name": "foo"}}\n',
     "item:foo"),
])
def test_a_target_name_is_present_exactly_when_the_type_is_not_project(
        tmp_path, capsys, monkeypatch, argv, stdin, says):
    """A project target has no name and every other target has one; nothing
    checked either. `--type project --name foo` stored `project:foo`, which
    `context --target project:` never shows (measured 2026-09-26: six such rows
    in one adopter store, written for named subjects), and a nameless item
    printed as `item:None` with a hint to query the literal name "None"."""
    if stdin:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin.replace("}}", '}, "body": "b"}')))
    else:
        argv = [*argv, "--body", "b"]
    assert run(*argv, store_dir=tmp_path) == 1
    assert says in capsys.readouterr().err
    assert not store.exists(tmp_path) or store.load(tmp_path) == []


def test_resolve_ref_adds_to_the_inherited_refs(tmp_path, capsys):
    """Two sessions, two days apart, typed `resolve <id> --ref commit:…` and
    got `unrecognized arguments`; the workaround, `supersede --status resolved
    --ref`, REPLACES the refs and drops the inherited ones without a word.
    On resolve the flag adds: the inherited refs are never re-resolved, so a
    file since deleted prints no catalog-miss note."""
    _declare(tmp_path, '[catalogs]\nfile = "printf \'live.py\\\\n\'"\n')
    run("add", "--kind", "bug", "--type", "item", "--name", "x", "--ref", "item:a",
        "--ref", "file:gone.py", "--body", "stub", store_dir=tmp_path)
    out = capsys.readouterr()
    nid = out.out.strip()
    assert "'gone.py' matches nothing" in out.err, "the miss this test looks for is reported"
    assert run("resolve", nid, "--ref", "item:b", "--ref", "item:a", "--ref", "file:live",
               store_dir=tmp_path) == 0
    assert "gone.py" not in capsys.readouterr().err, "an inherited ref was re-resolved"
    head = store.heads(store.load(tmp_path))[0]
    assert head.status == "resolved"
    assert [(r.type, r.name) for r in head.refs] == [
        ("item", "a"), ("file", "gone.py"), ("item", "b"), ("file", "live.py")]
    # resolve on a resolved entry refuses first (2026-11-02); supersede adds refs alike.
    assert run("supersede", head.id, "--add-ref", "itm:c", store_dir=tmp_path) == 1
    assert "itm" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 2


def test_a_ref_given_twice_is_stored_once(tmp_path, capsys):
    """`add --ref X --ref X` stored X twice, and `show` printed it twice
    (2026-11-06). A repeat drops after the name rule, so two spellings of one
    catalog name keep one; the first keeps its place."""
    _declare(tmp_path, '[catalogs]\nfile = "printf \'live.py\\\\n\'"\n')
    refs = lambda: [(r.type, r.name) for r in store.heads(store.load(tmp_path))[0].refs]
    assert run("add", "--kind", "note", "--type", "item", "--name", "x", "--ref", "item:a",
               "--ref", "file:live", "--ref", "item:a", "--ref", "file:live.py", "--body", "stub",
               store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    assert refs() == [("item", "a"), ("file", "live.py")]
    assert run("supersede", nid, "--add-ref", "item:b", "--add-ref", "item:b",
               store_dir=tmp_path) == 0
    assert refs() == [("item", "a"), ("file", "live.py"), ("item", "b")]
    assert run("supersede", nid, "--ref", "", "--ref", "item:c", "--ref", "item:c",
               "--ref", "item:a", "--ref", "file:live.py", "--ref", "item:b",
               store_dir=tmp_path) == 0
    assert refs() == [("item", "c"), ("item", "a"), ("file", "live.py"), ("item", "b")]


def test_supersede_ref_empty_clears_the_refs(tmp_path, capsys):
    """`--due ''` and `--arc-id ''` cleared their fields; `--ref ''` was
    refused as `unknown ref type ''`, so a wrong ref could be replaced but
    never removed."""
    run("add", "--kind", "note", "--type", "item", "--name", "x", "--ref", "item:a", "--body", "stub",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("supersede", nid, "--ref", "", store_dir=tmp_path) == 0
    assert store.heads(store.load(tmp_path))[0].refs == ()


def test_supersede_ref_adds_and_a_replace_names_what_it_dropped(tmp_path, capsys):
    """`add --ref` adds, and `supersede --ref` replaced: a session that meant
    to add a fixing commit dropped the row's refs (2026-10-01). A refusal of
    the drop (2026-10-15) became the refusal agents hit most, each one a
    retry that meant "add". So `--ref` adds here too, as `--add-ref` does,
    `--rm-ref` takes one off, and a leading '' replaces them, which names
    what it dropped."""
    run("add", "--kind", "note", "--type", "item", "--name", "x", "--ref", "item:a",
        "--tag", "keep", "--tag", "star", "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("supersede", nid, "--ref", "item:b", "--add-ref", "item:c", "--add-tag", "new",
               store_dir=tmp_path) == 0
    assert "dropping" not in capsys.readouterr().err
    head = store.heads(store.load(tmp_path))[0]
    assert [(r.type, r.name) for r in head.refs] == [("item", "a"), ("item", "b"), ("item", "c")]
    assert head.tags == ("keep", "new", "star")
    assert run("supersede", head.id, "--rm-ref", "item:a", "--add-tag", "keep",   # not a retag
               store_dir=tmp_path) == 0
    capsys.readouterr()
    head = store.heads(store.load(tmp_path))[0]
    assert [(r.type, r.name) for r in head.refs] == [("item", "b"), ("item", "c")]
    n = len(store.load(tmp_path))
    assert run("supersede", head.id, "--rm-ref", "item:z", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "--rm-ref item:z: not one of its refs (item:b, item:c); nothing was written" in err, err
    assert len(store.load(tmp_path)) == n
    assert run("supersede", head.id, "--ref", "item:a", store_dir=tmp_path) == 0
    capsys.readouterr()
    head = store.heads(store.load(tmp_path))[0]
    assert run("supersede", head.id, "--ref", "", "--ref", "item:b", "--tag", "keep",
               "--tag", "new", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "--ref replaced the refs, dropping item:c, item:a\n" in err, err
    assert "--tag replaced the tags, dropping 'star'; --add-tag" in err
    assert [(r.type, r.name) for r in store.heads(store.load(tmp_path))[0].refs] \
        == [("item", "b")]


@pytest.mark.parametrize("argv", [
    ["add", "--kind", "note", "--type", "item", "--name", "x", "--ref", "item:x", "--body", "stub"],
    ["add", "--kind", "note", "--type", "project", "--ref", "project:", "--body", "stub"],
    ["supersede", "SELF", "--ref", "item:y"],
    ["resolve", "SELF", "--ref", "item:y"],
    ["resolve", "SELF", "--add-ref", "item:y"],      # supersede's word, typed by habit
])
def test_a_ref_to_the_rows_own_target_is_dropped(tmp_path, capsys, argv):
    """A self-edge adds nothing, and `context --target` then reported the row
    twice (a fresh agent's skill test, 2026-09-24). Refusing it cost a
    retyped write each time (2026-11-12): the ref is dropped, and the rest of the write lands."""
    run("add", "--kind", "task", "--type", "item", "--name", "y", "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run(*[nid if a == "SELF" else a for a in argv], store_dir=tmp_path) == 0
    heads = store.heads(store.load(tmp_path))
    assert len(heads) == (2 if argv[0] == "add" else 1)
    assert all(h.refs == () for h in heads)
    assert argv[0] != "resolve" or store.read_status(heads[0]) == "resolved"


@pytest.mark.parametrize("ref, hint", [
    ("123456-abc", "'123456-abc' is an entry's id: a ref names an object, never an entry. "
                   "Give this entry that entry's target, and cite its id in the body"),
    ("src/x.py", "a path takes its type: --ref file:src/x.py"),
])
def test_an_unknown_ref_type_says_what_was_meant(tmp_path, capsys, ref, hint):
    """Two shapes of a refused `--ref` with no type: an entry's id, which a
    body cites, and a bare path (2026-11-11)."""
    _declare(tmp_path, '[catalogs]\nfile = "echo src/x.py"\n')
    assert run("add", "--kind", "note", "--type", "item", "--name", "x", "--ref", ref,
               "--body", "stub", store_dir=tmp_path) == 1
    assert hint in capsys.readouterr().err


def test_list_kind_takes_a_comma_list(tmp_path, capsys):
    """`list --kind task,bug,idea` was refused as one kind's name (2026-11-07
    to 11-10). Each name is checked."""
    for kind in ("task", "bug", "note"):
        run("add", "--kind", kind, "--type", "item", "--name", "x", "--body", f"a {kind}",
            store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--kind", "task,bug", "--json", store_dir=tmp_path) == 0
    assert sorted(e["kind"] for e in json.loads(capsys.readouterr().out)) == ["bug", "task"]
    assert run("list", "--kind", "task,nope", store_dir=tmp_path) == 2
    assert "invalid kind 'nope'" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["--kind", "task", "--kind", "bug"],
    ["--kind", "task", "--tag", "t", "--kind", "bug"],
    ["--type", "task", "--kind", "bug"],
])
def test_list_reads_a_repeated_kind_as_either(argv, tmp_path, capsys):
    """An entry has one kind, so two can only mean either. The last one stood
    alone, and `--json` said nothing of the other (dogfood, 2026-12-23)."""
    for kind in ("task", "bug", "note"):
        run("add", "--kind", kind, "--target", "item:x", "--tag", "t", "--body", f"a {kind}",
            store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", *argv, "--json", store_dir=tmp_path) == 0
    got = capsys.readouterr()
    assert sorted(e["kind"] for e in json.loads(got.out)) == ["bug", "task"]
    assert "read `--kind task --kind bug` as `--kind task,bug`" in got.err


def test_a_repeated_list_filter_is_refused_with_forms_that_run(tmp_path, capsys):
    """`list --tag a --tag b` listed b alone (dogfood, 2026-12-23). Agents
    meant both by it, and either, so neither is guessed: each form named is
    run here, on an entry that `a` alone would also find."""
    for name, tags in (("both", "ab"), ("a", "a"), ("b", "b"), ("near", ["ab"]), ("none", "")):
        run("add", "note", "--target", f"item:{name}", "--body", f"on {' '.join(tags)}.",
            *(x for t in tags for x in ("--tag", t)), store_dir=tmp_path)
    capsys.readouterr()

    def names(*argv):
        assert run("list", *argv, "--json", store_dir=tmp_path) == 0
        return sorted(e["target"]["name"] for e in json.loads(capsys.readouterr().out))
    for flag, x, y in (("--tag", "a", "b"), ("--grep", r"\ba\b", r"\bb\b")):
        assert run("list", flag, x, flag, y, "--json", store_dir=tmp_path) == 2
        got = capsys.readouterr()
        assert got.out == "" and f"{flag}: given twice, {x!r} then {y!r}" in got.err
        both, either = re.search(r"for both: `list (.*?)`; for either: `list (.*?)`", got.err).groups()
        assert names(*shlex.split(both)) == ["both"]
        assert names(*shlex.split(either)) == ["a", "b", "both"]


@pytest.mark.parametrize("argv, flag", [
    (["list", "--author", "ada", "--author", "bob"], "--author"),
    (["list", "--target", "item:x", "--target=item:y"], "--target"),
    (["list", "--id", "a", "--id", "b"], "--id"),
    (["add", "check", "--target", "item:x", "--result", "r", "--checked", "one", "--checked", "two"],
     "--checked"),
    (["add", "note", "--target", "item:x", "--body", "one", "--body", "two"], "--body"),
    (["supersede", "ID", "--append-file", "one", "--append-file", "two"], "--append-file"),
    (["arc", "create", "--name", "one", "--name", "two"], "--name"),
])
def test_a_second_value_for_a_flag_that_takes_one_is_refused(argv, flag, tmp_path, capsys):
    """argparse keeps the last value and drops the first unsaid: a second
    `add --checked` took a verdict's evidence (dogfood, 2026-12-23). Nothing
    is written."""
    run("add", "note", "--target", "item:z", "--body", "stub", store_dir=tmp_path)
    before = (tmp_path / "notes.jsonl").read_bytes()
    capsys.readouterr()
    assert run(*argv, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert re.search(rf"argument \S*{flag}\S*: given twice, ", err), err
    assert (tmp_path / "notes.jsonl").read_bytes() == before


def test_a_flag_given_twice_with_one_value_runs(tmp_path, capsys):
    """Nothing is dropped. A long value is quoted by its start."""
    run("add", "note", "--target", "item:x", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--author", "user", "--author", "user", "--json", store_dir=tmp_path) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert run("add", "note", "--target", "item:x", "--body", "one " * 200, "--body", "two",
               store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "(800 characters)" in err and len(err.splitlines()[-1]) < 300


def test_serve_list_prints_each_running_serve(tmp_path, monkeypatch, capsys):
    """Agents typed `serve --list` to find a store's URL, and only
    `--restart` printed the serves, by restarting them (2026-11-08)."""
    from symbion.gui import servers
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert cli.main(["serve", "--list"]) == 0
    assert capsys.readouterr().out == "no symbion serve is running\n"
    servers._dir().mkdir(parents=True)
    (servers._dir() / f"{os.getpid()}.json").write_text(json.dumps(
        {"pid": os.getpid(), "url": "http://127.0.0.1:1", "store": "/x/a-notes",
         "started": 1.0, "build": "abc1234"}))
    assert cli.main(["serve", "--list"]) == 0
    assert capsys.readouterr().out == \
        f"/x/a-notes: http://127.0.0.1:1 (pid {os.getpid()}, at abc1234)\n"


def test_serve_list_runs_outside_any_project(tmp_path, monkeypatch, capsys):
    """`serve --list` reads no store, as its help says, but outside a git
    repo it refused with 'not a git repository' (a Windows home dir,
    2026-11-13)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (tmp_path / "away").mkdir()
    monkeypatch.chdir(tmp_path / "away")
    assert cli.main(["serve", "--list"]) == 0
    assert capsys.readouterr().out == "no symbion serve is running\n"
    # So does a prefix argparse takes for it (audit, 2026-11-21)
    for flag in ("--lis", "--sto"):
        rc = cli.main(["serve", flag])
        out, err = capsys.readouterr()
        if flag == "--sto" and os.name == "nt":     # --stop needs POSIX signals: no store read
            assert rc == 1 and "need POSIX signals" in err, err
            continue
        assert rc == 0, err
        assert out.startswith("no symbion serve is running"), flag


def test_the_target_list_prints_is_one_context_accepts(tmp_path, capsys):
    """`list` printed a project target as `project:(project)`; pasted into
    `context --target` it read `0 notes` at exit 0."""
    run("add", "--kind", "task", "--type", "project", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    run("list", store_dir=tmp_path)
    target = capsys.readouterr().out.splitlines()[1].split()[1]
    run("context", "--target", target, store_dir=tmp_path)
    assert capsys.readouterr().out.startswith("1 entry for project:"), target


def test_the_target_name_rule_covers_supersede_seed_and_rename(tmp_path, capsys):
    run("add", "--kind", "task", "--type", "item", "--name", "x", "--ref", "project:", "--body", "stub",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert nid, "the legal shapes still write: item with a name, project ref without"
    assert run("supersede", nid, "--ref", "item:", store_dir=tmp_path) == 1
    assert "needs a name" in capsys.readouterr().err
    run("arc", "create", "--name", "A", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    for argv in (["arc", "seed", aid, "--scope", "item", "--name", ""],
                 ["arc", "seed", "--scope", "item", "--name", "", "--dry-run"],
                 ["rename", "x", "", "--type", "item"]):
        assert run(*argv, store_dir=tmp_path) == 1, argv
        assert "needs a name" in capsys.readouterr().err, argv
    assert len(store.load(tmp_path)) == 1


def test_rows_filed_on_a_named_project_move_to_an_item(tmp_path, capsys):
    """A store from 0.1.0 holds `project:NAME` rows, which the name rule now
    refuses, so a follow-up could not share its predecessor's target and
    `rename` kept the type (2026-09-30). The refusal names the stored rows
    and the command that moves them; `--to-type` moves target and ref alike,
    each check keeping its stamp."""
    store.ensure_store(tmp_path)
    legacy = [store.note_from_dict({
        "id": store.new_id(), "kind": kind, "created_at": "2026-09-22T00:00:00Z",
        "target": target, "refs": refs, "provenance": {"sha": "a" * 40},
        **({"checked": "count", "result": "7"} if kind == "check" else {})})
        for kind, target, refs in (
            ("check", {"type": "project", "name": "cluster"}, []),
            ("note", {"type": "project", "name": None}, [{"type": "project", "name": "cluster"}]))]
    for n in legacy:
        store._append_note_unlocked(tmp_path, n)

    for argv in (["--target", "project:cluster"], ["--target", "item:x", "--ref", "project:cluster"]):
        assert run("add", "note", *argv, store_dir=tmp_path) == 1
        err = capsys.readouterr().err
        assert "this store holds 2 entries on project:cluster" in err, argv
        assert " rename cluster cluster --type project --to-type item` moves them" in err, argv
    assert run("add", "note", "--target", "project:other", store_dir=tmp_path) == 1
    assert "moves them" not in capsys.readouterr().err, "no entries, no migration"

    assert run("rename", "cluster", "cluster", "--type", "project", "--to-type", "item",
               store_dir=tmp_path) == 0
    assert capsys.readouterr().out == \
        "re-targeted 1 entry, re-pointed 1 ref: project:cluster -> item:cluster\n"
    hs = {n.id: n for n in store.heads(store.load(tmp_path))}
    moved, repointed = hs[legacy[0].id], hs[legacy[1].id]
    assert moved.target == store.Target("item", "cluster")
    assert moved.provenance == legacy[0].provenance, "a re-target is not a re-run"
    assert repointed.refs == (store.Target("item", "cluster"),)
    assert run("add", "note", "--target", "project:cluster", store_dir=tmp_path) == 1
    assert "moves them" not in capsys.readouterr().err, "moved entries are not counted"


def test_rename_to_another_type_resolves_the_name_as_that_type(repo, tmp_path, capsys):
    """`new` is resolved as the type it moves to: an item named by a short sha
    moved onto `commit` lands on the full sha, as `add` would store it."""
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
         "--allow-empty", "-m", "c1")
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                         capture_output=True, text=True).stdout.strip()
    s = tmp_path / "s"
    run("add", "note", "--target", "item:the fix", "--body", "stub", store_dir=s)
    capsys.readouterr()
    assert run("rename", "the fix", sha[:7], "--type", "item", "--to-type", "commit",
               store_dir=s) == 0
    assert capsys.readouterr().out.endswith(f"item:the fix -> commit:{sha}\n")
    assert [n.target for n in store.heads(store.load(s))] == [store.Target("commit", sha)]


def test_rename_onto_an_arc_needs_the_arc(tmp_path, capsys):
    """`rename … --to-type arc` moved rows onto an arc no page reaches, where
    `add --target arc:nosuch` is refused."""
    run("add", "note", "--target", "item:thing", "--body", "stub", store_dir=tmp_path)
    assert run("rename", "thing", "nosuch", "--type", "item", "--to-type", "arc",
               store_dir=tmp_path) == 1
    assert "no arc 'nosuch'" in capsys.readouterr().err
    assert [n.target for n in store.load(tmp_path)] == [store.Target("item", "thing")]
    run("arc", "create", "--name", "real", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    assert run("rename", "thing", aid, "--type", "item", "--to-type", "arc",
               store_dir=tmp_path) == 0
    assert [n.target for n in store.heads(store.load(tmp_path))] == [store.Target("arc", aid)]


def test_arc_list_aligns_the_progress_column_on_the_longest_id(tmp_path, capsys):
    long = "an arc whose slug runs past thirty-two characters"
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    run("arc", "create", "--name", long, "--scope", "item", store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "list", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert len({ln.index(" 0/0") for ln in lines}) == 1


def test_a_verb_no_branch_takes_is_refused_by_name(tmp_path, capsys):
    """A parsed verb with no handler printed nothing and exited 0 (dogfood,
    2026-11-09)."""
    store.ensure_store(tmp_path)
    ctx = api.resolve(str(tmp_path))
    assert cli._dispatch(argparse.Namespace(cmd="ghost"), ctx) == 2
    assert cli._dispatch_arc(argparse.Namespace(cmd="arc", acmd="ghost"), ctx) == 2
    err = capsys.readouterr().err.splitlines()
    assert err == [f"symbion {v}: no handler ran, so nothing was done; this is a bug in symbion"
                   for v in ("ghost", "arc ghost")], err


def test_dir_is_accepted_after_the_subcommand(tmp_store, tmp_path):
    """_extract_dir's whole reason to exist: a leading-only global --dir
    would need docs warning agents never to put it later. Every
    other test in this file passes it first, which cannot see the difference."""
    assert cli.main(["add", "--kind", "note", "--type", "project",
                     "--body", "b", "--dir", str(tmp_path)]) == 0
    assert cli.main(["add", "--kind", "note", "--type", "project",
                     "--body", "b2", f"--dir={tmp_path}"]) == 0
    assert len(store.load(tmp_path)) == 2
    # A flag's text that starts `--dir=` is the text (audit, 2026-11-08).
    text = "--dir=~/x is not expanded by a shell"
    assert cli.main(["add", "--kind", "note", "--type", "project",
                     "--body", text, "--dir", str(tmp_path)]) == 0
    assert text in {n.body for n in store.load(tmp_path)}


def test_supersede_ref_replaces_the_inherited_refs_and_checks_the_type(tmp_path, capsys):
    """Attaching a decision to an object after the fact had no path but prose,
    which is exactly what --ref exists to avoid. Same type check as add,
    through the shared _refs_from_flags + api.check_refs, and the same
    resolution under the lock (canonicalize_rows)."""
    run("add", "--kind", "decision", "--type", "project", "--body", "d",
        "--ref", "item:one", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()

    assert run("supersede", nid, "--ref", "itm:two", store_dir=tmp_path) == 1
    assert "itm" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 1, "a refused supersede writes nothing"

    assert run("supersede", nid, "--body", "d2", store_dir=tmp_path) == 0
    inherited = store.heads(store.load(tmp_path))[0]
    assert [r.name for r in inherited.refs] == ["one"], "omitting --ref inherits"

    assert run("supersede", inherited.id, "--ref", "", "--ref", "item:two",
               store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert [(r.type, r.name) for r in head.refs] == [("item", "two")]


def test_arc_todo_and_list_arc_agree_on_the_open_set(tmp_path, capsys):
    """The invariant that broke: these are the two ways to read one campaign,
    and they disagreed silently -- `todo` collapsed several items on one target
    to one and dropped bugs outright, while `list --arc` showed them
    all. A user reading either one alone cannot tell which is short."""
    run("arc", "create", "--name", "C", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    for body in ("first", "second"):
        run("add", "--kind", "task", "--type", "item", "--name", "x.h",
            "--status", "open", "--arc-id", aid, "--body", body, store_dir=tmp_path)
    run("add", "--kind", "bug", "--type", "item", "--name", "broken",
        "--status", "open", "--arc-id", aid, store_dir=tmp_path)
    capsys.readouterr()

    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    todo = {n["id"] for n in json.loads(capsys.readouterr().out)}
    run("list", "--arc", aid, "--json", store_dir=tmp_path)
    listed = {n["id"] for n in json.loads(capsys.readouterr().out)
              if n["status"] == "open"}
    assert todo == listed, f"todo is short by {listed - todo}"
    assert len(todo) == 3


def test_supersede_can_file_a_note_under_an_arc(repo, tmp_store, tmp_path, capsys):
    """The GUI's edit dialog could do this before the CLI could, which breaks
    symbion's premise that both surfaces write the same store."""
    from symbion import api
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "camp", "d", "project", author="ada")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b"}, author="ada")
    assert n.arc_id is None

    rc = cli.main(["--dir", str(tmp_path), "supersede", n.id,
                   "--arc-id", act.id])
    capsys.readouterr()
    assert rc == 0
    head = store.heads(store.load(tmp_path))[0]
    assert head.arc_id == act.id


def test_supersede_can_detach_a_note_from_its_arc(repo, tmp_store, tmp_path, capsys):
    """The other direction. `--arc-id ''` detaches; without the empty-string
    case the flag can attach but never undo an attach."""
    from symbion import api
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "camp", "d", "project", author="ada")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b", "arc_id": act.id}, author="ada")
    assert n.arc_id == act.id

    rc = cli.main(["--dir", str(tmp_path), "supersede", n.id, "--arc-id", ""])
    capsys.readouterr()
    assert rc == 0
    assert store.heads(store.load(tmp_path))[0].arc_id is None


def test_add_tag_fast_path_does_not_swallow_an_arc_edit(repo, tmp_store, tmp_path, capsys):
    """--add-tag routes through api.retag, which knows nothing about
    arc_id. Combining the two must take the full supersede path or the
    arc edit is silently dropped."""
    from symbion import api
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "camp", "d", "project", author="ada")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b", "tags": ["keep"]}, author="ada")

    rc = cli.main(["--dir", str(tmp_path), "supersede", n.id,
                   "--add-tag", "extra", "--arc-id", act.id])
    capsys.readouterr()
    assert rc == 0
    head = store.heads(store.load(tmp_path))[0]
    assert head.arc_id == act.id, "the arc edit was dropped"
    assert "extra" in head.tags


def test_list_id_resolves_a_superseded_row_and_reports_a_miss(tmp_path, capsys):
    """A superseded id shows its chain's head, as `resolve`, `supersede` and
    `--grep` already took it: an id cited in a handoff went stale within
    hours, and its `--json` `status` read `open` on a resolved thread
    (dogfood, 2026-10-11). Until then `--id` meant "you named an exact row";
    `--all` still reads that version. A miss goes to stderr with exit 1 --
    an empty listing would be indistinguishable from a row that exists and
    matched nothing else."""
    run("add", "--kind", "note", "--type", "project", "--body", "first",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    run("supersede", nid, "--body", "second", store_dir=tmp_path)
    head = capsys.readouterr().out.strip()
    assert head == nid, "an edit keeps the entry's id"
    nid = _earlier(tmp_path, capsys, head)

    for argv in (["list", "--id", nid, "--json"], ["show", nid, head, "--json"]):
        assert run(*argv, store_dir=tmp_path) == 0
        out, err = capsys.readouterr()
        assert [(r["id"], r["body"]) for r in json.loads(out)] == [(head, "second")], argv
        assert err == f"note: {nid} was superseded; this is its head, {head} " \
                      f"(--all shows {nid} itself)\n", err
    for argv in (["list", "--id", nid, "--json", "--all"], ["show", "--all", nid, "--json"]):
        assert run(*argv, store_dir=tmp_path) == 0
        out, err = capsys.readouterr()
        assert [(r["id"], r["body"]) for r in json.loads(out)] == [(nid, "first")], argv
        assert not err, err

    assert run("list", "--id", "no-such-id", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    # A newcomer typed `show 6` (a tail must be a whole segment) and
    # `show "login page"` (a search): the miss names both forms.
    assert err == ("no entry found: no-such-id (an id, or its tail after a dash: 123456-a1b, "
                   "a1b; list --grep TEXT searches the entries)\n"), err
    assert run("resolve", "no-such-id", store_dir=tmp_path) == 1
    assert "list --grep TEXT searches" in capsys.readouterr().err, "same helper on every miss"


def test_a_full_id_that_misses_names_the_one_entry_its_tail_names(tmp_path, capsys):
    """An agent took a 10-character tail from symbion's output and guessed
    the date around it, twice; each `no entry found` cost a call (2026-11-18).
    A tail that names one entry is that entry."""
    run("add", "note", "--target", "project", "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    guess = "20000101-000000-" + nid[-10:]
    assert run("show", guess, store_dir=tmp_path) == 1
    assert f"did you mean {nid}?" in capsys.readouterr().err
    assert run("show", "20000101-000000-000000-abc", store_dir=tmp_path) == 1
    assert "did you mean" not in capsys.readouterr().err


def test_show_into_a_pipe_indents_every_line_of_a_body(tmp_path, capsys):
    """Only a body's first line was indented, and three fresh agents each
    read its second paragraph as outside the row (2026-10-11). Blank lines
    stay blank, and the body's own indents are kept under the row's."""
    run("add", "--kind", "note", "--type", "project", "--body",
        "first\n\nsecond\n  - nested", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("supersede", nid, "--append", "--author", "human", "--body", "reply\nmore",
        store_dir=tmp_path)
    capsys.readouterr()
    assert run("show", nid, store_dir=tmp_path) == 0
    out = capsys.readouterr().out.splitlines()
    i = out.index("    first")
    assert out[i:i + 7] == ["    first", "", "    second", "      - nested",
                            out[i + 4], "    reply", "    more"], out
    assert out[i + 4].startswith("    -- human added below"), out


def test_show_with_several_ids_reads_each_body_for_cites_once(tmp_path, capsys, monkeypatch):
    """`show A B C` looked for cites in every body of the store once per id
    named, half the call's time at eight ids (dogfood, 2026-12-23)."""
    ids = []
    for word in ("first", "second", "third"):
        run("add", "--kind", "note", "--type", "project", "--body",
            f"{word} body for cites" + "".join(f", after {i[-10:]}" for i in ids), store_dir=tmp_path)
        ids.append(capsys.readouterr().out.strip())
    read, real = collections.Counter(), summ._CITE
    monkeypatch.setattr(summ, "_CITE", SimpleNamespace(
        findall=lambda body: read.update([body.split(" ")[0]]) or real.findall(body)))
    assert run("show", *ids, store_dir=tmp_path) == 0
    assert capsys.readouterr().out.count("    cited by ") == 3
    assert read == {"first": 1, "second": 1, "third": 1}


def test_show_keeps_the_citers_that_matter_and_counts_the_rest(tmp_path, capsys, monkeypatch):
    """Session surveys that each named one entry put a `cited by` line each
    under it, past what an agent's shell shows, and readers cut every such line
    to reach the body, the open entries' lines too (2026-12-21 to 12-26)."""
    store.ensure_store(tmp_path)
    old = store.add(tmp_path, kind="note", target={"type": "project", "name": None},
                    body="the claim", author="user").id

    def cite(kind, n, **kw):
        return [store.add(tmp_path, kind=kind, target={"type": "project", "name": None},
                          body=f"{kind} {i} on {old[-10:]}", author="user", **kw).id[-10:]
                for i in range(n)]
    ideas = cite("idea", 5)
    closed = cite("task", 5, status="resolved")

    def by(*argv):
        assert run("show", old, *argv, store_dir=tmp_path) == 0
        out = _ANSI.sub("", capsys.readouterr().out).splitlines()
        return [ln.split()[2] for ln in out if ln.startswith("    cited by ")], out[-1].strip()
    capsys.readouterr()
    ids, last = by()
    assert ids == [*closed[::-1], *ideas[::-1]] and "more cite" not in last, "ten print whole"
    notes = cite("note", 4)
    want = [*notes[:0:-1], *closed[:1:-1], *ideas[::-1]]
    for tty in (False, True):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
        ids, last = by()
        assert ids == want, "the newest 3 of each kind, and every open one"
        assert last == "+3 more cite this entry: note 1, task 2 (--full)"
        ids, last = by("--full")
        assert ids == [*notes[::-1], *closed[::-1], *ideas[::-1]] and "more cite" not in last


def test_show_of_a_long_entry_ends_on_the_flag_that_shortens_it(tmp_path, capsys, monkeypatch):
    """Readers after the newest amendment of a long entry piped `show` through
    `tail` and got its `cited by` lines: they did not know `--last`
    (2026-12-06, 2026-12-26). So the line stands below those."""
    store.ensure_store(tmp_path)
    nid = store.add(tmp_path, kind="note", target={"type": "project", "name": None},
                    body="the claim", author="user").id
    store.add(tmp_path, kind="note", target={"type": "project", "name": None},
              body=f"see {nid[-10:]}", author="user")

    def last(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        return _ANSI.sub("", capsys.readouterr().out).splitlines()[-1].strip()
    for i in range(5):
        assert last("show", nid).startswith("cited by "), i
        assert run("supersede", nid, "--append", "--body", f"more {i}", store_dir=tmp_path) == 0
        capsys.readouterr()
    hint = "5 amendments above (--last N: the first text and the newest N alone)"
    assert last("show", nid) == hint
    assert last("show", nid, "--last", "2").startswith("cited by ")
    assert "amendments above" not in last("list", "--full")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert last("show", nid) == hint


def test_show_reads_the_rows_a_body_cites_through_their_heads(tmp_path, capsys, monkeypatch):
    """A body's cite of a row here prints with that row's head, and the
    rows that cite any version of this one are named. Across many stores,
    over half the cites between rows named a version since superseded,
    mostly by a resolve, and only a `show` of each said so (dogfood,
    2026-10-11).
    Another store's id, and a cite of the row's own chain, are no link."""
    run("add", "--kind", "bug", "--type", "project", "--body", "npm audit fails",
        store_dir=tmp_path)
    bug = capsys.readouterr().out.strip()
    run("add", "--kind", "task", "--type", "project", "--body",
        f"CI goes green; blocked by `{bug[-10:]}`, not 20990101-000000-000000-abc",
        store_dir=tmp_path)
    task = capsys.readouterr().out.strip()
    run("add", "--kind", "note", "--type", "project", "--body", f"see {bug[-17:]}",
        store_dir=tmp_path)
    see = capsys.readouterr().out.strip()
    run("resolve", bug, "--body", f"was {bug[-10:]}; the lockfile", store_dir=tmp_path)
    assert capsys.readouterr().out.strip() == bug, "a resolve keeps the entry's id"
    kept = _earlier(tmp_path, capsys, bug)
    run("add", "--kind", "note", "--type", "project", "--body", f"as {kept[-10:]} said",
        store_dir=tmp_path)
    old = capsys.readouterr().out.strip()

    def links(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        return [ln for ln in capsys.readouterr().out.splitlines()
                if ln.startswith(("    cites ", "    cited by "))]

    assert links("show", task) == [
        f"    cites {bug[-10:]} bug [resolved]: npm audit fails was {bug[-10:]}; the lockfile"]
    assert links("show", old) == [
        f"    cites {kept[-10:]} -> {bug[-10:]} bug [resolved]: npm audit fails was "
        f"{bug[-10:]}; the lockfile"]
    assert links("show", bug) == [
        f"    cited by {old[-10:]} note: as {kept[-10:]} said",
        f"    cited by {see[-10:]} note: see {bug[-17:]}",
        f"    cited by {task[-10:]} task [open]: CI goes green; blocked by `{bug[-10:]}`, "
        f"not 20990101-000000-000000-abc"]
    assert links("list", "--full") == [], "a listing is not one entry read"

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("show", old, store_dir=tmp_path)
    out = _ANSI.sub("", capsys.readouterr().out)
    assert f"cites {kept[-10:]} -> {bug[-10:]} bug [resolved]: npm audit" in out, out


def test_a_cited_check_with_no_body_leads_with_what_it_found(tmp_path, capsys):
    """A check with `--checked` and `--result` and no body, SKILL.md's first
    example, printed `cites <id> check` and nothing more (2026-10-11). An
    older store holds one with no result, which `add` refuses now."""
    run("add", "check", "--target", "project", "--checked", "pytest -k up --count 50",
        "--result", "50 passed", store_dir=tmp_path)
    ran = capsys.readouterr().out.strip()
    bare = store.add(tmp_path, kind="check", target={"type": "project", "name": None},
                     checked="make lint").id
    run("add", "note", "--target", "project", "--body", f"per {ran[-10:]}, {bare[-10:]}",
        store_dir=tmp_path)
    see = capsys.readouterr().out.strip()
    run("show", see, store_dir=tmp_path)
    assert [ln for ln in capsys.readouterr().out.splitlines() if "    cites " in ln] == [
        f"    cites {ran[-10:]} check: result: 50 passed",
        f"    cites {bare[-10:]} check: checked: make lint"]


def test_a_superseded_row_names_the_head_of_its_chain(tmp_path, capsys):
    """`list --id` on a superseded bug printed `[open]` and nothing else; its
    chain ended two hops later in a resolved row (2026-09-23), and it read
    as a live bug. The head is named, not the next hop, and the head
    itself carries no marker. The old row's own `[open]` and its due phrase
    are history: printed first, they still read as live (2026-09-28). The
    head's status in brackets read as the row's own, and with a prediction's
    `state=pending` and `(due in 9d)`, as a second open prediction
    (2026-10-14): it prints in parentheses after the head's id, and the old
    row prints no state and no due phrase."""
    run("add", "--kind", "bug", "--type", "project", "--body", "b",
        "--due", "2020-01-01", store_dir=tmp_path)
    first = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    run("supersede", first, "--body", "c", store_dir=tmp_path)
    mid = capsys.readouterr().out.strip()
    assert mid == first, "an edit keeps the entry's id"
    first = _earlier(tmp_path, capsys, mid)

    assert run("list", "--id", first, "--all", store_dir=tmp_path) == 0
    line = capsys.readouterr().out.splitlines()[0]
    assert f"project: superseded -> {mid} (open) due=2020-01-01  " in line, line

    run("resolve", mid, store_dir=tmp_path)
    head = capsys.readouterr().out.strip()
    assert run("list", "--id", first, "--all", store_dir=tmp_path) == 0
    line = capsys.readouterr().out.splitlines()[0]
    assert f"project: superseded -> {head} (resolved) due=2020-01-01  " in line, line
    run("list", "--id", first, "--all", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)[0]["head"] == head
    run("list", "--all", store_dir=tmp_path)
    assert capsys.readouterr().out.count("superseded ->") == 2, "both old entries, not the head"
    run("list", "--id", head, "--json", store_dir=tmp_path)
    assert "head" not in json.loads(capsys.readouterr().out)[0]

    run("add", "prediction", "--target", "item:p", "--body", "p", "--checked", "c",
        "--due", "2099-01-01", store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    run("supersede", pid, "--append", "--body", "more", store_dir=tmp_path)
    capsys.readouterr()
    old = _earlier(tmp_path, capsys, pid)
    run("list", "--all", "--grep", "^p", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    was = next(ln for ln in lines if ln.endswith(old))
    assert f"superseded -> {pid} (open) due=2099-01-01  " in was, was
    assert "state=" not in was and "[" not in was, was
    now = next(ln for ln in lines if ln.endswith(pid))
    assert "[open] state=pending due=2099-01-01 (due in" in now, now


def test_seed_refusal_points_at_the_catalog_config(tmp_path, capsys):
    """After a fresh init no catalogs are configured, so `item` is the only
    scope on offer and the --name help's 'omit to sweep the catalog' is advice
    that cannot work. The refusal must name where catalogs live or the reader
    has nothing to act on. Other direction: a configured scope still sweeps --
    test_seed_dry_run_creates_nothing covers it."""
    assert run("arc", "seed", "x", "--scope", "item", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "--name" in err, "the CLI message names the flag, not the concept"
    assert "[catalogs]" in err and "symbion.toml" in err


def test_add_body_file_reads_a_path_and_a_dash_reads_stdin(tmp_path, capsys,
                                                           monkeypatch):
    """Bodies are prose with contractions, and --body on a single-quoted shell
    line turns every apostrophe into a four-character escape. One flag covers
    both directions: argparse.FileType already treats '-' as stdin."""
    prose = "it's two paragraphs\n\nand it's got apostrophes"
    p = tmp_path / "b.md"
    p.write_text(prose)
    run("add", "--kind", "note", "--type", "project", "--body-file", str(p),
        store_dir=tmp_path)
    capsys.readouterr()

    monkeypatch.setattr("sys.stdin", io.StringIO(prose + " piped"))
    run("add", "--kind", "note", "--type", "project", "--body-file", "-",
        store_dir=tmp_path)
    capsys.readouterr()

    assert sorted(n.body for n in store.load(tmp_path)) == \
        sorted([prose, prose + " piped"])


def test_result_and_checked_take_a_file_and_a_dash_reads_stdin(tmp_path, capsys, monkeypatch):
    """A verdict with an apostrophe had no safe quoting: single quotes end at
    it, double quotes run backticks and expand `$`, and the shell changed
    verdicts' text (2026-11-26 to 12-19). --result-file and
    --checked-file read it as --body-file reads a body, on add, resolve and
    supersede; one call reads stdin once."""
    text = "0.65's batch held `x` at $5"
    f = tmp_path / "v.txt"
    f.write_text(text + "\n")
    monkeypatch.setattr("sys.stdin", io.StringIO(text + " piped\n"))
    assert run("add", "check", "--target", "project", "--body", "a", "--checked-file", str(f),
               "--result-file", "-", store_dir=tmp_path) == 0
    cid = capsys.readouterr().out.strip()
    n = store.load(tmp_path)[0]
    assert (n.checked, n.result) == (text, text + " piped")
    assert run("add", "prediction", "--target", "project", "--body", "p", "--checked", "c",
               store_dir=tmp_path) == 0
    pid = capsys.readouterr().out.strip()
    assert run("resolve", pid, "--result-file", str(f), store_dir=tmp_path) == 0
    # the tag-only fast path must not drop it (it once dropped a new field)
    assert run("supersede", cid, "--add-tag", "x", "--checked-file", str(f), "--result-file",
               str(f), store_dir=tmp_path) == 0
    capsys.readouterr()
    heads = {n.id: n for n in store.heads(store.load(tmp_path))}
    assert heads[pid].result == text and heads[cid].tags == ("x",)
    assert (heads[cid].checked, heads[cid].result) == (text, text)
    assert run("add", "check", "--target", "project", "--body-file", "-", "--checked", "c",
               "--result-file", "-", store_dir=tmp_path) == 1
    assert "--body-file and --result-file both read stdin" in capsys.readouterr().err
    assert run("add", "check", "--target", "project", "--body", "b", "--checked", "c",
               "--result", "r", "--result-file", str(f), store_dir=tmp_path) == 2
    (tmp_path / "blank").write_text("\n")
    assert run("resolve", pid, "--result-file", str(tmp_path / "blank"), store_dir=tmp_path) == 1
    assert "read nothing but whitespace" in capsys.readouterr().err


def test_body_and_body_file_together_are_refused(tmp_path, capsys):
    """Two sources for one field is a silent coin flip; argparse refuses it.
    Assert the REASON, not just the 2 -- an unrecognized flag exits 2 as well,
    so a bare code check would also pass on a build with no --body-file."""
    p = tmp_path / "b.md"
    p.write_text("x")
    # main() catches argparse's SystemExit and returns its code.
    assert run("add", "--kind", "note", "--type", "project", "--body", "y",
               "--body-file", str(p), store_dir=tmp_path) == 2
    assert "not allowed with" in capsys.readouterr().err


def test_a_missing_body_file_is_an_error_not_a_traceback(tmp_path, capsys):
    """OSError reaches no handler in main(); without the wrap the user gets a
    stack trace for a typo'd path."""
    assert run("add", "--kind", "note", "--type", "project",
               "--body-file", str(tmp_path / "nope.md"), store_dir=tmp_path) == 1
    assert "--body-file" in capsys.readouterr().err


def test_from_json_still_refuses_a_body_file(tmp_path, capsys):
    """--body-file must not slip past the guard --body trips. It resolves into
    the same args.body, and this is the assertion that keeps it there."""
    p = tmp_path / "b.md"
    p.write_text("x")
    assert run("add", "--from-json", "-", "--body-file", str(p),
               store_dir=tmp_path) == 2
    assert "no other note flags" in capsys.readouterr().err


def test_supersede_takes_a_body_file_too(tmp_path, capsys):
    """A correction is as long as the thing it corrects, and the GUI edit
    dialog is a textarea for both. The CLI should not be the surface where an
    apostrophe decides how you write."""
    run("add", "--kind", "note", "--type", "project", "--body", "first",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    p = tmp_path / "b.md"
    p.write_text("second, with an apostrophe's worth of prose")
    run("supersede", nid, "--body-file", str(p), store_dir=tmp_path)
    capsys.readouterr()

    head = store.heads(store.load(tmp_path))[0]
    assert head.body == "second, with an apostrophe's worth of prose"


@pytest.mark.parametrize("verb", ["supersede", "resolve", "add"])
@pytest.mark.parametrize("piped", ["", " \n\n"])
def test_a_body_file_that_reads_nothing_writes_nothing(tmp_path, capsys, monkeypatch,
                                                       verb, piped):
    """`producer | symbion supersede <id> --body-file -` with a producer that
    failed (no pipefail) read "" and replaced a long body at exit 0. Empty
    stdin is a broken producer far more often than intent; `--body ''` says intent."""
    run("add", "task", "--target", "project", "--body", "keep me", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    before = store.load(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(piped))
    args = {"supersede": ["supersede", nid], "resolve": ["resolve", nid],
            "add": ["add", "task", "--target", "project"]}[verb]
    assert run(*args, "--body-file", "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "--body-file" in err and "nothing was written" in err
    # The verb leads the line: a log reader counts a refusal by it.
    assert f"\n{verb}: --body-file -: read nothing" in "\n" + err, err
    assert ("--body ''" in err) == (verb == "supersede")
    assert store.load(tmp_path) == before


def _kept_body(err: str) -> tuple[str, Path | None]:
    """The refusal's last line, and the file it says keeps the body."""
    last = err.rstrip("\n").splitlines()[-1]
    m = re.search(r"the body read from stdin is kept: retry with --body-file (.+)$", last)
    return last, m and Path(shlex.split(m[1])[0])


def test_a_refused_write_keeps_its_stdin_body_for_the_retry(tmp_path, capsys, monkeypatch):
    """A refusal found after the heredoc was read (an option over 60
    characters) made the retry send the whole body again (dogfood,
    2026-11-07 to 12-01). The refusal's own line names a file that holds
    the body, so `2>&1 | tail -1` keeps both, and the retry reads it. A
    body given inline keeps nothing: the decision was stdin's."""
    body = "Which parser should the import use?\n\nThe old one drops `$HOME` lines.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    assert run("add", "question", "--target", "project", "--option", "x" * 61,
               "--body-file", "-", store_dir=tmp_path) == 1
    last, kept = _kept_body(capsys.readouterr().err)
    assert last.startswith("add: nothing was written: option 1 is over 60 characters"), last
    assert kept and kept.read_text(encoding="utf-8") == body, last
    assert store.load(tmp_path) == []
    assert run("add", "question", "--target", "project", "--option", "x" * 60,
               "--body-file", str(kept), store_dir=tmp_path) == 0
    assert store.load(tmp_path)[0].body == body
    capsys.readouterr()

    nid = store.load(tmp_path)[0].id
    assert run("supersede", nid, "--append", "--body", "an answer below", store_dir=tmp_path) == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("a whole new question"))
    assert run("supersede", nid, "--body-file", "-", store_dir=tmp_path) == 1
    last, kept = _kept_body(capsys.readouterr().err)
    assert last.startswith("error: --body replaces the whole text"), last
    assert kept and kept.read_text(encoding="utf-8") == "a whole new question", last

    assert run("add", "question", "--target", "project", "--option", "x" * 61,
               "--body", "inline", store_dir=tmp_path) == 1
    last, kept = _kept_body(capsys.readouterr().err)
    assert last.startswith("add: nothing was written: option 1") and kept is None, last


def test_a_refusal_the_command_prints_keeps_the_body_too(tmp_path, capsys, monkeypatch):
    """A verb that prints its own refusal names the kept body on that line;
    one this file does not mark gets it on the line after. A write that
    landed before a later error keeps nothing: its retry would write the
    entry twice."""
    nid = _add(tmp_path, capsys, "task", "--target", "project", "--body", "the task")
    monkeypatch.setattr("sys.stdin", io.StringIO("a note on it"))
    assert run("supersede", nid, "--append", "--ref", "nosuchtype:x", "--body-file", "-",
               store_dir=tmp_path) == 1
    last, kept = _kept_body(capsys.readouterr().err)
    assert last.startswith("supersede: ") and kept, last
    assert kept.read_text(encoding="utf-8") == "a note on it"

    with monkeypatch.context() as m:
        m.setattr(cli, "_with_kept_body", lambda msg: msg)
        m.setattr("sys.stdin", io.StringIO("a third note on it"))
        assert run("supersede", nid, "--append", "--ref", "nosuchtype:x", "--body-file", "-",
                   store_dir=tmp_path) == 1
        last, kept = _kept_body(capsys.readouterr().err)
        assert last.startswith("symbion: the body read from stdin is kept") and kept, last

    # `add` refuses at exit 2 after reading stdin too, and kept nothing (audit, 2026-12-16)
    for argv, says in ((["add", "bug"], "add: a kind and a target are required"),
                       (["add", "bug", "--kind", "bug", "--target", "project"],
                        "add: KIND or --kind, not both"),
                       (["add", "bug", "--target", "project", "--type", "item", "--name", "x"],
                        "add: --target or --type/--name, not both"),
                       (["add", "--from-json", "rows.json"],
                        "add: --from-json takes no other note flags")):
        monkeypatch.setattr("sys.stdin", io.StringIO(f"the body for {says}"))
        assert run(*argv, "--body-file", "-", store_dir=tmp_path) == 2, argv
        last, kept = _kept_body(capsys.readouterr().err)
        assert last.startswith(says) and kept, last
        assert kept.read_text(encoding="utf-8") == f"the body for {says}"
    with monkeypatch.context() as m:
        m.setattr(cli, "_with_kept_body", lambda msg: msg)
        m.setattr("sys.stdin", io.StringIO("an unmarked exit 2"))
        assert run("add", "bug", "--body-file", "-", store_dir=tmp_path) == 2
        last, kept = _kept_body(capsys.readouterr().err)
        assert last.startswith("symbion: the body read from stdin is kept") and kept, last

    def late(*a, **k):
        raise ValueError("a note after the write failed")
    monkeypatch.setattr(cli, "_name_unknown_ids", late)
    monkeypatch.setattr("sys.stdin", io.StringIO("a second note on it"))
    assert run("supersede", nid, "--append", "--body-file", "-", store_dir=tmp_path) == 1
    last, kept = _kept_body(capsys.readouterr().err)
    assert last == "error: a note after the write failed" and kept is None, last
    assert store.chain_tip(store.load(tmp_path), nid).body.endswith("a second note on it")


@pytest.mark.parametrize("flag", ["--append-file", "--prepend-file"])
def test_a_mode_file_that_reads_nothing_names_its_own_flag(tmp_path, capsys, monkeypatch,
                                                           flag):
    """`supersede ID --append-file -` on empty stdin was refused as
    `--body-file -`, a flag the caller never typed, with a hint to blank the
    body, which an addition cannot do (dogfood, 2026-10-15)."""
    nid = _add(tmp_path, capsys, "task", "--target", "project", "--body", "keep me")
    monkeypatch.setattr("sys.stdin", io.StringIO(" \n"))
    assert run("supersede", nid, flag, "-", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert f"\nsupersede: {flag} -: read nothing but whitespace" in "\n" + err, err
    assert "--body ''" not in err, err
    assert run("supersede", nid, flag, str(tmp_path / "missing.md"), store_dir=tmp_path) == 1
    assert f"\nsupersede: {flag}: " in "\n" + capsys.readouterr().err


@pytest.mark.parametrize("verb", ["resolve", "supersede"])
def test_a_field_the_kind_cannot_hold_is_named_when_a_write_drops_it(tmp_path, capsys,
                                                                    verb):
    """A legacy bug carrying checked/result (a migrated store's) loses them
    from the head on its next write: the store drops what the kind cannot
    hold. Silent, that is text loss; said, the writer can move it into the body."""
    run("add", "bug", "--target", "project", "--body", "b", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    path = store.notes_path(tmp_path)
    path.write_text(path.read_text(encoding="utf-8")
                    .replace('"checked": null', '"checked": "ran it"')
                    .replace('"result": null', '"result": "it failed"'), encoding="utf-8")
    args = ["--body", "fixed"] if verb == "resolve" else ["--add-tag", "x"]
    assert run(verb, nid, *args, store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert out.strip() == nid
    assert "checked, result" in err and "verdict bit" in err
    assert f"its earlier version {_earlier(tmp_path, capsys, nid)} keeps them" in err, err

    capsys.readouterr()
    assert run("supersede", out.strip(), "--add-tag", "y", store_dir=tmp_path) == 0
    assert "keeps them" not in capsys.readouterr().err, "a clean entry says nothing"


def test_a_rename_names_the_rows_that_dropped_a_field(tmp_path, capsys):
    """A sweep supersedes each row it moves, so a legacy row's field its kind
    cannot hold left the head with only the sweep's counts printed
    (reproduced 2026-10-03)."""
    run("add", "decision", "--target", "item:a", "--body", "d", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("add", "decision", "--target", "item:a", "--body", "clean", store_dir=tmp_path)
    path = store.notes_path(tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    lines[0] = lines[0].replace('"checked": null', '"checked": "ran it"')
    path.write_text("".join(lines), encoding="utf-8")
    capsys.readouterr()
    assert run("rename", "a", "b", "--type", "item", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert (f"note: 1 entry dropped checked, a field its kind cannot hold; the old entry "
            f"keeps it: show {_earlier(tmp_path, capsys, nid)} --all --json") in err, err
    capsys.readouterr()
    assert run("rename", "b", "c", "--type", "item", store_dir=tmp_path) == 0
    assert "dropped" not in capsys.readouterr().err, "the moved entries are clean now"


def test_resolve_body_and_add_tag_land_on_the_resolving_row(repo, tmp_path, capsys):
    """A question's answer and an idea's fate are the value of closing them;
    one command, one row. The answer goes below the question: replacing it
    left 111 of 149 adopter resolves without their own claim (2026-09-26).
    `--append` is still accepted, and supersede is the way to replace."""
    for i, extra in enumerate(([], ["--append"])):
        run("add", "--kind", "question", "--type", "item", "--name", f"q{i}",
            "--body", "which?", "--tag", "design", store_dir=tmp_path)
        qid = capsys.readouterr().out.strip()
        assert run("resolve", qid, "--body", "decided: the first", "--add-tag", "adopted",
                   *extra, store_dir=tmp_path) == 0
        capsys.readouterr()
        head, = [h for h in store.heads(store.load(tmp_path)) if h.target.name == f"q{i}"]
        assert (head.status, head.body, head.tags) == \
            ("resolved", "which?\n\ndecided: the first", ("adopted", "design")), extra
    run("add", "--kind", "question", "--type", "item", "--name", "r", "--body", "which?",
        store_dir=tmp_path)
    qid = capsys.readouterr().out.strip()
    assert run("supersede", qid, "--status", "resolved", "--body", "decided",
               store_dir=tmp_path) == 0
    head, = [h for h in store.heads(store.load(tmp_path)) if h.target.name == "r"]
    assert (head.status, head.body) == ("resolved", "decided")


def test_bare_resolve_inherits_body_and_tags(repo, tmp_path, capsys):
    run("add", "--kind", "task", "--type", "item", "--name", "t", "--body", "do it",
        "--tag", "x", store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    assert run("resolve", tid, store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.status, head.body, head.tags) == ("resolved", "do it", ("x",))


def test_resolve_body_file_reads_stdin(repo, tmp_path, capsys, monkeypatch):
    run("add", "--kind", "idea", "--type", "project", "--body", "maybe", store_dir=tmp_path)
    iid = capsys.readouterr().out.strip()
    monkeypatch.setattr("sys.stdin", io.StringIO("retired: no demand\n"))
    assert run("resolve", iid, "--body-file", "-", store_dir=tmp_path) == 0
    assert store.heads(store.load(tmp_path))[0].body == "maybe\n\nretired: no demand\n"


def test_append_adds_to_the_body_on_supersede_and_resolve(repo, tmp_path, capsys,
                                                          monkeypatch):
    """--append turns --body/--body-file into an addition after the current
    body. On resolve it is how a question keeps its question beside the answer."""
    run("add", "--kind", "question", "--type", "item", "--name", "q",
        "--body", "which?\n", store_dir=tmp_path)
    qid = capsys.readouterr().out.strip()
    assert run("supersede", qid, "--append", "--body", "AMENDED: or both?",
               store_dir=tmp_path) == 0
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO("decided: the first\n"))
    assert run("resolve", qid, "--append", "--body-file", "-", store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.status, head.body) == (
        "resolved", "which?\n\nAMENDED: or both?\n\ndecided: the first\n")


@pytest.mark.parametrize("verb", ["supersede", "resolve"])
def test_append_without_a_body_is_refused_by_name(repo, tmp_path, capsys, verb):
    """Bare --append has nothing to add. Refused with the flags that supply
    it, and nothing written -- a no-op resolve would still close the row."""
    run("add", "--kind", "task", "--type", "item", "--name", "t", "--body", "do it",
        store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    assert run(verb, tid, "--append", store_dir=tmp_path) != 0
    assert "--body" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 1


def test_supersede_corrects_a_check_verdict(tmp_path, capsys):
    """`checked` and `result` are what `list` prints and what makes a check
    queryable rather than prose, so a typo in a verdict was permanent in the
    way the body never was -- supersede could rewrite the prose and not the
    finding. Backwards, and store.supersede took **fields all along."""
    run("add", "--kind", "check", "--type", "project", "--body", "ran it",
        "--checked", "the suit", "--result", "412 pased", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()

    assert run("supersede", nid, "--checked", "the suite",
               "--result", "412 passed", store_dir=tmp_path) == 0
    capsys.readouterr()
    head = store.heads(store.load(tmp_path))[0]
    assert (head.checked, head.result) == ("the suite", "412 passed")
    assert head.body == "ran it", "omitting --body still inherits it"


def test_add_tag_fast_path_does_not_swallow_a_verdict(tmp_path, capsys):
    """--add-tag alone routes through api.retag, which carries tags and
    nothing else. Combined with --checked/--result it must fall through to
    the full supersede, or the verdict is dropped while the command prints a
    new id and exits 0 -- a silent empty result wearing a success."""
    run("add", "--kind", "check", "--type", "project", "--body", "b",
        "--checked", "c", "--result", "wrong", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()

    assert run("supersede", nid, "--add-tag", "release", "--result", "right",
               store_dir=tmp_path) == 0
    capsys.readouterr()
    head = store.heads(store.load(tmp_path))[0]
    assert head.result == "right", "the retag fast path swallowed --result"
    assert set(head.tags) == {"release"}, "and the tag still landed"


from symbion import kinds as K

PREREG = ('[kinds]\nprediction = { status = true, verdict = true }\n'
          'task = { status = true }\nnote = {}\n')


def _declare(store_dir, text):
    store.ensure_store(store_dir)
    (store_dir / "symbion.toml").write_text(text)


def test_prepend_puts_a_new_lead_above_the_body_but_never_a_pre_registrations(
        repo, tmp_path, capsys):
    """Correcting a long row's lead took a rebuild by hand: list --json, the
    body to one file, the new lead to another, cat, --body-file - (2026-10-02).
    A pre-registration keeps its registered text on top, so it refuses."""
    _declare(tmp_path, PREREG)
    run("add", "task", "--target", "item:t", "--body", "STILL BROKEN\n\ntables",
        store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    assert run("supersede", tid, "--prepend", "--body", "FIXED", store_dir=tmp_path) == 0
    assert store.heads(store.load(tmp_path))[0].body == "FIXED\n\nSTILL BROKEN\n\ntables"
    assert run("supersede", tid, "--prepend", "--append", "--body", "x",
               store_dir=tmp_path) != 0
    capsys.readouterr()
    run("add", "prediction", "--target", "item:p", "--checked", "run x", "--body", "x rises",
        store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    assert run("supersede", pid, "--prepend", "--body", "lead", store_dir=tmp_path) == 1
    assert "pre-registration" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 3, "the task's two versions and the prediction"


def test_replace_swaps_a_span_that_occurs_once_and_keeps_the_rest(repo, tmp_path, capsys):
    """Changing one phrase took `show --json`, a script and `--body-file`
    (dogfood, 2026-11-04). `--replace OLD NEW` swaps a span that occurs
    exactly once, pairs in order, beside `--add-tag` in one row."""
    run("add", "task", "--target", "item:t", "--body", "see `a.py:105`\n\nthen b, then c",
        store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    assert run("supersede", tid, "--replace", "a.py:105", "a.py:120", "--replace", "then c",
               "then d", "--add-tag", "moved", store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.body, set(head.tags)) == ("see `a.py:120`\n\nthen b, then d", {"moved"})
    for pair, why in ((["then", "x"], "occurs more than once"), (["gone", "x"], "is not in"),
                      (["", "x"], "is empty")):
        capsys.readouterr()
        assert run("supersede", tid, "--replace", *pair, store_dir=tmp_path) == 1, pair
        assert why in capsys.readouterr().err
    assert run("supersede", tid, "--append", "--replace", "b,", "B,", store_dir=tmp_path) != 0
    assert len(store.load(tmp_path)) == 2, "one edit, and no refused one written"
    # An earlier version's id edits the tip, read under the lock, as --append does.
    store.supersede(tmp_path, _earlier(tmp_path, capsys, tid), author="x",
                    replace_body=[("then b", "then B")])
    assert store.heads(store.load(tmp_path))[0].body == "see `a.py:120`\n\nthen B, then d"
    # The new text's cites are checked as a body's are (audit #32, 2026-11-08).
    capsys.readouterr()
    assert run("supersede", tid, "--replace", "then d", "then 20990101-000000-000000-abc",
               store_dir=tmp_path) == 0
    assert "note: no entry in this store matches 20990101-000000-000000-abc" in \
        capsys.readouterr().err
    assert run("supersede", tid, "--replace", "then 20990101-000000-000000-abc", "then d",
               store_dir=tmp_path) == 0


def test_replace_reaches_checked_or_result_when_the_text_sits_there(tmp_path, capsys):
    """Text in checked or result answered "is not in ID's body" (dogfood,
    2026-11-09 and 11-10), then named the flag, and replaces kept coming for
    text that sat in a result (2026-12-11). A replace
    whose text is not in the body, and occurs once in checked or result,
    swaps it there. One that --checked or --result also sets, or text in
    both fields, refuses and names why."""
    run("add", "check", "--target", "item:t", "--checked", "pytest -q", "--result",
        "5 passed", "--body", "a run", store_dir=tmp_path)
    cid = capsys.readouterr().out.strip()
    assert run("supersede", cid, "--replace", "5 passed", "6 passed", store_dir=tmp_path) == 0
    assert run("supersede", cid, "--replace", "pytest -q", "pytest -x", store_dir=tmp_path) == 0
    n = store.chain_tip(store.load(tmp_path), cid)
    assert (n.body, n.checked, n.result) == ("a run", "pytest -x", "6 passed")
    capsys.readouterr()
    assert run("supersede", cid, "--replace", "6 passed", "7", "--result", "8",
               store_dir=tmp_path) == 1
    assert f"is in {cid[-10:]}'s result, which --result also sets" in capsys.readouterr().err
    run("add", "check", "--target", "item:t", "--checked", "run 3", "--result", "3 of 3",
        "--body", "b run", store_dir=tmp_path)
    both = capsys.readouterr().out.strip()
    assert run("supersede", both, "--replace", "3", "4", store_dir=tmp_path) == 1
    assert "is in more than one of" in capsys.readouterr().err


def test_replace_keeps_a_pre_registrations_registered_text(repo, tmp_path, capsys):
    run("add", "prediction", "--target", "item:p", "--checked", "run x",
        "--body", "x rises by 3", store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    run("commit", store_dir=tmp_path)
    capsys.readouterr()
    assert run("supersede", pid, "--replace", "rises", "falls", store_dir=tmp_path) == 1
    assert "pre-registration" in capsys.readouterr().err
    # its registered run too, now that a replace reaches checked (2026-12-11)
    assert run("supersede", pid, "--replace", "run x", "run y", store_dir=tmp_path) == 1
    assert "--checked names its registered run" in capsys.readouterr().err


def test_a_pre_registrations_registered_text_and_run_take_no_rewrite(repo, tmp_path, capsys):
    """`--prepend` refused, but `--body` replaced a committed prediction's
    text at exit 0, and `show` printed `registered at <sha>:` above the new
    text (2026-10-13). The registered text and run stay as written; a body
    that keeps the text as its prefix, as the GUI's dialog sends, still goes."""
    run("add", "prediction", "--target", "item:p", "--checked", "run x", "--body", "x rises",
        store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    run("commit", store_dir=tmp_path)
    for flags in (["--body", "x falls"], ["--checked", "run y"]):
        capsys.readouterr()
        assert run("supersede", pid, *flags, store_dir=tmp_path) == 1, flags
        assert "pre-registration" in capsys.readouterr().err
    assert run("supersede", pid, "--body", "x rises\n\nlater: y too", "--checked", "run x",
               store_dir=tmp_path) == 0
    assert run("supersede", pid, "--append", "--body", "and z", store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.body, head.checked) == ("x rises\n\nlater: y too\n\nand z", "run x")


def test_a_pre_registrations_uncommitted_amendment_takes_a_rewrite(repo, tmp_path, capsys):
    """An amendment git has not seen is a draft: a placeholder left in an
    uncommitted `--append` took a second append to patch, since `--body`
    had to keep the whole tip (2026-10-15). The registered text and each
    committed amendment still stay as written."""
    def add(name, body):
        capsys.readouterr()
        run("add", "prediction", "--target", f"item:{name}", "--checked", "run",
            "--body", body, store_dir=tmp_path)
        return capsys.readouterr().out.strip()
    p = add("p", "x rises")
    run("supersede", p, "--append", "--body", "seen: y", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)
    q = add("q", "q holds")                       # nothing of it committed
    for rid in (p, q):
        run("supersede", rid, "--append", "--body", "n = TODO", store_dir=tmp_path)
    capsys.readouterr()
    for rid, body in ((p, "x rises\n\nn = 40"), (p, "x rises\n\nseen: z\n\nn = 40"),
                      (q, "q fails\n\nn = 40")):
        assert run("supersede", rid, "--body", body, store_dir=tmp_path) == 1, body
        err = capsys.readouterr().err
        assert "a body may change only text added since" in err
        # Only q is wholly uncommitted, and read as editable (dogfood, 2026-10-31).
        assert ("None of it is committed: `symbion undo " in err) == (rid == q), err
    for rid, body in ((p, "x rises\n\nseen: y\n\nn = 40"), (q, "q holds\n\nn = 40")):
        assert run("supersede", rid, "--body", body, store_dir=tmp_path) == 0
        assert store.chain_tip(store.load(tmp_path), rid).body == body


def test_a_fresh_pre_registrations_checked_refusal_names_undo(repo, tmp_path, capsys):
    """`supersede --checked` on a pre-registration refused and named no way back
    (dogfood, 2026-11-08). Uncommitted, the refusal names
    undo, and undo works; committed, undo cannot reach it and goes unnamed."""
    run("add", "prediction", "--target", "item:p", "--body", "x rises", "--checked", "run w",
        store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    assert run("supersede", pid, "--checked", "run x", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert (f"None of it is committed: `symbion undo {pid[-10:]}` takes back its last write "
            f"if no other write or commit came since, then add it anew") in err, err
    assert run("undo", pid[-10:], store_dir=tmp_path) == 0
    capsys.readouterr()
    run("add", "prediction", "--target", "item:q", "--body", "y rises", "--checked", "run w",
        store_dir=tmp_path)
    qid = capsys.readouterr().out.strip()
    run("commit", store_dir=tmp_path)
    capsys.readouterr()
    assert run("supersede", qid, "--checked", "run y", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "stays as written" in err and "symbion undo" not in err, err


def test_an_add_with_no_body_is_refused(repo, tmp_path, capsys):
    """A stray `add` with no --body wrote an empty entry, the next write put
    it out of undo's reach, and a note saying so went where the caller's
    `2>/dev/null` sent it (dogfood, 2026-10-31 and 2026-11-10). Both
    directions: a run's record and an arc's box may still go bodiless."""
    for body in ([], ["--body", " "]):
        assert run("add", "bug", "--target", "project", *body, store_dir=tmp_path) == 1
        assert "nothing was written: no body: give --body" in capsys.readouterr().err
    assert store.load(tmp_path) == []
    run("arc", "create", "--name", "a", "--scope", "item", store_dir=tmp_path)
    for argv in (["check", "--target", "project", "--checked", "ran x", "--result", "ok"],
                 ["measurement", "--target", "project", "--measure", "n=1"],
                 ["task", "--target", "item:box", "--arc-id", "a"]):
        assert run("add", *argv, store_dir=tmp_path) == 0, argv


def test_an_edit_that_empties_a_body_is_refused(repo, tmp_path, capsys):
    """`supersede --body ""`, or a `--body "$X"` with X unset, emptied an
    entry at exit 0 where `add` refuses one (2026-11-11). A run's record may
    still go bodiless, and an entry already bodiless takes other edits."""
    nid = _add(tmp_path, capsys, "note", "--target", "project", "--body", "kept")
    for edit in (["--body", ""], ["--body", " "], ["--replace", "kept", ""]):
        assert run("supersede", nid, *edit, store_dir=tmp_path) == 1, edit
        assert "no body: this edit would leave" in capsys.readouterr().err
    assert [n.body for n in store.load(tmp_path)] == ["kept"]
    cid = _add(tmp_path, capsys, "check", "--target", "project", "--checked", "ran x",
               "--result", "ok", "--body", "why")
    assert run("supersede", cid, "--body", "", store_dir=tmp_path) == 0
    store.add(tmp_path, kind="note", target={"type": "project", "name": None}, body="",
              author="user")                   # a row from before add refused one
    old = [n.id for n in store.load(tmp_path) if n.kind == "note" and not n.body][0]
    assert run("supersede", old, "--add-tag", "x", "--body", "", store_dir=tmp_path) == 0


def test_a_fresh_store_keeps_a_predictions_registered_text(repo, tmp_path, capsys):
    """A cold-start store had no status + verdict kind. Asked to write its
    expected counts down before a run, an agent filed a `note` and appended
    the result before the first commit, which rewrote the row in place: the
    store could no longer show the prediction came first (2026-10-09). The
    defaults carry `prediction`, and an edit keeps its registered text."""
    run("add", "prediction", "--target", "item:p", "--checked", "run x",
        "--body", "x rises", store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    assert run("supersede", pid, "--append", "--body", "x rose", store_dir=tmp_path) == 0
    rows = {n.id: n for n in store.load(tmp_path)}
    assert rows[rows[pid].supersedes].body == "x rises" and len(rows) == 2, \
        "a prediction keeps its registered text"
    assert store.read_status(rows[pid]) == "open", "a pre-registration: status and verdict"


def test_add_kind_choices_come_from_the_table_and_the_error_names_it(tmp_path, capsys):
    _declare(tmp_path, '[kinds]\nanomaly = { status = true }\n')
    assert run("add", "--kind", "anomaly", "--type", "project", "--body", "stub", store_dir=tmp_path) == 0
    capsys.readouterr()
    rc = run("add", "--kind", "bug", "--type", "project", "--body", "stub", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert rc == 2 and "invalid kind 'bug'" in err and "anomaly" in err and "[kinds]" in err
    # The skill names the defaults: the store's kind with the same bits comes
    # before the table edit (dogfood, 2026-11-09).
    assert "'bug' is a default kind, with the bits of this store's anomaly: use that, or" in err
    # A default the table lacks names the line to paste: an older table has
    # no `prediction`.
    assert run("add", "prediction", "--target", "item:p", "--body", "stub", store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "add under [kinds]" in err and "prediction = { status = true, verdict = true" in err
    assert "'prediction' is a default kind: to use it here" in err, err


_VOCAB = '[kinds]\nanomaly = { status = true }\nnote = {}\n[catalogs]\nfile = "echo a.py"\n'


def test_a_bare_value_set_flag_names_its_values(tmp_path, capsys):
    """argparse's "expected one argument" named the flag but not what it
    takes; `add --type` bare is how a human asks what the types are
    (2026-09-24). One case per way a flag holds its set: config-extended
    through `type=` (kind, type) and static through `choices=` (status).
    --name holds no set and keeps the stock message."""
    _declare(tmp_path, _VOCAB)
    for argv, legal in ((["add", "--type"], "arc, commit, doc, file, item, project"),
                        (["add", "--kind"], "anomaly, note"),
                        (["list", "--status"], "open, resolved, all")):
        assert run(*argv, store_dir=tmp_path) == 2
        assert capsys.readouterr().err.endswith(
            f"argument {argv[-1]}: expected one argument (choose from {legal})\n")
    assert run("add", "--name", store_dir=tmp_path) == 2
    assert capsys.readouterr().err.endswith("argument --name: expected one argument\n")


def test_an_unknown_flag_names_the_subcommand_and_its_usage(tmp_path, capsys):
    """argparse reported a subcommand's leftover arguments from the top-level
    parser, whose usage lists the subcommands and none of their flags, so an
    agent could not see what the typed command takes (2026-09-23..26). One
    case per depth: a verb, and a verb under `arc`."""
    for argv, prog, flag in ((["add", "--kind", "bug", "--bogus"], "symbion add", "--kind"),
                             (["resolve", "x", "--bogus"], "symbion resolve", "--body"),
                             (["arc", "create", "--name", "x", "--scope", "item", "--bogus"],
                              "symbion arc create", "--desc")):
        assert run(*argv, store_dir=tmp_path) == 2
        err = capsys.readouterr().err
        assert err.startswith(f"usage: {prog} ") and flag in err
        assert f"{prog}: error: unrecognized arguments: " in err


def test_add_without_kind_or_type_names_both_sets(tmp_path, capsys):
    _declare(tmp_path, _VOCAB)
    assert run("add", "--body", "x", store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "kinds: anomaly, note" in err and "types: arc, commit, doc, file, item, project" in err
    assert store.load(tmp_path) == []


def test_from_json_unknown_target_type_names_the_types(tmp_path, capsys):
    """Its siblings -- unknown kind, unknown ref type -- already named the set."""
    _declare(tmp_path, _VOCAB)
    p = tmp_path / "entries.jsonl"
    p.write_text('{"kind": "note", "target": {"type": "fiel", "name": "a.py"}}\n')
    assert run("add", "--from-json", str(p), store_dir=tmp_path) == 1
    assert ("unknown target type 'fiel' (choose from arc, commit, doc, file, item, project)"
            in capsys.readouterr().err)


@pytest.mark.parametrize("argv, what", [
    (["add", "task", "--target", "item:x", "--ref", "check:1"], "ref"),
    (["add", "task", "--target", "check:1"], "target"),
    (["add", "--from-json", "{rows}"], "target"),
])
def test_a_kind_typed_as_a_type_is_told_rows_join_through_objects(tmp_path, capsys, argv, what):
    """`--ref check:<id>` meant a row, and the refusal named only the
    types (dogfood, 2026-09-30)."""
    p = tmp_path / "entries.jsonl"
    p.write_text('{"kind": "note", "target": {"type": "check", "name": "1"}}\n')
    assert run(*[a.format(rows=p) for a in argv], store_dir=tmp_path) in (1, 2)
    assert (f"'check' is a kind: a {what} names an object, never an entry. Give this entry "
            f"that entry's target, and cite its id in the body") in capsys.readouterr().err
    assert store.load(tmp_path) == []


@pytest.mark.parametrize("argv", [
    ["add", "idea", "--target", "item:x", "--ref", "item:20261002-120000-123456-abc", "--body", "stub"],
    ["add", "idea", "--target", "item:123456-abc", "--body", "stub"],
    ["add", "idea", "--target", "item:x", "--ref", "item:…120000-123456-abc", "--body", "stub"],
])
def test_an_item_named_like_a_row_id_is_refused(tmp_path, capsys, argv):
    """`--ref item:<row id>` meant "see this row" and stored a new item by
    that name at exit 0, three times in one session (2026-10-02)."""
    assert run(*argv, store_dir=tmp_path) == 1
    assert ("has the shape of an entry id: an item names an object, never an entry. Give this "
            "entry that entry's target, and cite its id in the body") in capsys.readouterr().err
    assert store.load(tmp_path) == []
    assert run("add", "idea", "--target", "item:build 123456", "--body", "stub", store_dir=tmp_path) == 0


@pytest.mark.parametrize("argv", [
    ["add", "note", "--target", "commit:--output=x", "--body", "stub"],
    ["add", "note", "--target", "item:x", "--ref", "commit:-p", "--body", "stub"],
])
def test_a_commit_name_that_reads_as_an_option_is_refused(tmp_path, capsys, argv):
    """A commit name reaches git among its arguments; `--output=PATH` was
    stored at exit 0, and every later `list` wrote the log to PATH."""
    assert run(*argv, store_dir=tmp_path) == 1
    assert "starts with '-', which git reads as an option" in capsys.readouterr().err
    assert store.load(tmp_path) == []
    assert run("add", "note", "--target", "item:--json flag", "--body", "stub", store_dir=tmp_path) == 0


def test_show_is_list_id(tmp_path, capsys):
    """Agents typed `symbion show <id>` from CLI habit and read the
    invalid-choice error as "no such command"."""
    store.ensure_store(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "b", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("list", "--id", nid, "--json", store_dir=tmp_path) == 0
    want = capsys.readouterr().out
    assert json.loads(want)[0]["id"] == nid
    assert run("show", nid, "--json", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == want
    # The flag first, as agents type it, read as `list --id --json ID`: a
    # usage error (2026-10-09).
    assert run("show", "--json", nid, store_dir=tmp_path) == 0
    assert capsys.readouterr().out == want
    assert run("show", "nope", store_dir=tmp_path) == 1
    capsys.readouterr()
    # a list filter read the row away: `no note found` for a row that exists
    assert run("show", nid, "--grep", "zzz", store_dir=tmp_path) == 2
    assert "symbion show: error: unrecognized arguments: --grep zzz" in capsys.readouterr().err
    # a flag's prefix: show's parser took it, the rewrite did not, and the
    # run said it was a bug in symbion (audit, 2026-11-12)
    for flag in (["--js"], ["--fu"], ["--al"], ["--las", "1"]):
        assert run("show", nid, *flag, store_dir=tmp_path) == 2, flag
        err = capsys.readouterr().err
        assert f"unrecognized arguments: {flag[0]}" in err and "bug" not in err, err
    # list's --full, typed from habit, exited 2 (a trial, 2026-10-26)
    assert run("show", nid, "--full", "--json", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == want
    assert run("show", "-h", store_dir=tmp_path) == 0, "was `list --id -h`: an error"
    assert capsys.readouterr().out.startswith(
        "usage: symbion show [-h] [--json] [--all] [--full] [--last N] id [id ...]")


def test_show_takes_several_ids(tmp_path, capsys):
    """`show A B` failed with `symbion list: error: unrecognized arguments: B`
    and printed the usage of a verb the caller never typed."""
    store.ensure_store(tmp_path)
    ids = []
    for body in ("a", "b", "c"):
        run("add", "--kind", "note", "--type", "project", "--body", body, store_dir=tmp_path)
        ids.append(capsys.readouterr().out.strip())
    # in the order given: a script pairs its arguments with the rows (2026-10-14)
    for want in ([ids[0], ids[2]], [ids[2], ids[0]]):
        assert run("show", *(i[-10:] for i in want), "--json", store_dir=tmp_path) == 0
        assert [r["id"] for r in json.loads(capsys.readouterr().out)] == want
        assert run("show", *want, store_dir=tmp_path) == 0
        out = capsys.readouterr().out
        assert out.index(want[0]) < out.index(want[1]), out
    assert run("show", ids[0], "nope", store_dir=tmp_path) == 1
    out, err = capsys.readouterr()
    assert "no entry found: nope" in err and "list" not in err.split("(")[0]
    # The rows that exist print beside the miss: one typo hid them all (2026-11-06).
    assert ids[0] in out, out
    assert run("show", ids[2], "nope", ids[0], "--json", store_dir=tmp_path) == 1
    out, err = capsys.readouterr()
    assert [r["id"] for r in json.loads(out)] == [ids[2], ids[0]]
    assert "no entry found: nope" in err


def test_show_names_who_added_each_amendment_and_when(tmp_path, capsys, tty):
    """A user's reply appended to an agent's row read, in `show`, as the
    agent's own text: only a serve page marked the seam, so the agent signed
    each paragraph by hand (2026-10-10)."""
    store.ensure_store(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--author", "claude",
        "--body", "human decides", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("supersede", nid, "--append", "--body", "keep it", "--author", "ada", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("supersede", nid, "--prepend", "--body", "settled", "--author", "claude",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    want = ["settled", "-- claude added the above, T --", "human decides",
            "-- ada added below, T --", "keep it"]
    stamp = re.compile(r", \d{4}-\d\d-\d\d \S+ --$")
    assert run("show", nid, store_dir=tmp_path) == 0
    body = capsys.readouterr().out.splitlines()[2:]
    assert [stamp.sub(", T --", ln) for ln in body] == [f"    {w}" for w in want]
    tty()
    assert run("show", nid, store_dir=tmp_path) == 0
    lines = [stamp.sub(", T --", ln.strip()) for ln in _screen(capsys.readouterr().out)]
    assert [ln for ln in lines if ln in want] == want, lines


def test_show_last_keeps_the_first_text_and_the_newest_amendments(tmp_path, capsys, tty):
    """`show` on an entry with many amendments buried its claim and its
    latest state (dogfood, 2026-11-04). `--last N` keeps the first text and the
    newest N amendments, and the line between them counts the rest."""
    store.ensure_store(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--author", "claude",
        "--body", "the claim", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    for who, text in (("ada", "first finding"), ("claude", "second finding"),
                      ("human", "third finding")):
        run("supersede", nid, "--append", "--body", text, "--author", who, store_dir=tmp_path)
        nid = capsys.readouterr().out.strip()
    stamp = re.compile(r", \d{4}-\d\d-\d\d \S+ --$")

    def body(*argv):
        assert run("show", *argv, store_dir=tmp_path) == 0
        return [stamp.sub(", T --", ln.strip()) for ln in capsys.readouterr().out.splitlines()[2:]]
    hid = "amendments not shown (show without --last prints all)"
    assert body(nid, "--last", "1") == body("--last", "1", nid) == body(nid, "--last=1") == [
        "the claim", f"-- 2 {hid}; human added below, T --", "third finding"]
    assert body(nid, "--last", "0") == ["the claim", f"-- 3 {hid} --"]
    two = body(nid, "--last", "2")      # one hidden: a cut of one read as none (audit, 2026-11-12)
    assert two[:2] == ["the claim", "-- 1 amendment not shown (show without --last prints all); "
                                    "claude added below, T --"] and "first finding" not in two, two
    assert body(nid, "--last", "3") == body(nid, "--last", "9") == body(nid)
    tty()
    assert run("show", nid, "--last", "1", store_dir=tmp_path) == 0
    screen = " ".join(ln.strip() for ln in _screen(capsys.readouterr().out))
    assert "the claim" in screen and "third finding" in screen and "second finding" not in screen
    assert f"2 {hid}" in screen, screen


def test_last_without_a_full_body_is_refused(tmp_path, capsys):
    """A cut no output can show must not pass for one that ran."""
    store.ensure_store(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    for argv in (["list", "--last", "1"], ["show", nid, "--json", "--last", "1"]):
        assert run(*argv, store_dir=tmp_path) == 2, argv
        assert "--last" in capsys.readouterr().err, argv
    assert run("show", nid, "--last", "-1", store_dir=tmp_path) == 2


def test_a_unique_id_tail_stands_for_the_id_on_every_verb_that_takes_one(tmp_store, tmp_path, capsys):
    """A short tail is what gets cited (`a1b`, `…123456-a1b`), and `show a1b` read
    `no note found` (measured 2026-09-24: 17 comment lines in one adopter's
    tree cited ids no verb could follow). A tail on a `-` boundary expands
    when exactly one id ends in it; a shared tail lists every candidate and
    writes nothing."""
    a = store.add(tmp_path, id="20260101-000000-000001-abc", kind="task",
                  target={"type": "item", "name": "x"}, body="first abc", status="open")
    store.add(tmp_path, id="20260101-000000-000002-abc", kind="task",
              target={"type": "item", "name": "y"}, body="second abc", status="open")
    c = store.add(tmp_path, id="20260101-000000-000003-def", kind="task",
                  target={"type": "item", "name": "z"}, body="only def", status="open")

    for tail in ("def", "000003-def", "…def", "...def", c.id):
        assert run("show", tail, "--json", store_dir=tmp_path) == 0, tail
        assert [r["id"] for r in json.loads(capsys.readouterr().out)] == [c.id], tail
    # As symbion prints a tail ("rows end in -abc"), and past a `--`: `show
    # -def` printed nothing and exited 0 (the user, 2026-10-09).
    for argv in (["-def"], ["-000003-def"], ["--", "def"], ["--", "-def"]):
        assert run("show", *argv, "--json", store_dir=tmp_path) == 0, argv
        assert [r["id"] for r in json.loads(capsys.readouterr().out)] == [c.id], argv
    assert run("list", "--id", "000001-abc", "--json", store_dir=tmp_path) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)] == [a.id]
    assert run("show", "ef", store_dir=tmp_path) == 1, "a tail ends on a `-` boundary"
    assert "no entry found: ef" in capsys.readouterr().err

    assert run("resolve", "abc", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert err.splitlines()[0] == "ambiguous id 'abc': 2 entries end in -abc; give more of it", err
    assert "20260101-000000-000001-abc" in err and "second abc" in err
    assert len(store.load(tmp_path)) == 3, "an ambiguous tail writes nothing"

    assert run("resolve", "def", store_dir=tmp_path) == 0
    assert run("supersede", "000001-abc", "--body", "b2", store_dir=tmp_path) == 0
    heads = {n.target.name: n for n in store.heads(store.load(tmp_path))}
    assert heads["z"].status == "resolved" and heads["x"].body == "b2"


def test_reconcile_json_is_the_report_alone_on_stdout(tmp_path, capsys):
    """SKILL.md documented `arc reconcile --json` for 20 days before the flag
    existed. stdout must still parse when a write runs: the applied line goes
    to stderr."""
    aid = _seeded_reconcile_arc(tmp_path)
    capsys.readouterr()
    assert run("arc", "reconcile", aid, "--json", "--resolve-stale", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    rows = json.loads(out)
    assert {(r["target_name"], r["status"]) for r in rows} == \
        {("live1", "live"), ("stale1", "stale")}
    assert set(rows[0]) == {"id", "target_type", "target_name", "status",
                            "suggestion", "needs_result"}
    assert "applied: 0 re-targeted and 0 re-pointed (renamed, whole store), " \
        "1 resolved (stale)" in err


def test_the_arc_flag_takes_both_spellings_on_every_verb(tmp_path, capsys):
    """add and supersede spelled it --arc-id and list spelled it --arc, so
    `list --arc-id` was refused as unrecognized (2026-09-24). add's --arc
    worked only as argparse's prefix abbreviation of --arc-id."""
    store.ensure_store(tmp_path)
    run("arc", "create", "--name", "A", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    # --arc is also argparse's abbreviation of --arc-id: each verb takes --arc-id itself
    assert run("add", "--kind", "task", "--type", "item", "--name", "x", "--arc", aid, "--body", "stub",
               store_dir=tmp_path) == 0
    assert run("add", "--kind", "task", "--type", "item", "--name", "z", "--arc-id", aid,
               "--body", "stub", store_dir=tmp_path) == 0
    run("add", "--kind", "task", "--type", "item", "--name", "y", "--body", "stub", store_dir=tmp_path)
    other = capsys.readouterr().out.split()[-1]
    assert run("supersede", other, "--arc-id", aid, store_dir=tmp_path) == 0
    capsys.readouterr()
    for flag in ("--arc", "--arc-id"):
        assert run("list", flag, aid, "--json", store_dir=tmp_path) == 0
        assert {r["target"]["name"] for r in json.loads(capsys.readouterr().out)} == {"x", "y", "z"}


def test_context_refuses_an_unknown_target_type(tmp_path, capsys):
    """`context --target fiel:a.py` printed "0 notes" and exited 0: a typo read
    as a clean target. test_context_names_its_count_and_what_it_is_for holds
    the other direction, a known type with no notes."""
    _declare(tmp_path, _VOCAB)
    assert run("context", "--target", "fiel:a.py", store_dir=tmp_path) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert "invalid type 'fiel' (choose from arc, commit, doc, file, item, project)" in err
    assert run("context", "--target", "file:a.py", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == "0 entries for file:a.py\n"


def test_list_kind_filters_on_a_declared_label(tmp_path, capsys):
    _declare(tmp_path, '[kinds]\nanomaly = { status = true }\nnote = {}\n')
    run("add", "--kind", "anomaly", "--type", "project", "--body", "stub", store_dir=tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--kind", "anomaly", "--json", store_dir=tmp_path) == 0
    assert [r["kind"] for r in json.loads(capsys.readouterr().out)] == ["anomaly"]


def test_resolve_result_closes_a_prediction_and_its_absence_is_refused(tmp_path, capsys):
    _declare(tmp_path, PREREG)
    run("add", "--kind", "prediction", "--type", "project", "--checked", "the sweep",
        "--body", "falsified if the control shows it", store_dir=tmp_path)
    pid = capsys.readouterr().out.strip()
    assert run("resolve", pid, store_dir=tmp_path) == 1
    assert "--result" in capsys.readouterr().err
    assert store.read_status(store.heads(store.load(tmp_path))[0]) == "open"
    assert run("resolve", pid, "--result", "HELD", store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.status, head.result) == ("resolved", "HELD")


def test_a_new_tag_near_an_existing_one_names_it(tmp_path, capsys):
    """Near-duplicate tags split one subject silently: `list --tag
    flaky-test` missed 5 rows tagged `flaky-tests` (measured 2026-09-26:
    such pairs in two adopter stores). A write that brings a tag no other
    head carries names the existing tag it nearly is: case, `_`/`-`, a
    trailing s."""
    for i in range(2):
        run("add", "--kind", "note", "--type", "item", "--name", "a", "--tag", "flaky-test",
            "--body", f"b{i}", store_dir=tmp_path)
    capsys.readouterr()

    def err(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        return _sans_pending(capsys.readouterr().err)

    want = ("note: new tag 'flaky-tests'; this store has 'flaky-test' (2): if they mean "
            "the same, reuse it\n")
    assert err("add", "--kind", "note", "--type", "item", "--name", "b",
               "--tag", "flaky-tests", "--body", "b") == want
    assert "this store has 'flaky-test' (2)" in err(
        "add", "--kind", "note", "--type", "item", "--name", "c", "--tag", "Flaky_Test",
        "--body", "c")
    assert err("add", "--kind", "note", "--type", "item", "--name", "d",
               "--tag", "flaky-test", "--tag", "unrelated", "--body", "d") == ""
    nid = store.heads(store.load(tmp_path))[0].id
    assert "new tag 'flaky-tests'" not in err("supersede", nid, "--add-tag", "flaky-tests"), \
        "a tag another head carries is not new"
    assert "new tag 'FLAKY-TEST'" in err("supersede", nid, "--add-tag", "FLAKY-TEST")


def test_list_json_names_the_matches_it_hides_on_stderr(tmp_path, capsys):
    """A body that replaced a claim left `list --grep <claim> --json` at
    `[]`, exit 0, empty stderr, while the text form said `+1 superseded
    (--all)` (measured 2026-09-26: 111 of 149 adopter resolves dropped the
    claim's words from the head). stdout stays the bare array."""
    run("add", "--kind", "question", "--type", "item", "--name", "x",
        "--body", "should alpha run?", store_dir=tmp_path)
    qid = capsys.readouterr().out.strip()
    run("supersede", qid, "--status", "resolved", "--body", "answered: no", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--grep", "alpha", "--json", store_dir=tmp_path) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == [] and \
        out.err == "note: not in this array: 1 entry matches only in an older version (--all)\n", out.err
    run("list", "--grep", "answered", "--json", store_dir=tmp_path)
    assert capsys.readouterr().err == "", "nothing hidden, nothing said"
    run("list", "--json", store_dir=tmp_path)
    assert capsys.readouterr().err == "", "an unfiltered array is heads by contract"
    run("list", "--grep", "alpha", "--all", "--json", store_dir=tmp_path)
    out = capsys.readouterr()
    assert len(json.loads(out.out)) == 1 and out.err == "", "--all hides nothing"
    run("add", "--kind", "note", "--type", "item", "--name", "y", "--tag", "t", "--body", "stub",
        store_dir=tmp_path)
    run("supersede", capsys.readouterr().out.strip(), "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--tag", "t", "--json", store_dir=tmp_path)
    out = capsys.readouterr()
    assert len(json.loads(out.out)) == 1 and out.err == "", "its head is in the array"


def test_a_null_word_is_not_a_verdict(tmp_path, capsys):
    """`resolve --result None` closed a pre-registration with the string
    "None" as its verdict, and open predictions registered with `--result
    None` (measured 2026-09-26: 3 of 11 in one adopter store) would pass the
    guard on a bare `resolve`. The words are refused; an inherited one is
    dropped on the next supersede, as any field a row cannot hold is."""
    _declare(tmp_path, PREREG)
    for flag, word in (("--result", "None"), ("--checked", "null")):
        argv = ["add", "--kind", "prediction", "--type", "project", flag, word]
        argv += ["--checked", "c"] if flag == "--result" else []
        assert run(*argv, store_dir=tmp_path) == 1
        assert "omit the flag" in capsys.readouterr().err
    assert store.load(tmp_path) == []
    legacy = store.note_from_dict({"id": store.new_id(), "kind": "prediction",
                                   "created_at": "2026-09-01T00:00:00Z", "status": "open",
                                   "target": {"type": "project", "name": None},
                                   "checked": "c", "result": "None"},
                                  kinds=K.read_kinds(tmp_path))
    store._append_note_unlocked(tmp_path, legacy)
    assert run("resolve", legacy.id, store_dir=tmp_path) == 1, "None is no verdict"
    assert "--result" in capsys.readouterr().err
    assert run("supersede", legacy.id, "--append", "--body", "amended", store_dir=tmp_path) == 0
    head = store.heads(store.load(tmp_path))[0]
    assert (head.status, head.result, head.checked) == ("open", None, "c")


def test_resolve_help_names_no_label(tmp_path, capsys):
    parser = cli._build_parser(frozenset(), frozenset(), frozenset(), tmp_path, K.DEFAULT_KINDS)
    with pytest.raises(SystemExit):
        parser.parse_args(["resolve", "--help"])
    out = capsys.readouterr().out
    assert "open entry" in out and "bug/task" not in out
    # what it closes, in any words: --body's help names question and idea on purpose
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    resolve = sub.choices["resolve"]
    (id_help,) = [a.help or "" for a in resolve._actions if a.dest == "id"]
    said = f"{resolve.description or ''} {id_help}"
    assert not [k for k in K.DEFAULT_KINDS if re.search(rf"\b{k}\b", said)], said


@pytest.mark.parametrize("argv, names", [
    ([], ["summary", "show ID", "commit"]),
    (["arc"], ["todo", "create"]),
])
def test_a_bare_verb_prints_its_help_not_an_internal_name(tmp_path, capsys, argv, names):
    """Bare `symbion` said `the following arguments are required: cmd`: the
    parser's own field name, and no way forward."""
    assert run(*argv, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "required" not in err and all(n in err for n in names), err


@pytest.mark.parametrize("alias, status", [("--open", "open"), ("--resolved", "resolved"),
                                           ("--closed", "resolved")])
def test_list_takes_an_obvious_status_flag_as_the_status(alias, status, tmp_path, capsys):
    """`list --open` was the guess agents made most, in three projects (field,
    2026-09-21..29); the hint answered it, and the next call was the same list.
    It reads as `--status open` now, and its two opposites as `resolved`."""
    run("add", "task", "--target", "item:a", "--body", "stays open", store_dir=tmp_path)
    run("add", "task", "--target", "item:b", "--body", "gets done", store_dir=tmp_path)
    done = capsys.readouterr().out.split()[-1]
    run("resolve", done, store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--status", status, "--json", store_dir=tmp_path)
    want = capsys.readouterr().out
    assert len(json.loads(want)) == 1
    assert run("list", alias, "--json", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == want


@pytest.mark.parametrize("guess, form", [
    (["search", "drawer", "design"], ["list", "--grep", "drawer design"]),
    (["search", "drawer", "--full"], ["list", "--grep", "drawer", "--full"]),
    (["list", "--search", "drawer"], ["list", "--grep", "drawer"]),
    (["list", "--text", "drawer"], ["list", "--grep", "drawer"]),
    (["list", "--body", "drawer"], ["list", "--grep", "drawer"]),
    (["list", "--by", "ada"], ["list", "--author", "ada"]),
    (["list", "--type", "task"], ["list", "--kind", "task"]),
    (["list", "--open"], ["list", "--status", "open"]),
    (["list", "-n", "1"], ["list", "--limit", "1"]),           # head's habit (dogfood, 2026-10-30)
    (["list", "--grep", "-i", "DRAWER"], ["list", "--grep", "drawer"]),
    (["list", "--grep", "-F", "x.y"], ["list", "--grep", "x.y", "-F"]),
])
def test_a_read_guess_runs_as_its_form_and_says_so_once_a_session(guess, form, tmp_path, capsys,
                                                                   monkeypatch):
    """A read's guess that is unambiguous and seen in the field runs
    (2026-10-01). Its note names the form symbion documents, once an agent
    session and again after session start (the user, 2026-10-30); with no
    session key, every time."""
    run("add", "task", "--target", "item:a", "--body", "drawer design, x.y", store_dir=tmp_path)
    run("add", "note", "--target", "item:b", "--body", "xzy", "--author", "ada",
        store_dir=tmp_path)
    run("add", "note", "--target", "item:c", "--body", "a drawer alone", store_dir=tmp_path)  # not "drawer design"
    capsys.readouterr()
    assert run(*form, "--json", store_dir=tmp_path) == 0
    want = capsys.readouterr()
    assert json.loads(want.out) and "note: read" not in want.err

    def notes():
        assert run(*guess, "--json", store_dir=tmp_path) == 0
        got = capsys.readouterr()
        assert got.out == want.out
        return got.err.count("note: read `")
    assert [notes(), notes()] == [1, 1], "no session: each time"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert [notes(), notes()] == [1, 0]
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=tmp_path)
    capsys.readouterr()
    assert notes() == 1, "a compacted session has lost it"


def test_a_guess_that_still_fails_names_no_form_it_ran_as(tmp_path, capsys):
    """The note says what ran: a guess the parser then refuses ran nothing."""
    assert run("list", "--by", store_dir=tmp_path) == 2
    assert "note: read" not in capsys.readouterr().err
    assert run("list", "--by", "ada", "--bogus", store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "--bogus" in err and "note: read" not in err, err


def test_the_status_aliases_stay_out_of_list_help(tmp_path, capsys):
    """`-h` is what agents read: it teaches one form, `--status`."""
    run("list", "-h", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "--status" in out and not any(f in out for f in ("--open", "--resolved", "--closed"))


def test_supersede_takes_append_file_and_prepend_file(tmp_path, capsys, monkeypatch):
    """The -file twins of --append and --prepend, guessed from --body-file in
    fresh-agent runs and in demo sessions (2026-10-14). The hint
    that named `--append --body-file` went to stderr, which one agent
    dropped. Each takes a path or `-`; beside a body or the other mode it is
    refused, as --body-file is."""
    nid = _add(tmp_path, capsys, "note", "--target", "item:x", "--body", "lead")
    _commit(tmp_path, capsys)
    (tmp_path / "below.md").write_text("below\n")
    assert run("supersede", nid, "--append-file", str(tmp_path / "below.md"),
               store_dir=tmp_path) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("above\n"))
    assert run("supersede", nid, "--prepend-file", "-", store_dir=tmp_path) == 0
    capsys.readouterr()
    run("show", nid, "--json", store_dir=tmp_path)
    body = json.loads(capsys.readouterr().out)[0]["body"]
    assert body.startswith("above") and "lead" in body and body.rstrip().endswith("below"), body
    f = str(tmp_path / "below.md")
    for argv, says in ((["--append-file", f, "--body", "x"], "not allowed with"),
                       (["--append-file", f, "--prepend-file", f], "not allowed with"),
                       (["--append-file", f, "--prepend"], "pick one"),
                       (["--prepend", "--append-file", f], "pick one")):
        assert run("supersede", nid, *argv, store_dir=tmp_path) != 0, argv
        assert says in capsys.readouterr().err, argv


@pytest.mark.parametrize("argv, says", [
    (["delete", "x"], "append-only: `resolve ID` closes"),
    (["rm", "x"], "`undo ID` takes back your last write before a commit"),
    (["edit", "x"], "`supersede ID --body"),
    (["append", "x"], "`supersede ID --append --body"),   # dogfood, 2026-10-01
    (["close", "x"], "`resolve ID`"),
    # a kind typed as the verb, by a Gemini model in Pi during setup (2026-11-04)
    (["check", "--external", "--target", "project", "--body", "x"],
     "no verb 'check': 'check' is a kind: `add check --target TYPE:NAME`"),
    (["note", "--target", "project"], "no verb 'note': 'note' is a kind: `add note"),
    (["search"], "`list --grep TEXT`"),       # `search TEXT` runs as it
    (["due", "--help"], "`list --overdue`"),         # an adopter's agent, 2026-09-25
    (["add", "bug", "--target", "item:x", "login times out"], 'text goes in --body "…"'),
    # three runs taught three rules (dogfood, 2026-10-09): one names them all
    (["add", "task", "login times out", "--tag", "x"],
     'text goes in --body "…"; a target is required: --target TYPE:NAME'),
    (["add", "task", "login times out", "--target", "project:login"],
     'text goes in --body "…"; a project target takes no name'),
    # quoted text fills KIND: its quotes are there, its --body is not
    (["add", "--target", "item:x", "login times out"],
     "'login times out' was read as KIND: text goes in --body \"…\"; "
     "a kind is required: `add KIND`"),
    (["add", "--target", "item:x", "--kind", "bug", "login times out"],
     "'login times out' was read as KIND: text goes in --body \"…\"\n"),
    # an unquoted value that split (dogfood, 2026-09-27: the hint above sent
    # its author to --body when the target lacked quotes)
    (["add", "task", "--target", "item:leak", "list", "coverage"],
     'a value with spaces needs quotes: --target "item:a b"'),
    # the split value's next word fills the optional KIND, whose error listed
    # the kinds (dogfood, 2026-09-29: with --kind already given)
    (["add", "--kind", "note", "--target", "project", "--ref", "item:login", "page", "timeout"],
     'a value with spaces needs quotes: --ref "item:a b"'),
    (["add", "--target", "item:login", "page", "timeout"],
     'a value with spaces needs quotes: --target "item:a b"'),
    (["add", "bgu", "--target", "item:x"], "invalid kind 'bgu' (choose from"),
    # SKILL.md speaks of adding a gotcha; the summary counts `parked` (2026-10-30)
    (["add", "gotcha", "--target", "item:x"],
     "'gotcha' is a tag, not a kind: --tag gotcha (a new trap: `add note --tag gotcha"),
    (["list", "--status", "parked"],
     "'parked' is a kind bit, not a status: `list --kind idea --status open`"),
    # said only that --name is required (dogfood, 2026-10-09)
    (["arc", "create", "Adoption"],
     "required: --name; 'Adoption' went unused: it goes in --name \"Adoption\""),
    (["arc", "create", "My", "arc", "--scope", "item"],
     "'My arc' went unused: it goes in --name \"My arc\""),
    (["rename", "a", "b"], "required: --type\n"),     # its positionals took them
    # a verb typed as a flag printed 60 lines of help, none naming it (2026-10-13)
    (["--init"], "--init is no flag; did you mean `symbion init`?"),
    (["arc", "--create"], "--create is no flag; did you mean `symbion arc create`?"),
    # a verb's flag with no verb, or before a verb that lacks it (2026-11-07)
    (["--author", "ada"], "--author is a verb's flag, and goes after the verb: `symbion VERB -h`"),
    (["--author", "ada", "arc", "list"], "--author is a verb's flag, and goes after the verb"),
    # each named a flag the verb lacks, or none (dogfood, 2026-10-14)
    (["add", "note", "--target", "project", "-F", "x"], "-F: use --body-file"),
    (["commit", "-F", "msg.txt"], '-F: use -m "$(cat FILE)"'),
    # a filter list lacks; another verb answers it (dogfood, 2026-10-30)
    (["list", "--cites", "x"],
     "--cites: use `show ID`, which lists the entries that cite ID, or `list --grep ID`"),
    (["add", "--type", "bug", "--body", "x"], "'bug' is a kind: `add bug --target TYPE:NAME`"),
    (["add", "bug", "--target", "login page"], "--target 'item:login page'"),
    # a mode flag read as taking the text (fresh agents, 2026-10-14: four in a day)
    (["supersede", "x", "--append", "more", "text"],
     'unrecognized arguments: more text; text goes in --append --body "…"'),
    (["supersede", "x", "--prepend", "new lead"], 'text goes in --prepend --body "…"'),
    (["supersede", "x", "--ref", "item:login", "page"], 'needs quotes: --ref "item:a b"'),
    (["supersede", "x", "--target", "item:login", "page"], 'needs quotes: --target "item:a b"'),
    # a pattern that starts with `-` reads as a flag, and `--` is no help after one (2026-11-12)
    (["list", "--grep", "--ref|x"], "a value that starts with - goes after =: '--grep=--ref|x'"),
    (["list", "--grep", "--", "--ref|x"], "a value that starts with - goes after =: '--grep=--ref|x'"),
    (["arc", "show", "abc"], "no `arc show`: `list --arc ID` lists an arc's entries, "
                             "`arc todo ID` its open boxes"),
    # the summary prints an arc's id, and `arc ID` was the next command typed (2026-12-06)
    (["arc", "audit-1"], "invalid choice: 'audit-1' (choose from "),   # a typo keeps the verbs
    (["arc", "audit-1"], "; if 'audit-1' is an arc's id, `arc todo audit-1` lists its open boxes "
                         "and `list --arc audit-1` all its entries"),
    # reported as `symbion list: error: argument --id` (2026-10-09 review)
    (["show"], "symbion show: error: the following arguments are required: id"),
    (["show", "--json"], "symbion show: error: the following arguments are required: id"),
])
def test_a_first_guess_that_fails_names_the_command_that_works(tmp_path, capsys, argv, says):
    """A first-day user's guesses, each met by an error that named no way
    forward (newcomer walk-through, 2026-09-26): an invalid choice, a bare
    `unrecognized arguments`, `invalid type 'bug'`, a TYPE list for a
    target typed without its TYPE."""
    assert run(*argv, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert says in err, err


def test_a_long_stray_text_shows_its_start_before_the_hint(tmp_path, capsys):
    """`supersede ID --append "TEXT"` echoed a 700-character TEXT whole, and
    the hint that fixes the call came after it (2026-11-24)."""
    text = "the run on the second box read clean " * 20
    assert run("supersede", "x", "--append", text, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert (f"unrecognized arguments: {text[:60]}… ({len(text)} characters); "
            f'text goes in --append --body "…"') in err, err
    assert text[60:120] not in err, err
    # the `list --target` hint repeated it whole (audit, 2026-12-16)
    assert run("context", "--target", "project", "--grep", text, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "`list --target project --grep" in err and text[60:120] not in err, err


def test_type_then_a_bare_target_is_that_types_target(tmp_path, capsys):
    """`add bug --type file --target src/run.py` was refused with the form
    it meant (`needs TYPE:NAME`), and agents in the field typed the pair
    again (2026-11-28). With --type given, a bare --target is that type's
    name, a colon in it too, which read as an invalid type (audit, 2026-12-16);
    a --type that names another type is still both forms."""
    store.ensure_store(tmp_path)
    for argv in (["--type", "item", "--target", "a"], ["--type=item", "--target", "b"],
                 ["--target", "c", "--type", "item"], ["--type", "item", "--target", "item:d"],
                 ["--type", "item", "--target", "relay: the listener"]):
        assert run("add", "bug", *argv, "--body", f"b {argv[-1]}", store_dir=tmp_path) == 0, argv
    assert [(r["target"]["type"], r["target"]["name"]) for r in store.pending_rows(tmp_path)] == [
        ("item", "a"), ("item", "b"), ("item", "c"), ("item", "d"), ("item", "relay: the listener")]
    capsys.readouterr()
    assert run("list", "--target", "a", "--type", "item", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.count("b a") == 1
    assert run("add", "bug", "--type", "item", "--target", "project", "--body", "e",
               store_dir=tmp_path) == 2
    assert "--target or --type/--name, not both" in capsys.readouterr().err


def test_a_bare_target_that_is_a_file_on_disk_is_shown_files_form(repo, tmp_path, capsys,
                                                                   monkeypatch):
    """`--target src/x.py` for a file on disk was shown `--target
    item:src/x.py` (dogfood, 2026-11-11). From the checkout's root or the
    cwd, it is shown file's; a name that is no file keeps item's, and a
    verb with no --type offers no --type pair."""
    store.ensure_store(tmp_path)
    with open(tmp_path / "symbion.toml", "a", encoding="utf-8") as f:
        f.write('[catalogs]\nfile = "git ls-files --cached --others --exclude-standard"\n')
    (repo / "src").mkdir()
    (repo / "src" / "x.py").write_text("x = 1")

    def err(*argv):
        assert run(*argv, store_dir=tmp_path) == 2
        return capsys.readouterr().err
    assert "--target file:src/x.py, or --type file --name src/x.py" in \
        err("add", "bug", "--target", "src/x.py", "--body", "b")
    said = err("context", "--target", "src/x.py")
    assert "--target file:src/x.py" in said and "--name" not in said, said
    assert "--target item:login" in err("add", "bug", "--target", "login", "--body", "b")
    monkeypatch.chdir(repo / "src")
    assert "--target file:x.py, or --type file --name x.py" in \
        err("add", "bug", "--target", "x.py", "--body", "b")
    # from src/, src/x.py is no file here: the checkout's root decides
    assert "--target file:src/x.py" in err("add", "bug", "--target", "src/x.py", "--body", "b")


@pytest.mark.parametrize("argv, fixed", [
    (["--author", "ada", "arc", "create", "--name", "x"], "arc create --name x --author ada"),
    (["--json", "list"], "list --json"),
    (["--kind", "task", "list"], "list --kind task"),
    (["arc", "--json", "list"], "arc list --json"),
    (["--replace", "a", "b", "supersede", "x"], "supersede x --replace a b"),
])
def test_a_verb_flag_before_the_verb_is_moved_after_it(tmp_path, capsys, argv, fixed):
    """`symbion --dir D --author ada arc list` named `ada` as the bad verb
    (2026-11-07). The fix keeps `--dir`, which the parser never sees. A
    flag the verb lacks gets the general hint (the first-guess cases)."""
    assert run(*argv, store_dir=tmp_path) == 2
    flag = next(a for a in argv if a.startswith("--"))
    want = f"error: {flag} goes after the verb: `symbion --dir {shlex.quote(str(tmp_path))} {fixed}`\n"
    err = capsys.readouterr().err
    assert want in err, err


def test_a_stray_word_beside_a_body_file_names_no_body(tmp_path, capsys):
    """The text came by --body-file, and the hint still sent it to --body
    (dogfood, 2026-10-15). Both directions: with no body it still does."""
    body = tmp_path / "body.md"
    body.write_text("text")
    for argv, hinted in ((["--body-file", str(body)], False),
                         (["--append-file", str(body)], False), ([], True)):
        verb = ["supersede", "x"] if "--append-file" in argv else ["add", "note"]
        assert run(*verb, "--target", "item:login", "page", *argv, store_dir=tmp_path) == 2
        err = capsys.readouterr().err
        assert ("--body \"…\"" in err) is hinted, (argv, err)
        assert 'needs quotes: --target "item:a b"' in err


@pytest.mark.parametrize("argv, flag", [
    (["context", "--target", "item:x", "--open"], "--status"),
    (["show", "x", "--text", "y"], "--grep"),       # --search's guess moved to list's
])
def test_a_flag_hint_names_only_a_flag_the_verb_takes(tmp_path, capsys, argv, flag):
    """`list --text x` said `use --body`, and `list` takes no --body: the next
    try failed too (dogfood, 2026-10-14). A hint the verb cannot take is left out."""
    assert run(*argv, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    # no hint at all: --text's names --body first, which show lacks as well
    assert "unrecognized arguments" in err and f"use {flag}" not in err and "use --" not in err, err


def test_an_unknown_flags_value_is_not_read_as_a_split_value(tmp_path, capsys):
    """`add … -m x`, typed from `git commit` habit, was told "a value with
    spaces needs quotes": `x` is the value of `-m`, not half of another."""
    assert run("add", "note", "--target", "item:x", "-m", "x", store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    assert "-m: use --body" in err and "spaces" not in err, err


@pytest.mark.parametrize("argv", [
    ["add", "check", "--target", "project", "--measure", "a=1", "b=2", "c=3"],
    ["add", "--kind", "check", "--target", "project", "--measure", "a=1", "b=2"],  # b=2 fills KIND
    ["resolve", "x", "--measure", "a=1", "b=2"],
    ["supersede", "x", "--measure", "a=1", "b=2"],
])
def test_several_pairs_after_one_measure_name_the_flag_per_pair(tmp_path, capsys, argv):
    """`--measure a=1 b=2` was told "a value with spaces needs quotes", and
    its author looked for a quoting error that did not exist (dogfood,
    2026-10-08): `--measure` takes one pair per flag."""
    assert run(*argv, store_dir=tmp_path) == 2
    err = capsys.readouterr().err
    pairs = " ".join(f"--measure {p}" for p in argv[argv.index("a=1") + 1:])   # each stray pair
    assert f"each KEY=VALUE needs its own --measure: {pairs}" in err, err
    assert "needs quotes" not in err, err


def test_a_body_that_cites_no_row_says_so(tmp_path, capsys):
    """Bodies cited rows that did not exist yet, as placeholders
    (`20990101-123xxx`, a full id of zeros), four times in five days, and
    each was found only by reading the row back; a tail's too (`588877-xxx`,
    2026-10-16). Never a refusal."""
    run("add", "task", "--target", "project", "--body", "x", store_dir=tmp_path)
    real = capsys.readouterr().out.strip()
    bad = ("20990101-123xxx", "20990102-000000-000000-000", "123456-abc", "588877-xxx")
    body = (f"see {real} and …{real[-10:]}, not {bad[0]}, {bad[1]}, `{bad[2]}` or {bad[3]}; "
            f"2026-09-27 is a date, {real[:15]} a prefix, 20990101-000000Z a stamp, "
            f"20991009-131946 and 20991009-1319 file stamps and 50000000-byte a size")
    assert run("add", "note", "--target", "project", "--body", body, store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    # One line: a retro that cited four rows of another store printed four
    # (dogfood, 2026-10-11), and cross-store cites are often asked for.
    assert [ln for ln in err.splitlines() if "matches" in ln] == \
        [f"note: no entry in this store matches {', '.join(bad)} (cited in the body)"], err
    assert run("resolve", real, "--body", "see 654321-fed", store_dir=tmp_path) == 0
    assert "matches 654321-fed" in capsys.readouterr().err
    assert run("supersede", real, "--append", "--body", "and 654321-fee",
               store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "matches 654321-fee" in err and "654321-fed" not in err, "only the new text"


def test_a_row_a_sibling_store_holds_is_found_there(tmp_path, capsys, monkeypatch):
    """Projects cite each other's rows, and a session looked up the rows it
    had filed in another project's store: each `show` missed, and the next
    call needed `--dir` (2026-10-25). A miss names the sibling `*-notes`
    store that holds the one id, and a cite of its row is no miss."""
    here, far = tmp_path / "here-notes", tmp_path / "far-notes"
    run("add", "task", "--target", "project", "--body", "far away", store_dir=far)
    there = capsys.readouterr().out.strip()
    run("add", "task", "--target", "project", "--body", "x", store_dir=here)
    capsys.readouterr()
    monkeypatch.chdir(tmp_path)
    for argv in (("show", there[-10:]), ("resolve", there)):
        assert run(*argv, store_dir=here) == 1
        err = capsys.readouterr().err
        assert err.splitlines()[1:] == [f"  far-notes has it: symbion --dir far-notes show {there}"], \
            (argv, err)
    assert run("show", "123456-abc", store_dir=here) == 1
    assert len(capsys.readouterr().err.splitlines()) == 1, "no store holds it: the miss alone"
    # A date and a digit is no id or tail: it named the one sibling row it starts (2026-11-20).
    assert run("show", there[:10], store_dir=here) == 1
    assert len(capsys.readouterr().err.splitlines()) == 1, "a prefix no lookup takes: the miss alone"
    assert run("add", "note", "--target", "project", "--body",
               f"as {there[-10:]} says, not 123456-abc", store_dir=here) == 0
    assert "matches 123456-abc (cited" in capsys.readouterr().err


def test_a_sibling_store_that_does_not_load_is_skipped(tmp_path, capsys):
    """A sibling's toml a stopped pull left in conflict raised past the write:
    the row was stored and the verb exited 1 on an AttributeError, so a retry
    wrote it twice (audit 2026-10-28)."""
    here, far = tmp_path / "here-notes", tmp_path / "far-notes"
    run("add", "task", "--target", "project", "--body", "far away", store_dir=far)
    with open(far / "symbion.toml", "a") as f:
        f.write("<<<<<<< HEAD\n")
    assert run("add", "note", "--target", "project", "--body", "see 123456-abc",
               store_dir=here) == 0
    assert "matches 123456-abc (cited" in capsys.readouterr().err
    assert len(store.load(here)) == 1
    assert run("show", "123456-abc", store_dir=here) == 1
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_a_ref_to_an_item_no_row_names_says_so(tmp_path, capsys):
    """A `--ref item:NAME` meant for an existing followup named
    nothing, and was stored with no word (dogfood, 2026-10-10): `item` has
    no catalog to miss. A ref to a known item, a target and an inherited
    ref stay quiet; a new one is a note, never a refusal. The note names the
    targets that contain the name, as `list --name` does: a short ref
    started an item beside the longer one it meant (dogfood, 2026-10-13)."""
    run("add", "task", "--target", "item:dwell", "--body", "stub", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("add", "note", "--target", "project", "--body", "y",
               "--ref", "item:dwel", "--ref", "item:dwell", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    new = [ln for ln in err.splitlines() if "starts a new item" in ln]
    assert new == ["note: no other entry names item:dwel, so this ref starts a new item; "
                   "these contain it: item:dwell (1 entry)"], err
    for argv in (["supersede", out.strip(), "--append", "--body", "z"],
                 ["add", "task", "--target", "item:fresh", "--body", "stub"]):
        assert run(*argv, store_dir=tmp_path) == 0
        assert "starts a new item" not in capsys.readouterr().err, argv
    assert run("resolve", nid, "--ref", "item:typo", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "names item:typo" in err and "contain it" not in err, err
    assert run("supersede", nid, "--add-ref", "item:typo2", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "names item:typo2" in err and "item:typo," not in err, err


def test_a_big_batch_of_new_items_is_one_note_and_no_guesses(tmp_path, capsys, monkeypatch):
    """500 new item names took 8 s of typo guesses after the write, and 500
    note lines (audit, 2026-11-08). Past the cap: one line, and no guess."""
    assert run("add", "task", "--target", "item:stored", "--body", "b", store_dir=tmp_path) == 0
    called = []
    monkeypatch.setattr(cli.catalog, "did_you_mean", lambda *a: called.append(a) or "")
    n = cli._GUESS_CAP + 1
    src = tmp_path.with_name(tmp_path.name + "-batch.jsonl")
    src.write_text("".join(json.dumps({"kind": "note", "target": "project", "body": f"b{i}",
                                       "refs": [f"item:new {i}"]}) + "\n" for i in range(n)))
    capsys.readouterr()
    assert run("add", "--from-json", str(src), store_dir=tmp_path) == 0
    notes = [ln for ln in capsys.readouterr().err.splitlines() if "new item" in ln]
    assert notes == [f"note: {n} new item names, more than {cli._GUESS_CAP}, so none was "
                     f"checked against the stored names for a typo; these refs start new "
                     f"items: item:new 0, item:new 1, item:new 2, +{n - 3} more"], notes
    assert called == []


def test_a_new_item_a_letter_off_a_stored_one_says_did_you_mean(tmp_path, capsys):
    """`add --target item:NAME` one letter off a stored item forked its thread
    at exit 0 (2026-10-13, 2026-10-15): `item` has no catalog to miss. A new
    target is named only beside a near name, as a catalog miss is: a new item
    is how a task starts. Names that differ only in digits are a series."""
    for name in ("parser timeout", "nightly run 2099-01-05"):
        run("add", "task", "--target", f"item:{name}", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    assert run("add", "task", "--target", "item:Parser timout", "--body", "stub", store_dir=tmp_path) == 0
    assert ("note: no other entry names item:Parser timout; did you mean 'parser timeout'?\n"
            in capsys.readouterr().err)
    for name in ("nightly run 2099-01-07", "a fresh thread", "parser timeout"):
        # a body of its own: `parser timeout` with `stub` again is a twin, and writes nothing
        assert run("add", "task", "--target", f"item:{name}", "--body", f"stub {name}",
                   store_dir=tmp_path) == 0
        err = capsys.readouterr().err
        assert "already stored" not in err and "did you mean" not in err, (name, err)
    assert run("add", "note", "--target", "project", "--ref", "item:parser timeot", "--body", "stub",
               store_dir=tmp_path) == 0
    assert ("so this ref starts a new item; did you mean 'parser timeout', 'Parser timout'?"
            in capsys.readouterr().err)
    assert run("add", "task", "--target", "item:Nightly run 2099-01-07", "--body", "stub", store_dir=tmp_path) == 0
    assert "did you mean 'nightly run 2099-01-07'?" in capsys.readouterr().err, "case is no series"


def test_a_new_item_a_stored_item_holds_says_so(tmp_path, capsys):
    """A new target whose name a stored item's name holds is near it too: a
    fuzzy match missed `relay` beside `relay: the listener on port 9000`, and
    the bet was filed on a new item at exit 0 (2026-12-02). A tag of that
    name is no stored item."""
    run("add", "note", "--target", "item:relay: the listener on port 9000", "--tag", "relay",
        "--body", "the box", store_dir=tmp_path)
    capsys.readouterr()
    assert run("add", "task", "--target", "item:relay", "--body", "a bet", store_dir=tmp_path) == 0
    assert ("note: no other entry names item:relay; these contain it: "
            "item:relay: the listener on port 9000 (1 entry)") in capsys.readouterr().err
    assert run("add", "task", "--target", "item:quiet thread", "--body", "x", store_dir=tmp_path) == 0
    assert "no other entry names" not in capsys.readouterr().err


def test_a_new_item_that_differs_in_separators_says_did_you_mean(tmp_path, capsys):
    """A space, `-` and `_` fold as case does: `item:RUN_2099_01_05` beside a
    stored `item:run 2099-01-05` scored 0.79 and said nothing."""
    run("add", "task", "--target", "item:run 2099-01-05", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    assert run("add", "task", "--target", "item:RUN_2099_01_05", "--body", "stub2", store_dir=tmp_path) == 0
    assert "item:RUN_2099_01_05; did you mean 'run 2099-01-05'?" in capsys.readouterr().err
    assert run("add", "task", "--target", "item:run_2099_01_06", "--body", "stub3", store_dir=tmp_path) == 0
    assert "did you mean" not in capsys.readouterr().err, "a series still"


def test_arc_rename_and_describe_take_creates_flags(tmp_path, capsys):
    """`arc rename ID --name X` and `arc describe ID --desc X`, as `arc create`
    spells them, failed `unrecognized arguments` (dogfood, 2026-11-20)."""
    run("arc", "create", "--name", "a", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    assert run("arc", "rename", "--name", "b", aid, store_dir=tmp_path) == 0
    assert run("arc", "describe", aid, "--desc", "for b", store_dir=tmp_path) == 0
    (a,) = store.load_arcs(tmp_path)
    assert (a.name, a.description) == ("b", "for b")
    capsys.readouterr()
    assert run("arc", "rename", aid, store_dir=tmp_path) == 2
    assert "arc rename ID NAME, or --name NAME" in capsys.readouterr().err
    assert run("arc", "describe", aid, store_dir=tmp_path) == 2
    assert "arc describe ID TEXT, or --desc TEXT" in capsys.readouterr().err


def test_arc_create_and_describe_take_description_for_desc(tmp_path, capsys):
    """`--description`, a first guess, failed `unrecognized arguments` on both
    (dogfood, 2026-11-21)."""
    assert run("arc", "create", "--name", "a", "--description", "first", store_dir=tmp_path) == 0
    aid = capsys.readouterr().out.strip()
    assert store.load_arcs(tmp_path)[0].description == "first"
    assert run("arc", "describe", aid, "--description", "second", store_dir=tmp_path) == 0
    assert store.load_arcs(tmp_path)[0].description == "second"


def test_no_store_at_a_directory_names_the_file_it_lacks(tmp_path, capsys):
    """A repo holding only symbion.toml read `no store at DIR; run symbion
    init`, which named no file it lacked (2026-11-17)."""
    d = tmp_path / "bare-notes"
    d.mkdir()
    (d / "symbion.toml").write_text("")
    assert run("list", store_dir=d) == 1
    assert capsys.readouterr().err.splitlines()[-1].endswith(
        "bare-notes is a directory but no store: it has no notes.jsonl, which init writes")
    assert run("list", store_dir=tmp_path / "nowhere") == 1
    assert "is a directory" not in capsys.readouterr().err


def test_an_add_identical_to_a_stored_entry_writes_nothing(tmp_path, capsys, monkeypatch):
    """A shell command whose `$(...)` failed after its add ran was retried,
    and the store held the entry twice (2026-10-15); `undo` reaches only the
    last write. An add whose every field equals an uncommitted entry's prints
    that entry's id and writes nothing, so a retry is safe. An external
    stamp's time is no field. A batch holding one refuses whole, naming the
    line. A committed twin is a new run."""
    argv = ["add", "note", "--target", "item:x", "--body", "same", "--tag", "t"]
    assert run(*argv, store_dir=tmp_path) == 0
    first = capsys.readouterr().out.strip()
    assert run(*argv, store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert out == f"{first}\n"
    assert f"note: an identical entry is already stored: {first}; nothing written" in err
    assert len(store.load(tmp_path)) == 1
    assert run(*argv[:-1], "u", store_dir=tmp_path) == 0, "one field apart is new"
    ext = ["add", "check", "--target", "project", "--checked", "c", "--result", "r",
           "--external"]
    for sec in (5, 16):                  # a retry seconds later: its stamp's time differs
        with monkeypatch.context() as m:
            m.setattr(store, "_now_iso", lambda: f"2099-01-01T00:00:{sec}+00:00")
            assert run(*ext, store_dir=tmp_path) == 0
    assert len(store.load(tmp_path)) == 3
    rows = tmp_path / "entries.jsonl"
    rows.write_text("".join(json.dumps(r) + "\n" for r in (
        {"kind": "note", "target": {"type": "item", "name": "x"}, "body": "new"},
        {"kind": "note", "target": {"type": "item", "name": "x"}, "body": "same",
         "tags": ["t"]})))
    capsys.readouterr()
    assert run("add", "--from-json", str(rows), store_dir=tmp_path) == 1
    assert (f"add: --from-json line 2: identical to stored entry {first}; nothing was written\n"
            in capsys.readouterr().err)
    assert len(store.load(tmp_path)) == 3
    assert run("commit", "--all", store_dir=tmp_path) == 0
    assert run(*argv, store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() not in ("", first), "a committed twin is a new run"
    assert len(store.load(tmp_path)) == 4


def test_a_verdict_row_with_no_checked_says_so(tmp_path, capsys):
    """A verdict row with no `--checked` still reads `current` or `behind N`,
    as if something ran (2026-09-26: a quarter of the verdict heads in two
    adopter stores had neither field). A note, never a refusal; a row that
    names its run, and a kind with no verdict, stay quiet."""
    assert run("add", "check", "--target", "project", "--body", "x", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "note: no --checked on this check entry: it has a state but names no run" in err, err
    assert run("add", "check", "--target", "project", "--result", "ok", store_dir=tmp_path) == 0
    assert "no --checked" in capsys.readouterr().err, "a result alone names no run"
    for argv in (["add", "check", "--target", "project", "--checked", "pytest", "--result", "ok"],
                 ["add", "task", "--target", "project", "--body", "x"]):
        assert run(*argv, store_dir=tmp_path) == 0
        assert "no --checked" not in capsys.readouterr().err, argv


def test_a_pre_registration_without_checked_is_refused(tmp_path, capsys):
    """Only the add sets a pre-registration's --checked (supersede refuses it),
    and the note that said so came after an `add && commit` had made the gap
    permanent (dogfood, 2026-11-11). The add refuses and writes nothing; a blank
    --checked is none."""
    for blank in ([], ["--checked", "  "]):
        assert run("add", "prediction", "--target", "project", "--body", "x rises", *blank,
                   store_dir=tmp_path) == 1
        out, err = capsys.readouterr()
        assert not out and "add: nothing was written: kind 'prediction' needs --checked: it is " \
            "a pre-registration" in err, err
    assert store.load(tmp_path) == []
    assert run("add", "prediction", "--target", "project", "--body", "x rises",
               "--checked", "pytest -k x, 50 runs", store_dir=tmp_path) == 0
    assert "no --checked" not in capsys.readouterr().err


def test_a_check_that_says_what_ran_and_not_what_it_found_is_refused(tmp_path, capsys):
    """`add check` with --checked and no --result wrote a check with no verdict,
    and said nothing (dogfood, 2026-12-22). Numbers are a verdict, and a body
    alone stays a legal measurement. --from-json takes the same rule, and a
    row stored before it still takes an edit."""
    said = "needs --result or --measure beside --checked"
    row = json.dumps({"kind": "check", "target": "project", "body": "b0", "checked": "pytest"})
    (tmp_path / "in.jsonl").write_text(row + "\n")
    for add in (["check", "--target", "project", "--body", "b1", "--checked", "pytest"],
                ["check", "--target", "project", "--body", "b2", "--checked", "pytest",
                 "--result", "  "],
                ["measurement", "--target", "project", "--body", "b3", "--checked", "pytest"],
                ["--from-json", str(tmp_path / "in.jsonl")]):
        assert run("add", *add, store_dir=tmp_path) == 1, add
        out, err = capsys.readouterr()
        assert not out and said in err and "nothing was written" in err, err
    assert store.load(tmp_path) == []
    for add in (["check", "--body", "b4", "--checked", "pytest", "--result", "412 passed"],
                ["check", "--body", "b5", "--checked", "pytest", "--measure", "passed=412"],
                ["measurement", "--body", "b6"],
                ["prediction", "--body", "b7", "--checked", "pytest"]):
        assert run("add", *add, "--target", "project", store_dir=tmp_path) == 0, add
    assert len(store.load(tmp_path)) == 4
    old = store.add(tmp_path, kind="check", target={"type": "project", "name": None},
                    checked="make lint").id
    assert run("supersede", old, "--append", "--body", "more", store_dir=tmp_path) == 0


def test_a_pre_registration_says_resolve_closes_it_whole(tmp_path, capsys):
    """Scoring one claim of a prediction closed a second one judged days later,
    which was then registered again (dogfood, 2026-11-04). The add says so
    while undo still reaches it; no other kind hears it."""
    assert run("add", "prediction", "--target", "project", "--body", "two claims",
               "--checked", "pytest", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert "note: resolve --result closes a prediction whole" in err, err
    # A commit ends the undo too: "while it is the store's last" led an agent
    # to try one after a commit (dogfood, 2026-11-09).
    assert f"undo {out.strip()[-10:]}` takes this write back until another write or a commit" \
        in err, err
    for kind in ("check", "task"):
        assert run("add", kind, "--target", "project", "--body", f"one {kind}",
                   store_dir=tmp_path) == 0
        assert "closes a" not in capsys.readouterr().err, kind


def test_a_due_date_already_past_at_the_write_says_so(tmp_path, capsys):
    """A trial agent registered a prediction with the date the user gave,
    after it: the row read overdue at once, and nothing said so
    (2026-10-26). Quiet on a later date, and on a row written closed."""
    assert run("add", "prediction", "--target", "project", "--body", "p", "--checked", "c",
               "--due", "2000-01-01", store_dir=tmp_path) == 0
    assert "note: --due 2000-01-01 has passed" in capsys.readouterr().err
    for extra in (["--due", "2999-01-01"], ["--due", "2000-01-01", "--status", "resolved"]):
        assert run("add", "task", "--target", "project", "--body", "x", *extra,
                   store_dir=tmp_path) == 0
        assert "has passed" not in capsys.readouterr().err, extra


def test_a_batch_says_each_kind_of_warning_once(tmp_path, capsys, monkeypatch):
    """A 12-row batch with a past due and a new item ref on each row printed
    one warning per row, all on one long id line (2026-12-01).
    A batch's past dues, new item refs and times ahead of the clock are one
    line each; a single row keeps its own wording (the tests above)."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T04:09:30+00:00")     # far from any real today
    run("add", "task", "--target", "item:parser timeout", "--body", "stub", store_dir=tmp_path)
    src = tmp_path.with_name(tmp_path.name + "-batch.jsonl")
    names = ("fresh one", "fresh two", "parser timeot", "fresh four")
    src.write_text("".join(json.dumps({"kind": "task", "target": "project", "body": f"b at ~04:1{i + 3}Z",
                                       "due": f"2000-01-0{i + 1}", "refs": [f"item:{name}"]}) + "\n"
                           for i, name in enumerate(names)))
    capsys.readouterr()
    assert run("add", "--from-json", str(src), store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    ids = [i[-10:] for i in out.split()]
    assert len(ids) == 4, out
    notes = err.splitlines()
    assert [ln for ln in notes if "has passed" in ln] == [
        f"note: --due has passed on 4 entries: {ids[0]} (2000-01-01), {ids[1]} (2000-01-02), "
        f"{ids[2]} (2000-01-03), +1 more; each reads overdue at every session start from now; "
        f"give a later date if that window is still open"], err
    assert [ln for ln in notes if "no other entry names" in ln] == [
        "note: no other entry names item:fresh one, item:fresh two, item:parser timeot, "
        "item:fresh four, so these refs start new items; item:parser timeot: did you mean "
        "'parser timeout'?"], err
    assert [ln for ln in notes if "later than this write's clock" in ln] == [
        "note: ~04:13Z, ~04:14Z, ~04:15Z, ~04:16Z are later than this write's clock, 04:09Z: a "
        "time meant as now is wrong (`date -u`); a planned one is fine. This note reads times 2 "
        "to 15 minutes ahead only"], err


def test_a_held_warning_is_one_line_with_single_spaces():
    """`hold` put a space for each line break and kept the next line's
    indent, so a wrapped warning read with three-space runs (2026-12-01)."""
    held = cli._IdsLast()
    try:
        held.hold("first line\n    second line")
    finally:
        held.release()
    assert held.warnings == ["first line second line"]


def test_a_time_ahead_of_the_writes_clock_says_so(tmp_path, capsys, monkeypatch):
    """Loops typed the time from memory, minutes ahead of the write ('Scored
    ~04:15Z' at 04:09Z), and a pre-registration's text cannot be fixed
    (dogfood, 2026-11-10). Each write that takes text names a time 2 to 15
    minutes ahead; rounding, a plan an hour out, the past, another day and the
    MM:SS of a stamp stay quiet."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T04:09:30+00:00")     # far from any real today
    note = "note: ~04:15Z is later than this write's clock, 04:09Z"
    assert run("add", "task", "--target", "project", "--body", "Scored ~04:15Z.",
               store_dir=tmp_path) == 0
    tid = capsys.readouterr()
    assert note in tid.err
    tid = tid.out.strip()
    for i, flags in enumerate((["--checked", "ran ~04:15Z", "--result", "ok"],
                               ["--checked", "ran", "--result", "seen ~04:15Z"])):
        assert run("add", "check", "--target", "project", "--body", f"c{i}", *flags,
                   store_dir=tmp_path) == 0
        assert note in capsys.readouterr().err, flags
    assert run("supersede", tid, "--append", "--body", "Again ~04:15Z.", store_dir=tmp_path) == 0
    assert note in capsys.readouterr().err
    assert run("resolve", tid, "--body", "Done 04:2xZ 01-10.", store_dir=tmp_path) == 0
    assert "note: 04:2xZ 01-10 is later" in capsys.readouterr().err
    for i, body in enumerate(("At 04:10Z.", "The window closes 05:00Z.", "Seen 04:05Z.",
                              "Seen 04:20Z 01-09.", "Seen 2026-01-09 04:20Z.", "At 03:04:14Z.")):
        assert run("add", "note", "--target", "project", "--body", body, store_dir=tmp_path) == 0
        assert "is later than this write's clock" not in capsys.readouterr().err, body
    # Past midnight with no date, and a span read as a date (audit, 2026-11-21)
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T23:55:30+00:00")
    for body, tok in (("Ran ~00:0xZ.", "~00:0xZ"), ("Starts 00:05Z 10-15 minutes.", "00:05Z"),
                      ("At 00:06Z 10-15 mins of work.", "00:06Z"),       # audit, 2026-11-28
                      ("At 00:07Z 10-12 hrs.", "00:07Z"), ("At 00:08Z 10-20 secs.", "00:08Z")):
        assert run("add", "note", "--target", "project", "--body", body, store_dir=tmp_path) == 0
        assert f"note: {tok} is later than this write's clock, 23:55Z" in capsys.readouterr().err, body


def test_an_x_minute_time_typed_as_now_says_so(tmp_path, capsys, monkeypatch):
    """Hourly loops typed `22:3xZ` as now, where their rules forbid it, and the
    future note missed each one that was not ahead (2026-12-08 to 12-20). An
    x-minute time whose ten minutes hold the clock, or end at most ten
    before it, with no clock reading beside it, draws a note. A reading
    beside it, an older decade, another day, a `not` and a full time stay
    quiet."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T04:09:30+00:00")     # far from any real today
    head = "is a time typed as now, near this write's clock, 04:09Z"
    for i, (body, tok) in enumerate((("Scored 04:0xZ.", "04:0xZ"), ("Ran ~03:5xZ.", "~03:5xZ"),
                                     ("Read Sat Jan 10 04:0x UTC 2026.", "04:0x UTC"),
                                     ("At 2026-01-10T04:0xZ.", "2026-01-10T04:0xZ"))):
        assert run("add", "note", "--target", "project", "--body", f"{i} {body}",
                   store_dir=tmp_path) == 0
        assert f"note: {tok} {head}" in capsys.readouterr().err, body
    for i, body in enumerate(("Ran 03:4xZ.", "Ran 04:0xZ, read 04:09:12Z by date -u.",
                              "Ran 04:0xZ 01-09.", "Ran later, not 04:0xZ.", "At 04:05Z.",
                              "Next at 04:1xZ.")):
        assert run("add", "note", "--target", "project", "--body", f"q{i} {body}",
                   store_dir=tmp_path) == 0
        assert "typed as now" not in capsys.readouterr().err, body
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T00:03:30+00:00")      # past midnight
    assert run("add", "note", "--target", "project", "--body", "Ran 23:5xZ.", store_dir=tmp_path) == 0
    assert "note: 23:5xZ is a time typed as now, near this write's clock, 00:03Z" \
        in capsys.readouterr().err
    tid = run("add", "task", "--target", "project", "--body", "t", store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    for verb in (("resolve", tid, "--body", "Done 00:0xZ."),
                 ("supersede", tid, "--append", "--body", "Seen 00:0xZ again.")):
        assert run(*verb, store_dir=tmp_path) == 0
        assert "note: 00:0xZ is a time typed as now" in capsys.readouterr().err, verb


def test_a_time_as_date_u_prints_it_is_read_too(tmp_path, capsys, monkeypatch):
    """`date -u` prints `Sat Jan 10 04:15:02 UTC 2026`, and a time copied from
    it, or typed in its shape (`04:2x UTC`), was never read: the check took
    only `HH:MMZ` (2026-12-01)."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T04:09:30+00:00")
    for body, tok in (("Read Sat Jan 10 04:15:02 UTC 2026.", "04:15:02 UTC"),
                      ("Read 04:2x UTC on the box.", "04:2x UTC"),
                      ("Ran at 04:16:40Z.", "04:16:40Z")):
        assert run("add", "note", "--target", "project", "--body", body, store_dir=tmp_path) == 0
        assert f"note: {tok} is later than this write's clock, 04:09Z" in capsys.readouterr().err, body
    assert run("add", "note", "--target", "project", "--body", "Read 04:05:02 UTC.",
               store_dir=tmp_path) == 0
    assert "is later than this write's clock" not in capsys.readouterr().err


def test_a_time_a_nearby_date_or_a_not_sets_apart_is_not_read_as_now(tmp_path, capsys,
                                                                      monkeypatch):
    """The note fired on times their sentence dated to another day (2026-12-06),
    on a range's start whose date came after its end, which also refused a
    pre-registration (2026-12-09), and on the time a correction rejects
    (2026-12-08). A bare range ending past now stays a note: twice
    it was a guess, and both were rewritten (2026-12-09). So does a time
    that a comma or more words part from another day's date: a replay over
    every stored version found both shapes (2026-12-10)."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T04:09:30+00:00")     # far from any real today
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    for kind, body in (("note", "At 04:15:31Z (the 01-08 run) and 04:16Z for day 2 (01-03)."),
                       ("prediction", "Done in 3 to 5 days (04:14:50Z to 07:07:50Z 01-13)."),
                       ("note", "Correction: written at 04:05Z, not ~04:15Z.")):
        extra = ("--checked", "c") if kind == "prediction" else ()
        assert run("add", kind, "--target", "project", *extra, "--body", body,
                   store_dir=tmp_path) == 0, body
        assert "later than" not in capsys.readouterr().err, body
    for body, tok in (("The run window 03:15-04:15Z had no gate.", "04:15Z"),
                      ("Still open, 04:00-04:16Z; seen 01-05 too.", "04:16Z"),
                      ("Load 03:15-04:15Z against the same hours of 01-02..01-08.", "04:15Z"),
                      ("The deploy at 04:2xZ, as on 01-08, so the user runs it.", "04:2xZ"),
                      # a date that opens the next stamp, or the next line (audit, 2026-12-16)
                      ("Ran 04:15Z vs 01-09 04:10Z.", "04:15Z"), ("Ran 04:15Z\n01-09 was empty.", "04:15Z"),
                      ("Ran 04:16Z\nthe 01-09 run was empty.", "04:16Z")):
        assert run("add", "note", "--target", "project", "--body", body, store_dir=tmp_path) == 0
        assert f"note: {tok} is later than this write's clock" in capsys.readouterr().err, body


def test_a_pre_registration_with_a_time_ahead_of_the_clock_is_refused_once(tmp_path, capsys,
                                                                           monkeypatch):
    """A pre-registration took '~19:3xZ' typed at 19:24Z: its text is fixed
    once written, and a commit chained after it locked the wrong time in
    (dogfood, 2026-11-17). In an agent session its add refuses the first time,
    and the same command again writes it, for a planned time. With no session,
    and for any other kind, the note after the write stays."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T19:24:30+00:00")     # far from any real today

    def add(kind, body):
        extra = ("--checked", "c") if kind == "prediction" else ()
        rc = run("add", kind, "--target", "project", *extra, "--body", body, store_dir=tmp_path)
        return rc, capsys.readouterr().err
    rc, err = add("prediction", "Ran ~19:3xZ.")
    assert rc == 0 and "later than this write's clock" in err, "no session: the note"
    # A refusal it cannot mark refused every retry (audit, 2026-11-21): the note
    (tmp_path / "file").write_text("")
    for key, cache in (("a.b", None), ("s0", tmp_path / "file")):    # a key no mark takes, a cache in a file
        with monkeypatch.context() as m:
            m.setenv("CLAUDE_CODE_SESSION_ID", key)
            if cache:
                m.setenv("XDG_CACHE_HOME", str(cache))
            rc, err = add("prediction", f"Ran ~19:3xZ, unmarked {key}.")
            assert rc == 0 and "later than this write's clock" in err, (key, err)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    n = len(store.load(tmp_path))
    rc, err = add("prediction", "Ran ~19:3xZ, again.")
    assert rc == 1 and "add: nothing was written: ~19:3xZ is later than the clock, 19:24Z" in err
    assert "a planned one: run the same command again" in err, err
    # A rerun 8 s later named one time fewer, and nothing said why (2026-12-19).
    assert "The check reads times 2 to 15 minutes ahead only" in err, err
    assert len(store.load(tmp_path)) == n
    assert add("prediction", "Ran ~19:3xZ, again.")[0] == 0
    assert len(store.load(tmp_path)) == n + 1
    # A retry that fixed one of two times was refused for the other, and told
    # to run the same command again (audit, 2026-11-28).
    rc, err = add("prediction", "a at 19:31Z, b at 19:38Z.")
    assert rc == 1 and "nothing was written: 19:31Z, 19:38Z are later" in err, err
    assert add("prediction", "a at 19:21Z, b at 19:38Z.")[0] == 0
    assert len(store.load(tmp_path)) == n + 2
    rc, err = add("task", "Ran ~19:3xZ, a task.")
    assert rc == 0 and "later than this write's clock" in err, "a task: the note"


def test_a_pre_registrations_checked_may_name_a_planned_time(tmp_path, capsys, monkeypatch):
    """A pre-registration's --checked names the run to come, so a time ahead
    of the clock there is planned: 'after 18:02Z 12-14' was refused once
    (2026-12-14). Its body still refuses once, and a plain check's --checked,
    which names a run done, still draws the note."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T19:24:30+00:00")     # far from any real today
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert run("add", "prediction", "--target", "project", "--checked", "at the tick after 19:32Z 01-10",
               "--body", "x rises", store_dir=tmp_path) == 0
    assert "later than" not in capsys.readouterr().err
    assert run("add", "prediction", "--target", "project", "--checked", "c",
               "--body", "x rises by 19:33Z", store_dir=tmp_path) == 1
    assert "nothing was written: 19:33Z is later than the clock" in capsys.readouterr().err
    assert run("add", "check", "--target", "project", "--checked", "ran at 19:32Z",
               "--result", "ok", "--body", "a run", store_dir=tmp_path) == 0
    assert "note: 19:32Z is later than this write's clock" in capsys.readouterr().err


def test_a_write_names_what_others_wrote_since_the_writers_last(tmp_path, capsys, monkeypatch):
    """A user's reply through the GUI mid-session reached the agent only by
    commit's per-author count, four times (2026-10-10, 2026-10-11). A write
    names each row someone else wrote or amended since the writer's previous
    one, as the summary prints it. A first write says nothing: the session
    start covered that. A row this write touched is not news."""
    clock = (f"2026-10-12T10:00:{s:02d}+00:00" for s in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    run("add", "question", "--target", "project", "--body", "ship it? " + "why " * 40,
        store_dir=tmp_path)
    q = capsys.readouterr().out.strip()
    run("add", "bug", "--target", "item:x", "--body", "x broke", "--author", "human",
        store_dir=tmp_path)
    bug = capsys.readouterr().out.strip()
    run("supersede", q, "--append", "--body", "yes, ship it", "--author", "human",
        store_dir=tmp_path)
    capsys.readouterr()
    run("add", "task", "--target", "project", "--body", "y", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert f"  waits on you, from human [bug] item:x  x broke  {bug}" in err, err
    assert "  waits on you, last by human [question, +1 amendment] project:  ship it? why" in err, err
    assert "\n    human added " in err and ": yes, ship it\n" in err, err
    run("add", "task", "--target", "project", "--body", "z", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err, "said once"
    run("resolve", bug, "--body", "fixed", "--author", "human", store_dir=tmp_path)
    capsys.readouterr()
    run("supersede", bug, "--add-tag", "seen", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err, "the entry this write touched"


def test_an_arc_seed_names_the_news_and_an_arc_write_without_rows_does_not(tmp_path, capsys,
                                                                           monkeypatch):
    """`arc seed` wrote rows and left `wrote` empty, so it said no news; an
    arc write with no rows has no place in the file to count news from, and
    the next row write would repeat it (2026-10-28)."""
    clock = (f"2026-10-12T10:00:{s:02d}+00:00" for s in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    run("add", "task", "--target", "project", "--body", "first", store_dir=tmp_path)
    run("add", "bug", "--target", "item:x", "--body", "x broke", "--author", "human",
        store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "create", "--name", "a", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    assert "previous write" not in capsys.readouterr().err
    run("arc", "seed", aid, "--scope", "item", "--name", "s1", store_dir=tmp_path)
    assert "from human [bug] item:x  x broke" in capsys.readouterr().err
    run("add", "task", "--target", "project", "--body", "z", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err, "said once"


def test_the_session_start_text_fits_the_hook_limit(tmp_path, capsys, monkeypatch):
    """Claude Code saves a hook's text past 10,000 characters to a file and
    gives the agent only its path and first 2,000 characters, and the handoff
    prints last. The hook's text drops rows, least needed first, each counted
    into its block's `+N more` line, until it fits, and a line says so."""
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    soon = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()
    kinds = [("task", {})] * 60 + [("bug", {"due": soon})] * 15 + \
        [("task", {"tags": ["priority"]})] * 15 + [("task", {"author": "human"})] * 15
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(
        json.dumps({"kind": k, "target": {"type": "item", "name": f"t{i}"},
                    "body": f"{k} {i}: " + "words " * 40, **extra}) + "\n"
        for i, (k, extra) in enumerate(kinds))))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    for i in range(10):
        run("arc", "create", "--name", f"an arc with a name of some length, number {i}",
            store_dir=tmp_path)
    for n in store.load(tmp_path)[:5]:              # the agent's, closed by the user
        run("resolve", n.id, "--author", "human", "--body", "done", store_dir=tmp_path)
    assert run("commit", "--all", "--wrap", "-m", "Next: pick up t1\n\nthe handoff paragraph, "
               + "about what the session did " * 15, store_dir=tmp_path) == 0
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    whole = capsys.readouterr().out
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    run("summary", "--hook", store_dir=tmp_path)
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert len(whole.encode("utf-16-le")) // 2 > summ.HOOK_CHARS, "the store must be over it"
    assert len(text.encode("utf-16-le")) // 2 <= summ.HOOK_CHARS
    assert "the handoff paragraph" in text and "more cut to fit the session-start hook" in text
    d = summ.summary(tmp_path, api.resolve(str(tmp_path)).cfg, reader="agent")
    fitted = summ.fit(d)
    for block in summ._TRIM:
        assert len(fitted[block]) + fitted[f"{block}_elided"] == \
            len(d[block]) + d[f"{block}_elided"], block
    assert fitted["fitted"] == sum(len(d[b]) - len(fitted[b]) for b in summ._TRIM)
    assert len(fitted["waiting"]) == len(d["waiting"]) and fitted["due"], \
        "the open list goes before the due rows"
    small = summ.summary(tmp_path, api.resolve(str(tmp_path)).cfg, reader="agent") | \
        {"heads": [], "due": [], "priority": [], "people": []}
    assert summ.fit(small) == small, "under the limit, nothing changes"


def test_a_handoff_too_long_for_the_hook_is_clipped_last(tmp_path, capsys, monkeypatch):
    """`fit` never clipped the wrap: an 11.2k-character handoff dropped every
    row, an overdue one too, and still ran over the hook's limit, past which
    the agent gets a file path and 2,000 characters (audit 2026-10-28)."""
    run("add", "task", "--target", "project", "--body", "late", "--due", "2000-01-01",
        store_dir=tmp_path)
    assert run("commit", "--all", "--wrap", "-m", "Next: the gist\n\n" + "a long handoff. " * 800,
               store_dir=tmp_path) == 0
    capsys.readouterr()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    run("summary", "--hook", store_dir=tmp_path)
    text = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert len(text.encode("utf-16-le")) // 2 <= summ.HOOK_CHARS
    assert "Next: the gist" in text and "a long handoff." in text
    assert (f"git -C {shlex.quote(str(tmp_path))} log -1 --grep='^Wrap: ' prints it whole"
            in text), text[-300:]


def test_a_sessions_first_write_skips_what_its_start_summary_printed(tmp_path, capsys,
                                                                      monkeypatch):
    """The floor was the writer's previous write, so a session's first write
    repeated, as news, the rows its session-start summary had printed, and
    the agent went on without a word (2026-10-13). A row written after that
    summary is still news."""
    clock = (f"2026-10-13T10:00:{s:02d}+00:00" for s in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    run("add", "task", "--target", "project", "--body", "earlier", store_dir=tmp_path)
    run("add", "bug", "--target", "item:x", "--body", "x broke", "--author", "human",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=tmp_path)
    assert "x broke" in capsys.readouterr().out
    run("add", "task", "--target", "project", "--body", "y", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err, "session start printed it"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")          # the user, at a terminal
    run("add", "bug", "--target", "item:z", "--body", "z broke", "--author", "human",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    capsys.readouterr()
    run("add", "task", "--target", "project", "--body", "w", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert "z broke" in err and "x broke" not in err, err
    run("add", "note", "--target", "project", "--body", "the user's words", "--author", "human",
        store_dir=tmp_path)
    capsys.readouterr()
    run("add", "task", "--target", "project", "--body", "v", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err, \
        "an entry this session wrote in the user's words is not news to it"


def test_commit_names_what_others_wrote_since_the_session_began_or_last_committed(
        tmp_path, capsys, monkeypatch):
    """A write names someone else's rows once, and an agent piped that write
    through `tail -1`: the user's answers waited hours for the next session
    start (2026-11-03). `commit` names them again, from the later of this
    session's start summary and its previous commit; never a row this session
    wrote in the user's words, and nothing outside a session."""
    clock = (f"2026-10-13T10:00:{s:02d}+00:00" for s in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")

    def by_human(body):                 # the user, at a terminal or in the GUI
        with monkeypatch.context() as m:
            m.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
            run("add", "bug", "--target", "item:x", "--body", body, "--author", "human",
                store_dir=tmp_path)

    def commit() -> str:
        capsys.readouterr()
        run("commit", store_dir=tmp_path)     # 1 with none of the session's own to take
        return capsys.readouterr().out

    by_human("x broke")
    out = commit()
    assert "left pending" in out and "someone else" not in out, "outside a session"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=tmp_path)
    run("add", "task", "--target", "project", "--body", "mine", store_dir=tmp_path)
    by_human("y broke")
    run("add", "note", "--target", "project", "--body", "the user's words", "--author", "human",
        store_dir=tmp_path)
    out = commit()
    assert "note: written by someone else since this session's start:\n" in out, out
    assert "y broke" in out and "x broke" not in out and "the user's words" not in out, out
    by_human("z broke")
    out = commit()
    assert "note: written by someone else since your previous commit:\n" in out, out
    assert "z broke" in out and "y broke" not in out, out
    assert "someone else" not in commit(), "each row once a commit"


def test_a_row_in_the_users_words_stays_the_sessions_own_past_anothers_commit(
        tmp_path, capsys, monkeypatch):
    """A commit from another process, serve's or one outside any session,
    emptied the record of which session wrote each row, and the next write
    and commit named a row this session wrote in the user's words as someone
    else's (2026-11-11). The user's own edit of that row after the commit is
    still news."""
    clock = (f"2026-10-13T10:00:{s:02d}+00:00" for s in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=tmp_path)
    run("add", "task", "--target", "project", "--body", "mine", store_dir=tmp_path)
    capsys.readouterr()
    words = _add(tmp_path, capsys, "note", "--target", "project", "--body", "the user's words",
                 "--author", "human")

    def outside(*a):                    # serve, or the user at a terminal
        with monkeypatch.context() as m:
            m.delenv("CLAUDE_CODE_SESSION_ID")
            run(*a, store_dir=tmp_path)
        capsys.readouterr()

    outside("commit", "--all")
    run("add", "task", "--target", "project", "--body", "after", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err
    run("commit", store_dir=tmp_path)
    assert "someone else" not in capsys.readouterr().out
    outside("supersede", words, "--append", "--body", "the user's reply", "--author", "human")
    run("add", "task", "--target", "project", "--body", "later", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert "note: written by someone else since your previous write:" in err
    assert "the user's reply" in err, err


def test_news_past_its_cap_names_the_listing_for_this_store(tmp_path, capsys, monkeypatch):
    """`+N more` named `symbion list --since T`, which under `--dir` lists
    the default store (audit, 2026-11-12)."""
    clock = iter(f"2026-10-16T10:{m:02d}:00+00:00" for m in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    run("add", "task", "--target", "project", "--body", "mine", store_dir=tmp_path)
    for i in range(cli._NEWS_CAP + 2):
        run("add", "note", "--target", "project", "--body", f"theirs {i}", "--author", "human",
            store_dir=tmp_path)
    capsys.readouterr()
    run("add", "task", "--target", "project", "--body", "later", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert re.search(r"\n  \+2 more: symbion --dir \S+ list --since 2026-10-16T10:01:00\+00:00\n",
                     err), err


def test_the_news_floor_is_the_writers_row_above_this_write(tmp_path, capsys, monkeypatch):
    """The floor was the writer's last row stamped before the command began,
    and a stamp holds whole seconds. A write in the second the next command
    began did not count, and commands run in parallel all began before any of
    them wrote: each printed the same news (2026-10-15).
    By place in the file instead: the writer's last row above this write."""
    monkeypatch.setattr(store, "_now_iso", lambda: "2026-10-16T10:00:00+00:00")
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")

    def add(body, *extra):
        run("add", "task", "--target", "project", "--body", body, *extra, store_dir=tmp_path)
        return capsys.readouterr()
    add("first")
    bug = add("x broke", "--author", "human").out.strip()
    err = add("all in one second").err
    assert f"from human [task] project:  x broke  {bug}" in err, err
    assert "previous write" not in add("still that second").err, "said once"
    add("y broke", "--author", "human")
    out = add("mine to edit")
    assert "y broke" in out.err, out.err
    run("supersede", out.out.strip(), "--body", "edited", store_dir=tmp_path)
    assert "previous write" not in capsys.readouterr().err, \
        "the version it replaced is the writer's row above it, after y"
    add("v broke", "--author", "human")
    run("supersede", bug, "--add-tag", "seen", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert "v broke" in err and "x broke" not in err, err

    clock = (f"2026-10-16T10:00:{s:02d}+00:00" for s in range(1, 60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    add("z broke", "--author", "human")
    real = api.add_fields

    def parallel(ctx, fields):          # another command's write lands first
        monkeypatch.setattr(api, "add_fields", real)
        real(ctx, [dict(fields[0], body="the other command's")])
        return real(ctx, fields)
    monkeypatch.setattr(api, "add_fields", parallel)
    assert "previous write" not in add("this command's").err, \
        "the other command's row is above this one, and its news was its own"

    def after(ctx, fields):             # someone else writes after this write
        monkeypatch.setattr(api, "add_fields", real)
        mine = real(ctx, fields)
        real(ctx, [dict(fields[0], body="w broke", author="human")])
        return mine
    monkeypatch.setattr(api, "add_fields", after)
    assert "w broke" not in add("before w").err, "news is what landed before this write"
    assert "w broke" in add("after w").err


def test_a_write_to_an_old_id_names_the_row_it_changed(tmp_path, capsys):
    """`supersede b3d --body again` after b3d was superseded replaced the
    newer row's text, and `resolve` on a resolved row replaced its
    resolution; each printed only a new id (newcomer walk-through,
    2026-09-26). The fast-forward stays: it is what closes the race."""
    run("add", "bug", "--target", "item:x", "--body", "v1", store_dir=tmp_path)
    old = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    run("supersede", old, "--body", "v2", store_dir=tmp_path)
    tip = capsys.readouterr().out.strip()
    old = _earlier(tmp_path, capsys, tip)
    assert run("supersede", old, "--body", "v3", store_dir=tmp_path) == 0
    assert f"note: {old} was superseded by {tip}; this applies to {tip}" in \
        capsys.readouterr().err
    head = store.heads(store.load(tmp_path))[0]
    assert run("resolve", head.id, store_dir=tmp_path) == 0
    assert _sans_pending(capsys.readouterr().err) == "", "a live open head: nothing to say"
    head = store.heads(store.load(tmp_path))[0]
    rows = len(store.load(tmp_path))
    assert run("resolve", head.id, store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert f"note: {head.id} is already resolved" in err
    # It went on to say `edited in place`: with nothing to add, nothing is
    # written, and the id printed is the row's own (2026-10-09 review).
    assert "nothing to add, so nothing was written" in err and "in place" not in err, err
    assert out.strip() == head.id and len(store.load(tmp_path)) == rows


def test_resolve_on_a_resolved_entry_refuses_and_names_supersede(tmp_path, capsys):
    """A second `resolve --result` on a resolved prediction wrote a second
    judgment, and a prediction keeps each addition below its registration
    (2026-10-31). The user chose a refusal (2026-11-02): supersede corrects
    a resolved entry. A bare repeat still writes nothing at exit 0."""
    pid = _add(tmp_path, capsys, "prediction", "--target", "item:p", "--checked", "the run",
               "--body", "x rises")
    assert run("resolve", pid, "--result", "rose", store_dir=tmp_path) == 0
    capsys.readouterr()
    rows = len(store.load(tmp_path))
    for extra in (["--result", "rose again"], ["--body", "and why"], ["--add-tag", "t"],
                  ["--ref", "item:r"]):
        assert run("resolve", pid, *extra, store_dir=tmp_path) == 1, extra
        out, err = capsys.readouterr()
        assert out == "" and err.startswith(
            f"resolve: {pid} is already resolved, so nothing was written; "
            f"`symbion supersede {pid[-10:]} --append --body TEXT` adds below it"), err
    assert len(store.load(tmp_path)) == rows
    assert run("supersede", pid, "--append", "--body", "and why", store_dir=tmp_path) == 0


def test_text_a_human_reads_says_what_it_means(tmp_path, capsys, monkeypatch):
    """From the newcomer walk-through (2026-09-26): `tags` on a store with
    none printed nothing; `2 notes uncommitted` read as unsaved; the
    summary's `before a write: load the symbion skill` line is for an agent,
    and a human at a terminal read it as noise."""
    run("add", "note", "--target", "project", "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("tags", store_dir=tmp_path)
    assert capsys.readouterr().out == "no tags yet (add --tag NAME)\n"
    home = Path(os.environ["HOME"])
    (home / cli._SKILL_LINK).mkdir(parents=True)
    (home / cli._SKILL_LINK / "SKILL.md").write_text("x")
    run("summary", store_dir=tmp_path)
    piped = capsys.readouterr().out
    assert re.search(r"1 entry not yet in the store's git \(symbion --dir \S+ commit\)\n", piped), piped
    assert "load the symbion skill" in piped, "a pipe is how the hook and agents read it"
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("summary", store_dir=tmp_path)
    assert "load the symbion skill" not in capsys.readouterr().out
    p = cli._build_parser(frozenset({"item"}), frozenset(), frozenset(), tmp_path,
                          K.DEFAULT_KINDS)
    init = p._subparsers._group_actions[0].choices["init"]
    assert init.description and "~/.agents/skills" in init.description
    assert "the symbion plugin carries both" in init.description


def test_a_checklist_takes_one_try(tmp_path, capsys):
    """A newcomer needed four tries for a three-step checklist (2026-09-26):
    `arc create` required a --scope nothing explained, `arc seed` required
    one though the arc had its own, and `seeded 3 new task(s)` printed no
    ids to tick. --scope defaults (mixed on create; on seed the arc's own
    when seedable, else item for --name); seed prints ids like add."""
    assert run("arc", "create", "--name", "Release", store_dir=tmp_path) == 0
    aid = capsys.readouterr().out.strip()
    assert store.load_arcs(tmp_path)[0].target_scope == "mixed"
    assert run("arc", "seed", aid, "--name", "changelog", "--name", "tag",
               store_dir=tmp_path) == 0
    out = capsys.readouterr()
    ids = out.out.split()
    assert _sans_pending(out.err) == "seeded 2 new task(s)\n", out.err
    assert [n.id for n in store.load(tmp_path)] == ids
    assert {n.target.name for n in store.load(tmp_path)} == {"changelog", "tag"}
    run("arc", "create", "--name", "Items", "--scope", "item", store_dir=tmp_path)
    iid = capsys.readouterr().out.strip()
    assert run("arc", "seed", iid, "--name", "x", store_dir=tmp_path) == 0
    assert run("arc", "seed", aid, store_dir=tmp_path) == 2, "no names, no seedable scope"
    assert "--scope" in capsys.readouterr().err
    p = cli._build_parser(frozenset({"item"}), frozenset({"item", "mixed", "project"}),
                          frozenset({"item"}), tmp_path, K.DEFAULT_KINDS)
    arc = p._subparsers._group_actions[0].choices["arc"]
    assert "`add task --arc ID" in " ".join(arc.format_help().split())


def test_session_start_names_open_rows_a_person_wrote(tmp_path, capsys, monkeypatch):
    """A person's rows were invisible to agents when their kind was parked:
    the user's `idea` in one adopter store went unseen by every session,
    and an agent's `symbion commit` swept it in without a word (measured
    2026-09-24). The summary names open rows, parked included, by anyone
    other than its reader, once each, capped; not on a terminal, where the
    reader is the person. The label is the row's, not the block's: a person's
    row the heads block prints carries `from <author>` there, or the
    attribution would depend on which side of the cap the row fell. A parked
    row waits on no one (2026-11-29), so the cap holds a person's ideas."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    run("add", "task", "--target", "item:mine", "--body", "an agent's", store_dir=tmp_path)
    run("add", "task", "--target", "item:t", "--body", "alice's task", "--author", "alice",
        store_dir=tmp_path)
    for i in range(4):
        run("add", "idea", "--target", f"item:i{i}", "--body", f"alice idea {i}",
            "--author", "alice", store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out
    from_alice = [ln for ln in out.splitlines() if ln.startswith("  from alice [idea, parked]")]
    assert [ln.split("  ")[-2] for ln in from_alice] == \
        ["alice idea 3", "alice idea 2", "alice idea 1"], out
    assert from_alice[0].startswith("  from alice [idea, parked] item:i3"), from_alice[0]
    assert "  +1 more from others (--full)" in out.splitlines(), out
    assert out.count("alice's task") == 1, "an entry the heads block prints is not repeated"
    assert "  from alice [task] item:t" in out, \
        "attribution cannot depend on which side of the cap an entry fell: " + out
    assert "an agent's" in out and "from claude" not in out
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("summary", store_dir=tmp_path)
    assert "from alice" not in capsys.readouterr().out


def test_a_project_row_that_repeats_an_open_rows_first_line_names_it(tmp_path, capsys):
    """The open-rows notice skips `project`, every row's fallback target, so
    a revision there landed as a second open box beside its head (measured
    2026-09-24: same bold first line, 27 minutes apart). On `project` it
    names only the open rows whose first line the new row repeats."""
    def add(body):
        run("add", "task", "--target", "project", "--body", body, store_dir=tmp_path)
        c = capsys.readouterr()
        return c.out.strip(), c.err
    first, _ = add("**The cache never expires on restart.**\n\ndetail one")
    _, err = add("**The build is slow on a cold cache.**\n\nother")
    assert "open on project" not in err, "distinct first lines stay silent"
    _, err = add("Done.\n\na")
    _, err = add("Done.\n\nb")                # not a twin: the second writes
    assert "already stored" not in err and "open on project" not in err, \
        "a short first line is not a title"
    _, err = add("The cache never expires on RESTART.\n\nrevised detail")
    assert "note: 1 open on project: with this title; " in err, err
    # each row with its lead, so a duplicate shows without a `show` (2026-10-07)
    assert f"\nnote:   {first}  The cache never expires on restart. detail one\n" in err, err
    _, err = add("The cache never expires on restart. It drops every entry at boot.")
    assert "open on project: with this title; " in err, "a plain line's title is its first sentence"
    # The measured pair: a bold title with its detail on the same line, then
    # the same title alone. The title is the bold lead, else the first sentence.
    lead, _ = add("**Handoffs keep symbion workarounds after the fix.** one handoff still says X.")
    _, err = add("**Handoffs keep symbion workarounds after the fix.**\n\nDone: a, b.")
    assert f"\nnote:   {lead}  Handoffs keep symbion workarounds" in err, err


def test_context_on_a_commit_git_does_not_know_says_so(repo, tmp_path, capsys):
    """`context --commit deadbeef` read `0 notes` at exit 0 (doc claims
    audit, 2026-09-27). A rebased-away commit keeps its rows, so the name
    is still matched as typed; stderr says git does not know it."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    assert run("context", "--commit", "deadbeef", store_dir=store_dir) == 0
    assert "git does not know commit 'deadbeef'" in capsys.readouterr().err
    run("context", "--commit", "HEAD", store_dir=store_dir)
    assert capsys.readouterr().err == ""


def test_a_write_on_a_commit_git_does_not_know_says_so(repo, tmp_path, capsys):
    """`add --target commit:<typo>` stored the typed string with nothing
    said, where `context --commit` names the miss (2026-10-09 review)."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    note = "note: git does not know commit 'deadbeef' here; taken as typed"
    assert run("add", "note", "--target", "commit:deadbeef", "--body", "stub", store_dir=store_dir) == 0
    assert note in capsys.readouterr().err
    assert run("add", "note", "--target", "project", "--ref", "commit:deadbeef", "--body", "stub",
               store_dir=store_dir) == 0
    assert note in capsys.readouterr().err
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True).stdout.strip()
    for name in ("HEAD", head):
        assert run("add", "note", "--target", f"commit:{name}", "--body", "stub", store_dir=store_dir) == 0
        assert "git does not know" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["list", "--json"], ["context", "--json"],
                                  ["arc", "list", "--json"]])
def test_a_json_read_of_an_absent_store_says_so_on_stderr(tmp_path, capsys, argv):
    """A wrong --dir read as an empty store: `list --json` printed `[]` at
    exit 0 with empty stderr (doc claims audit, 2026-09-27). The shape and
    the exit stay, since a consumer parses them; stderr names the path.
    `summary --json` keeps its `store: null` gate and says nothing."""
    gone = tmp_path / "no-such-store"
    assert run(*argv, store_dir=gone) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) is not None
    assert f"symbion: no store at {gone}" in out.err, out.err
    if argv[0] == "context":
        # summary's gate: a client that reads only stdout and the exit code
        # showed "no notes" for a missing store (2026-10-03)
        assert json.loads(out.out)["store"] is None
    assert run("summary", "--json", store_dir=gone) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["store"] is None and out.err == ""


def test_an_arc_target_or_ref_names_an_arc(tmp_path, capsys):
    """`--arc-id` had to name an arc and `--target arc:nosuch` did not: the
    row was on nothing (doc claims audit, 2026-09-27)."""
    run("arc", "create", "--name", "Real", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    for argv in (["add", "note", "--target", "arc:nosuch", "--body", "x"],
                 ["add", "note", "--target", "project", "--ref", "arc:nosuch", "--body", "x"]):
        assert run(*argv, store_dir=tmp_path) == 1, argv
        assert "no arc 'nosuch'" in capsys.readouterr().err
    assert run("add", "note", "--target", f"arc:{aid}", "--ref", f"arc:{aid}",
               "--body", "x", store_dir=tmp_path) == 0
    assert store.heads(store.load(tmp_path))[0].refs == (), "a self-ref is dropped"
    capsys.readouterr()
    assert run("add", "note", "--target", "project", "--ref", f"arc:{aid}", "--body", "x",
               store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    assert run("add", "note", "--target", f"arc:{aid}", "--body", "y", store_dir=tmp_path) == 0
    assert run("supersede", nid, "--ref", "arc:nosuch", store_dir=tmp_path) == 1
    assert run("resolve", nid, "--ref", "arc:nosuch", store_dir=tmp_path) == 1
    assert len(store.load(tmp_path)) == 3


def test_an_open_pre_registration_names_its_registration_date(tmp_path, capsys):
    """14 of 14 open prediction heads in three adopter stores opened with
    "PRE-REGISTERED <date>" (measured 2026-09-26): an amendment is a new row,
    so the head's own date is not the registration, and nothing printed the
    root's. The session-start line names it; the body can lead with the claim."""
    _declare(tmp_path, PREREG)
    root = store.add(tmp_path, kind="prediction", target={"type": "item", "name": "p"},
                     status="open", checked="the sweep", body="falsified if X",
                     created_at="2026-09-20T12:00:00+00:00")
    run("supersede", root.id, "--append", "--body", "amended", store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "item:p" in ln)
    assert line.startswith("  [prediction, registered 2026-09-20, +1 amendment] "
                           "item:p  falsified if X"), line


def test_the_summary_counts_the_amendments_its_line_cannot_show(tmp_path, capsys):
    """A digest prints a body's start, so `--append` never reaches it: a
    prediction's corrected registration time printed its typo until the row
    resolved (dogfood, 2026-09-30). An appended body counts; a rewrite (whose
    new start is printed), a tag change and a first body do not."""
    def add(name, body):
        run("add", "task", "--target", f"item:{name}", "--body", body, store_dir=tmp_path)
        return capsys.readouterr().out.strip()
    two, other = add("two", "at ~10:00Z"), add("other", "v1")
    first = store.add(tmp_path, kind="task", target={"type": "item", "name": "first"}).id
    for argv in (["supersede", two, "--append", "--body", "no, 09:41Z"],
                 ["supersede", two, "--add-tag", "x"],
                 ["supersede", two, "--append", "--body", "and again"],
                 ["supersede", other, "--body", "v2, rewritten longer"],
                 ["supersede", other, "--add-tag", "x"],
                 ["supersede", first, "--append", "--body", "a first body"]):
        _commit(tmp_path, capsys)            # each edit its own row
        assert run(*argv, store_dir=tmp_path) == 0
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert next(ln for ln in lines if "item:two" in ln).startswith(
        "  [task, +2 amendments] item:two  at ~10:00Z"), lines
    assert all("amendment" not in ln for ln in lines if "item:two" not in ln), lines
    run("summary", "--json", store_dir=tmp_path)
    heads = json.loads(capsys.readouterr().out)["heads"]
    assert {h["target"]: h.get("amendments") for h in heads} == \
        {"item:two": 2, "item:other": None, "item:first": None}


def test_from_names_who_raised_a_row_and_last_who_wrote_its_head(tmp_path, capsys,
                                                                 monkeypatch):
    """`from <author>` named the head's author, so an amendment relabelled a
    request: the user's task, amended by Codex, printed `from codex`, and one
    the reader amended lost its label, left the block of rows by others, and
    read as the agent's own (the user's call, 2026-10-02: name both)."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def add(kind, name, author):
        run("add", kind, "--target", f"item:{name}", "--body", name, "--author", author,
            store_dir=tmp_path)
        return capsys.readouterr().out.strip()

    def append(nid, author):
        assert run("supersede", nid, "--append", "--body", "more", "--author", author,
                   store_dir=tmp_path) == 0
        capsys.readouterr()
    append(add("task", "relabelled", "alice"), "codex")
    append(add("idea", "amended-by-me", "alice"), "claude")
    append(add("idea", "mine-amended", "claude"), "alice")
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out

    def line(name):
        return next((ln.strip() for ln in out.splitlines() if f"item:{name} " in ln), "")
    assert line("relabelled").startswith("from alice, last by codex [task, +1 amendment] "), out
    assert line("amended-by-me").startswith("from alice, last by claude [idea, parked, +1 amendment] "), out
    assert line("mine-amended").startswith("last by alice [idea, parked, +1 amendment] "), out


def test_rows_that_wait_on_the_reader_are_counted_first_and_lead_their_block(
        tmp_path, capsys, monkeypatch):
    """SKILL.md's rule, "an open row someone else wrote is a request to
    you", loaded after the summary was read, and it also covered a row the
    reader answered last (2026-10-14). The summary opens on the count of the
    rows whose newest word is someone else's and lists them under it, ahead
    of every other block: spread over the blocks, after a wrap they sat among
    the reader's own, and three of four fresh agents read the lines under the
    count as those rows (2026-10-14). A due one keeps its phrase. A
    pre-registration asks for nothing until it comes due."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    import datetime as dt
    soon = (dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=2)).isoformat()

    def add(name, *a):
        run("add", "task", "--target", f"item:{name}", "--body", name, "--author", "alice", *a,
            store_dir=tmp_path)
        return capsys.readouterr().out.strip()
    add("waits0")
    add("waits1", "--due", soon)
    run("supersede", add("answered"), "--append", "--body", "my answer", store_dir=tmp_path)
    run("add", "prediction", "--target", "item:p", "--checked", "the sweep", "--body", "x rises",
        "--author", "alice", store_dir=tmp_path)
    run("add", "task", "--target", "item:mine", "--tag", "priority", "--body", "mine",
        store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[1:4] == [
        "  2 open entries wait on you: someone else wrote the newest word on each; act on them "
        "or name them to the user before other work",
        next(ln for ln in lines if ln.startswith("  due in 2d from alice [task] item:waits1 ")),
        next(ln for ln in lines if ln.startswith("  from alice [task] item:waits0 "))], lines
    assert sum("item:waits1 " in ln for ln in lines) == 1, "the due block does not repeat it"
    assert any(ln.startswith("  from alice, last by claude [task, +1 amendment] item:answered ")
               for ln in lines), lines
    run("summary", "--full", "--json", store_dir=tmp_path)
    d = json.loads(capsys.readouterr().out)
    assert [w["target"] for w in d["waiting"]] == ["item:waits1", "item:waits0"]
    assert d["waiting"][0]["phrase"] == "due in 2d" and "phrase" not in d["waiting"][1]
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    run("summary", store_dir=tmp_path)
    assert "wait on you" not in capsys.readouterr().out, "at a terminal the reader is the person"


def test_the_summary_names_no_reader_where_no_one_set_one(tmp_path, capsys, monkeypatch):
    """The reader defaults to the store's git user.name, and the header
    compared it with the cwd's: a person's summary in a project that commits
    as its agent read `(for Dana)`, a setting nobody made (audit, 2026-12-16)."""
    monkeypatch.delenv("SYMBION_AUTHOR", raising=False)
    monkeypatch.setattr(store, "agent_marker", lambda: None)
    monkeypatch.setattr(api, "_git_user_name", lambda cwd=None: "Dana" if cwd else "claude-bot")
    run("add", "task", "--target", "item:t", "--body", "a task", store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    assert "(for " not in capsys.readouterr().out.splitlines()[0]


def test_the_summary_names_a_reader_its_agent_would_not_be(tmp_path, capsys, monkeypatch):
    """A `$SYMBION_AUTHOR` left exported made a Claude Code session read as
    another author: the block of what waits on you listed the agent's own
    questions, and was nearly reported as its view (2026-10-16).
    The first line names the reader when it is not the shell's agent's own
    name, as Codex's hook sets it."""
    run("add", "question", "--target", "item:q", "--body", "which?", "--author", "claude",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDECODE", "1")

    def first(*env):
        monkeypatch.delenv("SYMBION_AUTHOR", raising=False)
        for name in env:
            monkeypatch.setenv("SYMBION_AUTHOR", name)
        capsys.readouterr()
        run("summary", store_dir=tmp_path)
        return capsys.readouterr().out.splitlines()[0]
    assert first("other-agent").endswith(
        " (for other-agent): open outside arcs: bug 0, task 0, question 1, prediction 0")
    assert "(for " not in first()
    assert "(for " not in first("claude"), "the agent's own name"
    monkeypatch.setenv("SYMBION_AUTHOR", "other-agent")
    run("summary", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)["reader"] == "other-agent"


def test_the_line_someone_else_added_prints_below_the_lead(tmp_path, capsys, monkeypatch):
    """A user's answer appended to a question sits at the body's end, and a
    digest prints the start: two sessions in a row relayed answered decisions
    as pending, `last by <name>` the only sign (2026-10-07). The newest
    amendment by someone other than the reader prints its first new line,
    unless the clipped lead already shows it; the reader's own `noted` after
    it does not hide it. It says when the lead was rewritten after it: an
    answer the reader had already acted on read as a fresh answer to the new
    lead (2026-10-07). An append, `noted`, is no rewrite of the lead."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    sec = iter(range(60))

    def w(*argv):
        # one second per write: under load, real time passed a minute and `just now` read `1m ago`
        monkeypatch.setenv("SYMBION_NOW", f"2026-01-10T10:00:{next(sec):02d}+00:00")
        assert run(*argv, store_dir=tmp_path) == 0
        nid = capsys.readouterr().out.strip()
        _commit(tmp_path, capsys)             # each edit its own row
        return nid
    asked = w("add", "task", "--target", "item:asked", "--body", "ship it?\n\n" + "a reason. " * 30)
    answered = w("supersede", asked, "--append", "--body", "yes, ship it", "--author", "alice")
    noted = w("supersede", answered, "--append", "--body", "noted")
    w("supersede", noted, "--add-tag", "x", "--author", "alice")    # adds no line
    gone = w("add", "task", "--target", "item:gone", "--body", "g")
    gone = w("supersede", gone, "--append", "--body", "an answer", "--author", "alice")
    w("supersede", gone, "--drop-added", "--body", "g, rewritten without it")
    mine = w("add", "task", "--target", "item:mine", "--body", "m")
    w("supersede", mine, "--append", "--body", "my own amendment")
    led = w("add", "task", "--target", "item:led", "--body", "l")
    redone = w("add", "task", "--target", "item:redone", "--body", "do it?\n\n" + "why. " * 30)
    redone = w("supersede", redone, "--append", "--body", "go ahead", "--author", "alice")
    w("supersede", redone, "--prepend", "--body", "DONE: did it. OPEN: the next part?")
    w("supersede", led, "--prepend", "--body", "DECIDED", "--author", "alice")

    def below(out, name):
        lines = out.splitlines()
        i = next(i for i, ln in enumerate(lines) if f"item:{name} " in ln)
        return lines[i + 1] if i + 1 < len(lines) else ""
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out
    want = "    alice added just now: yes, ship it"
    assert below(out, "asked") == want, out
    assert below(out, "redone") == "    alice added just now, lead rewritten since: go ahead", out
    assert " added " not in below(out, "mine") + below(out, "led") + below(out, "gone"), out
    run("summary", "--json", store_dir=tmp_path)
    d = json.loads(capsys.readouterr().out)
    heads = {h["target"]: h for h in d["heads"] + d["waiting"]}      # asked waits on the reader
    a = heads["item:asked"]
    assert (a["added"], a["added_by"], a["lead_rewritten_since"]) == ("yes, ship it", "alice", False)
    assert heads["item:redone"]["lead_rewritten_since"] is True
    run("list", "--all", "--json", "--limit", "0", store_dir=tmp_path)
    assert a["added_at"] == next(r["created_at"] for r in json.loads(capsys.readouterr().out)
                                 if r["author"] == "alice" and r["body"].endswith("ship it"))
    assert not any("added" in heads[f"item:{t}"] for t in ("mine", "led", "gone"))
    run("list", "--status", "open", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert want in out.splitlines(), out
    assert out.count(" added ") == 2, out


def test_a_waiting_row_says_what_its_newest_word_changed(tmp_path, capsys, monkeypatch):
    """The user starred an idea, and it waited on the agent under the line
    `phreakocious added 5d ago: …`, a link the agent had answered since: a
    link that changes fields and no text printed nothing (2026-10-16). The
    newest link, when someone else's, says what it changed, under the lines
    added before it. Since 2026-10-22 such a link alone waits on no one
    (test_an_edit_by_someone_else_with_no_text_waits_on_no_one), so here
    someone else's text comes before it. Since 2026-11-29 a parked row waits
    on no one, so the starred row is a task."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def w(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        nid = capsys.readouterr().out.strip()
        _commit(tmp_path, capsys)             # each edit its own row
        return nid
    star = w("add", "task", "--target", "item:star", "--body", "look at this", "--author", "alice")
    star = w("supersede", star, "--append", "--body", "looked: it holds")
    star = w("supersede", star, "--append", "--body", "and the next one?", "--author", "alice")
    w("supersede", star, "--add-tag", "priority", "--author", "alice")
    tag = w("add", "task", "--target", "item:tag", "--body", "do this", "--author", "alice")
    tag = w("supersede", tag, "--append", "--body", "on it")
    tag = w("supersede", tag, "--append", "--body", "and that", "--author", "alice")
    w("supersede", tag, "--add-tag", "later", "--due", "2030-01-01", "--author", "alice")
    w("supersede", w("add", "task", "--target", "item:mine", "--body", "m"), "--add-tag", "x")
    run("summary", "--full", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    at = {name: next(i for i, ln in enumerate(lines) if f"item:{name} " in ln)
          for name in ("star", "tag", "mine")}
    assert lines[at["star"] + 1] == "    alice starred it just now", lines
    assert lines[at["tag"] + 1] == "    alice changed its due date, tags just now", lines
    assert sum("starred it" in ln or "changed its" in ln for ln in lines) == 2, \
        "the reader's own retag is no news"
    run("summary", "--json", store_dir=tmp_path)
    w_ = {r["target"]: r for r in json.loads(capsys.readouterr().out)["waiting"]}
    assert (w_["item:star"]["changed"], w_["item:star"]["changed_by"]) == ("starred it", "alice")


def test_an_edit_by_someone_else_with_no_text_waits_on_no_one(tmp_path, capsys, monkeypatch):
    """Someone else's options on the agent's own questions put each in its
    `wait on you` block (2026-10-22). The user ruled out every edit with
    no body text: options, a star, a tag, a due date, an arc. Text below
    still waits, and the GUI's `asks` reads as `waits` does."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def w(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        nid = capsys.readouterr().out.strip()
        _commit(tmp_path, capsys)             # each edit its own row
        return nid
    arc = w("arc", "create", "--name", "x")
    for name, *edit in (("opts", "--option", "a", "--option", "b"), ("star", "--add-tag", "priority"),
                        ("tag", "--add-tag", "later"), ("due", "--due", "2030-01-01"),
                        ("arc", "--arc-id", arc), ("text", "--append", "--body", "and this?")):
        nid = w("add", "question", "--target", f"item:{name}", "--body", "which?")
        w("supersede", nid, *edit, "--author", "alice")
    run("summary", "--json", store_dir=tmp_path)
    d = json.loads(capsys.readouterr().out)
    assert [r["target"] for r in d["waiting"]] == ["item:text"], d["waiting"]
    assert [r["target"] for r in d["priority"]] == ["item:star"], "a star still prints"
    loaded = store.load(tmp_path)
    by_id = {n.id: n for n in loaded}
    assert [n.target.name for n in store.heads(loaded)
            if summ.asks("claude", by_id, n)] == ["text"]


def test_a_parked_row_waits_on_no_one_and_still_prints(tmp_path, capsys, monkeypatch):
    """Parked means parked (the vocabulary spec, 2026-09-08), but `waits`
    held parked rows: the user's own ideas, and one an agent wrote in the
    user's words, led every later session as rows to act on before other
    work (2026-11-26). A parked row waits on no one, however it was parked;
    the block of rows by others still prints it."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def add(kind, name, *a):
        run("add", kind, "--target", f"item:{name}", "--body", name, "--author", "alice", *a,
            store_dir=tmp_path)
        return capsys.readouterr().out.strip()
    add("idea", "born-parked")
    run("supersede", add("task", "parked-later"), "--kind", "idea", "--append",
        "--body", "parking as an idea for now", "--author", "alice", store_dir=tmp_path)
    add("task", "asked")
    capsys.readouterr()
    run("summary", "--full", "--json", store_dir=tmp_path)
    d = json.loads(capsys.readouterr().out)
    assert [r["target"] for r in d["waiting"]] == ["item:asked"], d["waiting"]
    assert sorted(r["target"] for r in d["people"]) == ["item:born-parked", "item:parked-later"]


def test_an_answer_below_an_edited_lead_still_prints(tmp_path, capsys, monkeypatch):
    """A user answered by rewriting the body: the lead lost its last
    sentence, and the answer went on a line below it. The first changed line
    was the edited lead, which the summary already shows, so the answer never
    printed (2026-10-11). The line printed is the first new one the lead does
    not show."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    assert run("add", "question", "--target", "item:asked", "--body",
               "keep it or flip it? " + "why. " * 30 + "Answer with resolve --body.",
               store_dir=tmp_path) == 0
    asked = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    assert run("supersede", asked, "--body", "keep it or flip it? " + "why. " * 30
               + "\n\nb. a would mislead",
               "--author", "alice", store_dir=tmp_path) == 0
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "    alice added just now: b. a would mislead" in out.splitlines(), out


def test_each_other_author_keeps_a_line_below_the_lead(tmp_path, capsys, monkeypatch):
    """The user answered an agent's question `approved.`, then a reviewer
    appended a relay: the agent's summary printed the reviewer's line alone,
    and the answer reached it only by `show` (2026-10-14). Each other author's
    newest line prints, oldest first; an author whose newest line the lead
    shows prints none, and does not hide an earlier author's."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    sec = iter(range(60))

    def w(*argv):
        # one second per write: under load, real time passed a minute and `just now` read `1m ago`
        monkeypatch.setenv("SYMBION_NOW", f"2026-01-10T10:00:{next(sec):02d}+00:00")
        assert run(*argv, store_dir=tmp_path) == 0
        nid = capsys.readouterr().out.strip()
        _commit(tmp_path, capsys)
        return nid
    asked = w("add", "question", "--target", "item:rig", "--body", "a rig?\n\n" + "why. " * 30)
    asked = w("supersede", asked, "--append", "--body", "approved.", "--author", "alice")
    asked = w("supersede", asked, "--append", "--body", "seconded", "--author", "carol")
    asked = w("supersede", asked, "--append", "--body", "relay: no second rig", "--author", "bob")
    w("supersede", asked, "--append", "--body", "noted")
    led = w("add", "question", "--target", "item:led", "--body", "l?\n\n" + "why. " * 30)
    led = w("supersede", led, "--append", "--body", "yes", "--author", "alice")
    w("supersede", led, "--prepend", "--body", "DECIDED", "--author", "bob")
    twice = w("add", "question", "--target", "item:twice", "--body", "t?\n\n" + "why. " * 30)
    twice = w("supersede", twice, "--append", "--body", "first", "--author", "alice")
    w("supersede", twice, "--append", "--body", "second", "--author", "alice")

    run("summary", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    i = next(i for i, ln in enumerate(lines) if "item:rig " in ln)
    assert lines[i + 1:i + 4] == ["    alice added just now: approved.",
                                  "    carol added just now: seconded",
                                  "    bob added just now: relay: no second rig"], lines
    i = next(i for i, ln in enumerate(lines) if "item:led " in ln)
    assert lines[i + 1] == "    alice added just now, lead rewritten since: yes", lines
    i = next(i for i, ln in enumerate(lines) if "item:twice " in ln)
    assert lines[i + 1] == "    alice added just now: second", lines
    assert sum(" added " in ln for ln in lines) == 5, lines
    run("summary", "--json", store_dir=tmp_path)
    d = json.loads(capsys.readouterr().out)
    rig = next(h for h in d["heads"] + d["waiting"] if h["target"] == "item:rig")
    assert (rig["added"], rig["added_by"]) == ("relay: no second rig", "bob")
    assert [a["added_by"] for a in rig["added_earlier"]] == ["alice", "carol"]
    run("list", "--status", "open", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "    alice added just now: approved." in out.splitlines(), out


def test_a_row_someone_else_closed_reaches_its_raiser_until_it_writes(tmp_path, capsys,
                                                                    monkeypatch):
    """A user answered an agent's question with `resolve --body`, and every
    summary block lists open rows, so the agent never saw the answer
    (2026-10-11). The raiser's summary names who closed the row and the line
    they added, until the raiser writes again. Not a row the raiser closed
    that someone re-tagged after, nor a row someone else raised."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def w(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        nid = capsys.readouterr().out.strip()
        _commit(tmp_path, capsys)
        return nid
    asked = w("add", "question", "--target", "item:asked", "--body", "flip it?\n\n" + "why. " * 30)
    done = w("add", "task", "--target", "item:done", "--body", "d")
    done = w("resolve", done, "--body", "did it")
    answer = w("resolve", asked, "--body", "flip it.", "--author", "alice")
    w("supersede", done, "--add-tag", "x", "--author", "alice")
    theirs = w("add", "task", "--target", "item:theirs", "--body", "t", "--author", "alice")
    w("resolve", theirs, "--author", "alice")

    run("summary", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    i = next(i for i, ln in enumerate(lines) if "closed by" in ln)
    assert lines[i].startswith("  closed by alice [question") and "item:asked" in lines[i], lines
    assert lines[i + 1] == "    alice added just now: flip it.", lines
    assert sum("closed by" in ln for ln in lines) == 1, lines
    run("summary", "--json", store_dir=tmp_path)
    c = json.loads(capsys.readouterr().out)["closed"]
    assert [(r["id"], r["closed_by"], r["added"]) for r in c] == [(answer, "alice", "flip it.")]

    w("add", "note", "--target", "item:asked", "--body", "flipped")
    run("summary", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)["closed"] == []


def test_waiting_lists_each_answer_until_its_reader_writes_on_it(tmp_path, capsys, monkeypatch):
    """A loop's tick asks one thing: did the user answer? The summary's own
    `closed by` line goes at the next write under the reader's name, which any
    session makes, so an hourly tick read nothing over an answer (2026-12-27)."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def at(clock, *argv):
        monkeypatch.setenv("SYMBION_NOW", f"2026-10-01T{clock}:00+00:00")
        assert run(*argv, store_dir=tmp_path) == 0
        return capsys.readouterr().out.strip()

    def alice(*argv):                       # in no agent's session
        with monkeypatch.context() as m:
            m.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
            return at(*argv, "--author", "alice")

    def start(clock):                       # a session's, and each compaction's in it
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
        at(clock, "summary", "--hook")

    def waiting(clock):
        return at(clock, "summary", "--waiting").splitlines()

    def ask(clock, name):
        return at(clock, "add", "question", "--target", f"item:{name}", "--body", f"{name}?")
    before, opened, closed = ask("08:00", "before"), ask("08:01", "opened"), ask("08:02", "closed")
    at("08:03", "add", "task", "--target", "item:mine", "--body", "my own work")
    alice("08:10", "resolve", before, "--body", "yes")
    at("08:20", "add", "note", "--target", "item:x", "--body", "a write past that answer")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    start("09:00")
    assert waiting("09:01") == ["nothing waits on you"]
    said = ask("09:05", "said")
    at("09:06", "resolve", said, "--body", "their words, by this session", "--author", "alice")
    assert waiting("09:07") == ["nothing waits on you"]
    at("09:08", "commit")
    assert waiting("09:09") == ["nothing waits on you"], "nor once a commit took it"
    alice("09:10", "supersede", opened, "--append", "--body", "go on")
    alice("09:11", "resolve", closed, "--body", "no")
    at("09:20", "add", "note", "--target", "item:x", "--body", "another session writes")
    start("09:30")
    assert "closed by" not in at("10:00", "summary")
    lines = waiting("10:00")
    assert lines[0] == ("1 open entry waits on you: someone else wrote the newest word on it; act on "
                        "it or name it to the user before other work")
    assert lines[1].startswith("  last by alice [question, +1 amendment] item:opened  opened? go on")
    me = f"symbion {cli._named_store(api.resolve(str(tmp_path)))}"
    assert lines[2] == ("1 closed entry has someone else's newest word: act on it; `"
                        f"{me} supersede ID --append --body TEXT` takes it off this list")
    assert lines[3].startswith("  closed by alice [question") and "item:closed  closed? no" in lines[3]
    assert len(lines) == 4, lines
    assert waiting("10:00") == lines, "a second look says the same"
    at("10:01", "supersede", opened, "--append", "--body", "going")
    at("10:02", "supersede", closed, "--append", "--body", "stopped")
    assert waiting("10:03") == ["nothing waits on you"]


def test_waiting_reads_as_the_browser_does_for_a_person(tmp_path, capsys, monkeypatch):
    """By an agent's rule every task an agent ever wrote waits on the person."""
    def add(kind, name, author):
        run("add", kind, "--target", f"item:{name}", "--body", name, "--author", author,
            store_dir=tmp_path)
        return capsys.readouterr().out.strip()
    add("task", "agents", "claude")
    mine = add("task", "mine", "user")
    done = add("task", "done", "user")
    capsys.readouterr()
    for tty in (False, True):
        monkeypatch.setattr(sys.stdout, "isatty", lambda: tty)
        assert run("summary", "--waiting", store_dir=tmp_path) == 0
        assert _ANSI.sub("", capsys.readouterr().out) == "nothing waits on you\n"
    add("question", "which", "claude")
    run("supersede", mine, "--append", "--body", "stuck", "--author", "claude", store_dir=tmp_path)
    run("resolve", done, "--body", "did it", "--author", "claude", store_dir=tmp_path)
    capsys.readouterr()
    assert run("summary", "--waiting", store_dir=tmp_path) == 0
    out = _ANSI.sub("", capsys.readouterr().out)
    assert out.splitlines()[0] == "2 open entries wait on you: someone else wrote the newest word on each"
    assert "item:which" in out and "item:mine" in out and "item:done" not in out, out


def test_waiting_lists_past_the_summarys_cap(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    n = summ.WAITING_CAP + 1
    for i in range(n):
        run("add", "task", "--target", f"item:t{i}", "--body", f"do {i}", "--author", "alice",
            store_dir=tmp_path)
    capsys.readouterr()
    assert run("summary", "--waiting", store_dir=tmp_path) == 0
    head, *rows = capsys.readouterr().out.splitlines()
    assert head.startswith(f"{n} open entries wait on you: ") and len(rows) == n, rows


def test_waiting_names_a_line_it_cannot_read(tmp_path, capsys, monkeypatch):
    """`nothing waits on you` over a line no reader parsed is a guess."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    run("add", "note", "--target", "project", "--body", "x", store_dir=tmp_path)
    with open(tmp_path / "notes.jsonl", "a") as f:
        f.write("{broken\n")
    capsys.readouterr()
    assert run("summary", "--waiting", store_dir=tmp_path) == 0
    first, bad = capsys.readouterr().out.splitlines()
    assert first == "nothing waits on you" and bad.startswith("1 entry unreadable, first: line 2:"), bad
    for flag in ("--json", "--hook"):
        assert run("summary", "--waiting", flag, store_dir=tmp_path) == 2
        assert "not allowed with argument" in capsys.readouterr().err


def test_a_correction_to_a_row_the_reader_closed_reaches_it(tmp_path, capsys, monkeypatch):
    """An agent resolved its bug with a claim, and the user appended a
    correction: the row was resolved, so no block printed it, and the agent's
    next session read only its own stale claim (2026-10-12). A row the reader
    raised or closed prints in the closed block when someone else wrote to its
    body after the reader's last write."""
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")

    def w(*argv):
        assert run(*argv, store_dir=tmp_path) == 0
        nid = capsys.readouterr().out.strip()
        _commit(tmp_path, capsys)
        return nid
    mine = w("add", "bug", "--target", "item:lint", "--body", "ruff fails. " + "why. " * 30)
    w("resolve", mine, "--body", "fixed; the format drift is deliberate")
    theirs = w("add", "task", "--target", "item:ship", "--body", "ship it. " + "why. " * 30,
               "--author", "alice")
    w("resolve", theirs, "--body", "shipped")
    w("supersede", mine, "--append", "--body", "not deliberate: the README formats",
      "--author", "alice")
    w("supersede", theirs, "--append", "--body", "not shipped: no tag", "--author", "alice")

    run("summary", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    at = [i for i, ln in enumerate(lines) if "closed by" in ln]
    assert [lines[i].split(" [")[0] for i in at] == ["  closed by claude, from alice",
                                                     "  closed by claude, last by alice"], lines
    assert [lines[i + 1] for i in at] == ["    alice added just now: not shipped: no tag",
                                          "    alice added just now: not deliberate: the README formats"]

    w("add", "note", "--target", "item:lint", "--body", "read it")
    run("summary", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)["closed"] == []


def test_a_line_from_an_edit_that_wrote_no_paragraph_reads_edited(tmp_path, capsys,
                                                                 monkeypatch):
    """An agent rewrote a row the user had amended, and the user's summary
    printed `claude added 18h ago: Fix options: …`, a reworded sentence of
    the first version, under a row with no amendment count (2026-10-12).
    A line from a link that wrote no paragraph of its own reads `edited`;
    an append still reads `added` and counts."""
    monkeypatch.setenv("SYMBION_AUTHOR", "ada")
    lead = "the build fails. " + "why. " * 30
    run("add", "bug", "--target", "item:b", "--body", lead + "\n\nfix: restore the dir.",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)

    def summary():
        run("summary", store_dir=tmp_path)
        lines = capsys.readouterr().out.splitlines()
        i = next(i for i, ln in enumerate(lines) if "item:b " in ln)
        return lines[i], lines[i + 1]
    run("supersede", nid, "--body", lead + "\n\nfix: restore the dir, or document it.",
        "--author", "sam", store_dir=tmp_path)
    _commit(tmp_path, capsys)
    row, line = summary()
    assert "[bug]" in row and line == "    sam edited just now: fix: restore the dir, or document it."
    run("supersede", nid, "--append", "--body", "also: pin it.", "--author", "sam",
        store_dir=tmp_path)
    _commit(tmp_path, capsys)
    row, line = summary()
    assert "[bug, +1 amendment]" in row and line == "    sam added just now: also: pin it."
    # A body written onto a row that had none is the link's own text: seams()
    # marks no seam on an empty body.
    eid = store.add(tmp_path, kind="task", target={"type": "item", "name": "e"}).id
    _commit(tmp_path, capsys)
    run("supersede", eid, "--body", lead + "\n\nsee: the log.", "--author", "sam",
        store_dir=tmp_path)
    _commit(tmp_path, capsys)
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "    sam added just now: see: the log." in out.splitlines(), out


@pytest.mark.parametrize("since, want", [
    (False, "alice added 19h ago:"), (True, "alice added 19h ago, lead rewritten since:")])
def test_the_added_line_says_its_age_and_a_lead_rewritten_since(since, want):
    from datetime import datetime, timedelta, timezone
    at = (datetime.now(timezone.utc) - timedelta(hours=19, minutes=5)).isoformat()
    assert summ.added_label({"added_by": "alice", "added_at": at,
                             "lead_rewritten_since": since}) == want


def test_json_rows_name_who_raised_them_and_when(tmp_path, capsys, monkeypatch):
    """`author` is the head's, so one `supersede --append` by a teammate moved
    a row out of a consumer's filter on its raiser (an agent harness, 2026-10-07).
    `raised_by` is the author of the chain's first row, on every JSON row, and
    `raised_at` its time: by `created_at`, a row amended today read as filed
    today, and dating each chain took a walk of `supersedes` (2026-10-12)."""
    run("arc", "create", "--name", "a", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "task", "--target", "item:x", "--body", "b", "--author", "ada",
        "--arc-id", aid, store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    run("list", "--json", store_dir=tmp_path)
    filed = json.loads(capsys.readouterr().out)[0]["created_at"]
    monkeypatch.setattr(store, "_now_iso", lambda: "2099-01-01T00:00:00+00:00")
    run("supersede", nid, "--append", "--body", "more", "--author", "grace",
        store_dir=tmp_path)
    run("add", "task", "--target", "item:y", "--body", "b", "--author", "solo",
        store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert {r["target"]["name"]: (r["author"], r["raised_by"]) for r in rows} == \
        {"x": ("grace", "ada"), "y": ("solo", "solo")}
    assert {r["target"]["name"]: (r["created_at"], r["raised_at"]) for r in rows} == \
        {"x": ("2099-01-01T00:00:00+00:00", filed),
         "y": ("2099-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00")}
    run("context", "--target", "item:x", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)["notes"][0]["raised_by"] == "ada"
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)[0]["raised_by"] == "ada"


def test_a_row_keeps_its_labels_in_every_summary_block(tmp_path, capsys, monkeypatch):
    """`from <author>` and a pre-registration's `registered <date>` rode on
    the heads block only, so a star, or a due date coming near, moved a row
    to a block that dropped both (a fresh agent starred its prediction and
    lost the date, 2026-09-29). The labels are the row's, not the block's."""
    import datetime as dt
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    _declare(tmp_path, PREREG)
    soon = (dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=2)).isoformat()
    kw = dict(kind="prediction", status="open", checked="the sweep", author="ada",
              created_at="2026-09-20T12:00:00+00:00")
    store.add(tmp_path, target={"type": "item", "name": "starred"}, body="s",
              tags=["priority"], **kw)
    store.add(tmp_path, target={"type": "item", "name": "due"}, body="d", due=soon, **kw)
    store.add(tmp_path, target={"type": "item", "name": "plain"}, body="p", **kw)
    run("add", "task", "--target", "item:mine", "--tag", "priority", "--body", "m",
        store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()

    def line(name):
        return next(ln for ln in lines if f"item:{name} " in ln)
    assert line("starred").startswith("  priority from ada "), line("starred")
    assert line("due").startswith("  due in 2d from ada "), line("due")
    for name in ("starred", "due", "plain"):
        assert "from ada [prediction, registered 2026-09-20" in line(name), line(name)
    assert "registered 2026-09-20, starred " in line("starred"), "a star's age rides along"
    assert line("mine").startswith("  priority [task] item:mine "), line("mine")


def test_a_full_row_says_when_and_by_whom_and_what_it_revises(tmp_path, capsys, monkeypatch):
    """Text `show` had no date, no author and no earlier versions; only
    --json carried created_at and supersedes (newcomer walk-through,
    2026-09-26). The id is a timestamp no human reads as one. The two
    writes are a minute apart: in one second, either time read right."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00+00:00")
    run("add", "note", "--target", "item:x", "--body", "v1", "--author", "ada",
        store_dir=tmp_path)
    old = capsys.readouterr().out.strip()
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:01:00+00:00")
    run("supersede", old, "--body", "v2", "--author", "sam", store_dir=tmp_path)
    new = capsys.readouterr().out.strip()
    rows = {n.id: n for n in store.load(tmp_path)}
    head = store.heads(rows.values())[0]
    run("show", new[-3:], store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    utc = [r.created_at.replace("T", " ").replace("+00:00", "Z")
           for r in (rows[head.supersedes], head)]
    assert lines[1] == (f"    written {utc[0]} by ada; body changed {utc[1]} by sam; "
                        f"earlier version saved as {head.supersedes}"), lines
    assert new == old != head.supersedes
    run("list", store_dir=tmp_path)
    assert "written" not in capsys.readouterr().out, "a page stays one line per entry"


def test_a_star_does_not_take_the_bodys_authorship(tmp_path, capsys, monkeypatch):
    """The user starred an agent's bug, and `show` said the row was
    "written … by" the user: an edit keeps the id, so the head's author
    read as the body's (2026-10-12). The line names who wrote the body and
    what the newest link changed."""
    run("add", "bug", "--target", "item:x", "--body", "b", "--author", "ada",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("supersede", nid, "--add-tag", "priority", "--due", "2030-01-01", "--author", "sam",
        store_dir=tmp_path)
    capsys.readouterr()
    rows = {n.id: n for n in store.load(tmp_path)}
    head, first = rows[nid], rows[rows[nid].supersedes]
    utc = [r.created_at.replace("T", " ").replace("+00:00", "Z") for r in (first, head)]
    run("show", nid, store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[1] == (
        f"    written {utc[0]} by ada; due, tags changed {utc[1]} by sam; "
        f"earlier version saved as {head.supersedes}")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("COLUMNS", "200")
    run("show", nid, store_dir=tmp_path)
    assert (f"written {utc[0]} by ada · due, tags changed {utc[1]} by sam · earlier version saved as"
            in _ANSI.sub("", capsys.readouterr().out))


def test_supersede_kind_parks_a_task_in_place(tmp_path, capsys):
    """Asked to park a task, 4 of 5 fresh agents kept it open with a due date,
    and 1 filed an idea and resolved the task, which then read as done under
    another id (2026-10-14). `--kind idea` parks it in place: the same id,
    still open. Beside --add-tag it is one write, past the retag fast path."""
    run("add", "task", "--target", "item:x", "--body", "b", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("supersede", nid, "--kind", "idea", "--add-tag", "later",
               store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == nid
    head = store.heads(store.load(tmp_path))[0]
    assert (head.id, head.kind, head.status, head.tags) == (nid, "idea", "open", ("later",))


def test_an_addition_does_not_take_the_raisers_authorship(tmp_path, capsys):
    """A gotcha the user wrote and the agent amended read `written … by` the
    agent: the line named the newest body's author only (skill trial,
    2026-10-14). It names who raised the entry, then who changed its body."""
    run("add", "task", "--target", "item:x", "--body", "b", "--author", "ada",
        store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("supersede", nid, "--body", "more", "--append", "--author", "sam", store_dir=tmp_path)
    capsys.readouterr()
    rows = {n.id: n for n in store.load(tmp_path)}
    head, first = rows[nid], rows[rows[nid].supersedes]
    utc = [r.created_at.replace("T", " ").replace("+00:00", "Z") for r in (first, head)]
    run("show", nid, store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[1] == (
        f"    written {utc[0]} by ada; body changed {utc[1]} by sam; "
        f"earlier version saved as {head.supersedes}")


def test_list_since_keeps_the_rows_written_in_a_window(tmp_store, tmp_path, capsys, east_of_utc):
    """An adopter's agent typed `symbion list --since 2h` to see what the
    last hours wrote, and got `unrecognized arguments` (measured 2026-09-25).
    `git log --since` is the convention: a span back from now, a date, or a
    datetime. Rows written before offsets were stamped are naive: local."""
    from datetime import datetime, timedelta, timezone
    now = datetime.now().astimezone()
    def add(when, body):
        store.add(tmp_path, kind="note", target={"type": "item", "name": body},
                  body=body, created_at=when)
    add((now - timedelta(hours=3)).isoformat(timespec="seconds"), "three hours ago")
    add((now - timedelta(minutes=30)).isoformat(timespec="seconds"), "half an hour ago")
    add("2026-09-02T10:00:00", "naive, early September")

    def bodies(*argv):
        assert run("list", *argv, "--json", store_dir=tmp_path) == 0
        return {r["body"] for r in json.loads(capsys.readouterr().out)}
    assert bodies("--since", "2h") == {"half an hour ago"}
    assert bodies("--since", "90m") == {"half an hour ago"}
    assert bodies("--since", "1d") == {"half an hour ago", "three hours ago"}
    assert bodies("--since", "2026-09-01") >= {"naive, early September"}
    legacy = datetime(2026, 9, 2, 10).astimezone()       # naive: the writer's local time
    after = (legacy + timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    assert "naive, early September" not in bodies("--since", after)
    assert run("list", "--since", "yesterday", store_dir=tmp_path) == 2
    assert "30m, 2h, 3d, 1w" in capsys.readouterr().err
    run("list", "--since", "2h", store_dir=tmp_path)
    assert capsys.readouterr().out.startswith("1 of 3 match --since 2h")


def test_list_since_wrap_opens_the_window_at_the_last_wrap(tmp_store, tmp_path, capsys,
                                                            monkeypatch):
    """A handoff written from memory rounded a "mostly held" result up to
    "held" (2026-10-15). `--since wrap` lists what was written since the last
    wrap, a resolve included, each entry with its state and result, so a wrap
    writes from what the store holds. With no wrap yet it says what to type."""
    from datetime import datetime, timedelta
    before = (datetime.now().astimezone() - timedelta(hours=3)).isoformat(timespec="seconds")
    store.add(tmp_path, kind="note", target={"type": "project", "name": None},
              body="an early fact", created_at=before)
    p = store.add(tmp_path, kind="prediction", target={"type": "project", "name": None},
                  body="it will work", checked="the run", created_at=before)
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 2
    assert "no wrap in this store yet" in capsys.readouterr().err
    monkeypatch.setenv("SYMBION_AUTHOR", "ada")
    assert run("commit", "--wrap", "-m", "the gist\n\nthe day", store_dir=tmp_path) == 0
    assert run("resolve", p.id, "--result", "mostly held; missed one", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 of 2 match --since wrap"), out
    assert "result: mostly held; missed one" in out and "early fact" not in out


def test_list_since_wrap_with_no_wrap_yet_lists_this_sessions_rows(tmp_path, capsys, monkeypatch):
    """wrap.md step 3 runs `list --since wrap`, so a store's first wrap read
    exit 2 (a stranger run, 2026-11-04). In an agent session it lists from the
    session's start summary, as the user chose; outside one it says what to type."""
    clock = (f"2026-10-13T10:00:{s:02d}+00:00" for s in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    run("add", "note", "--target", "project", "--body", "before the session", store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=tmp_path)
    run("add", "task", "--target", "project", "--body", "this session's task", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert "this session's task" in out and "before the session" not in out, out
    assert "note: --since wrap" not in err, err
    (cli._session_cache() / "s1.start").unlink()     # a session begun before the start mark
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert "this session's task" in out and "before the session" not in out, out
    assert "no wrap in this store yet; listing since this session's start" in err, err
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 2
    assert "give a time instead" in capsys.readouterr().err


def test_list_since_wrap_opens_at_this_sessions_start_not_a_siblings_wrap(tmp_path, capsys,
                                                                          monkeypatch):
    """A sibling session's wrap opened the window mid-session, and this
    session's wrap missed its own earlier rows (2026-11-08). The window opens at
    this session's last wrap, else its start; a compaction's summary is no start."""
    def at(m):
        monkeypatch.setenv("SYMBION_NOW", f"2026-01-10T10:{m:02d}:00+00:00")

    def in_session(sid):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)

    def hook(sid):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(
            json.dumps({"session_id": sid}).encode())))
        run("summary", "--hook", store_dir=tmp_path)

    def task(body):
        assert run("add", "task", "--target", "project", "--body", body, store_dir=tmp_path) == 0

    at(0), task("before the session")
    in_session("s1")
    at(1), hook("s1")
    at(2), task("s1 before its compaction")
    at(3), hook("s1")                                  # the summary a compaction prints
    at(4), task("s1 after its compaction")
    at(5), run("commit", "-m", "s1's rows", store_dir=tmp_path)
    in_session("s2")
    at(6), run("commit", "--wrap", "-m", "s2's gist\n\ns2's day", store_dir=tmp_path)
    in_session("s1")
    capsys.readouterr()
    at(7)
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "s1 before its compaction" in out and "s1 after its compaction" in out, out
    assert "before the session" not in out, out
    run("commit", "--wrap", "-m", "s1's gist\n\ns1's day", store_dir=tmp_path)
    at(8), task("s1 after its own wrap")
    capsys.readouterr()
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "s1 after its own wrap" in out and "after its compaction" not in out, out
    # A wrap in a second store keeps this store's mark (audit, 2026-11-08).
    other = tmp_path.with_name(tmp_path.name + "-other")
    store.ensure_store(other)
    at(9), run("commit", "--wrap", "-m", "elsewhere\n\nscratch", store_dir=other)
    capsys.readouterr()
    assert run("list", "--since", "wrap", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "s1 after its own wrap" in out and "after its compaction" not in out, out


def test_an_arc_line_symbion_cannot_read_survives_every_arc_write(tmp_path, capsys):
    """load_arcs skipped an unreadable line silently and every arc write
    rewrote the registry from what it had read, so the next `arc create`
    erased a hand-edited line for good (reproduced 2026-09-27). Each write
    keeps such a line verbatim, and the summary counts it."""
    run("arc", "create", "--name", "A", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    bad = '{"id": "hand-edited", "name": "B", "target_scope": "item"}'
    with open(tmp_path / "arcs.jsonl", "a") as f:
        f.write(bad + "\n")
    for argv in (["arc", "create", "--name", "C"], ["arc", "rename", aid, "A2"],
                 ["arc", "archive", aid]):
        assert run(*argv, store_dir=tmp_path) == 0, argv
        assert bad in (tmp_path / "arcs.jsonl").read_text().splitlines(), argv
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    # line 3: a rewrite keeps the line after the arcs it wrote (a, c)
    assert "1 arc line unreadable, first: line 3: missing key 'created_at'" in \
        capsys.readouterr().out


@pytest.mark.parametrize("file, line, what", [
    ("notes.jsonl", {"target": {"type": "global", "name": None}}, "entry"),
    ("notes.jsonl", {"target": {"type": "activity", "name": "a"}}, "entry"),
    ("notes.jsonl", {"target": {"type": "project", "name": None},
                     "refs": [{"type": "global", "name": None}]}, "entry"),
    ("arcs.jsonl", {"target_scope": "global"}, "arc line"),
])
def test_a_row_or_arc_in_the_retired_vocabulary_is_named_on_load(tmp_path, capsys, file, line, what):
    """The vocabulary spec's safety argument: a row or arc left in the
    retired vocabulary is refused on load, with the migration named. Kinds
    were; `global`/`activity` targets and refs, and a `global` arc scope,
    loaded silently (spec drift audit, 2026-09-25). One case per name."""
    store.ensure_store(tmp_path)
    base = ({"id": "20260901-000000-000001-abc", "kind": "note", "created_at": "2026-09-01T00:00:00Z"}
            if file == "notes.jsonl" else
            {"id": "old", "name": "Old", "created_at": "2026-09-01T00:00:00Z"})
    raw = json.dumps(base | line)
    (tmp_path / file).write_text(raw + "\n")
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert f"1 {what} unreadable" in out and "global->project" in out, out
    assert raw in (tmp_path / file).read_text(), "reported, never dropped"


def test_summary_heads_are_newest_first_within_one_second(tmp_path, capsys, monkeypatch):
    """`created_at` is to the second, and the summary sorted on it alone, so
    a batch written in one second printed oldest first (doc claims audit,
    2026-09-27). The id breaks the tie, as in `list`."""
    rows = "".join(json.dumps({"kind": "task", "target": {"type": "item", "name": f"t{i}"},
                               "body": f"entry {i}"}) + "\n" for i in range(4))
    monkeypatch.setattr("sys.stdin", io.StringIO(rows))
    run("add", "--from-json", "-", store_dir=tmp_path)
    ids = capsys.readouterr().out.split()
    assert len({n.created_at for n in store.load(tmp_path)}) == 1, "the batch shares a second"
    run("summary", store_dir=tmp_path)
    shown = [ln.split()[-1] for ln in capsys.readouterr().out.splitlines() if "[task]" in ln]
    assert shown == ids[::-1], shown


def test_every_verb_and_arc_verb_says_what_it_does(tmp_path):
    """`symbion arc -h` listed create, list, rename, archive and seed with no
    text beside them, and `context` read `pull-based detail`."""
    p = cli._build_parser(frozenset({"item"}), frozenset(), frozenset(), tmp_path,
                          K.DEFAULT_KINDS)
    top = p._subparsers._group_actions[0]
    arc = top.choices["arc"]._subparsers._group_actions[0]
    for sub in (top, arc):
        # argparse lists a verb in _choices_actions only when it has help=.
        said = {a.dest for a in sub._choices_actions if (a.help or "").strip()}
        assert set(sub.choices) - said == set(), set(sub.choices) - said
    assert "pull-based" not in top.choices["context"].format_help()


def test_list_text_renders_the_verdict_on_any_verdict_kind(tmp_path, capsys):
    _declare(tmp_path, '[kinds]\naudit = { verdict = true }\n')
    run("add", "--kind", "audit", "--type", "project", "--checked", "x", "--result", "y",
        store_dir=tmp_path)
    capsys.readouterr()
    run("list", store_dir=tmp_path)
    out = capsys.readouterr().out.splitlines()
    assert out[2].startswith("    checked") and out[2].endswith(": x") and out[3] == "    result: y", out


def test_seed_kind_mints_it_and_an_ineligible_one_is_a_clean_error(tmp_path, capsys):
    _declare(tmp_path, '[kinds]\nfollowup = { status = true }\nfact = {}\n')
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    capsys.readouterr()
    assert run("arc", "seed", aid, "--scope", "item", "--name", "a", "--kind", "followup",
               store_dir=tmp_path) == 0
    assert "seeded 1 new followup(s)" in capsys.readouterr().err
    rc = run("arc", "seed", aid, "--scope", "item", "--name", "b", "--kind", "fact",
             store_dir=tmp_path)
    assert rc == 1 and "status bit" in capsys.readouterr().err
    rc = run("arc", "seed", aid, "--scope", "item", "--name", "c", store_dir=tmp_path)
    assert rc == 1 and "--kind" in capsys.readouterr().err, "no task declared: name the flag"


def test_reconcile_reports_a_prediction_as_needing_a_result(tmp_path, capsys):
    (tmp_path / "symbion.toml").write_text(
        '[catalogs]\nthing = "echo live1"\n' + PREREG)
    run("arc", "create", "--name", "x", "--scope", "thing", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "thing", "--name", "stale1", store_dir=tmp_path)
    run("add", "--kind", "prediction", "--type", "thing", "--name", "stale2", "--arc-id", aid, "--checked", "c",
        store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "reconcile", aid, "--resolve-stale", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "STALE    thing:stale2  (no catalog entry; needs --result)" in out, out
    assert "applied: 0 re-targeted and 0 re-pointed (renamed, whole store), 1 resolved (stale), 1 skipped (needs --result)" in out


def test_reconcile_names_what_a_stale_target_lacks_in_the_store_s_words(tmp_path, capsys):
    """`stale_target_noun` names a catalog's members in the STALE line; a
    store that catalogs atlas entries says so, not "catalog entry"."""
    (tmp_path / "symbion.toml").write_text(
        'stale_target_noun = "live atlas entry"\n[catalogs]\nthing = "echo live1"\n')
    run("arc", "create", "--name", "x", "--scope", "thing", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "thing", "--name", "stale1", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "reconcile", aid, store_dir=tmp_path) == 0
    assert "STALE    thing:stale1  (no live atlas entry)" in capsys.readouterr().out


def test_reconcile_apply_alone_reports_zero_skipped(tmp_path, capsys):
    """`--apply` without `--resolve-stale` never attempts a stale row, so
    `skipped` (a count of ATTEMPTS that needed --result) must read 0 --
    not the count of stale/needs_result rows in the batch, which is what
    `skipped` used to report even when no attempt was made on them."""
    (tmp_path / "symbion.toml").write_text(
        '[catalogs]\nthing = "echo live1"\n' + PREREG)
    run("arc", "create", "--name", "x", "--scope", "thing", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    run("arc", "seed", aid, "--scope", "thing", "--name", "stale1", store_dir=tmp_path)
    run("add", "--kind", "prediction", "--type", "thing", "--name", "stale2", "--arc-id", aid, "--checked", "c",
        store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "reconcile", aid, "--apply", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "applied: 0 re-targeted and 0 re-pointed (renamed, whole store), 0 resolved (stale), 0 skipped (needs --result)" in out


def test_schema_text_and_json(tmp_path, capsys):
    _declare(tmp_path, '[kinds]\nanomaly = { status = true, when = "off the curve" }\n')
    run("add", "--kind", "anomaly", "--type", "project", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    assert run("schema", store_dir=tmp_path) == 0
    text = capsys.readouterr().out
    assert text.startswith("kinds  (symbion.toml [kinds])") and "anomaly" in text
    assert run("schema", "--json", store_dir=tmp_path) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["declared"] is True and d["kinds"][0]["rows"] == 1


def test_schema_counts_versions_and_says_so(tmp_path, capsys):
    """The column counts every version, since a rename rewrites them all, and
    its header said `entries`: one question and its superseded version read
    as 2 questions (2026-10-26)."""
    run("add", "--kind", "question", "--type", "project", "--body", "a", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)
    nid = capsys.readouterr().out.split()[0]
    run("supersede", nid, "--body", "b", store_dir=tmp_path)
    capsys.readouterr()
    run("schema", store_dir=tmp_path)
    head, *rows = capsys.readouterr().out.splitlines()
    assert head.endswith(" versions"), head
    assert re.search(r"^  question .* 2  ", next(r for r in rows if "question" in r)), rows


def test_schema_on_an_absent_store_names_it_in_text_and_prints_defaults_in_json(repo, tmp_path, capsys):
    """Silence was for the hook, which stopped running schema; after that it
    read as a store with no kinds."""
    assert run("schema", store_dir=tmp_path / "nowhere") == 1
    assert capsys.readouterr().err == f"symbion: no store at {tmp_path / 'nowhere'}; run `symbion init`\n"
    assert run("schema", "--json", store_dir=tmp_path / "nowhere") == 0
    d = json.loads(capsys.readouterr().out)
    assert d["declared"] is False and [k["label"] for k in d["kinds"]] == list(K.DEFAULT_KINDS)


def test_schema_toml_prints_the_table_to_paste(tmp_path, capsys):
    """A `[kinds]` table replaces the defaults, so a store adding a kind
    copies the ones it keeps; with no table in its symbion.toml there was
    nothing to copy, and 3 of 4 fresh agents guessed the `when` key
    (2026-09-29). Both shapes: no table prints the defaults, a declared
    table prints itself."""
    store.ensure_store(tmp_path)
    assert run("schema", "--toml", store_dir=tmp_path) == 0
    text = capsys.readouterr().out
    assert text.startswith("[kinds]\n") and "when = " in text
    assert K.parse_kinds(tomllib.loads(text)["kinds"]) == K.DEFAULT_KINDS
    _declare(tmp_path, PREREG)
    assert run("schema", "--toml", store_dir=tmp_path) == 0
    got = K.parse_kinds(tomllib.loads(capsys.readouterr().out)["kinds"])
    assert got == K.read_kinds(tmp_path) and "prediction" in got


# ---- resolvers, end to end ----
from _resolvers import reading_store, calls


def _reading_add(store_dir, name, *extra):
    """A body per name: two neighbours resolve to one target, and with one
    body the second add was a twin that wrote nothing."""
    return run("add", "--kind", "note", "--type", "reading", "--name", name,
               "--body", f"x {name}", *extra, store_dir=store_dir)


def test_add_stores_the_resolvers_answer(repo, tmp_path, capsys):
    s = reading_store(tmp_path)
    assert _reading_add(s, "40.40") == 0
    assert _reading_add(s, "40.45") == 0
    assert [n.target.name for n in store.load(s)] == ["40.40", "40.40"]


def test_add_from_json_batch_of_neighbours_stores_one_target(repo, tmp_path, capsys, monkeypatch):
    s = reading_store(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": {"type": "reading", "name": "40.40"}, "body": "b"}\n'
        '{"kind": "note", "target": {"type": "reading", "name": "40.45"}, "body": "b"}\n'))
    assert run("add", "--from-json", "-", store_dir=s) == 0
    assert [n.target.name for n in store.load(s)] == ["40.40", "40.40"]


def test_list_name_resolves_through_the_resolver(repo, tmp_path, capsys):
    s = reading_store(tmp_path)
    _reading_add(s, "40.40")
    _reading_add(s, "50.00")                # far from 40.45: a list that ignored --name shows it
    capsys.readouterr()
    assert run("list", "--type", "reading", "--name", "40.45", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "40.40" in out and "50.00" not in out, out


def test_supersede_ref_hands_the_original_query_to_the_resolver(repo, tmp_path, capsys):
    """Refs resolved before the lock, then again in it, handed the resolver
    its own answer the second time. The resolver here answers another name,
    so that second query differs from the typed one."""
    s = reading_store(tmp_path)
    (tmp_path / "resolve_reading.py").write_text(
        "import sys\nq = sys.stdin.readline().rstrip('\\n')\n"
        f"open('{tmp_path.as_posix()}/seen', 'a').write(q + '\\n')\n"
        "print({'41.25': '41.00'}.get(q, q))\n")
    _reading_add(s, "40.40")
    nid = capsys.readouterr().out.strip()
    before = (tmp_path / "seen").read_text().splitlines()
    assert run("supersede", nid, "--ref", "reading:41.25", store_dir=s) == 0
    assert (tmp_path / "seen").read_text().splitlines()[len(before):] == ["41.25"]


def test_seed_explicit_names_resolve_and_a_sweep_runs_the_resolver_zero_times(repo, tmp_path, capsys):
    s = reading_store(tmp_path, counter=True)
    _reading_add(s, "40.40")
    _reading_add(s, "44.00")
    run("arc", "create", "--name", "x", "--scope", "reading", store_dir=s)
    aid = capsys.readouterr().out.strip().splitlines()[-1]
    before = calls(s)
    assert run("arc", "seed", aid, "--scope", "reading", store_dir=s) == 0
    assert "seeded 2" in capsys.readouterr().err and calls(s) == before
    assert run("arc", "seed", aid, "--scope", "reading", "--name", "40.45", store_dir=s) == 0
    assert "seeded 0" in capsys.readouterr().err and calls(s) == before + 1
    assert run("arc", "seed", aid, "--scope", "reading", "--dry-run", store_dir=s) == 0
    assert capsys.readouterr().out.splitlines()[1:] == ["40.40", "44.00"]


def test_seed_sweep_over_an_empty_catalog_fails_even_with_a_resolver(repo, tmp_path, capsys):
    s = reading_store(tmp_path)
    run("arc", "create", "--name", "x", "--scope", "reading", store_dir=s)
    aid = capsys.readouterr().out.strip().splitlines()[-1]
    assert run("arc", "seed", aid, "--scope", "reading", store_dir=s) == 1
    assert "produced no names" in capsys.readouterr().err
    assert store.load(s) == []


def test_a_failing_resolver_stores_nothing_and_says_so(repo, tmp_path, capsys):
    s = reading_store(tmp_path)
    (s / "symbion.toml").write_text((s / "symbion.toml").read_text().replace(
        "[resolvers]\nreading = ", '[resolvers]\nreading = "exit 1" # '))
    assert _reading_add(s, "40.40") == 1
    assert "error:" in capsys.readouterr().err
    assert store.load(s) == []


def test_a_piped_catalog_checks_its_producer_or_reads_it_as_empty(repo, tmp_path, capsys):
    """Both directions of the trap the starter toml warns about. The check is
    `out=$(…) &&`, not `set -o pipefail`: dash, Debian's and Ubuntu's `sh`,
    refuses that, so on Linux this test passed on the refusal (2026-10-14)."""
    s = tmp_path / "s"
    s.mkdir()
    (s / "symbion.toml").write_text(
        '[catalogs]\nt = "false | cat"\n[resolvers]\nt = "head -1"\n')
    assert run("add", "--kind", "note", "--type", "t", "--name", "q", "--body", "x",
               store_dir=s) == 0, "sh reports cat's status: the failure is silent"
    (s / "symbion.toml").write_text(
        '[catalogs]\nt = \'out=$(false) && printf "%s\\n" "$out" | cat\'\n[resolvers]\nt = "head -1"\n')
    assert run("add", "--kind", "note", "--type", "t", "--name", "q2", "--body", "x",
               store_dir=s) == 1
    assert [n.target.name for n in store.load(s)] == ["q"]


def test_a_resolver_without_its_catalog_is_a_config_error(repo, tmp_path, capsys):
    s = tmp_path / "s"
    s.mkdir()
    (s / "symbion.toml").write_text('[catalogs]\nt = "echo a"\n[resolvers]\nu = "head -1"\n')
    assert run("summary", store_dir=s) == 1
    err = capsys.readouterr().err
    assert "['u']" in err and "[catalogs]" in err, err


def test_summary_json_names_the_store_or_null(repo, tmp_path, capsys):
    """The gate a session-end tool needs:
    an absent store and an empty one printed byte-identical JSON, both exit 0,
    so nothing could tell "no store" from "nothing open". `store` is the
    resolved path when one exists and null when none does."""
    store_dir = tmp_path / "store"
    assert run("summary", "--json", store_dir=store_dir) == 0
    assert json.loads(capsys.readouterr().out)["store"] is None
    store.ensure_store(store_dir)
    assert run("summary", "--json", store_dir=store_dir) == 0
    assert json.loads(capsys.readouterr().out)["store"] == str(store_dir)


def test_summary_text_on_an_absent_store_names_it_and_exits_0(repo, tmp_path, capsys):
    """Silence here read as "no store yet" twice in the field (a `.symbion`
    pointer to nowhere, a renamed repo) while the next `add` forked a second
    store. Exit 0 keeps the hook harmless."""
    store_dir = tmp_path / "store"
    assert run("summary", store_dir=store_dir) == 0
    out, err = capsys.readouterr()
    assert out.strip() == f"symbion: no store at {store_dir}; run `symbion init`"
    assert err == ""
    # The existing-but-empty direction is unchanged: the zero-counts line.
    store.ensure_store(store_dir)
    assert run("summary", store_dir=store_dir) == 0
    assert "open outside arcs" in capsys.readouterr().out


def test_arc_archive_and_rename_print_the_id(tmp_path, capsys):
    """Every other write prints; silence on success read as "did nothing"
    and had to be confirmed with a second command (measured 2026-09-08)."""
    run("arc", "create", "--name", "x", "--scope", "item", store_dir=tmp_path)
    aid = store.load_arcs(tmp_path)[0].id
    capsys.readouterr()
    assert run("arc", "rename", aid, "y", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == aid
    assert run("arc", "archive", aid, store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == aid
    assert run("arc", "archive", "nope", store_dir=tmp_path) == 1
    assert "no arc 'nope'" in capsys.readouterr().err


def test_arc_unarchive_and_describe_change_an_arc_after_a_commit(tmp_path, capsys):
    """After a commit no verb took an archive back, and none changed an arc's
    description (the user, 2026-10-30: two verbs, as rename and archive are)."""
    def said(*a):
        capsys.readouterr()
        assert run(*a, store_dir=tmp_path) == 0
        return capsys.readouterr()

    run("arc", "create", "--name", "x", "--desc", "first", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "task", "--target", "item:a", "--body", "one", "--arc-id", aid, store_dir=tmp_path)
    assert f"arc unarchive {aid} undoes the archive" in said("arc", "archive", aid).err
    _commit(tmp_path, capsys)
    assert said("arc", "unarchive", aid).out.strip() == aid
    (a,) = store.load_arcs(tmp_path)
    assert not a.archived and a.archived_at is None
    assert f"note: {aid} is not archived; nothing changed" in said("arc", "unarchive", aid).err
    assert said("arc", "describe", aid, "second").out.strip() == aid
    assert store.load_arcs(tmp_path)[0].description == "second"
    assert "nothing changed" in said("arc", "describe", aid, "second").err
    for verb in (["unarchive", "nope"], ["describe", "nope", "x"]):
        assert run("arc", *verb, store_dir=tmp_path) == 1
        assert "no arc 'nope'" in capsys.readouterr().err


def test_arc_writes_say_what_their_id_alone_hides(tmp_path, capsys):
    """Each seen 2026-10-28: a second arc by one name, a no-op rename or
    archive, a box filed in an archived arc, `context --target arc:` and
    `show` given an arc's id each read as something else."""
    def err(*a):
        capsys.readouterr()
        run(*a, store_dir=tmp_path)
        return capsys.readouterr().err

    run("arc", "create", "--name", "Audit", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "task", "--target", "item:x", "--body", "one", "--arc-id", aid, store_dir=tmp_path)
    assert f"note: arc {aid} is named 'Audit' too (0/1); arc rename " in \
        err("arc", "create", "--name", "audit")
    assert "nothing changed" in err("arc", "rename", aid, "Audit")
    assert "nothing changed" not in err("arc", "archive", aid)
    assert f"note: {aid} was archived " in err("arc", "archive", aid)
    assert "nothing changed" not in err("arc", "rename", aid, "Done")
    said = f"note: arc {aid} is archived: this open entry lists outside arcs"
    assert said in err("add", "task", "--target", "item:y", "--body", "two", "--arc-id", aid)
    assert "is archived" not in err("add", "note", "--target", "item:y", "--body", "closing",
                                    "--arc-id", aid)
    assert "these 2 open entries" in err("arc", "seed", aid, "--scope", "item",
                                         "--name", "z1", "--name", "z2")
    capsys.readouterr()
    run("context", "--target", f"arc:{aid}", store_dir=tmp_path)
    assert capsys.readouterr().out.startswith(
        f"0 entries for arc:{aid}; +5 entries filed in the arc (list --arc {aid}; ")
    assert run("show", aid, store_dir=tmp_path) == 1
    assert capsys.readouterr().err.startswith(f"{aid} is an arc, not an entry: arc todo {aid}")


def test_arc_text_marks_archived_arcs_and_checks_a_desc(tmp_path, capsys):
    """Smaller gaps seen 2026-10-28: a miss listed archived arcs unmarked,
    `arc list` gave no archive date, `arc archive -h` and `arc create -h`
    said nothing of their effect or flags, and a cite in --desc went
    unchecked."""
    run("arc", "create", "--name", "One", "--desc", "see 20991231-000000-000000-abc",
        store_dir=tmp_path)
    c = capsys.readouterr()
    assert "matches 20991231-000000-000000-abc (cited in --desc)" in c.err
    aid = c.out.strip()
    # describe skipped the check (audit 2026-11-02)
    run("arc", "describe", aid, "now see 20991231-000000-000000-def", store_dir=tmp_path)
    assert "matches 20991231-000000-000000-def (cited in the description)" in \
        capsys.readouterr().err
    run("arc", "archive", aid, store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "list", "--all", store_dir=tmp_path)
    assert re.search(r"\(archived \d{4}-\d\d-\d\d\)", capsys.readouterr().out)
    assert run("arc", "todo", "nope", store_dir=tmp_path) == 1
    assert f"arcs: {aid} (archived)" in capsys.readouterr().err
    for verb, says in (("archive", "its open entries then list outside arcs"),
                       ("create", "the arc's name, as the summary prints it")):
        assert run("arc", verb, "-h", store_dir=tmp_path) == 0
        assert says in " ".join(capsys.readouterr().out.split()), verb


def test_add_says_when_a_catalog_name_is_stored_as_typed(tmp_path, capsys):
    """A catalog disambiguates, it does not whitelist -- so a typo'd path is
    stored verbatim by design. It used to be stored SILENTLY, and two rows
    about one file then sat under two names (measured 2026-09-20). Both
    directions: a miss says so on stderr, an exact hit says nothing, and a
    substring hit names the pick."""
    (tmp_path / "symbion.toml").write_text('[catalogs]\nfile = "echo src/parser.py"\n')
    assert run("add", "--kind", "bug", "--type", "file", "--name", "src/parsre.py",
               "--body", "b", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert "'src/parsre.py' matches nothing in the file catalog; taken as typed" in err
    # the likely fix on the same line, as `rename` and arc misses give it
    assert _sans_pending(err).rstrip().endswith("; did you mean 'src/parser.py'?"), err
    run("list", "--type", "file", "--name", "src/lexer.py", store_dir=tmp_path)    # 0.72
    assert "did you mean" not in capsys.readouterr().err, "a new file is no typo"
    run("list", "--type", "file", "--name", "src/parser2.py", store_dir=tmp_path)  # 0.96
    assert "did you mean" not in capsys.readouterr().err, "a numbered sibling is a series"
    # case is no evidence of a new name: 'Src/Parsre.py' scored 0.77 as typed
    run("list", "--type", "file", "--name", "Src/Parsre.py", store_dir=tmp_path)
    assert capsys.readouterr().err.splitlines()[0].endswith("; did you mean 'src/parser.py'?")
    assert out.strip() == store.load(tmp_path)[-1].id, "stdout is still just the id"
    assert run("add", "--kind", "bug", "--type", "file", "--name", "src/parser.py",
               "--body", "b", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert _sans_pending(err) == "", err
    assert run("add", "--kind", "bug", "--type", "file", "--name", "parser", "--body", "stub",
               store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    # line 2 names the bug added above on the same file (_name_open_neighbours)
    assert err.splitlines()[0] == ("note: 'parser' resolved to 'src/parser.py' "
                                   "(unique substring in the file catalog)"), err
    assert store.load(tmp_path)[-1].target.name == "src/parser.py"


def test_a_read_that_misses_the_catalog_does_not_claim_a_write(tmp_path, capsys):
    """catalog.match is the one picker for both verbs, so its miss note must be
    true on both: on a read nothing is stored, and an agent that believed
    "stored as typed" on a `list` read a phantom write into a read-only
    command (adopter report, 2026-09-28). The other direction is the test
    above: on `add` the row really is stored under the typed name."""
    (tmp_path / "symbion.toml").write_text('[catalogs]\nfile = "echo src/parser.py"\n')
    run("add", "--kind", "bug", "--type", "file", "--name", "src/parser.py", "--body", "stub",
        store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--type", "file", "--name", "src/parsre.py",
               store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert "'src/parsre.py' matches nothing in the file catalog; taken as typed" in err
    assert "stored" not in err, err
    assert out.startswith("0 of 1 match --type file --name src/parsre.py")
    assert len(store.load(tmp_path)) == 1, "list writes nothing"


# ---- commit: a write is not off this disk until a push ----
def _store_with_origin(tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    _git(store_dir, "remote", "add", "origin", str(bare))
    return store_dir


def test_commit_reports_the_unpushed_count_when_the_store_has_a_remote(tmp_path, capsys):
    """SKILL.md's footgun ('a write is not in git history until symbion
    commit') had a second half nothing stated: not off this disk until a
    push. Measured 2026-09-22, the first session with an origin on the
    store: commit said 'committed' and the commit sat unpushed."""
    store_dir = _store_with_origin(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=store_dir)
    capsys.readouterr()
    assert run("commit", store_dir=store_dir) == 0
    out = capsys.readouterr().out
    assert "1 commit" in out and f"symbion --dir {store_dir.as_posix()} push" in out, out
    assert "no remote" not in out


def test_push_sends_the_store_to_origin_and_names_what_it_leaves(tmp_path, capfd):
    """commit's hint was `git -C <store> push`: a path to paste, where the
    store is one symbion already resolves. A note written after the commit
    is not in that push, so push names it, and whose it is. Its line began
    `not pushed:`, as a failed push's does, and read as a refusal of the
    push it followed (2026-10-31): push says what it sent first, in an
    agent's shell too, where one pipe takes both streams."""
    store_dir = _store_with_origin(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=store_dir)
    run("commit", store_dir=store_dir)
    run("add", "--kind", "note", "--type", "project", "--body", "y", store_dir=store_dir)
    r = subprocess.run([sys.executable, "-m", "symbion", "--dir", str(store_dir), "push"],
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert r.returncode == 0 and gitref.unpushed(store_dir) == 0, r.stdout
    assert re.search(r"\npushed 1 commit to origin\nnot in this push: 1 entry \(1 by user\) not yet "
                     r"in the store's git \(symbion --dir \S+ commit\)\n\Z", r.stdout), r.stdout
    assert "not pushed" not in r.stdout, r.stdout
    capfd.readouterr()
    assert run("push", store_dir=store_dir) == 0
    assert "pushed" not in capfd.readouterr().out, "nothing new went"


def test_notes_prints_again_what_a_tail_dropped(tmp_path):
    """`2>&1 | tail -1` keeps the id's line, and the notes above it went
    unread; a write cannot run again without a twin (2026-11-26). In an agent
    session the write keeps them, its line names `symbion notes`, and that
    prints them. Outside a session nothing is kept and the line is as before."""
    if _pipe_has_no_id():
        pytest.skip("this platform's pipes carry no file id: the id prints first")
    store.ensure_store(tmp_path)
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache"), "CLAUDE_CODE_SESSION_ID": "s1"}

    def sym(*argv, key="s1"):
        return subprocess.run([sys.executable, "-m", "symbion", "--dir", str(tmp_path), *argv],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True,
                              env={**env, "CLAUDE_CODE_SESSION_ID": key})

    assert sym("notes").returncode == 1, "nothing kept yet"
    r = sym("add", "note", "--target", "project:", "--body", "word " * 120)
    last = r.stdout.splitlines()[-1]
    assert re.search(r"\(1 line of notes above: `symbion notes` prints it again\)$", last), last
    r = sym("notes")
    assert r.returncode == 0 and "this write's text runs 599 chars" in r.stdout, r.stdout
    r = sym("add", "note", "--target", "project:", "--body", "word " * 121, key="")
    assert r.stdout.splitlines()[-1].endswith("(1 line of notes above)"), r.stdout


def test_notes_keeps_each_writes_notes_until_it_runs(tmp_path):
    """Each write's id line promises `symbion notes` prints its notes, and the
    verb kept only the last write's: two writes in a row lost the first's
    (audit, 2026-12-16). It prints every write's since it last ran, each
    under its id, and then holds none."""
    if _pipe_has_no_id():
        pytest.skip("this platform's pipes carry no file id: the id prints first")
    store.ensure_store(tmp_path)
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache"), "CLAUDE_CODE_SESSION_ID": "s1"}

    def sym(*argv):
        return subprocess.run([sys.executable, "-m", "symbion", "--dir", str(tmp_path), *argv],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, env=env)

    def task(item, body):            # the second on an item names the first above its id
        return sym("add", "task", "--target", f"item:{item}", "--body", body
                   ).stdout.splitlines()[-1].split()[0]

    firsts, ids = zip(*((task(i, f"{i}1"), task(i, f"{i}2")) for i in "ab"))
    r = sym("notes")
    assert r.returncode == 0, r.stdout
    blocks = r.stdout.split("notes above ")[1:]
    assert [b.split(":", 1)[0] for b in blocks] == list(ids), r.stdout
    assert firsts[0] in blocks[0] and firsts[1] in blocks[1], r.stdout
    assert sym("notes").returncode == 1, "printed once, then cleared"


def test_notes_keeps_the_lines_its_id_line_counts(tmp_path):
    """The id line counts the notes above it but the `not committed` line
    every write ends on, and `notes` printed that line too, a line the next
    commit makes untrue: a late `notes` run replayed one per write, each
    stale (2026-12-17). It prints the lines the id line counted."""
    if _pipe_has_no_id():
        pytest.skip("this platform's pipes carry no file id: the id prints first")
    store.ensure_store(tmp_path)
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache"), "CLAUDE_CODE_SESSION_ID": "s1"}

    def sym(*argv):
        return subprocess.run([sys.executable, "-m", "symbion", "--dir", str(tmp_path), *argv],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, env=env)

    sym("add", "task", "--target", "item:a", "--body", "a1")
    r = sym("add", "task", "--target", "item:a", "--body", "a2")
    *above, last = r.stdout.splitlines()
    assert "not committed" in above[-1] and last.endswith(
        "(2 lines of notes above: `symbion notes` prints them again)"), r.stdout
    head, *kept = sym("notes").stdout.splitlines()
    assert head == f"notes above {last.split()[0]}:" and kept == above[:-1], kept


def test_notes_replays_this_stores_lines_that_are_still_true(tmp_path):
    """A late `notes` replayed open lists naming entries resolved since and an
    undo window after later writes (2026-12-17), and `--dir X notes` replayed
    another store's blocks (2026-12-20). It replays this store's, drops each
    state line a later write or commit made untrue, and keeps the text lines
    and the other store's blocks. A block from before the store line reads as
    this store's."""
    if _pipe_has_no_id():
        pytest.skip("this platform's pipes carry no file id: the id prints first")
    a, b = tmp_path / "a-notes", tmp_path / "b-notes"
    for d in (a, b):
        store.ensure_store(d)
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path / "cache"), "CLAUDE_CODE_SESSION_ID": "s1"}

    def sym(d, *argv):
        return subprocess.run([sys.executable, "-m", "symbion", "--dir", str(d), *argv],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, env=env)

    def wrote(r):
        return r.stdout.splitlines()[-1].split()[0]

    def task(d, item, body):         # the second on an item names the first above its id
        return wrote(sym(d, "add", "task", "--target", f"item:{item}", "--body", body))

    first, second = task(a, "x", "x1"), task(a, "x", "x2 " + "word " * 120)
    third, fourth = task(a, "y", "y1"), task(a, "y", "y2")
    theirs, there = task(b, "q", "q1"), task(b, "q", "q2")
    sym(a, "resolve", first, "--body", "done")
    out = sym(a, "notes").stdout
    assert f"notes above {second}:" in out and "runs 602 chars" in out, out
    assert f"note:   {first}" not in out, "its open list names an entry resolved since"
    assert f"notes above {fourth}:\nnote: 1 open on item:y" in out and f"note:   {third}" in out, out
    assert there not in out and theirs not in out, "the other store's"
    out = sym(b, "notes").stdout
    assert f"notes above {there}:\nnote: 1 open on item:q" in out and f"note:   {theirs}" in out, out
    # The undo window holds while undo reaches the entry it names
    pre = wrote(sym(a, "add", "prediction", "--target", "item:z", "--checked", "c", "--body", "z"))
    sym(a, "resolve", pre, "--result", "held")
    sym(a, "add", "note", "--target", "project:", "--body", "a later write")
    assert "closes a prediction whole" not in sym(a, "notes").stdout
    env["CLAUDE_CODE_SESSION_ID"] = "s2"
    pre = wrote(sym(a, "add", "prediction", "--target", "item:w", "--checked", "c", "--body", "w"))
    sym(a, "resolve", pre, "--result", "held")
    assert "closes a prediction whole" in sym(a, "notes").stdout, "undo still reaches it"
    # An options line holds while the question offers those options
    qs = [wrote(sym(a, "add", "question", "--target", "project:", "--body", f"Which {o}?",
                    "--option", o, "--option", "no")) for o in ("yes", "up")]
    for q in qs:
        sym(a, "supersede", q, "--append", "--body", "Or a third way?")
    sym(a, "supersede", qs[0], "--option", "yes", "--option", "maybe", "--append", "--body", "Two.")
    out = sym(a, "notes").stdout
    assert f"question {qs[1][-10:]} still offers" in out and qs[0][-10:] not in out, out
    # A block from before the store line: replayed as this store's
    mark = tmp_path / "cache" / "symbion" / "gotchas" / "s2.said"
    mark.write_text("notes above 20260101-000000-000000-abc:\nnote: an old line\n")
    out = sym(a, "notes").stdout
    assert out == "notes above 20260101-000000-000000-abc:\nnote: an old line\n", out


def test_notes_prints_its_blocks_whole_when_the_truth_check_fails(tmp_path, capsys, monkeypatch):
    """`notes` takes the kept file before it checks each line against the
    store, so a check that raised (a held lock, an unreadable row) would end
    the run with the notes gone: they print unfiltered instead."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    store.ensure_store(tmp_path / "s-notes")
    mark = tmp_path / "cache" / "symbion" / "gotchas" / "s1.said"
    mark.parent.mkdir(parents=True)
    block = "notes above 20260101-000000-000000-abc:\nnote: 1 open on item:x\nnote:   x  y\n"
    mark.write_text(f"{cli._STORE_LINE}{(tmp_path / 's-notes').resolve()}\n{block}")

    def broken(*a):
        raise RuntimeError("the store is held")
    monkeypatch.setattr(cli, "_true_now", broken)
    assert run("notes", store_dir=tmp_path / "s-notes") == 0
    assert capsys.readouterr().out == block


def test_a_write_in_one_stream_counts_the_notes_above_its_id(tmp_path):
    """One pipe takes both streams in an agent's shell, and holds stdout to the
    end, so a write's id prints below its notes: `2>&1 | tail -1` kept the id
    alone, and the notes went unread (2026-11-23). The id's line counts the
    lines above it but the `not committed` line every write ends on, and holds
    each warning itself (2026-12-01); with no other note, or with stdout apart,
    the id stands bare."""
    store.ensure_store(tmp_path)

    def write(body, err=subprocess.STDOUT):
        return subprocess.run([sys.executable, "-m", "symbion", "--dir", str(tmp_path), "add",
                               "note", "--target", "project:", "--body", body],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err,
                              text=True)

    r = write("cites 999999-abc")
    *above, last = r.stdout.splitlines()
    notes = _sans_pending("".join(f"{ln}\n" for ln in above)).splitlines()
    assert r.returncode == 0, r.stdout
    warning = "note: no entry in this store matches 999999-abc (cited in the body)"
    if _pipe_has_no_id():     # the two streams never read as one: the id stays bare
        assert warning in notes[0] and re.fullmatch(r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}", last)
    else:                     # a warning moves onto the id's line, where `tail -1` keeps it
        count = rf"  \({summ._count(len(notes), 'line')} of notes above\)" if notes else ""
        assert re.fullmatch(rf"\d{{8}}-\d{{6}}-\d{{6}}-[0-9a-f]{{3}}  {re.escape(warning)}{count}",
                            last), r.stdout
        assert not any("999999-abc" in ln for ln in above), r.stdout
    r = write("a plain note")
    *above, last = r.stdout.splitlines()
    assert r.returncode == 0 and "not committed" in above[-1], r.stdout
    assert re.fullmatch(r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}", last), r.stdout
    if not _pipe_has_no_id():     # an unheld note, an open row on the target, is counted
        for body in ("first", "second"):
            r = subprocess.run([sys.executable, "-m", "symbion", "--dir", str(tmp_path), "add",
                                "task", "--target", "item:x", "--body", body],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
        assert re.fullmatch(r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}  \(2 lines of notes above(: .*)?\)",
                            r.stdout.splitlines()[-1]), r.stdout
    r = write("cites 999998-abd", err=subprocess.PIPE)
    assert "999998-abd" in r.stderr and re.fullmatch(r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}\n",
                                                     r.stdout), (r.stdout, r.stderr)
    # `arc seed` ends every run on its count line, which read as a note (audit, 2026-11-28)
    arc = store.create_arc(tmp_path, "a", "", "item").id
    r = subprocess.run([sys.executable, "-m", "symbion", "--dir", str(tmp_path), "arc", "seed",
                        arc, "--scope", "item", "--name", "x", "--name", "y"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True)
    *above, last = r.stdout.splitlines()
    assert r.returncode == 0 and "seeded 2 new task(s)" in above, r.stdout
    assert re.fullmatch(r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}", last), r.stdout


def test_a_seed_dry_run_in_one_stream_keeps_its_notes_off_its_names(tmp_path):
    """A dry run lists names, not ids: its last name took the run's warnings,
    as if they were part of the name (review, 2026-12-01)."""
    store.ensure_store(tmp_path)
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "guide-x.md").write_text("x\n")
    arc = store.create_arc(tmp_path, "a", "", "doc").id
    r = _one_stream(tmp_path, "arc", "seed", arc, "--scope", "doc", "--name", "guide", "--dry-run")
    assert r.returncode == 0, r.stdout
    assert r.stdout.splitlines()[-1] == "guide-x.md", r.stdout
    assert "'guide' resolved to 'guide-x.md'" in r.stdout, r.stdout


def _one_stream(store_dir, *args):
    """A symbion run whose stdout and stderr are one pipe, as in an agent's shell."""
    return subprocess.run([sys.executable, "-m", "symbion", "--dir", str(store_dir), *args],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)


@pytest.mark.skipif(_pipe_has_no_id(), reason="a pipe with no file id never reads as one stream")
def test_a_write_in_one_stream_puts_an_unknown_commit_on_the_id_line(repo, tmp_path):
    """A resolve stored `--ref commit:<typo>`; git's word on it printed above the
    id, `2>&1 | tail -1` dropped it, and the session reported that symbion said
    nothing (2026-11-30). The warning prints on the id's line instead."""
    store.ensure_store(tmp_path / "s")
    r = _one_stream(tmp_path / "s", "add", "note", "--target", "project:", "--ref",
                    "commit:deadbee", "--body", "x")
    *above, last = r.stdout.splitlines()
    assert r.returncode == 0, r.stdout
    assert re.match(r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}  note: git does not know commit 'deadbee'",
                    last), r.stdout
    assert not any("deadbee" in ln for ln in above), r.stdout


def test_a_failed_write_in_one_stream_still_prints_its_warning(repo, tmp_path):
    """A warning held for the id's line prints anyway when the write fails and
    no id comes, where it printed, above the refusal: `tail -1` keeps the
    refusal, not a line that reads as a write that landed (review, 2026-12-01)."""
    store.ensure_store(tmp_path / "s")
    r = _one_stream(tmp_path / "s", "supersede", "999999-zzz", "--ref", "commit:deadbee")
    *above, last = r.stdout.splitlines()
    assert r.returncode == 1 and last.startswith("no entry found: 999999-zzz"), r.stdout
    assert "note: git does not know commit 'deadbee' here; taken as typed" in above, r.stdout
    # A refusal raised past the verb, in main's own except clauses
    (tmp_path / "s" / "symbion.toml").write_text(
        '[catalogs]\nfile = "git ls-files --cached --others"\n')
    for f in ("main.py", "src/abc.py", "tests/test_abc.py"):
        (repo / f).parent.mkdir(exist_ok=True)
        (repo / f).write_text("")
    r = _one_stream(tmp_path / "s", "add", "note", "--target", "file:mai", "--ref", "file:abc.py",
                    "--body", "x")
    *above, last = r.stdout.splitlines()
    assert r.returncode == 1 and last.startswith("error: ref 'abc.py' matches 2"), r.stdout
    assert any("'mai' resolved to 'main.py'" in ln for ln in above), r.stdout


_ID = r"\d{8}-\d{6}-\d{6}-[0-9a-f]{3}"


@pytest.mark.skipif(_pipe_has_no_id(), reason="a pipe with no file id never reads as one stream")
def test_a_batch_in_one_stream_puts_its_warnings_on_the_last_id_line(tmp_path):
    """Each warning of a batch goes on its last id's line; the ids before stand bare."""
    store.ensure_store(tmp_path / "s")
    src = tmp_path / "rows.jsonl"
    src.write_text('{"kind": "note", "target": {"type": "project"}, "body": "cites 999999-abc"}\n'
                   '{"kind": "note", "target": {"type": "project"}, "body": "b", '
                   '"refs": [{"type": "item", "name": "brand-new-thing"}]}\n')
    r = _one_stream(tmp_path / "s", "add", "--from-json", str(src))
    lines = r.stdout.splitlines()
    ids = [i for i, ln in enumerate(lines) if re.match(_ID, ln)]
    assert r.returncode == 0 and len(ids) == 2 and ids[1] == len(lines) - 1, r.stdout
    assert re.fullmatch(_ID, lines[ids[0]]), r.stdout
    assert "no entry in this store matches 999999-abc" in lines[-1], r.stdout
    assert "no other entry names item:brand-new-thing" in lines[-1], r.stdout


@pytest.mark.skipif(_pipe_has_no_id(), reason="a pipe with no file id never reads as one stream")
def test_a_twin_in_one_stream_says_nothing_written_on_its_id_line(tmp_path):
    store.ensure_store(tmp_path / "s")
    args = ("add", "note", "--target", "project:", "--body", "the same words")
    first = _one_stream(tmp_path / "s", *args).stdout.splitlines()[-1].split()[0]
    r = _one_stream(tmp_path / "s", *args)
    assert r.returncode == 0 and r.stdout.splitlines()[-1].startswith(
        f"{first}  note: an identical entry is already stored: {first}; nothing written"), r.stdout


@pytest.mark.skipif(_pipe_has_no_id(), reason="a pipe with no file id never reads as one stream")
def test_a_warning_with_a_newline_stays_on_one_line(repo, tmp_path):
    """The gotcha-lead warning is a header and one line per entry: held, it is
    one line."""
    store.ensure_store(tmp_path / "s")
    (tmp_path / "s" / "symbion.toml").write_text(
        '[catalogs]\nfile = "git ls-files --cached --others"\n')
    (repo / "main.py").write_text("")       # the hook matches a name of 4 or more characters
    r = _one_stream(tmp_path / "s", "add", "note", "--target", "file:main.py", "--tag", "gotcha",
                    "--body", "x" * 300)
    *above, last = r.stdout.splitlines()
    assert r.returncode == 0 and "the gotcha hook shows a session" in last, r.stdout
    assert "first paragraph 300 chars" in last, r.stdout
    assert not any(ln.startswith("  ") for ln in above), r.stdout


@pytest.mark.skipif(_pipe_has_no_id(), reason="a pipe with no file id never reads as one stream")
def test_a_write_in_one_stream_names_news_ids_on_its_id_line(tmp_path, monkeypatch):
    """The user's answer reached a session only as news above a write's id,
    which `tail -1` dropped; the block stays, and the id's line names each id."""
    monkeypatch.setenv("SYMBION_AUTHOR", "agent")
    s = tmp_path / "s"
    store.ensure_store(s)
    _one_stream(s, "add", "task", "--target", "project:", "--body", "mine")
    theirs = _one_stream(s, "add", "note", "--target", "project:", "--body", "the user's words",
                         "--author", "human").stdout.splitlines()[-1].split()[0]
    r = _one_stream(s, "add", "task", "--target", "project:", "--body", "later")
    *above, last = r.stdout.splitlines()
    assert "note: written by someone else since your previous write:" in above, r.stdout
    assert re.fullmatch(rf"{_ID}  1 new from others: {theirs[-10:]}  \(\d+ lines? of notes above\)",
                        last), r.stdout


def test_a_refused_push_of_a_store_not_shared_names_the_git_that_takes_origins_commits(
        tmp_path, capfd):
    """A store not marked shared, whose origin held one commit this clone
    lacked (a .gitignore line), was refused as a non-fast-forward, and
    `symbion pull` refuses a store that is not shared: no symbion way to push
    (dogfood, 2026-11-24). The refusal names the git that lists and takes it."""
    store_dir = _store_with_origin(tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=store_dir)
    run("commit", store_dir=store_dir)
    assert run("push", store_dir=store_dir) == 0
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(other)], check=True)
    (other / ".gitignore").write_text("x\n")
    _git(other, "add", ".gitignore")
    _git(other, "commit", "-q", "-m", "ignore x")
    _git(other, "push", "-q")
    run("add", "--kind", "note", "--type", "project", "--body", "y", store_dir=store_dir)
    run("commit", store_dir=store_dir)
    capfd.readouterr()
    assert run("push", store_dir=store_dir) == 1
    err = capfd.readouterr().err
    g = f"git -C {shlex.quote(str(store_dir))}"
    assert (f"push: origin holds 1 commit this clone lacks, and `symbion pull` merges only a "
            f"shared store's. `{g} log --stat HEAD..@{{u}}` lists it; when none touches "
            f"notes.jsonl, `{g} merge --no-edit @{{u}}` takes them, then push again\n") in err, err
    _git(store_dir, "merge", "-q", "--no-edit", "@{u}")
    assert run("push", store_dir=store_dir) == 0


def test_push_on_a_store_with_no_remote_says_it_is_on_one_disk(tmp_path, capfd):
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)
    capfd.readouterr()
    assert run("push", store_dir=tmp_path) == 1
    assert "no remote: this store exists on one disk" in capfd.readouterr().err


def test_commit_counts_its_rows_by_author(tmp_path, capsys, monkeypatch):
    """`commit` took every pending row under the caller's message, so with
    two agents on one store a commit named work it did not do (2026-10-02).
    A `Rows:` trailer says whose rows it holds, and so does the CLI."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # every row is this session's
    run("add", "--kind", "note", "--type", "project", "--body", "x", "--author", "codex",
        store_dir=tmp_path)
    for b in ("y", "z"):
        run("add", "--kind", "note", "--type", "project", "--body", b, "--author", "ada",
            store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "-m", "ada's work", store_dir=tmp_path) == 0
    assert "committed: entries 2 by ada, 1 by codex" in capsys.readouterr().out
    msg = subprocess.run(["git", "-C", str(tmp_path), "log", "-1", "--format=%B"],
                         capture_output=True, text=True).stdout
    assert msg.strip() == "ada's work\n\nRows: ada 2, codex 1", msg


def test_a_write_names_each_writer_by_count_then_name(tmp_path, capsys, monkeypatch):
    """"1 entry not committed (Dana 1)" read as a code to agents that were not
    Dana (a skill trial, 2026-12-08). A line says `1 by NAME`, a name with a
    space whole; the `Rows:` trailer keeps its form."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run("add", "--kind", "note", "--type", "project", "--body", "x", "--author", "Dana Smith",
        store_dir=tmp_path)
    assert "note: 1 entry not committed (1 by Dana Smith): " in capsys.readouterr().err
    assert store.by_author("") == ""
    assert store.by_author("ada 2, odd") == "2 by ada, odd"           # a part with no count


def test_commit_names_the_files_it_takes_beside_the_rows(tmp_path, capsys, monkeypatch):
    """`add -A` takes every path in the store. A plan went in with 7 rows
    under a line that named only the rows (2026-10-02), and a script did the
    same (2026-10-05)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # every row is this session's
    run("add", "--kind", "note", "--type", "project", "--body", "w", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)            # the store's own first files
    run("add", "--kind", "note", "--type", "project", "--body", "x", "--author", "ada",
        store_dir=tmp_path)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "measure.py").write_text("print(1)\n")
    capsys.readouterr()
    assert run("commit", store_dir=tmp_path) == 0
    assert "committed: entries 1 by ada; 1 file: tools/measure.py\n" in capsys.readouterr().out
    for name in ("a ä.md", "b.md", "c.md", "d.md"):
        (tmp_path / "tools" / name).write_text("plan\n")
    assert run("commit", store_dir=tmp_path) == 0
    assert ("committed: 4 files: tools/a ä.md, tools/b.md, tools/c.md, +1 more\n"
            in capsys.readouterr().out)
    # git pairs a deletion with a new file of its text as a rename, and the
    # line named the new one alone (audit, 2026-12-16)
    (tmp_path / "tools" / "b.md").rename(tmp_path / "tools" / "e.md")
    assert run("commit", store_dir=tmp_path) == 0
    assert "committed: 2 files: tools/b.md, tools/e.md\n" in capsys.readouterr().out


def test_commit_names_a_committed_line_gone_from_notes_jsonl(tmp_path, capsys, monkeypatch):
    """A line HEAD holds, gone from disk with no copy an edit kept: the dry
    run read `nothing to commit` over ` M notes.jsonl`, a plain
    commit left it unsaid, and `commit --all` took it under a bare
    `committed` (2026-11-02)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # every row is this session's
    run("add", "note", "--target", "project", "--body", "kept", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "lost", store_dir=tmp_path)
    kept, lost = capsys.readouterr().out.split()
    run("commit", store_dir=tmp_path)
    # An edit of a committed row moves its line aside under a new id: no loss.
    run("supersede", kept, "--body", "kept, edited", store_dir=tmp_path)
    notes = tmp_path / "notes.jsonl"
    notes.write_text("".join(ln + "\n" for ln in notes.read_text().splitlines() if lost not in ln))
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == (
        f"would commit: entries 1 by user (1 changed)\n"
        f"  changed  {kept[-10:]}  user  note  [body edited]  kept, edited\n"
        "would leave, as no entry keeps a copy: 1 line removed from notes.jsonl\n"
        f"  left  removed  {lost[-10:]}  user  note  lost\n")
    assert run("commit", "--all", "--dry-run", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == (
        "would commit: entries 1 by user (1 changed); 1 line removed from notes.jsonl\n"
        f"  changed  {kept[-10:]}  user  note  [body edited]  kept, edited\n"
        f"  removed  {lost[-10:]}  user  note  lost\n")
    assert run("commit", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("committed: entries 1 by user\n"), out
    assert re.search(r"left uncommitted, as no entry keeps a copy: 1 line removed from "
                     rf"notes\.jsonl: {lost[-10:]}; symbion --dir \S+ commit --all takes the "
                     r"removal\n", out), out
    assert run("commit", "--all", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"committed: 1 line removed from notes.jsonl: {lost[-10:]}\n"), out
    assert "left uncommitted" not in out, out


@pytest.mark.parametrize("key, value", [
    ("color.ui", "always"), ("diff.external", "echo"), ("GIT_EXTERNAL_DIFF", "echo")])
def test_a_diff_setting_of_the_users_hides_no_entry_from_a_commit(
        tmp_path, capsys, monkeypatch, key, value):
    """symbion reads its own rows back from a git diff. A diff tool set in
    git's config, or colour set to `always`, left a commit with no `Rows:`
    trailer and a bare `committed`, a lost line included (2026-12-27)."""
    run("add", "--kind", "note", "--type", "project", "--body", "w", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)
    if key == "GIT_EXTERNAL_DIFF":
        monkeypatch.setenv(key, value)
    else:
        _git(tmp_path, "config", key, value)
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith("would commit: entries 1 by user (1 new)\n")
    assert run("commit", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith("committed: entries 1 by user\n")
    rows = _git_out(tmp_path, "log", "-1", "--format=%(trailers:key=Rows,valueonly)")
    assert rows.strip() == "user 1"
    f = tmp_path / "notes.jsonl"
    f.write_text(f.read_text().splitlines(True)[0])
    assert run("commit", "--all", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith("committed: 1 line removed from notes.jsonl: ")


def test_commit_names_arcs_jsonl_as_its_dry_run_does(tmp_path, capsys, monkeypatch):
    """The dry run listed `arcs.jsonl` and the commit left it out, so the arc
    a session created went unnamed in the line it read after (2026-10-15)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # every row is this session's
    run("add", "--kind", "note", "--type", "project", "--body", "w", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)
    run("arc", "create", "--name", "a", "--scope", "item", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == "would commit: arc changes 1 by user; 1 file\n  arcs.jsonl\n"
    assert run("commit", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith("committed: arc changes 1 by user; 1 file: arcs.jsonl\n")

def test_commit_dry_run_lists_what_commit_would_take_and_takes_nothing(tmp_path, capsys, monkeypatch):
    """A careful commit read `git diff` by hand first, since `commit` took
    every writer's pending rows (dogfood, 2026-10-06)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # every row is this session's
    run("add", "--kind", "note", "--type", "project", "--body", "w", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    out = capsys.readouterr().out                 # before the first commit
    assert out.startswith("would commit: entries ") and "note  w\n" in out, out
    run("commit", store_dir=tmp_path)
    run("add", "--kind", "bug", "--type", "project", "--body", "**Login fails.** detail",
        "--author", "ada", store_dir=tmp_path)
    run("add", "--kind", "note", "--type", "project", "--body", "x", "--author", "codex",
        store_dir=tmp_path)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "measure.py").write_text("print(1)\n")
    ada, codex = (n.id for n in store.newest_first(store.load(tmp_path))[1::-1])
    head = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == (
        "would commit: entries 1 by ada, 1 by codex (2 new); 1 file\n"
        f"  new  {ada[-10:]}  ada  bug  Login fails. detail\n"
        f"  new  {codex[-10:]}  codex  note  x\n"
        "  tools/measure.py\n")
    assert subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout == head
    run("commit", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == "nothing to commit\n"


def test_a_write_ends_naming_whose_rows_commit_would_take(tmp_path, capsys, monkeypatch):
    """`add` wrote two rows and said nothing of their being uncommitted: the
    session found them by `git status` in the store at its end (dogfood,
    2026-10-11). Each write ends as `commit` does, with the command, and
    names whose rows they are."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # every row is this session's
    pending = re.compile(r"note: (.*) not committed \((.*)\): symbion --dir \S+ commit\n\Z")
    run("add", "--kind", "bug", "--type", "project", "--body", "b", "--author", "ada",
        store_dir=tmp_path)
    assert pending.search(capsys.readouterr().err).groups() == ("1 entry", "1 by ada")
    nid = store.load(tmp_path)[0].id
    run("supersede", nid, "--body", "c", "--author", "codex", store_dir=tmp_path)
    assert pending.search(capsys.readouterr().err).groups() == ("1 entry", "1 by ada, 1 by codex")
    _commit(tmp_path, capsys)
    run("resolve", nid, "--author", "ada", store_dir=tmp_path)
    assert pending.search(capsys.readouterr().err).groups() == ("1 entry", "1 by ada")


def test_every_write_says_what_commit_would_take_arc_writes_too(tmp_path, capsys, monkeypatch):
    """`arc archive` printed the arc's id alone, and its change to arcs.jsonl
    waited on a commit nothing named (dogfood, 2026-10-28). Each arc write,
    and `rename`, ends as `add` does."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    arcs_only = re.compile(r"note: arcs\.jsonl not committed: symbion --dir \S+ commit\n\Z")
    rows = re.compile(r"note: 1 entry not committed \(1 by user\): symbion --dir \S+ commit\n\Z")
    run("arc", "create", "--name", "a", "--scope", "item", store_dir=tmp_path)
    out, err = capsys.readouterr()
    aid = out.strip()
    assert arcs_only.search(err), err
    _commit(tmp_path, capsys)
    for verb in (["arc", "rename", aid, "b"], ["arc", "archive", aid]):
        assert run(*verb, store_dir=tmp_path) == 0
        assert arcs_only.search(capsys.readouterr().err), verb
        _commit(tmp_path, capsys)
    for verb in (["arc", "seed", aid, "--name", "step"], ["rename", "step", "pace", "--type", "item"]):
        assert run(*verb, store_dir=tmp_path) == 0
        assert rows.search(capsys.readouterr().err), verb
        _commit(tmp_path, capsys)
    # Another session's row pending: --all is for it, and the arc change is this one's.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    run("add", "note", "--target", "project", "--body", "theirs", store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    capsys.readouterr()
    assert run("arc", "rename", aid, "c", store_dir=tmp_path) == 0
    assert re.search(r"none of them yours: symbion --dir \S+ commit --all takes them; "
                     r"arcs\.jsonl changed too: symbion --dir \S+ commit takes it\n\Z",
                     capsys.readouterr().err)


def test_an_entry_edited_twice_before_a_commit_counts_once(tmp_path, capsys):
    """Two supersedes of a cited entry in one session read as two entries
    with one lead, in the write's note and the dry run (2026-10-14): the
    version the second edit kept, because another entry cites it, is a
    version of the entry, not a second one. An entry counts toward the
    author of its newest pending version."""
    run("add", "note", "--target", "item:a", "--body", "lead", store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("add", "note", "--target", "item:b", "--body", f"cites {nid[-10:]}", store_dir=tmp_path)
    run("commit", "--all", store_dir=tmp_path)
    run("supersede", nid, "--append", "--body", "one", store_dir=tmp_path)
    capsys.readouterr()
    run("supersede", nid, "--append", "--body", "two", store_dir=tmp_path)
    assert "note: 1 entry not committed (1 by user)" in capsys.readouterr().err
    assert len(store.pending_rows(tmp_path)) == 2, "the kept version is pending too"
    assert gitref.uncommitted(tmp_path) == (1, False)
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert re.fullmatch(r"would commit: entries 1 by user \(1 changed\)\n"
                        r"  changed  \S+  user  note  \[body added to\]  lead one two\n", out), out
    assert run("commit", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith("committed: entries 1 by user\n")


def test_commit_dry_run_says_how_each_committed_entry_changed(tmp_path, capsys, monkeypatch):
    """An agent that hands entries to subagents reads what they changed before
    it commits. The dry run listed a new entry and an edited one alike, and
    sessions compared notes.jsonl with its last commit by scripts of their
    own (dogfood, 2026-12-22)."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    note = _add(tmp_path, capsys, "note", "--target", "project", "--body", "a claim",
                "--tag", "topic/a", "--tag", "draft")
    task = _add(tmp_path, capsys, "task", "--target", "project", "--body", "do it")
    idea = _add(tmp_path, capsys, "task", "--target", "project", "--body", "some day")
    run("commit", "--all", store_dir=tmp_path)
    run("supersede", note, "--body", "a claim, narrower", "--add-tag", "corrected",
        "--rm-tag", "draft", "--ref", "item:x", store_dir=tmp_path)
    run("resolve", task, "--body", "done", store_dir=tmp_path)
    run("supersede", idea, "--kind", "idea", "--due", "2099-01-02", store_dir=tmp_path)
    capsys.readouterr()
    new = _add(tmp_path, capsys, "note", "--target", "project", "--body", "fresh")
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    head, *lines = capsys.readouterr().out.splitlines()
    assert head == "would commit: entries 4 by user (1 new, 3 changed)"
    assert sorted(lines) == sorted([
        f"  changed  {note[-10:]}  user  note  "
        "[tags +corrected -draft; refs +item:x; body edited]  a claim, narrower",
        f"  changed  {task[-10:]}  user  task  [resolved; body added to]  do it done",
        f"  changed  {idea[-10:]}  user  idea  [kind task -> idea; due none -> 2099-01-02]  some day",
        f"  new  {new[-10:]}  user  note  fresh"])


def test_a_version_an_edit_saved_is_no_new_entry_in_the_dry_run(tmp_path, capsys, monkeypatch):
    """Two sessions edit one committed entry: the first one's text is saved
    under an id of its own, which no commit holds. Read by id alone, a script
    listed such versions as new entries (dogfood, 2026-12-22)."""
    nid = _add(tmp_path, capsys, "note", "--target", "project", "--body", "first")
    run("commit", "--all", store_dir=tmp_path)
    for sid in ("s1", "s2"):
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
        run("supersede", nid, "--append", "--body", f"by {sid}", "--author", sid, store_dir=tmp_path)
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "by s1" in out and " new" not in out, out


@pytest.mark.parametrize("old, new, said", [
    ({"body": "a"}, {"body": "a\n\nb"}, "body added to"),
    ({"body": "b"}, {"body": "a\n\nb"}, "body added to"),
    ({"body": "fix"}, {"body": "prefix"}, "body edited"),
    ({"body": "a"}, {"body": "a, b"}, "body edited"),
    ({"status": "resolved"}, {"status": "open"}, "reopened"),
    ({"refs": [{"type": "commit", "name": "a" * 40}]}, {}, "refs -commit:aaaaaaa"),
    ({"target": {"type": "item", "name": "x"}}, {"target": {"type": "project", "name": None}},
     "target item:x -> project:"),
    ({"result": "1 of 2"}, {"result": "2 of 2"}, "result changed"),
    ({"options": ["a"]}, {"options": ["b"]}, "options changed"),
    ({"tags": [], "measurements": {}}, {}, "edited back, nothing differs"),
])
def test_the_words_for_a_pending_change(old, new, said):
    assert summ.pending_change(old, new) == said


def test_a_revision_names_the_base_its_commit_takes(tmp_path, capsys, monkeypatch):
    """A commit takes a revision's pending base, another session's too: a
    commit must not hold a revision of a row it lacks. The write's note and
    the dry run named that base as left, and the commit then took it
    (2026-10-13)."""
    run("add", "--kind", "note", "--type", "project", "--body", "w", store_dir=tmp_path)
    run("commit", "--all", store_dir=tmp_path)
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run("add", "question", "--target", "project", "--body", "q", store_dir=tmp_path)
    q = capsys.readouterr().out.strip()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    run("resolve", q, "--body", "answer", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert "1 entry not committed" in err and "it leaves" not in err, err
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("would commit: entries 1 by user (1 new)\n") and "would leave" not in out, out


def test_commit_takes_this_sessions_rows_and_names_the_ones_it_leaves(
        tmp_path, capsys, monkeypatch):
    """A commit took 9 of a live session's rows under a message about one
    (2026-10-09). It takes this session's rows and every file, says
    whose rows it left and how old the newest is, and `--all` takes them."""
    run("add", "--kind", "note", "--type", "project", "--body", "w", store_dir=tmp_path)
    run("commit", "--all", store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    run("add", "--kind", "note", "--type", "project", "--body", "theirs", "--author", "claude",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run("add", "--kind", "note", "--type", "project", "--body", "mine", "--author", "claude",
        store_dir=tmp_path)
    run("add", "--kind", "idea", "--type", "project", "--body", "as ada", "--author", "ada",
        store_dir=tmp_path)
    assert re.search(r"note: 2 entries not committed \(1 by ada, 1 by claude\): symbion --dir \S+ "
                     r"commit; it leaves 1 entry of other sessions \(1 by claude\), the newest "
                     r"written just now\n",
                     capsys.readouterr().err)
    (tmp_path / "plan.md").write_text("plan\n")
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith("would commit: entries 1 by ada, 1 by claude (2 new); 1 file\n"), out
    assert re.search(r"would leave, other sessions': entries 1 by claude \(1 new\)\n"
                     r"  left  new  \S+  claude  note  theirs\n\Z", out), out
    assert run("commit", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "committed: entries 1 by ada, 1 by claude; 1 file: plan.md\n" in out, out
    assert re.search(r"left pending, other sessions': entries 1 by claude, the newest written just now: "
                     r"symbion --dir \S+ commit --all takes them\n", out), out
    assert [r["body"] for r in store.pending_rows(tmp_path)] == ["theirs"]
    # `symbion commit`, named beside rows that are all another session's,
    # commits none of them (2026-10-12).
    run("summary", store_dir=tmp_path)
    assert re.search(r"1 entry not yet in the store's git \(symbion --dir \S+ commit --all once "
                     r"their session has ended, the newest written just now\)\n",
                     capsys.readouterr().out)
    assert run("commit", store_dir=tmp_path) == 1
    assert capsys.readouterr().out.startswith("nothing to commit\nleft pending")
    assert run("commit", "--all", store_dir=tmp_path) == 0
    assert store.pending_rows(tmp_path) == []


def test_commit_author_takes_the_entries_no_session_wrote(tmp_path, capsys, monkeypatch):
    """A script with no agent session wrote `--author nightly`, and a plain
    `commit` left the entry pending as another writer's, with no error
    (2026-11-17). An answer the user gave in serve stayed out of git through
    a wrap told `--all once their session has ended`, with no session to
    wait on (2026-11-19). Rows no session wrote are whole once written:
    `--author NAME` takes them now, and the hints name it."""
    run("add", "note", "--target", "project", "--body", "w", store_dir=tmp_path)
    run("commit", "--all", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "feed", "--author", "nightly",
        store_dir=tmp_path)
    assert re.search(r"none of them yours: symbion --dir \S+ commit --author nightly takes "
                     r"them now, as no agent session wrote them\n", capsys.readouterr().err)
    run("commit", store_dir=tmp_path)
    assert re.search(r": symbion --dir \S+ commit --author nightly takes them now",
                     capsys.readouterr().out)
    assert run("commit", "--author", "nightly", store_dir=tmp_path) == 0
    assert store.pending_rows(tmp_path) == []
    # In a session, --author ada takes ada's sessionless answer and the session's own
    # too. It took ada's alone: a session that ran the `--author ada now` it started
    # on, after writing, left its own row, named as another session's (2026-11-23).
    run("add", "question", "--target", "project", "--body", "q", "--author", "ada",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run("add", "note", "--target", "project", "--body", "mine", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--author", "ada", store_dir=tmp_path) == 0
    assert store.pending_rows(tmp_path) == []
    assert "left pending, " not in capsys.readouterr().out
    # The session's addition to ada's pending answer goes with it, and the wrap is
    # the caller's: `Wrap: ada` would say ada ended the session.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    q = _add(tmp_path, capsys, "question", "--target", "project", "--body", "q2",
             "--author", "ada")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    run("supersede", q, "--append", "--body", "an addition", store_dir=tmp_path)
    capsys.readouterr()
    run("commit", "--author", "ada", "--dry-run", store_dir=tmp_path)
    assert "would leave, " not in capsys.readouterr().out
    assert run("commit", "--author", "ada", "--wrap", "-m", "h", store_dir=tmp_path) == 0
    assert store.pending_rows(tmp_path) == []
    msg = subprocess.run(["git", "-C", str(tmp_path), "log", "-1", "--format=%B"],
                         capture_output=True, text=True).stdout
    assert msg.strip().endswith("Wrap: claude"), msg
    monkeypatch.delenv("SYMBION_AUTHOR")
    # A live session's row beside a sessionless one: no --author, as --all waits.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    run("add", "note", "--target", "project", "--body", "again", "--author", "ada",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    run("add", "note", "--target", "project", "--body", "s2's", "--author", "ada",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    assert "commit --all once their session has ended" in capsys.readouterr().out
    assert run("commit", "--all", "--author", "ada", store_dir=tmp_path) == 2


def test_rows_two_sessionless_authors_wrote_wait_on_no_session(tmp_path, capsys, monkeypatch):
    """Rows by ada and bob, both written outside any agent session, read in a
    session's summary `--all once their session has ended`, and at its commit
    `left pending, other sessions'`: there was no session to wait on (audit,
    2026-11-28)."""
    run("add", "note", "--target", "project", "--body", "w", store_dir=tmp_path)
    run("commit", "--all", store_dir=tmp_path)
    for who in ("ada", "bob"):
        run("add", "note", "--target", "project", "--body", f"{who}'s", "--author", who,
            store_dir=tmp_path)
    now = r"symbion --dir \S+ commit --all takes them now, as no agent session wrote them\n"
    assert re.search(r"none of them yours: " + now, capsys.readouterr().err)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run("summary", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "2 entries not yet in the store's git (symbion --dir " in out, out
    assert "commit --all now, as no agent session wrote them)" in out, out
    run("commit", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert re.search(r"left pending, other writers': entries 1 by ada, 1 by bob, the newest written "
                     r"just now: " + now, out), out
    assert run("commit", "--all", store_dir=tmp_path) == 0
    assert store.pending_rows(tmp_path) == []


def test_a_write_names_the_flag_for_entries_no_session_wrote_beside_its_own(
        tmp_path, capsys, monkeypatch):
    """A session's write beside a sessionless `human` entry read `it leaves 1
    entry of other sessions (1 by human)`: no session wrote it, and the note gave
    no command, where the post-commit line names `--author human`."""
    run("add", "note", "--target", "project", "--body", "theirs", "--author", "human",
        store_dir=tmp_path)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    capsys.readouterr()
    run("add", "note", "--target", "project", "--body", "mine", store_dir=tmp_path)
    err = capsys.readouterr().err
    assert "of other sessions" not in err, err
    assert re.search(r"commit; symbion --dir \S+ commit --author human also takes 1 entry no "
                     r"agent session wrote \(1 by human\)\n", err), err
    run("commit", "--author", "human", store_dir=tmp_path)
    assert store.pending_rows(tmp_path) == []


def test_every_line_that_names_other_sessions_entries_says_how_old_the_newest_is(
        tmp_path, capsys, monkeypatch):
    """Only a plain `commit` said how old the left entries were. A session
    read `it leaves N entries of other sessions` and `--all once their
    session has ended` again and again, never ran a plain `commit`, and took
    a live session's entries with `commit --all` (2026-11-06)."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T10:00:00Z")    # far from any real today
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    run("add", "note", "--target", "project", "--body", "theirs", store_dir=tmp_path)
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00Z")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    capsys.readouterr()
    run("add", "note", "--target", "project", "--body", "mine", store_dir=tmp_path)
    assert re.search(r"it leaves 1 entry of other sessions \(1 by user\), the newest written 2h "
                     r"ago\n", capsys.readouterr().err)
    run("commit", store_dir=tmp_path)
    assert ", the newest written 2h ago: " in capsys.readouterr().out
    run("summary", store_dir=tmp_path)
    assert re.search(r"commit --all once their session has ended, the newest written 2h ago\)\n",
                     capsys.readouterr().out)
    run("arc", "create", "--name", "a", store_dir=tmp_path)
    assert re.search(r"\(1 by user\), the newest written 2h ago, none of them yours: ",
                     capsys.readouterr().err)


def test_a_commit_names_each_arc_change_by_its_writer(tmp_path, capsys, monkeypatch):
    """A commit took the user's arc move from the GUI under a `Rows:` trailer
    of its own rows, and named only the file (2026-11-06). An `Arcs:` trailer
    names each change: a new arc by its author, a move by its mover, an
    edit of the arc by its writer, and a change with no writer (a hand edit)
    as unknown. A box a later move shifts keeps its mover, and counts once.
    `arc phases` counted unknown until each arc edit stamped its writer
    (dogfood, 2026-11-06). The clock ticks a microsecond a call, so every
    write lands in one second: an edit a second-resolution stamp could not
    tell from the committed one read as unknown."""
    from datetime import datetime, timedelta, timezone
    tick = iter(range(10**6))
    monkeypatch.setattr(store, "_utcnow", lambda: datetime(2026, 1, 10, 12, tzinfo=timezone.utc)
                        + timedelta(microseconds=next(tick)))
    aid, (a, b) = _phased_arc(tmp_path, capsys, "one", "two")
    run("arc", "create", "--name", "third", store_dir=tmp_path)
    third = capsys.readouterr().out.strip()
    _commit(tmp_path, capsys)
    run("arc", "move", b, "--phase", "later", "--author", "human", store_dir=tmp_path)
    run("arc", "move", a, "--phase", "later", "--after", b, store_dir=tmp_path)
    run("arc", "phases", aid, "next", "later", "soon", "--author", "bo", store_dir=tmp_path)
    run("arc", "create", "--name", "second", "--author", "ada", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "a row", store_dir=tmp_path)
    path = tmp_path / "arcs.jsonl"
    path.write_text("".join(ln.replace('"description": ""', '"description": "by hand"')
                            if f'"id": "{third}"' in ln else ln
                            for ln in path.read_text().splitlines(keepends=True)))
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    said = "arc changes 1 by ada, 1 by bo, 1 by human, 1 by unknown, 1 by user"
    assert capsys.readouterr().out.startswith(f"would commit: entries 1 by user (1 new); {said}; 1 file\n")
    assert run("commit", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.startswith(
        f"committed: entries 1 by user; {said}; 1 file: arcs.jsonl\n")
    msg = subprocess.run(["git", "-C", str(tmp_path), "log", "-1", "--format=%B"],
                         capture_output=True, text=True).stdout
    assert msg.strip() == ("update entries\n\nRows: user 1\n"
                           "Arcs: ada 1, bo 1, human 1, unknown 1, user 1")
    for verb in (["rename", aid, "renamed"], ["describe", aid, "a board"],
                 ["archive", aid], ["unarchive", aid]):
        assert run("arc", *verb, "--author", "cy", store_dir=tmp_path) == 0
        capsys.readouterr()
        assert run("commit", "--dry-run", store_dir=tmp_path) == 0
        assert "arc changes 1 by cy;" in capsys.readouterr().out, verb
        _commit(tmp_path, capsys)
    # The same mover moving the same box again, in the second of its last move.
    assert run("arc", "move", b, "--phase", "soon", "--author", "human", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    assert "arc changes 1 by human;" in capsys.readouterr().out
    _commit(tmp_path, capsys)
    run("add", "note", "--target", "project", "--body", "another row", store_dir=tmp_path)
    capsys.readouterr()
    run("commit", store_dir=tmp_path)
    assert capsys.readouterr().out.startswith("committed: entries 1 by user\n"), "no arc change"


_TAKE_CHANGED = ["arcs.jsonl", "docs/a.md", "docs/sub/b.md", "docs/x.md", "notes.jsonl", "tools/t.py"]


@pytest.fixture
def take_store(tmp_path, monkeypatch):
    """A store beside the cwd, resolved as `--dir` resolves it, for `_take_paths`."""
    s = tmp_path / "p-notes"
    store.ensure_store(s)
    monkeypatch.chdir(tmp_path)
    return s, api.resolve(str(s))


def test_take_paths_reads_a_path_from_here_or_from_the_stores_root(take_store, monkeypatch):
    """`./`, `../`, `~` and absolute read from where you stand; any other name
    from the store's root. A bare name that repeats the store's folder reads
    as a path inside it, and the refusal shows that path."""
    s, ctx = take_store
    for given in ("docs/x.md", "./p-notes/docs/x.md", str(s / "docs" / "x.md")):
        assert cli._take_paths(ctx, [given], _TAKE_CHANGED) == ["docs/x.md"], given
    with pytest.raises(ValueError, match=r"^--take p-notes/docs/x\.md: no change to take in "):
        cli._take_paths(ctx, ["p-notes/docs/x.md"], _TAKE_CHANGED)
    assert cli._take_paths(ctx, ["dir/n e w.md"], ["dir/n e w.md"]) == ["dir/n e w.md"]
    (s / "docs").mkdir(exist_ok=True)
    monkeypatch.chdir(s / "docs")
    assert cli._take_paths(ctx, ["../tools/t.py"], _TAKE_CHANGED) == ["tools/t.py"]
    for k in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(k, str(s.parent))
    assert cli._take_paths(ctx, ["~/p-notes/docs/x.md"], _TAKE_CHANGED) == ["docs/x.md"]


def test_take_paths_refuses_outside_the_store_and_notes_jsonl(take_store):
    """Entries go in by session: `--take notes.jsonl` would stage every
    session's pending rows, which `--all` alone may take."""
    s, ctx = take_store
    with pytest.raises(ValueError, match=r"^--take \S+elsewhere\.md: not in the store "):
        cli._take_paths(ctx, ["../elsewhere.md"], _TAKE_CHANGED)
    with pytest.raises(ValueError, match=r"^--take notes\.jsonl: entries go in by session; "
                                         r"--all takes every entry$"):
        cli._take_paths(ctx, ["notes.jsonl"], _TAKE_CHANGED)


def test_take_paths_refuses_an_empty_path(take_store):
    """An unset shell variable makes `--take ""`, and `Path("")` is `.`: it took
    every changed file, another writer's half-written edit included (review,
    2026-12-09). `.` names the store on purpose; an empty PATH names nothing."""
    s, ctx = take_store
    with pytest.raises(ValueError, match=r"^--take '': an empty PATH names no file$"):
        cli._take_paths(ctx, [""], _TAKE_CHANGED)


def test_take_paths_expands_a_directory_and_skips_notes_jsonl(take_store):
    s, ctx = take_store
    docs = ["docs/a.md", "docs/sub/b.md", "docs/x.md"]
    assert cli._take_paths(ctx, ["docs/"], _TAKE_CHANGED) == docs
    assert cli._take_paths(ctx, ["docs", "docs/a.md"], _TAKE_CHANGED) == docs
    with pytest.raises(ValueError):          # a name's prefix is no directory: docs/a takes no docs/a.md
        cli._take_paths(ctx, ["docs/a"], _TAKE_CHANGED)
    assert cli._take_paths(ctx, ["."], _TAKE_CHANGED) == \
        [p for p in _TAKE_CHANGED if p != "notes.jsonl"]


def test_take_paths_follows_a_symlinked_store(take_store, tmp_path, symlink):
    s, ctx = take_store
    symlink(tmp_path / "link", s, directory=True)
    assert cli._take_paths(ctx, [str(tmp_path / "link" / "docs" / "x.md")], _TAKE_CHANGED) == \
        ["docs/x.md"]
    assert cli._take_paths(api.resolve(str(tmp_path / "link")), ["docs/x.md"], _TAKE_CHANGED) == \
        ["docs/x.md"]


def test_a_commit_from_another_projects_tree_leaves_the_stores_files(tmp_path, capsys, monkeypatch):
    """A dogfood row's commit, run with --dir from another project, took two
    files a session of the store's own had changed, and its push shipped
    them (2026-10-31). From outside the store's project it takes its rows, arcs.jsonl
    and the new docs they name, and names each file it left."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    proj, s = tmp_path / "proj", tmp_path / "proj-notes"
    proj.mkdir()
    _git(proj, "init", "-q", "-b", "main")
    run("add", "note", "--target", "project", "--body", "w", store_dir=s)
    run("commit", "--all", store_dir=s)                 # the store's own first files
    (s / "tools").mkdir()
    (s / "tools" / "lint.sh").write_text("echo\n")     # a session of proj's own, at work
    (s / "docs").mkdir(exist_ok=True)
    (s / "docs" / "mine.md").write_text("detail\n")
    run("add", "note", "--target", "project", "--body", "from afar", "--ref", "doc:mine.md",
        store_dir=s)
    nid = capsys.readouterr().out.strip()
    assert run("commit", "--dry-run", store_dir=s) == 0     # the cwd: another project
    assert capsys.readouterr().out == (
        "would commit: entries 1 by user (1 new); 1 file\n"
        f"  new  {nid[-10:]}  user  note  from afar\n"
        "  docs/mine.md\n"
        "would leave, as the store is another project's: 1 file (--take PATH takes one you "
        "changed)\n"
        "  left  tools/lint.sh\n")
    assert run("commit", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "committed: entries 1 by user; 1 file: docs/mine.md\n" in out, out
    assert re.search(r"left uncommitted, as the store is another project's: 1 file: "
                     r"tools/lint\.sh; symbion --dir \S+ commit --take PATH takes one you "
                     r"changed, --all takes them all\n", out), out
    for cwd in (s, proj):                               # standing in the store, or its project
        monkeypatch.chdir(cwd)
        assert run("commit", "--dry-run", store_dir=s) == 0
        assert capsys.readouterr().out == "would commit: 1 file\n  tools/lint.sh\n"
    assert run("commit", store_dir=s) == 0
    assert capsys.readouterr().out.startswith("committed: 1 file: tools/lint.sh\n")


def test_a_commit_that_leaves_the_stores_files_leaves_a_staged_one(tmp_path, capsys, monkeypatch):
    """A change staged by hand (`git add`) went in with a commit from another
    project's tree, whose dry run had named it as left: the commit took the
    index as it found it (2026-11-09). The change stays on disk, unstaged. A
    new doc the rows name goes in, staged by hand or not."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    proj, s = tmp_path / "proj", tmp_path / "proj-notes"
    proj.mkdir()
    _git(proj, "init", "-q", "-b", "main")
    run("add", "note", "--target", "project", "--body", "w", store_dir=s)
    (s / "docs").mkdir(exist_ok=True)
    (s / "docs" / "theirs.md").write_text("v1\n")
    run("commit", "--all", store_dir=s)
    (s / "docs" / "theirs.md").write_text("v2\n")       # a session of proj's own, at work
    (s / "docs" / "mine.md").write_text("detail\n")
    _git(s, "add", "docs/theirs.md", "docs/mine.md")
    run("add", "note", "--target", "project", "--body", "from afar", "--ref", "doc:mine.md",
        store_dir=s)
    capsys.readouterr()
    assert run("commit", store_dir=s) == 0              # the cwd: another project
    out = capsys.readouterr().out
    assert "committed: entries 1 by user; 1 file: docs/mine.md\n" in out, out
    assert "left uncommitted, as the store is another project's: 1 file: docs/theirs.md;" in out, out
    took = subprocess.run(["git", "-C", str(s), "show", "--name-only", "--format=", "HEAD"],
                          capture_output=True, text=True).stdout.split()
    assert took == ["docs/mine.md", "notes.jsonl"]
    assert (s / "docs" / "theirs.md").read_text() == "v2\n"


def _git_out(cwd, *a) -> str:
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True,
                          text=True).stdout


def _cross_tree(tmp_path, monkeypatch):
    """A store whose project is beside it, and a cwd in neither: `commit`
    from another project's tree. The writes below are session s0's, the
    project's own, until a test switches to s1."""
    proj, s = tmp_path / "proj", tmp_path / "proj-notes"
    proj.mkdir()
    _git(proj, "init", "-q", "-b", "main")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s0")
    (s / "docs").mkdir(parents=True)
    return proj, s


@pytest.mark.parametrize("edit", [("supersede", "--append", "--body", "mine.md has v2"),
                                  ("resolve", "--body", "done")])
def test_a_commit_from_another_projects_tree_leaves_an_edit_named_by_an_older_entry(
        edit, tmp_path, capsys, monkeypatch):
    """An edit keeps an entry's id, so an append to, or a resolve of, an older
    entry made its editor the bringer of the docs it names, and the commit
    took another session's half-written edit to one (reproduced 2026-12-09).
    No edit to a tracked file goes in from another project's tree unless
    `--take` names it."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    (s / "docs" / "theirs.md").write_text("v1\n")
    run("add", "task", "--target", "project", "--body", "their plan", "--ref", "doc:theirs.md",
        store_dir=s)
    tid = capsys.readouterr().out.strip()
    run("commit", "--all", store_dir=s)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    (s / "docs" / "mine.md").write_text("v1\n")
    run("add", "note", "--target", "project", "--body", "from afar", "--ref", "doc:mine.md",
        "--ref", "doc:theirs.md", store_dir=s)
    run("commit", store_dir=s)
    assert "1 file: docs/mine.md\n" in capsys.readouterr().out
    (s / "docs" / "theirs.md").write_text("v2, half written\n")
    (s / "docs" / "mine.md").write_text("v2\n")
    assert run(edit[0], tid, *edit[1:], store_dir=s) == 0
    capsys.readouterr()
    head = lambda name: _git_out(s, "show", f"HEAD:docs/{name}")
    assert run("commit", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "committed: entries 1 by user\n" in out, out
    assert "2 files: docs/mine.md, docs/theirs.md;" in out, out
    assert (head("mine.md"), head("theirs.md")) == ("v1\n", "v1\n")
    assert run("commit", "--take", "docs/mine.md", store_dir=s) == 0
    assert "committed: 1 file: docs/mine.md\n" in capsys.readouterr().out
    assert (head("mine.md"), head("theirs.md")) == ("v2\n", "v1\n")


def test_commit_take_takes_a_deletion_both_halves_of_a_rename_and_a_directory(
        tmp_path, capsys, monkeypatch):
    proj, s = _cross_tree(tmp_path, monkeypatch)
    for name in ("docs/a.md", "docs/old.md", "tools/t.py"):
        (s / name).parent.mkdir(exist_ok=True)
        (s / name).write_text(f"{name} v1\n")
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    run("commit", "--all", store_dir=s)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    (s / "docs" / "a.md").unlink()
    _git(s, "mv", "docs/old.md", "docs/new.md")
    (s / "tools" / "n").mkdir()
    (s / "tools" / "n" / "x.py").write_text("new\n")
    (s / "tools" / "t.py").write_text("v2\n")
    run("add", "note", "--target", "project", "--body", "moved things", store_dir=s)
    capsys.readouterr()
    assert run("commit", "--take", "docs/a.md", "--take", "docs/old.md", "--take", "docs/new.md",
               "--take", "tools/", store_dir=s) == 0
    assert _git_out(s, "show", "--no-renames", "--name-status", "--format=", "HEAD") \
        .replace("\t", " ") \
        .splitlines() == ["D docs/a.md", "A docs/new.md", "D docs/old.md", "M notes.jsonl",
                          "A tools/n/x.py", "M tools/t.py"]
    assert gitref.store_changes(s) == ([], set())


def test_a_refused_take_stages_nothing_and_keeps_the_notes_order(tmp_path, capsys, monkeypatch):
    """Every PATH is checked before anything is staged: `_stage_kept` rewrites
    notes.jsonl's order, and a commit half made would hold some of it."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    run("commit", "--all", store_dir=s)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")   # another session's first, so a
    run("add", "note", "--target", "project", "--body", "two", store_dir=s)   # staging of
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")   # s1's rows would reorder the file
    run("add", "note", "--target", "project", "--body", "one", store_dir=s)
    capsys.readouterr()
    before, sha0 = (s / "notes.jsonl").read_bytes(), _git_out(s, "rev-parse", "HEAD")
    for args in (("commit", "--take", "docs/none.md"),
                 ("commit", "--dry-run", "--take", "docs/none.md"),
                 ("commit", "--wrap", "-m", "handoff", "--take", "docs/none.md")):
        assert run(*args, store_dir=s) == 2, args
        o, e = capsys.readouterr()
        assert o == "" and re.fullmatch(r"error: --take docs/none\.md: no change to take in \S+\n",
                                        e), (args, o, e)
    assert (s / "notes.jsonl").read_bytes() == before
    assert _git_out(s, "rev-parse", "HEAD") == sha0
    assert _git_out(s, "diff", "--cached", "--name-only") == ""


def test_a_take_of_an_ignored_path_names_the_rule(tmp_path, capsys, monkeypatch):
    """`no change to take` on a changed file git ignores sent the caller after
    a write that was never missing (2026-12-25). A path that is not there, and
    an empty directory a `!` rule lets in, have no change."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    with open(s / ".gitignore", "a") as f:
        f.write("docs/plans/\n!docs/kept/\n")
    (s / "docs" / "plans").mkdir()
    (s / "docs" / "kept").mkdir()
    (s / "docs" / "plans" / "a b.md").write_text("x\n")
    capsys.readouterr()
    line = (s / ".gitignore").read_text().splitlines().index("docs/plans/") + 1
    for path in ("docs/plans/a b.md", "docs/plans"):
        for dry in ((), ("--dry-run",)):
            assert run("commit", *dry, "--take", path, store_dir=s) == 2, path
            o, e = capsys.readouterr()
            assert (o, e) == ("", f"error: --take {path}: git ignores it, by line {line} of "
                                  f"{s / '.gitignore'}: docs/plans/\n")
    for path in ("docs/plans/none.md", "docs/kept"):
        assert run("commit", "--take", path, store_dir=s) == 2
        assert f"--take {path}: no change to take in " in capsys.readouterr().err


def test_commit_dry_run_lists_a_take_path_once(tmp_path, capsys, monkeypatch):
    """A PATH the commit takes anyway, a new doc its entry names, or one given
    twice, is listed once."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    (s / "docs" / "t.md").write_text("v1\n")
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    run("commit", "--all", store_dir=s)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    (s / "docs" / "t.md").write_text("v2\n")
    (s / "docs" / "mine.md").write_text("new\n")
    run("add", "note", "--target", "project", "--body", "from afar", "--ref", "doc:mine.md",
        store_dir=s)
    capsys.readouterr()
    assert run("commit", "--dry-run", "--take", "docs/t.md", "--take", "docs/mine.md",
               "--take", "docs/t.md", store_dir=s) == 0
    out = capsys.readouterr().out
    assert out.count("  docs/t.md\n") == 1 and out.count("  docs/mine.md\n") == 1, out
    assert "would leave" not in out, out


def test_take_in_the_stores_own_tree_and_beside_all_is_checked(tmp_path, capsys, monkeypatch):
    """`--take` adds nothing in the store's own tree or beside `--all`, which
    take every file, but a PATH with no change still refuses there."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    (s / "docs" / "t.md").write_text("v1\n")
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    run("commit", "--all", store_dir=s)
    (s / "docs" / "t.md").write_text("v2\n")
    monkeypatch.chdir(proj)
    capsys.readouterr()
    assert run("commit", "--take", "docs/none.md", store_dir=s) == 2
    assert "no change to take" in capsys.readouterr().err
    monkeypatch.chdir(tmp_path)
    assert run("commit", "--all", "--take", "docs/none.md", store_dir=s) == 2
    assert "no change to take" in capsys.readouterr().err
    assert run("commit", "--all", "--take", "docs/t.md", store_dir=s) == 0
    assert "committed: 1 file: docs/t.md\n" in capsys.readouterr().out


def _left_lint(tmp_path, monkeypatch, capsys):
    """A store committed by its project's session s0, then s1, from another
    project's tree, with an entry pending and tools/lint.sh, the project's
    own work, left."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    run("commit", "--all", store_dir=s)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    (s / "tools").mkdir()
    (s / "tools" / "lint.sh").write_text("half done\n")
    run("add", "note", "--target", "project", "--body", "from afar", store_dir=s)
    capsys.readouterr()
    return proj, s


_TAG = " (left uncommitted above: tools/lint.sh; --take PATH takes one you changed)"


def test_a_left_file_rides_the_last_line(tmp_path, capsys, monkeypatch):
    """A commit's output is often cut to its last line by a pipe, and a session
    that missed the left line left its own edit uncommitted (2026-11-24). The
    line that ends the output repeats the left files."""
    proj, s = _left_lint(tmp_path, monkeypatch, capsys)
    assert run("commit", store_dir=s) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == "no remote: this store exists on one disk" + _TAG, out
    assert re.search(r"; symbion --dir \S+ commit --take PATH takes one you changed, "
                     r"--all takes them all$", out[-2]), out


def test_a_left_file_rides_the_push_line_with_an_origin(tmp_path, capsys, monkeypatch):
    proj, s = _left_lint(tmp_path, monkeypatch, capsys)
    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "origin.git")], check=True)
    _git(s, "remote", "add", "origin", str(tmp_path / "origin.git"))
    assert run("commit", store_dir=s) == 0
    out = capsys.readouterr().out.splitlines()
    assert re.fullmatch(r"\d+ commits? not on origin: symbion --dir \S+ push" + re.escape(_TAG),
                        out[-1]), out


def _batches(tmp_path, monkeypatch, capsys):
    """One agent session's two batches, as its subagents write them: an entry
    each, a doc each names, and a file no entry names. The cwd is the
    store's own project."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    monkeypatch.chdir(proj)
    run("add", "note", "--target", "project", "--body", "w", store_dir=s)
    run("commit", "--all", store_dir=s)
    for b in "ab":
        (s / "docs" / f"{b}.md").write_text(f"{b}\n")
    (s / "coverage.json").write_text("{}\n")
    capsys.readouterr()
    ids = [_add(s, capsys, "note", "--target", "project", "--body", f"batch {b}",
                "--tag", f"topic/{b}", "--ref", f"doc:{b}.md") for b in "ab"]
    return s, *ids


def test_commit_tag_takes_one_batch_of_a_session(tmp_path, capsys, monkeypatch):
    """A lead's subagents share its session key, so its commit of one finished
    batch took the next one's half-written entries and docs, and it
    held each batch until the last was committed (2026-12-21). `--tag` takes
    the entries that carry it and the new docs they name; the rest stays,
    named as the session's own, never as `--all`'s to take."""
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    run("commit", "--dry-run", store_dir=s)
    assert capsys.readouterr().out.startswith("would commit: entries 2 by user (2 new); 3 files\n")
    assert run("commit", "--dry-run", "--tag", "topic/a", store_dir=s) == 0
    assert capsys.readouterr().out == (
        "would commit: entries 1 by user (1 new); 1 file\n"
        f"  new  {a[-10:]}  user  note  batch a\n"
        "  docs/a.md\n"
        "would leave, yours: entries 1 by user (1 new)\n"
        f"  left  new  {b[-10:]}  user  note  batch b\n"
        "would leave, as --id, --tag and --not-tag take only the new docs their entries name: "
        "2 files (--take PATH takes one you changed)\n"
        "  left  coverage.json\n"
        "  left  docs/b.md\n")
    assert run("commit", "--tag", "topic/a", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "committed: entries 1 by user; 1 file: docs/a.md\n" in out, out
    assert re.search(r"left pending, yours: entries 1 by user, the newest written just now: "
                     r"symbion( --dir \S+)? commit takes them\n", out), out
    assert re.search(r"left uncommitted, as --id, --tag and --not-tag take only the new docs "
                     r"their entries name: 2 files: coverage\.json, docs/b\.md; symbion( --dir \S+)? commit "
                     r"--files-only --take PATH takes one you changed\n", out), out
    # The line that ends the output says it too: a bare `--take` here takes batch b as well.
    assert out.endswith(" (left uncommitted above: coverage.json, docs/b.md; --files-only --take PATH "
                        "takes one you changed)\n"), out
    assert "--all" not in out, out
    assert _git_out(s, "show", "--name-only", "--format=", "HEAD").split() == \
        ["docs/a.md", "notes.jsonl"]
    assert [r["body"] for r in store.pending_rows(s)] == ["batch b"]
    # A file no entry names goes in by --take, from the store's own project too.
    assert run("commit", "--tag", "topic/b", "--take", "coverage.json", store_dir=s) == 0
    assert "2 files: coverage.json, docs/b.md\n" in capsys.readouterr().out
    assert run("commit", "--dry-run", store_dir=s) == 0
    assert capsys.readouterr().out == "nothing to commit\n"


def test_commit_id_and_tags_add_up(tmp_path, capsys, monkeypatch):
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    c = _add(s, capsys, "note", "--target", "project", "--body", "batch c")
    assert run("commit", "--id", c[-10:], a, store_dir=s) == 0          # tails, several to a flag
    assert [r["body"] for r in store.pending_rows(s)] == ["batch b"]
    capsys.readouterr()
    d = _add(s, capsys, "note", "--target", "project", "--body", "batch d")
    _add(s, capsys, "note", "--target", "project", "--body", "batch e")
    assert run("commit", "--tag", "topic/b", "--id", d, store_dir=s) == 0
    assert [r["body"] for r in store.pending_rows(s)] == ["batch e"]


def test_commit_not_tag_takes_all_but_the_batch_still_being_written(tmp_path, capsys,
                                                                    monkeypatch):
    """A lead wanted all but the running batch, its own untagged entries
    included, and passed each other id by hand (2026-12-22)."""
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    _add(s, capsys, "note", "--target", "project", "--body", "the lead's own")
    assert run("commit", "--not-tag", "topic/b", "--dry-run", store_dir=s) == 0
    out = capsys.readouterr().out
    assert out.startswith("would commit: entries 2 by user (2 new); 1 file\n"), out
    assert (f"would leave, yours: entries 1 by user (1 new)\n"
            f"  left  new  {b[-10:]}  user  note  batch b\n") in out, out
    assert run("commit", "--not-tag", "topic/b", store_dir=s) == 0
    r = capsys.readouterr()
    assert "1 file: docs/a.md\n" in r.out and "--not-tag topic/b: " not in r.err, r
    assert [r["body"] for r in store.pending_rows(s)] == ["batch b"]
    # Nothing left once it is excluded: no commit, and b stays.
    assert run("commit", "--not-tag", "topic/b", store_dir=s) == 1
    assert capsys.readouterr().out.startswith("nothing to commit\n")
    # A batch with nothing written yet, or a typo: said, on both runs, and no refusal.
    for dry in (("--dry-run",), ()):
        assert run("commit", "--not-tag", "topic/c", *dry, store_dir=s) == 0
        assert "note: --not-tag topic/c: no pending entry of yours carries it" in \
            capsys.readouterr().err
    assert store.pending_rows(s) == []


def test_commit_not_tag_narrows_what_tag_and_id_name(tmp_path, capsys, monkeypatch):
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    c = _add(s, capsys, "note", "--target", "project", "--body", "batch c", "--tag", "topic/a",
             "--tag", "draft")
    assert run("commit", "--tag", "topic/a", "--id", b, "--not-tag", "draft", store_dir=s) == 0
    assert [r["id"] for r in store.pending_rows(s)] == [c]


def test_commit_files_only_takes_the_named_files_and_no_entry(tmp_path, capsys, monkeypatch):
    """A lead had audit outputs to commit while its subagents' entries were
    pending: `--take` alone took the entries too, and `--id` needs an entry to
    name. It amended one to have it, and once ran git by hand (2026-12-22)."""
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    notes, pending = (s / "notes.jsonl").read_bytes(), store.pending_rows(s)
    args = ("commit", "--files-only", "--take", "coverage.json")
    assert run(*args, "--dry-run", store_dir=s) == 0
    assert capsys.readouterr().out == (
        "would commit: 1 file\n"
        "  coverage.json\n"
        "would leave, yours: entries 2 by user (2 new)\n"
        f"  left  new  {a[-10:]}  user  note  batch a\n"
        f"  left  new  {b[-10:]}  user  note  batch b\n"
        "would leave, as --files-only takes only what --take names: "
        "2 files (--take PATH takes one you changed)\n"
        "  left  docs/a.md\n"
        "  left  docs/b.md\n")
    assert run(*args, "-m", "audit outputs", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "committed: 1 file: coverage.json\n" in out, out
    assert "left pending, yours: entries 2 by user" in out, out
    assert _git_out(s, "show", "--name-only", "--format=", "HEAD").split() == ["coverage.json"]
    # The entries are as they were: on disk, pending, and still this session's.
    assert (s / "notes.jsonl").read_bytes() == notes and store.pending_rows(s) == pending
    assert run("commit", store_dir=s) == 0
    assert "committed: entries 2 by user; 2 files" in capsys.readouterr().out


def test_commit_files_only_leaves_a_session_its_entries(tmp_path, capsys, monkeypatch):
    """A commit rewrites the record of who wrote what (_forget_committed): the
    entries it leaves stay the session's own to commit, and another's stay
    another's. A pending edit of a committed entry moves that entry's line
    (_stage_kept): the commit holds the line as it was."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s0")
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    w = next(n.id for n in store.load(s) if n.body == "w")
    assert run("supersede", w, "--append", "--body", "more", store_dir=s) == 0
    edited = store.pending_rows(s)
    assert {w, a, b} <= {r["id"] for r in edited}
    capsys.readouterr()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    c = _add(s, capsys, "note", "--target", "project", "--body", "theirs")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s0")
    before = _git_out(s, "show", "HEAD:notes.jsonl")
    assert run("commit", "--files-only", "--take", "docs/a.md", store_dir=s) == 0
    assert _git_out(s, "show", "HEAD:notes.jsonl") == before
    assert store.pending_rows(s)[:len(edited)] == edited
    capsys.readouterr()
    assert run("commit", store_dir=s) == 0
    assert [r["id"] for r in store.pending_rows(s)] == [c]


def test_commit_tag_reads_the_entrys_newest_version(tmp_path, capsys, monkeypatch):
    """A pending edit by another author keeps the version before it as a row
    of its own. A tag the newest version dropped names nothing, or the commit
    would hold the old version without its edit; one it gained brings the
    version it edits."""
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    assert run("supersede", a, "--append", "--body", "moved", "--tag", "topic/z",
               "--author", "ada", store_dir=s) == 0
    assert len([r for r in store.pending_rows(s) if "batch a" in r["body"]]) == 2
    capsys.readouterr()
    assert run("commit", "--tag", "topic/a", store_dir=s) == 2
    assert "--tag topic/a: " in capsys.readouterr().err
    assert run("commit", "--tag", "topic/z", store_dir=s) == 0
    assert [r["body"] for r in store.pending_rows(s)] == ["batch b"]


def test_a_scoped_commit_never_widens_whose_entries_go_in(tmp_path, capsys, monkeypatch):
    """--id and --tag narrow what the commit would take anyway: another live
    session's entry stays, named or tagged. --author widens it, as without them."""
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    theirs = _add(s, capsys, "note", "--target", "project", "--body", "theirs",
                  "--tag", "topic/a")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    _add(s, capsys, "note", "--target", "project", "--body", "ada's", "--author", "ada",
         "--tag", "topic/a")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s0")
    assert run("commit", "--id", theirs, store_dir=s) == 2
    err = capsys.readouterr().err
    assert f"--id {theirs[-10:]}: other sessions' entry" in err
    # The caller's own, when its harness gave it a new session id midway: name what takes it.
    assert "commit --all` takes it, with every other pending entry and file" in err, err
    assert run("commit", "--tag", "topic/a", "--author", "ada", store_dir=s) == 0
    out = capsys.readouterr().out
    assert [r["body"] for r in store.pending_rows(s)] == ["batch b", "theirs"]
    assert "left pending, yours: entries 1 by user" in out, out
    assert re.search(r"left pending, other sessions': entries 1 by user, .* --all takes them\n",
                     out), out


@pytest.mark.parametrize("scope, code, said", [
    (("--tag", "topic/a", "--tag", "topc/b"), 2, "--tag topc/b: no pending entry of yours"),
    (("--id", "COMMITTED"), 2, "nothing pending"),
    (("--id", "20260101-000000-000000-abc"), 1, "no entry found: 20260101-000000-000000-abc"),
    (("--tag", "topic/a", "--all"), 2, "--all takes every"),
    (("--tag", "topic/a", "--wrap", "-m", "h"), 2, "--wrap"),
    (("--not-tag", "topic/a", "--all"), 2, "--all takes every"),
    (("--not-tag", "topic/a", "--wrap", "-m", "h"), 2, "--wrap"),
    (("--tag", "topic/a", "--take", "nope.md"), 2, "--take nope.md: no change"),
    (("--files-only",), 2, "add --take PATH for each"),
    (("--files-only", "--take", "nope.md"), 2, "--take nope.md: no change"),
    (("--files-only", "--take", "docs/a.md", "--tag", "topic/a"), 2, "takes no entry"),
    (("--files-only", "--take", "docs/a.md", "--not-tag", "topic/a"), 2, "takes no entry"),
    (("--files-only", "--take", "docs/a.md", "--id", "COMMITTED"), 2, "takes no entry"),
    (("--files-only", "--take", "docs/a.md", "--all"), 2, "takes no entry"),
    (("--files-only", "--take", "docs/a.md", "--author", "ada"), 2, "takes no entry"),
    (("--files-only", "--take", "docs/a.md", "--wrap", "-m", "h"), 2, "takes no entry"),
])
def test_a_scope_that_cannot_be_met_commits_nothing(scope, code, said, tmp_path, capsys,
                                                    monkeypatch):
    """A mistyped tag beside a good one would leave its batch out of a commit
    that read as whole."""
    s, a, b = _batches(tmp_path, monkeypatch, capsys)
    w = next(n.id for n in store.load(s) if n.body == "w")
    head = _git_out(s, "rev-parse", "HEAD")
    scope = [w if x == "COMMITTED" else x for x in scope]
    for dry in ((), ("--dry-run",)):
        assert run("commit", *scope, *dry, store_dir=s) == code
        r = capsys.readouterr()
        assert said in r.err, r
        assert r.out == "", r
    assert _git_out(s, "rev-parse", "HEAD") == head
    assert len(store.pending_rows(s)) == 2


def test_a_left_file_ends_a_local_only_stores_commit(tmp_path, capsys, monkeypatch):
    """With no push line after it, the left line itself ends the output: below
    the news, which a commit prints when someone else wrote since the
    session's start."""
    proj, s = _cross_tree(tmp_path, monkeypatch)
    run("add", "note", "--target", "project", "--body", "the base", store_dir=s)
    (s / "symbion.toml").write_text("local_only = true\n")
    run("commit", "--all", store_dir=s)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    run("summary", "--hook", store_dir=s)
    with monkeypatch.context() as m:           # the user, at a terminal
        m.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        run("add", "bug", "--target", "item:x", "--body", "x broke", "--author", "human",
            store_dir=s)
    (s / "tools").mkdir()
    (s / "tools" / "lint.sh").write_text("half done\n")
    run("add", "note", "--target", "project", "--body", "from afar", store_dir=s)
    capsys.readouterr()
    assert run("commit", store_dir=s) == 0
    out = capsys.readouterr().out
    assert "note: written by someone else since this session's start:\n" in out, out
    assert out.splitlines()[-1].startswith(
        "left uncommitted, as the store is another project's: 1 file: tools/lint.sh;"), out


def test_left_tag_names_three_then_counts():
    assert cli._left_tag([]) == ""
    assert cli._left_tag(["a", "b", "c", "d", "e"]) == \
        " (left uncommitted above: a, b, c, +2 more; --take PATH takes one you changed)"


def test_commit_on_a_store_with_no_remote_says_it_is_on_one_disk(tmp_path, capsys):
    """The other direction, which printed only `committed` -- the same as a
    backed-up store (2026-09-23). No push
    command either: there is nowhere to push. Said on 'nothing to commit'
    too, so it reports the state, not the change."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "no remote: this store exists on one disk" in out and "push" not in out, out
    assert run("commit", store_dir=tmp_path) == 1
    assert "no remote" in capsys.readouterr().out


def test_commit_on_a_local_only_store_says_nothing_of_a_remote(tmp_path, capsys):
    """A store kept on one disk on purpose read the nag at every commit
    (2026-10-03). `local_only = true` quiets it; push still
    refuses, since there is nowhere to push."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    (tmp_path / "symbion.toml").write_text("local_only = true\n")
    capsys.readouterr()
    assert run("commit", store_dir=tmp_path) == 0
    assert "no remote" not in capsys.readouterr().out
    assert run("push", store_dir=tmp_path) == 1


def test_a_misspelled_toml_key_is_named_with_its_near_miss(tmp_path, capsys, monkeypatch):
    """`local_onyl = true` read as unset in silence: rc 0, stderr empty, and
    `commit` still said "no remote" (2026-10-25). The hook merges stderr into
    its JSON stdout, so there the note joins the agent's text."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    (tmp_path / "symbion.toml").write_text("local_onyl = true\n")
    capsys.readouterr()
    assert run("schema", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "symbion.toml sets local_onyl (local_only?), which this symbion does not read" in err, err
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    run("summary", "--hook", store_dir=tmp_path)
    out, err = capsys.readouterr()
    assert "symbion.toml sets" not in err, err
    assert "local_onyl (local_only?)" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    (tmp_path / "symbion.toml").write_text("local_only = true\n")
    run("schema", store_dir=tmp_path)
    assert "symbion.toml sets" not in capsys.readouterr().err
    # [uses] went in 535af8e, and a known key hid it (audit, 2026-11-08)
    (tmp_path / "symbion.toml").write_text("[uses]\nx = 1\n")
    run("schema", store_dir=tmp_path)
    assert "symbion.toml sets uses, which this symbion does not read" in capsys.readouterr().err


def test_commit_a_hook_refuses_says_so_with_the_hooks_words(tmp_path, capsys,
                                                             refusing_hook):
    """It printed 'nothing to commit' and dropped the hook's output, so a
    secret scanner's catch read as an idle store (2026-09-28)."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    words = refusing_hook(tmp_path)
    capsys.readouterr()
    assert run("commit", store_dir=tmp_path) == 1
    out, err = capsys.readouterr()
    assert words in err and "refused" in err, err
    assert "nothing to commit" not in out, out


def test_commit_names_the_archive_paths_git_ignores(tmp_path, capsys):
    """adoption.md archives a scratch directory verbatim, and such a
    directory can carry its own `.gitignore` of `*`. The copy brings it
    along, `git add -A` stages none of the tree, and the step's own `cmp`
    passes against the working copy while the store's git holds nothing
    (2026-09-28). archive/ exists to be committed, so an ignored path there
    is the bug. Reported as STATE: it fires again on the next commit while
    the paths are still ignored, and goes quiet only once they are in."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    scratch = tmp_path / "archive" / "sdd"
    scratch.mkdir(parents=True)
    (scratch / ".gitignore").write_text("*\n")
    (scratch / "plan.md").write_text("the plan\n")
    capsys.readouterr()

    # The dry run lists what commit takes, and said nothing of these (2026-10-13).
    assert run("commit", "--dry-run", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "so this commit would not hold them: " in err and "archive/sdd/plan.md" in err, err
    assert run("commit", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "archive/sdd/plan.md" in err and "add -f archive" in err, err
    assert run("commit", store_dir=tmp_path) == 1        # nothing changed
    assert "archive/sdd/plan.md" in capsys.readouterr().err, "state, not change"

    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", "archive"], check=True)
    assert run("commit", store_dir=tmp_path) == 0
    assert "gitignored" not in capsys.readouterr().err


def test_the_archive_note_quotes_the_store_path(tmp_path, capsys):
    """The note's `git -C` hint is pasted into a shell: a store path with a
    space split into two words there (2026-10-29)."""
    store_dir = tmp_path / "my notes"
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=store_dir)
    scratch = store_dir / "archive" / "sdd"
    scratch.mkdir(parents=True)
    (scratch / ".gitignore").write_text("*\n")
    capsys.readouterr()
    assert run("commit", store_dir=store_dir) == 0
    assert f"(git -C '{store_dir}' add -f archive)" in capsys.readouterr().err



def test_the_archive_note_names_quoted_paths_and_not_the_users_own_ignores(tmp_path):
    """git C-quotes a name with a space or a non-ASCII byte in `--porcelain`,
    and the quoted line failed `startswith("archive/")`: 2 of 4 ignored files
    were named (audit 2026-10-28). And a `.DS_Store` the user's global
    excludes file ignores is their litter, not a copied tree's `.gitignore`:
    the note offered `add -f archive` for them (2026-10-28). Nor is a byproduct
    the store's own `.gitignore` hides, a `__pycache__/` (2026-10-30)."""
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    scratch = tmp_path / "archive" / "sdd"
    scratch.mkdir(parents=True)
    (scratch / ".gitignore").write_text("*\n")
    for name in ("plan.md", "a b.md", "café.md"):
        (scratch / name).write_text("x\n")
    with open(tmp_path / ".gitignore", "a") as f:
        f.write("__pycache__/\n")
    cache = tmp_path / "archive" / "tools" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "mod.cpython-311.pyc").write_bytes(b"x")
    excludes = tmp_path.parent / "global-ignore"
    excludes.write_text(".DS_Store\n")
    subprocess.run(["git", "-C", str(tmp_path), "config", "core.excludesFile", str(excludes)],
                   check=True)
    (tmp_path / "archive" / ".DS_Store").write_text("x")
    assert cli._ignored_paths(tmp_path, "archive") == [
        "archive/sdd/.gitignore", "archive/sdd/a b.md", "archive/sdd/café.md",
        "archive/sdd/plan.md"]


# ---- --dir names the store completely; the cwd need not be a git repo ----
def _store_with_a_check_and_a_note(tmp_path):
    """Written from inside the repo fixture, so the check carries a real
    provenance sha. The system temp dir sits in no git repo, so a chdir
    to tmp_path/elsewhere is a cwd outside any repository."""
    store_dir = tmp_path / "s"
    run("add", "--kind", "check", "--type", "project", "--checked", "suite",
        "--result", "ok", store_dir=store_dir)
    run("add", "--kind", "note", "--type", "project", "--body", "b", store_dir=store_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    return store_dir, elsewhere


def test_dir_read_outside_any_git_repo_degrades_instead_of_aborting(repo, tmp_path, monkeypatch, capsys):
    """Measured 2026-09-20 from a cwd outside any repo: the `--dir`
    listings all exited 1 with 'not a git repository'. A read needs the repo
    only for check state, which already degrades to `unverifiable` for a
    departed sha -- a missing repo is the same shape and reads the same."""
    store_dir, elsewhere = _store_with_a_check_and_a_note(tmp_path)
    capsys.readouterr()
    monkeypatch.chdir(elsewhere)

    assert run("list", "--all", "--json", store_dir=store_dir) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 2
    check = next(r for r in rows if r["kind"] == "check")
    assert check["state"] == "unverifiable" and check["distance"] is None

    assert run("list", store_dir=store_dir) == 0
    assert "unverifiable (commit unavailable)" in capsys.readouterr().out
    assert run("summary", store_dir=store_dir) == 0
    assert run("context", "--target", "project:", store_dir=store_dir) == 0


def test_a_verdict_write_outside_any_git_repo_refuses_and_names_the_cwd(repo, tmp_path, monkeypatch, capsys):
    """Provenance is stamped at write; an unstamped check would be a lie, so
    the write refuses rather than storing provenance: null. A plain note
    carries no stamp and goes through -- the other direction."""
    store_dir, elsewhere = _store_with_a_check_and_a_note(tmp_path)
    capsys.readouterr()
    monkeypatch.chdir(elsewhere)

    assert run("add", "--kind", "check", "--type", "project", "--checked", "x",
               "--result", "y", store_dir=store_dir) == 1
    err = capsys.readouterr().err
    assert "git repository" in err and str(elsewhere) in err and "provenance" in err
    assert len(store.load(store_dir)) == 2, "a refused write appends nothing"

    assert run("add", "--kind", "note", "--type", "project", "--body", "c",
               store_dir=store_dir) == 0
    assert len(store.load(store_dir)) == 3


@pytest.mark.parametrize("shape", ["fresh repo", "orphan branch"])
def test_a_verdict_write_on_an_unborn_branch_refuses_and_names_it(repo, tmp_path, monkeypatch,
                                                                   capsys, shape):
    """`git rev-parse HEAD` on a branch with no commits prints `HEAD` and exits
    128. That string was stored as the sha: the row read `unverifiable`, then
    `behind 0` for good once commits existed. Both shapes of an unborn
    branch; an external check and a plain note need no commit."""
    if shape == "fresh repo":
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        _git(fresh, "init", "-q", "-b", "new")
        monkeypatch.chdir(fresh)
    else:
        _git(repo, "checkout", "-q", "--orphan", "new")
    store_dir = tmp_path / "s"
    assert run("add", "check", "--target", "project", "--checked", "x", "--result", "y",
               store_dir=store_dir) == 1
    err = capsys.readouterr().err
    assert "no commits yet on new" in err and "--external" in err, err
    assert store.load(store_dir) == [], "a refused write appends nothing"

    assert run("add", "check", "--target", "item:dns", "--external", "--checked", "dig",
               "--result", "ok", store_dir=store_dir) == 0
    assert run("add", "note", "--target", "project", "--body", "b", store_dir=store_dir) == 0
    assert len(store.load(store_dir)) == 2



def test_an_external_check_needs_no_repo(repo, tmp_path, monkeypatch, capsys):
    """The refusal above is for a tree stamp. An external check has no tree
    to stamp from, so it writes from anywhere."""
    store_dir, elsewhere = _store_with_a_check_and_a_note(tmp_path)
    capsys.readouterr()
    monkeypatch.chdir(elsewhere)
    assert run("add", "check", "--target", "item:dns", "--external", "--checked", "dig",
               "--result", "ok", store_dir=store_dir) == 0
    nid = capsys.readouterr().out.strip()
    assert store.load(store_dir)[-1].id == nid


def test_an_external_check_lists_its_age_not_a_tree_state(repo, tmp_path, capsys):
    run("add", "check", "--target", "item:dns", "--external", "--checked", "dig",
        "--result", "ok", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", store_dir=tmp_path) == 0
    assert "state=external (<1d ago)" in capsys.readouterr().out
    run("list", "--json", store_dir=tmp_path)
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["state"], row["distance"]) == ("external", None)

    store.add(tmp_path, kind="check", target={"type": "item", "name": "old"}, author="t",
              checked="x", result="y",
              provenance={"external": True, "at": "2026-01-01T00:00:00+00:00"})
    run("list", "--name", "old", store_dir=tmp_path)
    days = summ.age_days("2026-01-01T00:00:00+00:00")
    assert f"state=external ({days}d ago)" in capsys.readouterr().out


def test_supersede_takes_external_only_where_the_row_already_has_it(repo, tmp_path, capsys):
    """A supersede keeps the row's stamp, so `--external` copied from the
    `add` that wrote the row failed as an unrecognized argument (2026-10-06).
    On an external row it changes nothing; on a commit-stamped one it refuses,
    naming the verb that makes an external reading."""
    ext = _add(tmp_path, capsys, "check", "--target", "item:dns", "--external",
               "--checked", "dig", "--result", "ok")
    assert run("supersede", ext, "--external", "--result", "ok, re-read",
               store_dir=tmp_path) == 0
    capsys.readouterr()
    sha = _add(tmp_path, capsys, "check", "--target", "item:t", "--checked", "pytest",
               "--result", "ok")
    assert run("supersede", sha, "--external", "--result", "x", store_dir=tmp_path) == 1
    assert "add --external" in capsys.readouterr().err
    rows = {n.id: n for n in store.load(tmp_path)}
    assert (rows[ext].result, rows[ext].provenance["external"]) == ("ok, re-read", True)
    assert rows[sha].result == "ok" and len(rows) == 3, "ext's two versions and sha"


def test_supersede_external_result_on_a_pre_registration_names_resolve(repo, tmp_path, capsys):
    """`supersede --status resolved --result R --external` on an open
    prediction was told to `add --external`, which splits the prediction from
    its result (2026-11-13). The refusal names the resolve that works."""
    pid = _add(tmp_path, capsys, "prediction", "--target", "item:p", "--checked", "a host's log",
               "--body", "x rises")
    for flags in (["--status", "resolved", "--result", "rose"], ["--result", "rose"]):
        assert run("supersede", pid, "--external", *flags, store_dir=tmp_path) == 1
        err = capsys.readouterr().err
        assert f"`symbion resolve {pid[-10:]} --result TEXT --external`" in err, err
        assert "add --external" not in err
    assert run("supersede", pid, "--external", "--append", "--body", "more",
               store_dir=tmp_path) == 1
    assert "add --external" in capsys.readouterr().err, "no result: a new reading is an add"
    assert run("resolve", pid, "--result", "rose", "--external", store_dir=tmp_path) == 0


def test_from_json_takes_external(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "check", "target": {"type": "item", "name": "dns"}, "external": true, '
        '"checked": "dig", "result": "NOERROR"}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    assert store.load(tmp_path)[0].provenance["external"] is True

def test_init_says_whether_the_session_start_hook_is_registered(capsys):
    """A re-run printed a line for the skill link and nothing for the hook, so
    "hook checked and present" and "hook not checked" read the same (adopter
    report, 2026-09-28). And presence was a substring match over the whole
    file, which a command under another event key -- or the path quoted in a
    note -- satisfies. Three states, each asserted: registered, not
    registered, and unknown because the file is not readable JSON."""
    settings = Path(os.environ["HOME"]) / ".codex" / "hooks.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    entry = cli._codex_hook_entry(Path(os.environ["HOME"]) / ".agents/skills/symbion")
    settings.write_text(json.dumps({"hooks": {"SessionStart": [entry]}}))
    cli._link_user_skill(agent="codex")
    out = capsys.readouterr().out
    assert f"kept hook in {settings}" in out, out
    elsewhere = {"hooks": {"Stop": [entry]}}
    settings.write_text(json.dumps(elsewhere))
    cli._link_user_skill(agent="codex")
    out = capsys.readouterr().out
    assert "does not register the symbion SessionStart hook" in out, out
    assert "kept hook" not in out, "the command is there, the SessionStart hook is not"
    settings.write_text("{ not json")
    cli._link_user_skill(agent="codex")
    out = capsys.readouterr().out
    assert "unknown" in out and "cannot be read" in out, out
    assert "does not register" not in out, "unreadable is not the negative case"


def test_the_printed_hook_entry_appends_beside_other_session_start_hooks(capsys):
    """init printed a whole `{"hooks": {"SessionStart": [...]}}` object. Pasted
    into a file that already has SessionStart hooks, it replaces them or is
    not JSON. Do what the message says, and the hook is registered and the
    other hook kept."""
    settings = Path(os.environ["HOME"]) / ".codex" / "hooks.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    other = {"matcher": "startup", "hooks": [{"type": "command", "command": "other-status"}]}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [other]}}))
    cli._link_user_skill(agent="codex")
    out = capsys.readouterr().out
    assert "append" in out and "SessionStart" in out, out
    entry, _ = json.JSONDecoder().raw_decode(out, out.index("{"))
    data = json.loads(settings.read_text())
    data["hooks"]["SessionStart"].append(entry)
    settings.write_text(json.dumps(data))
    cli._link_user_skill(agent="codex")
    assert f"kept hook in {settings}" in capsys.readouterr().out
    assert json.loads(settings.read_text())["hooks"]["SessionStart"][0] == other


def test_init_outside_any_git_repo_refuses(tmp_path, monkeypatch, capsys):
    """init installs files beside the project, and there is no project here
    to put them beside."""
    monkeypatch.chdir(tmp_path)
    assert run("init", "--yes", store_dir=tmp_path / "s") == 1
    assert "git repository" in capsys.readouterr().err
    assert not (tmp_path / "s" / "symbion.toml").exists()


# ---- list is bounded: a page is never mistaken for the whole ----
_ID_AT_END = re.compile(r"  \d{8}-\d{6}-\d{6}-[0-9a-f]{3}$")


def _add_notes(store_dir, n):
    for i in range(n):
        run("add", "--kind", "note", "--type", "item", "--name", f"t{i}",
            "--body", f"body {i}", store_dir=store_dir)


def test_list_is_bounded_by_default_and_the_header_says_so(tmp_path, capsys):
    """Hundreds of lines on one store (2026-09-21): an agent running it bare
    got a mess. Line 1 carries the total and what is shown, so a page never
    reads as the whole; --limit 0 lifts it. The created_at prefix is gone --
    the id IS the timestamp, and the row printed the same fact twice."""
    n = summ.LIST_CAP + 5
    _add_notes(tmp_path, n)
    capsys.readouterr()
    assert run("list", store_dir=tmp_path) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"{n} entries, showing {summ.LIST_CAP} newest"), lines[0]
    assert "--limit" in lines[0]
    assert len([l for l in lines[1:] if _ID_AT_END.search(l)]) == summ.LIST_CAP
    assert not re.match(r"20\d\d-\d\d-\d\dT", lines[1]), lines[1]
    assert f"    body {n - 1}" in lines and "    body 0" not in lines, "newest first"

    assert run("list", "--limit", "0", store_dir=tmp_path) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"{n} entries"
    assert len([l for l in lines[1:] if _ID_AT_END.search(l)]) == n


def test_list_json_is_whole_unless_limit_is_given(tmp_path, capsys):
    """The array is the agent's default and every consumer indexes it whole;
    a silent default cap there would be a 0 that reads as 'nothing exists'.
    An explicit --limit caps it and says so on stderr, never in the array."""
    n = summ.LIST_CAP + 5
    _add_notes(tmp_path, n)
    capsys.readouterr()
    assert run("list", "--json", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == n and err == ""
    assert run("list", "--json", "--limit", "5", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 5
    assert f"showing 5 of {n}" in err


def test_list_names_what_the_view_hides(tmp_path, capsys):
    """The rule: a 0 must never read as 'nothing exists' when it means
    'nothing matches the filter'. Each hidden set is a count plus the flag
    that shows it."""
    for i in range(3):
        run("add", "--kind", "bug", "--type", "item", "--name", f"b{i}", "--body", "stub", store_dir=tmp_path)
    ids = capsys.readouterr().out.split()
    _commit(tmp_path, capsys)
    run("resolve", ids[0], store_dir=tmp_path)
    run("supersede", ids[1], "--body", "edited", store_dir=tmp_path)
    capsys.readouterr()

    run("list", "--status", "open", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head.startswith("2 of 3 match --status open;"), head
    assert "+1 resolved (--status resolved)" in head and "+2 superseded (--all)" in head

    run("list", "--status", "resolved", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head.startswith("1 of 3 match --status resolved;") and "+2 open (--status open)" in head, head

    run("list", "--all", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head == "5 entries; --all: 2 superseded included", head


def test_list_clips_bodies_to_one_line_unless_full(tmp_path, capsys):
    """One clipped line per body by default; --full and --id print it as
    stored. context keeps printing whole bodies: it is pull-based detail."""
    body = "first paragraph " * 20 + "\n\nsecond paragraph"
    run("add", "--kind", "note", "--type", "project", "--body", body, store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()

    run("list", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "second paragraph" not in out and "…" in out
    run("list", "--full", store_dir=tmp_path)
    assert "second paragraph" in capsys.readouterr().out
    run("list", "--id", nid, store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "second paragraph" in out and not out.startswith("1 entry"), "--id is the entry itself, no header"
    run("context", "--target", "project:", store_dir=tmp_path)
    assert "second paragraph" in capsys.readouterr().out


def test_list_zero_names_the_denominator_and_the_filters(tmp_path, capsys):
    """`0 rows` against a full store read as 0-of-0 (measured 2026-09-22). A
    zero names what was scanned and every filter that dropped rows, spelled
    as flags so the line pastes back; the same head with matches says N of M."""
    for i in range(3):
        run("add", "--kind", "bug", "--type", "item", "--name", f"b{i}", "--body", "stub", store_dir=tmp_path)
    run("add", "--kind", "task", "--type", "item", "--name", "sp ace", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--kind", "bug", "--tag", "no-such-tag", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out == "0 of 4 match --kind bug --tag no-such-tag\n", out
    run("list", "--kind", "bug", store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[0] == "3 of 4 match --kind bug"
    run("list", "--name", "sp ace", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head == "1 of 4 match --name 'sp ace'", head
    run("list", store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[0] == "4 entries", "no filter, no denominator"


def test_list_all_echoes_that_it_included_nothing(tmp_path, capsys):
    """`--all` on a store with no superseded rows printed a header
    byte-identical to bare `list`, so the flag read as dropped (a widening
    flag that changed nothing says so)."""
    run("add", "--kind", "bug", "--type", "project", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    run("list", store_dir=tmp_path)
    bare = capsys.readouterr().out.splitlines()[0]
    run("list", "--all", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head != bare and head == "1 entry; --all: 0 superseded included", head


def test_arc_todo_names_the_open_count_and_the_resolved_set(tmp_path, capsys):
    """A finished arc printed nothing at exit 0 (measured 2026-09-22), the
    same as an arc nobody started, and nothing said the resolved rows
    exist. A count with its denominator, and the hidden set named with the
    command that shows it.
    --json stays a bare array: the consumer contract shared with list."""
    run("arc", "create", "--name", "A", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    assert run("arc", "todo", aid, store_dir=tmp_path) == 0
    assert capsys.readouterr().out == "0 open of 0 items\n"
    for i in range(2):
        run("add", "--kind", "task", "--type", "item", "--name", f"i{i}", "--arc-id", aid,
            store_dir=tmp_path)
    ids = capsys.readouterr().out.split()
    run("resolve", ids[0], store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"1 open of 2 items; +1 resolved (list --arc {aid})", lines[0]
    assert lines[1].endswith(ids[1]) and len(lines) == 2
    run("resolve", ids[1], store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, store_dir=tmp_path)
    assert capsys.readouterr().out == f"0 open of 2 items; +2 resolved (list --arc {aid})\n"
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out) == []


def test_arc_todo_lines_carry_kind_and_body_like_session_start(tmp_path, capsys):
    """A hand-written checklist puts many boxes on one target, so a line of
    target and id alone told a reader nothing about which box it was, and a
    project target printed as `project:None`. Each line is the session-start
    head line: kind, target, clipped body, id."""
    run("arc", "create", "--name", "A", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "--kind", "task", "--type", "project", "--arc-id", aid,
        "--body", "write the **README**\n\nthen the rest", store_dir=tmp_path)
    run("add", "--kind", "bug", "--type", "item", "--name", "x", "--arc-id", aid,
        store_dir=tmp_path)
    ids = capsys.readouterr().out.split()
    run("arc", "todo", aid, store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == f"[task] project:  write the README then the rest  {ids[0]}", lines[1]
    assert lines[2] == f"[bug] item:x    {ids[1]}", lines[2]


def test_context_names_its_count_and_what_it_is_for(tmp_path, capsys):
    """`context --target X` on a target with no notes printed nothing on
    stdout (2026-09-22). The first line carries the count and the subject;
    the bare view names the heads it leaves out with the verb that lists
    them, so its 0 never reads as an empty store."""
    store.ensure_store(tmp_path)
    assert run("context", "--target", "item:no/such.py", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == "0 entries for item:no/such.py\n"
    run("add", "--kind", "note", "--type", "item", "--name", "a.py", "--body", "b", store_dir=tmp_path)
    run("add", "--kind", "bug", "--type", "item", "--name", "a.py", "--body", "c", store_dir=tmp_path)
    ids = capsys.readouterr().out.split()
    run("resolve", ids[1], store_dir=tmp_path)
    capsys.readouterr()
    run("context", "--target", "item:a.py", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "2 entries for item:a.py", lines[0]
    run("context", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "1 entry; +1 other entry (list)", lines[0]
    run("context", "--json", store_dir=tmp_path)
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"store", "gui", "notes"}, "no header in json"
    assert data["store"] == str(tmp_path)


def test_context_names_the_target_it_resolved(repo, tmp_path, capsys):
    """`context --target doc:parser-design.md` headed its page with the name
    as typed, over an entry whose ref reads doc:docs/parser-design.md (a
    fresh agent, 2026-10-14). The header and --json give the stored name."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    (store_dir / "docs").mkdir(exist_ok=True)
    (store_dir / "docs" / "parser-design.md").write_text("# design\n")
    assert run("add", "note", "--target", "item:x", "--ref", "doc:parser-design.md",
               "--body", "b", store_dir=store_dir) == 0
    capsys.readouterr()
    run("context", "--target", "doc:parser", store_dir=store_dir)
    assert capsys.readouterr().out.splitlines()[0] == "1 entry for doc:parser-design.md"
    run("context", "--target", "doc:parser", "--json", store_dir=store_dir)
    assert json.loads(capsys.readouterr().out)["target"] == "doc:parser-design.md"


def test_a_list_filter_on_context_names_the_list_command(tmp_path, capsys):
    """`context --target item:X --status open` exited 2, unrecognized: asked
    what is open on one object, an agent took `context`, the verb SKILL.md
    names for one object (dogfood, 2026-10-15). The refusal gives `list`
    with the same words; a flag list lacks gets no such line."""
    store.ensure_store(tmp_path)
    assert run("context", "--target", "item:a b", "--status", "open", "--kind", "bug",
               store_dir=tmp_path) == 2
    assert ("`list --target 'item:a b' --status open --kind bug` filters them"
            in capsys.readouterr().err)
    assert run("context", "--target", "item:x", "--bogus", store_dir=tmp_path) == 2
    assert "list --target" not in capsys.readouterr().err
    # A bare target is the --target it meant, not a stray word kept after a
    # placeholder (dogfood, 2026-12-16).
    for bare in ("project", "item:a b"):
        assert run("context", bare, "--grep", "x", store_dir=tmp_path) == 2
        assert (f"`list --target {shlex.quote(bare)} --grep x` filters them"
                in capsys.readouterr().err), bare


def test_list_and_arc_list_on_an_empty_store_name_the_next_verb(tmp_path, capsys):
    """`0 rows` and a silent `arc list` on a fresh store (2026-09-22): the
    empty state names the verb that fills it, once, while it is empty."""
    store.ensure_store(tmp_path)
    assert run("list", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == f"0 entries; {summ.FIRST_CONTACT}\n"
    assert run("arc", "list", store_dir=tmp_path) == 0
    assert capsys.readouterr().out == "0 arcs (arc create --name NAME --scope item|file|mixed|project)\n"
    run("add", "--kind", "task", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    run("list", store_dir=tmp_path)
    assert capsys.readouterr().out.splitlines()[0] == "1 entry"


# ---- a named store resolves in ITS project, not the cwd's ----
@pytest.fixture
def two_projects(tmp_path, monkeypatch):
    """`own` with its sibling store `own-notes`, beside a second repo `other`,
    cwd `other`. The trees hold different .py files, so a catalog's answer
    says which tree computed it. Measured 2026-09-23: `--dir ../own-notes
    add` from `other` ran other's catalog."""
    def mk(name):
        r = tmp_path / name
        r.mkdir()
        _git(r, "init", "-q", "-b", "main")
        (r / f"{name}_only.py").write_text("x")
        _git(r, "add", "-A")
        _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
        return r
    own, other = mk("own"), mk("other")
    s = tmp_path / "own-notes"
    store.ensure_store(s)
    (s / "symbion.toml").write_text("[catalogs]\nfile = \"git ls-files '*.py'\"\n")
    monkeypatch.chdir(other)
    return own, other, s


def _head(r):
    return subprocess.run(["git", "-C", str(r), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()


def test_a_sibling_store_named_from_another_repo_resolves_in_its_own_project(two_projects, capsys):
    own, other, s = two_projects
    assert run("arc", "seed", "--scope", "file", "--dry-run", store_dir=s) == 0
    out, err = capsys.readouterr()
    assert "own_only.py" in out and "other_only.py" not in out, out
    assert str(own) in err and str(other) in err, "say which repo computed it"
    assert run("add", "--kind", "check", "--type", "project", "--checked", "x",
               "--result", "y", store_dir=s) == 0
    assert store.load(s)[0].provenance["sha"] == _head(own) != _head(other)


def test_a_sibling_store_named_from_outside_any_repo_resolves_in_its_project(two_projects, tmp_path, monkeypatch, capsys):
    """From outside any repo this degraded to `unverifiable`: with a project to find, find it."""
    own, _, s = two_projects
    monkeypatch.chdir(tmp_path)
    assert run("arc", "seed", "--scope", "file", "--dry-run", store_dir=s) == 0
    assert "own_only.py" in capsys.readouterr().out


def test_a_repo_that_points_at_the_store_keeps_its_own_tree(two_projects, capsys):
    """`other` shares own's store on purpose: its `.symbion` says so."""
    own, other, s = two_projects
    (other / ".symbion").write_text("../own-notes\n")
    assert run("arc", "seed", "--scope", "file", "--dry-run", store_dir=s) == 0
    out, err = capsys.readouterr()
    assert "other_only.py" in out and "own_only.py" not in out, out
    assert err == ""


def test_a_store_that_names_no_project_resolves_in_the_cwd(two_projects, tmp_path, capsys):
    """A scratch store probing this tree's catalog: nothing to follow."""
    _, _, s = two_projects
    scratch = tmp_path / "scratch"
    store.ensure_store(scratch)
    (scratch / "symbion.toml").write_text((s / "symbion.toml").read_text())
    assert run("arc", "seed", "--scope", "file", "--dry-run", store_dir=scratch) == 0
    out, err = capsys.readouterr()
    assert "other_only.py" in out and err == ""


def test_a_check_in_a_store_no_project_claims_says_whose_head_it_took(two_projects, tmp_path,
                                                                      capsys):
    """A trial agent wrote a check from another checkout into a store named
    by SYMBION_DIR: it took that checkout's HEAD, and nothing said so
    (2026-10-26). The stamp says so; a plain write stays quiet."""
    scratch = tmp_path / "scratch"
    store.ensure_store(scratch)
    assert run("add", "note", "--target", "item:x", "--body", "x", store_dir=scratch) == 0
    assert "no project claims" not in capsys.readouterr().err
    assert run("add", "check", "--target", "project", "--checked", "c", "--result", "r",
               store_dir=scratch) == 0
    assert f"no project claims {scratch.resolve()}" in capsys.readouterr().err


def test_a_refused_check_claims_no_stamp(tmp_path, monkeypatch, capsys):
    """On an unborn branch a check is refused, and the line after the
    refusal once said the entry was stamped with that HEAD."""
    repo = tmp_path / "fresh"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    scratch = tmp_path / "scratch"
    store.ensure_store(scratch)
    assert run("add", "check", "--target", "project", "--checked", "c", "--result", "r",
               store_dir=scratch) == 1
    err = capsys.readouterr().err
    assert "no commits yet" in err and "no project claims" not in err, err


def test_init_with_a_foreign_store_installs_in_the_cwd_and_points_there(two_projects):
    """`--dir X init` is how a project is pointed at a store it shares, so
    init never follows the store to its owner."""
    own, other, s = two_projects
    assert run("init", "--yes", store_dir=s) == 0
    assert not (other / ".claude").exists(), "init writes no agent files into a project"
    assert not (own / ".claude").exists()
    assert (other / ".symbion").read_text().strip() == "../own-notes"


def test_init_that_repoints_a_project_says_what_it_replaced(two_projects, capsys):
    """Re-pointing a project's `.symbion` leaves the old store unread from
    there; the line said `wrote .symbion -> X` and not what X replaced. A
    pointer to a store that is gone is broken already, so no --repoint."""
    own, other, s = two_projects
    (other / ".symbion").write_text("../elsewhere-notes\n")
    assert run("init", "--yes", store_dir=s) == 0
    gone = other.parent.resolve() / "elsewhere-notes"
    assert f"(was {gone}, where no store is)" in capsys.readouterr().out
    assert (other / ".symbion").read_text() == "../own-notes\n"


@pytest.mark.parametrize("argv", [["list"], ["schema"], ["arc", "list"], ["tags"],
                                  ["context"], ["arc", "todo", "a"]])
def test_a_read_on_an_absent_store_names_it_rather_than_the_verb_that_forks_it(tmp_path, capsys, argv):
    """An absent store is never first contact: init creates it. A mistyped
    --dir, a renamed repo, a cwd inside a store all land here, and `0 rows;
    no notes yet: symbion add` sent the reader to the write that starts a
    second store (2026-09-23). An error, so exit 1 on stderr:
    summary alone keeps stdout and 0, for the hook."""
    nowhere = tmp_path / "nowhere"
    assert run(*argv, store_dir=nowhere) == 1
    out, err = capsys.readouterr()
    assert (out, err) == ("", f"symbion: no store at {nowhere}; run `symbion init`\n")
    assert not nowhere.exists()


def test_a_renamed_repo_is_shown_the_store_no_project_names(repo, tmp_path, capsys):
    """A repo renamed without a `.symbion` reads `no store at <new>-notes;
    run symbion init`, and init starts a second store. Its old store sits
    beside it with no project of its name. A store some sibling's pointer
    names is claimed, though its name matches nothing (`claimed-notes`)."""
    store.ensure_store(tmp_path / "old-notes")
    store.ensure_store(tmp_path / "claimed-notes")
    (tmp_path / "plain-notes").mkdir()                   # not a store
    q = tmp_path / "q"
    q.mkdir()
    _git(q, "init", "-q", "-b", "main")
    (q / ".symbion").write_text("../claimed-notes\n")
    assert cli.main(["list"]) == 1
    err = capsys.readouterr().err
    assert err == (f"symbion: no store at {tmp_path.resolve() / 'p-notes'}; run `symbion init`\n"
                   "note: if this repo was renamed, its store may be ../old-notes, which no "
                   "project names: `echo ../old-notes > .symbion` points this repo at it, "
                   "instead of init\n"), err
    shutil.rmtree(tmp_path / "old-notes")
    assert cli.main(["list"]) == 1
    assert "note:" not in capsys.readouterr().err, "no orphan, no note"


@pytest.mark.parametrize("tracked", [False, True])
def test_a_pointer_to_nowhere_says_to_put_the_store_there_before_init(repo, tmp_path, capsys,
                                                                     tracked):
    """A committed `.symbion` read from a clone in another layout names no
    store, and `run symbion init` started a new, empty one there: a second
    person's agent split a shared store with no warning (a shared-store trial,
    2026-10-27).
    A tracked pointer is every clone's, so editing it is no way out there."""
    gone = tmp_path / "team-notes"
    (repo / ".symbion").write_text("../team-notes\n")
    if tracked:
        _git(repo, "add", ".symbion")
    assert cli.main(["list"]) == 1
    err = capsys.readouterr().err
    other_way = ("git tracks .symbion, so every clone reads that path" if tracked
                 else "or write your store's path in .symbion")
    assert err == (f"symbion: no store at {gone.resolve()}; run `symbion init`\n"
                   f"note: {repo / '.symbion'} names it. Clone or move the store there"
                   f"{': ' if tracked else ', '}{other_way}; init starts a new, empty store\n"), err
    assert cli.main(["summary"]) == 0
    assert "Clone or move the store there" in capsys.readouterr().out, "the session-start line too"
    store.ensure_store(gone)
    assert cli.main(["list"]) == 0
    assert "note:" not in capsys.readouterr().err, "a store there, no note"


@pytest.mark.parametrize("argv, code", [
    (["context", "--target", "widget:x", "--json"], 0),
    (["list", "--type", "widget"], 1),
    (["list", "--kind", "widget", "--json"], 0),     # a kind no default declares
    (["add", "prediction", "--target", "widget:x"], 1),
    (["arc", "create", "--name", "x", "--scope", "widget"], 1),
])
def test_an_absent_store_is_named_before_a_type_or_kind_its_config_would_declare(
        tmp_path, capsys, argv, code):
    """The types, kinds and scopes past the built-in ones are declared in the
    store's symbion.toml, so with the store absent, argparse refused a catalog
    type as `invalid type 'widget'`, and a client that shows stderr told its
    user the type was wrong (2026-10-03). The missing store is the error."""
    nowhere = tmp_path / "nowhere"
    assert cli.main(["--dir", str(nowhere), *argv]) == code
    err = capsys.readouterr().err
    assert err == f"symbion: no store at {nowhere}; run `symbion init`\n", err


def test_the_summary_header_counts_what_the_arcs_hold(tmp_path, capsys):
    """A cold bootstrap filed its one known bug in an arc, and the header
    read `bug 0`: correct under "outside arcs", read as bug-free at a
    glance (2026-09-27). The header says how many open rows the arcs hold."""
    run("arc", "create", "--name", "Cache", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("add", "bug", "--target", "item:x", "--arc", aid, store_dir=tmp_path)
    run("add", "task", "--target", "item:y", "--arc", aid, store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    # A --dir store is labelled (test_summary_names_a_store_...); the counts
    # are this test's claim.
    assert head.endswith(": open outside arcs: bug 0, task 0, question 0, prediction 0; "
                         "2 open in arcs"), head


def test_the_summary_header_counts_parked_entries(tmp_path, capsys):
    """After parking a task as an idea, fresh agents found no sign in the
    summary that a parked entry exists until its date (2026-10-14). The
    user: a count is enough. A resolved one is not counted. The command it
    names reads the store the summary read (audit, 2026-11-21)."""
    for body in ("a", "b", "c"):
        run("add", "idea", "--target", "project", "--body", body, store_dir=tmp_path)
    run("resolve", capsys.readouterr().out.split()[-1], store_dir=tmp_path)
    capsys.readouterr()
    run("summary", store_dir=tmp_path)
    head = capsys.readouterr().out.splitlines()[0]
    assert head.endswith(": open outside arcs: bug 0, task 0, question 0, prediction 0; "
                         "2 parked, 2 with no due date (oldest 0d: symbion --dir "
                         f"../{tmp_path.name} list --kind idea --undated)"), head
    run("summary", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)["parked"] == 2


def test_summary_says_nothing_when_the_store_is_the_one_the_tree_names(repo, capsys):
    """The label is for a store that was NAMED. The ordinary case -- standing
    in the project, reading its own sibling store -- must stay bare, or every
    session start in every project pays for the multi-store reader."""
    store.ensure_store(repo.parent / "p-notes")
    store.add(repo.parent / "p-notes", kind="bug",
              target={"type": "project", "name": None}, status="open")
    assert cli.main(["summary"]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith(
        "symbion: open outside arcs:")


def test_summary_names_a_store_the_cwd_tree_does_not(repo, tmp_path, capsys):
    """A hub's session reads its satellite's store beside its own, and the two
    summaries were byte-identical in their headers: nothing said which project
    either was about (2026-09-28). The header carries the flag that reaches
    it, since whoever reads the second summary must also write to it."""
    store.ensure_store(tmp_path / "sat-notes")
    store.add(tmp_path / "sat-notes", kind="bug",
              target={"type": "project", "name": None}, status="open")
    assert run("summary", store_dir=tmp_path / "sat-notes") == 0
    assert capsys.readouterr().out.splitlines()[0].startswith(
        "symbion --dir ../sat-notes: open outside arcs:")


def test_a_named_store_is_spelled_from_the_cwd(repo, tmp_path, capsys, monkeypatch):
    """From a subdirectory the header read `--dir ../sat-notes`, which names
    nothing there (2026-10-13). `../NAME` only where it reaches the store."""
    store.ensure_store(tmp_path / "sat-notes")
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    assert run("summary", store_dir=tmp_path / "sat-notes") == 0
    head = capsys.readouterr().out.splitlines()[0]
    assert head.startswith(f"symbion --dir {(tmp_path / 'sat-notes').resolve().as_posix()}:"), head


def test_summary_names_a_store_set_by_the_environment(repo, tmp_path, capsys,
                                                      monkeypatch):
    """SYMBION_DIR is the one pointer the summary's reader cannot see, so the
    label is keyed on what the TREE names, not on config.store_dir -- which
    answers with the env var and would leave this case bare."""
    monkeypatch.setenv("SYMBION_DIR", str(tmp_path / "env-notes"))
    store.ensure_store(tmp_path / "env-notes")
    store.add(tmp_path / "env-notes", kind="bug",
              target={"type": "project", "name": None}, status="open")
    assert cli.main(["summary"]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith(
        "symbion --dir ../env-notes: open outside arcs:")


@pytest.mark.parametrize("argv", [
    ["add", "note", "--target", "project", "--body", "b"],
    ["add", "--from-json", "-"],
    ["resolve", "x", "--body", "b"],
    ["supersede", "x", "--body", "b"],
    ["commit"],
    ["rename", "a", "b", "--type", "item"],
    ["arc", "create", "--name", "a", "--scope", "item"],
    ["arc", "seed", "a", "--scope", "item", "--name", "n"],
    ["arc", "rename", "a", "b"],
    ["arc", "archive", "a"],
    ["serve"],      # it served an empty page, and its first add made a second store
], ids=lambda a: " ".join(a[:2]))
def test_a_write_refuses_a_store_init_never_made(tmp_path, capsys, monkeypatch, argv):
    """A write created a missing store, so a renamed repo or a mistyped --dir
    started a second store and `add` printed an ordinary id (measured
    2026-09-11: two stores, two histories, no warning on either). Only `init`
    creates one now; the refusal names the path and the verb that makes it."""
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "note", "target": {"type": "project"}}\n'))
    fresh = tmp_path / "fresh-notes"
    assert cli.main(["--dir", str(fresh), *argv]) == 1
    assert capsys.readouterr().err == f"symbion: no store at {fresh}; run `symbion init`\n"
    assert not fresh.exists()


def test_no_git_on_path_is_named_not_a_traceback(tmp_path, monkeypatch, capsys):
    """A hook's PATH that held no git (the packages' dir left out, OpenBSD,
    2026-10-05) printed a FileNotFoundError traceback into the session."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert cli.main(["--dir", str(tmp_path / "s"), "summary"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: symbion runs git, and no `git` is on PATH") and "Traceback" not in err


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root reads a mode-0 file")
@pytest.mark.skipif(os.name == "nt", reason="chmod cannot make a file unreadable on Windows")
def test_an_unreadable_store_is_named_not_a_traceback(tmp_path, capsys):
    """A sandboxed agent shell (agy's) stats a store outside its workspace and
    refuses the open: every verb raised a PermissionError traceback."""
    s = tmp_path / "s"
    store.ensure_store(s)
    (s / "symbion.toml").write_text("")
    (s / "symbion.toml").chmod(0)
    try:
        assert cli.main(["--dir", str(s), "list"]) == 1
    finally:
        (s / "symbion.toml").chmod(0o644)
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "symbion.toml" in err
    assert "needs the runtime's approval or the user's permission" in err


def test_the_store_refuses_a_write_the_cli_did_not_screen(tmp_path):
    """The GUI and api write through store, not the CLI's guard: the store's
    own check is what keeps them from starting one."""
    fresh = tmp_path / "fresh-notes"
    ctx = api.resolve(str(fresh))
    with pytest.raises(ValueError, match="no store at .*run `symbion init`"):
        api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b"}, author="t")
    assert not fresh.exists()
    store.ensure_store(fresh)
    api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                  "body": "b"}, author="t")
    assert len(store.load(fresh)) == 1, "the same write lands once init made it"


def test_a_read_on_an_absent_store_keeps_its_json_shape(tmp_path, capsys):
    run("list", "--json", store_dir=tmp_path / "nowhere")
    assert json.loads(capsys.readouterr().out) == []
    run("arc", "list", "--json", store_dir=tmp_path / "nowhere")
    assert json.loads(capsys.readouterr().out) == []


# ---- a cwd inside a store: the store is the tree, not a project ----
def _bare(*argv):
    """No --dir: resolution comes from the cwd alone."""
    return cli.main(list(argv))


def test_a_cwd_inside_a_store_reads_that_store_in_its_own_project(two_projects, monkeypatch, capsys):
    """Measured 2026-09-23: the store repo was taken as a project, so every
    bare command read `<store>-notes` -- `list` said `0 rows` against a
    populated store, `schema` printed nothing. `cd` into the store to edit
    symbion.toml is what bootstrapping says to do."""
    own, other, s = two_projects
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    run("add", "--kind", "task", "--type", "project", "--body", "x", store_dir=s)
    (s / "archive").mkdir()
    for cwd in (s, s / "archive"):
        monkeypatch.chdir(cwd)
        capsys.readouterr()
        assert _bare("list") == 0
        out, err = capsys.readouterr()
        assert out.splitlines()[0] == "1 entry", out
        # On every read it was noise, so a real mismatch was skipped with it
        # (2026-10-01): a read is right for the store it reads.
        assert "belongs to" not in err, err
        assert _bare("arc", "seed", "--scope", "file", "--dry-run") == 0
        c = capsys.readouterr()
        assert "own_only.py" in c.out and f"{s} belongs to {own}" in c.err, "a catalog run says whose"
    assert _bare("add", "--kind", "check", "--type", "project",
                 "--checked", "c", "--result", "r") == 0
    assert f"{s} belongs to {own}" in capsys.readouterr().err, "a write says whose repo stamps it"
    assert store.load(s)[-1].provenance["sha"] == _head(own)
    # A write the user's repo decides nothing in is as quiet as a read: all
    # 6 writes of one session warned, on `item:` rows and a commit (2026-10-12).
    assert _bare("add", "task", "--target", "file:own_only.py", "--body", "y") == 0
    assert f"{s} belongs to {own}" in capsys.readouterr().err, "a catalog name says whose"
    assert _bare("add", "task", "--target", "item:x", "--body", "y") == 0
    tid = capsys.readouterr().out.strip()
    for argv in (("resolve", tid, "--body", "done"), ("commit", "-m", "m")):
        assert _bare(*argv) == 0, argv
        assert "belongs to" not in capsys.readouterr().err, argv
    assert not (s.parent / "own-notes-notes").exists()


def test_a_session_hears_whose_repo_a_store_reads_once(two_projects, monkeypatch, capsys):
    """A session wrote to its hub's store and had the line on most of its writes,
    then filtered it out of its logs (2026-12-21): once a session."""
    own, other, s = two_projects
    said = f"{s} belongs to {own}"
    def check(body):
        assert run("add", "check", "--target", "project", "--checked", body, "--result", "r",
                   store_dir=s) == 0
        return said in capsys.readouterr().err
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert [check("a"), check("b")] == [True, False]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    assert check("c"), "another session has not heard it"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert [check("d"), check("e")] == [True, True], "no session to remember it"


def test_a_cwd_inside_a_store_no_project_claims_runs_no_catalog_there(tmp_path, monkeypatch, capsys):
    """A store reached only by a pointer has no owner to follow. Its repo is
    not a project either: a catalog run there would list the store's files."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    s = tmp_path / "shared"
    store.ensure_store(s)
    (s / "symbion.toml").write_text("[catalogs]\nfile = \"git ls-files\"\n")
    _git(s, "add", "-A")
    _git(s, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "s")
    monkeypatch.chdir(s)
    assert _bare("add", "--kind", "task", "--type", "project", "--body", "x") == 0
    capsys.readouterr()
    assert _bare("list") == 0
    assert capsys.readouterr().out.splitlines()[0] == "1 entry"
    assert _bare("arc", "seed", "--scope", "file", "--dry-run") != 0
    assert "notes.jsonl" not in capsys.readouterr().out
    assert not (tmp_path / "shared-notes").exists()


def test_a_project_holding_a_notes_jsonl_is_still_a_project(repo, monkeypatch, capsys):
    """The marker is the PAIR ensure_store writes. `notes.jsonl` alone is a
    common filename; mistaking the project for its store would write rows
    into the project's own file."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / "notes.jsonl").write_text('{"mine": 1}\n')
    store.ensure_store(repo.parent / "p-notes")
    assert _bare("add", "--kind", "task", "--type", "project", "--body", "x") == 0
    assert (repo / "notes.jsonl").read_text() == '{"mine": 1}\n'
    assert len(store.load(repo.parent / "p-notes")) == 1


def test_init_inside_a_store_refuses_and_writes_nothing(two_projects, monkeypatch):
    """init installs into the cwd's project. Inside a store that is the store
    itself: before, it made `own-notes-notes`; unguarded, it would put the
    skill and hook into the store repo."""
    _, _, s = two_projects
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    monkeypatch.chdir(s)
    before = sorted(p.name for p in s.iterdir())
    assert _bare("init", "--yes") != 0
    assert sorted(p.name for p in s.iterdir()) == before
    assert not (s.parent / "own-notes-notes").exists()


# ---- --due ----
def _add(tmp_path, capsys, *a):
    assert run("add", *a, store_dir=tmp_path) == 0
    return capsys.readouterr().out.strip()


def test_list_overdue_is_open_and_past_due_only(repo, tmp_path, capsys):
    """Both directions: the past-due open row is listed; a future one, an
    undated one and a past-due RESOLVED one are not."""
    late = _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", "late",
                "--due", "2000-01-01", "--body", "stub")
    _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", "later",
         "--due", "2999-01-01", "--body", "stub")
    _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", "undated", "--body", "stub")
    done = _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", "done",
                "--due", "2000-01-01", "--body", "stub")
    run("resolve", done, store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--overdue", "--json", store_dir=tmp_path) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(r["id"], r["due"]) for r in rows] == [(late, "2000-01-01")]
    assert run("list", "--overdue", store_dir=tmp_path) == 0
    text = capsys.readouterr().out
    assert "match --overdue" in text.splitlines()[0]
    assert "due=2000-01-01 (overdue " in text


def test_add_takes_the_target_after_the_kind(tmp_path, capsys):
    """`add check file:x` reads natural beside a positional KIND, and two
    surveyed sessions and a maintainer's each lost a call to it (2026-11-06,
    11-18, 11-20). One stray TYPE:NAME, or `project`, with no target given is
    the target; given beside --target, it refuses."""
    assert run("add", "task", "item:foo", "--body", "stub a", store_dir=tmp_path) == 0
    assert run("add", "task", "--body", "stub b", "project", store_dir=tmp_path) == 0
    capsys.readouterr()
    rows = {n.body: (n.target.type, n.target.name) for n in store.load(tmp_path)}
    assert rows == {"stub a": ("item", "foo"), "stub b": ("project", None)}
    assert run("add", "task", "item:foo", "--target", "item:bar", "--body", "stub c",
               store_dir=tmp_path) == 2
    assert "unrecognized arguments: item:foo" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 2


def test_list_status_all_is_no_status_filter(tmp_path, capsys):
    """An agent guessed `--status all` and got a bare argparse error (2026-11-12)."""
    run("add", "note", "--target", "project", "--body", "stub", store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--status", "all", "--json", store_dir=tmp_path) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1


def test_a_flag_value_hint_skips_the_verbs_own_flags(tmp_path, capsys):
    """`--type --json` is a missing value, not a value that starts with -."""
    assert run("list", "--type", "--json", store_dir=tmp_path) == 2
    assert "goes after =" not in capsys.readouterr().err


def test_list_undated_is_open_status_entries_with_no_due_date(repo, tmp_path, capsys):
    """The list the summary's parked count names. A dated row, a resolved
    undated one and a row of a kind with no status are left out."""
    idea = _add(tmp_path, capsys, "--kind", "idea", "--type", "item", "--name", "shelf",
                "--body", "stub a")
    task = _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", "todo",
                "--body", "stub b")
    _add(tmp_path, capsys, "--kind", "idea", "--type", "item", "--name", "dated",
         "--due", "2999-01-01", "--body", "stub c")
    _add(tmp_path, capsys, "--kind", "note", "--type", "item", "--name", "fact", "--body", "stub d")
    done = _add(tmp_path, capsys, "--kind", "idea", "--type", "item", "--name", "done",
                "--body", "stub e")
    run("resolve", done, store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--undated", "--json", store_dir=tmp_path) == 0
    assert sorted(r["id"] for r in json.loads(capsys.readouterr().out)) == sorted([idea, task])
    assert run("list", "--kind", "idea", "--undated", store_dir=tmp_path) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "match --kind idea --undated" in lines[0]
    assert [ln for ln in lines if "stub" in ln] == [ln for ln in lines if "stub a" in ln] != []


def test_add_names_a_row_resolved_at_a_commit_this_branch_lacks(repo, tmp_path, capsys,
                                                                monkeypatch):
    """A fix on an unmerged branch read as done: an agent on main searched
    `--status open` and filed the bug again (demo run, 2026-10-10). A row
    resolved at a commit HEAD reaches stays quiet, as does one no branch
    holds (a squash merge), and this one once its branch merges. In an agent
    session the note comes once per row: it repeated on every add there."""
    git = lambda *a: _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", *a)
    c0 = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
                        capture_output=True).stdout.strip()
    git("switch", "-q", "-c", "fix")
    git("commit", "-q", "--allow-empty", "-m", "fix")
    fixed = _add(tmp_path, capsys, "bug", "--target", "item:lint", "--body", "ruff fails")
    run("resolve", fixed, "--ref", "commit:HEAD", store_dir=tmp_path)
    capsys.readouterr()
    old = _add(tmp_path, capsys, "bug", "--target", "item:lint", "--body", "an older one")
    run("resolve", old, "--ref", f"commit:{c0}", store_dir=tmp_path)
    git("switch", "-q", "-c", "squashed", "main")
    git("commit", "-q", "--allow-empty", "-m", "squashed away")
    capsys.readouterr()
    gone = _add(tmp_path, capsys, "bug", "--target", "item:lint", "--body", "merged by squash")
    run("resolve", gone, "--ref", "commit:HEAD", store_dir=tmp_path)
    git("switch", "-q", "main")
    git("branch", "-q", "-D", "squashed")
    capsys.readouterr()
    assert run("add", "bug", "--target", "item:lint", "--body", "ruff fails on main",
               store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    fix = store.heads(store.load(tmp_path))
    sha = next(r.name for n in fix if n.id == fixed for r in n.refs)
    assert (f"note: {fixed} on item:lint was resolved at {sha[:7]}, which fix holds and "
            f"this branch lacks: if this entry is the same fault, its fix is there\nnote:   ruff fails"
            ) in err, err
    assert old not in err and gone not in err, err
    with monkeypatch.context() as m:
        for sid, body, says in (("s1", "first in s1", True), ("s1", "again in s1", False),
                                ("s2", "first in s2", True)):
            m.setenv("CLAUDE_CODE_SESSION_ID", sid)
            assert run("add", "bug", "--target", "item:lint", "--body", body,
                       store_dir=tmp_path) == 0
            assert (f"note: {fixed} on item:lint" in capsys.readouterr().err) is says, body
        m.setenv("CLAUDE_CODE_SESSION_ID", "s1")     # a compaction drops the note from s1's context
        m.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(
            b'{"session_id": "s1", "hook_event_name": "SessionStart", "source": "compact"}')))
        run("summary", "--hook", store_dir=tmp_path)
        capsys.readouterr()
        assert run("add", "bug", "--target", "item:lint", "--body", "after s1's compaction",
                   store_dir=tmp_path) == 0
        assert f"note: {fixed} on item:lint" in capsys.readouterr().err
    git("merge", "-q", "fix")
    run("add", "bug", "--target", "item:lint", "--body", "again", store_dir=tmp_path)
    assert "this branch lacks" not in capsys.readouterr().err


def test_the_unmerged_fix_note_judges_a_rows_newest_commit_after_a_fault(repo, tmp_path,
                                                                          capsys):
    """The note named a row resolved on this branch for an older ref a kept
    prototype branch holds, once a session for good; and it named one after a
    `decision`, which records no fault (dogfood, 2026-11-09). The newest
    commit ref is the one `resolve --ref` appends, so a row that cites the
    commit that broke it, on this branch, and was fixed on another still
    gets the note."""
    git = lambda *a: _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", *a)
    head = lambda: subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
                                  capture_output=True).stdout.strip()
    broke = head()
    git("switch", "-q", "-c", "proto")
    git("commit", "-q", "--allow-empty", "-m", "prototype, kept")
    proto = head()
    git("switch", "-q", "main")
    git("commit", "-q", "--allow-empty", "-m", "done another way")
    other_way = _add(tmp_path, capsys, "idea", "--target", "item:cards", "--ref",
                     f"commit:{proto}", "--body", "cut a card's elements")
    run("resolve", other_way, "--ref", "commit:HEAD", store_dir=tmp_path)
    capsys.readouterr()
    git("switch", "-q", "-c", "fix")
    git("commit", "-q", "--allow-empty", "-m", "fix")
    fix = head()
    cites = _add(tmp_path, capsys, "bug", "--target", "item:cards", "--ref",
                 f"commit:{broke}", "--body", "cards render twice")
    run("resolve", cites, "--ref", "commit:HEAD", store_dir=tmp_path)
    capsys.readouterr()
    judged = _add(tmp_path, capsys, "prediction", "--target", "item:cards", "--checked",
                  "a render count", "--body", "cards render once on fix")
    run("resolve", judged, "--result", "once", "--ref", "commit:HEAD", store_dir=tmp_path)
    git("switch", "-q", "main")
    capsys.readouterr()
    assert run("add", "decision", "--target", "item:cards", "--body",
               "cards stay server-built", store_dir=tmp_path) == 0
    assert "this branch lacks" not in capsys.readouterr().err
    assert run("add", "bug", "--target", "item:cards", "--body", "cards render twice on main",
               store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert (f"note: {cites} on item:cards was resolved at {fix[:7]}, which fix holds") in err, err
    assert f"note: {other_way} on" not in err, err
    assert f"note: {judged} on" not in err, err    # a pre-registration's commit is no fix


def test_list_due_by_takes_rows_due_through_that_day(repo, tmp_path, capsys):
    """An hourly loop needed the rows due through a date and piped `--json`
    through a script (dogfood, 2026-10-13). A date is due through the end of
    its day, so DATE is in; a past-due row is due by then too. No status is
    implied: the loop wanted the predictions that had closed."""
    def task(name, *due):
        return _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", name,
                    *(("--due", due[0]) if due else ()), "--body", "stub")
    want = [task("late", "2000-01-01"), task("on the day", "2500-06-15"),
            task("that evening", "2500-06-15T23:00Z")]
    task("the day after", "2500-06-16")
    task("undated")
    run("resolve", want[0], store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--due-by", "2500-06-15", "--json", store_dir=tmp_path) == 0
    assert sorted(r["id"] for r in json.loads(capsys.readouterr().out)) == sorted(want)
    assert run("list", "--due-by", "2500-06-15", "--status", "open", store_dir=tmp_path) == 0
    text = capsys.readouterr().out
    assert "--due-by 2500-06-15" in text.splitlines()[0]
    assert want[0] not in text and want[1] in text, text
    assert run("list", "--due-by", "soon", store_dir=tmp_path) == 2
    assert "--due-by: 'soon' is not a date: use YYYY-MM-DD or a datetime" in capsys.readouterr().err


def test_list_due_by_takes_days_or_weeks_from_today(repo, tmp_path, capsys, monkeypatch):
    """`list --due-by 1d` was refused while `--since 70m` took a span, so a
    loop asking what was due by tomorrow computed a date first (dogfood,
    2026-11-13). A span of days counts forward from today, whole days."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T10:00:00Z")    # far from any real today
    def task(name, due):
        return _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", name,
                    "--due", due, "--body", f"stub {name}")
    today, tomorrow = task("today", "2026-01-10"), task("tomorrow", "2026-01-11")
    in_a_week = task("in a week", "2026-01-17")
    task("later", "2026-01-18")
    for span, want in (("0d", [today]), ("1d", [today, tomorrow]),
                       ("1w", [today, tomorrow, in_a_week]), ("7d", [today, tomorrow, in_a_week])):
        assert run("list", "--due-by", span, "--json", store_dir=tmp_path) == 0
        assert sorted(r["id"] for r in json.loads(capsys.readouterr().out)) == sorted(want), span
    assert run("list", "--due-by", "3x", store_dir=tmp_path) == 2
    assert "or a span from now (2h, 90m, 1d, 2w)" in capsys.readouterr().err


def test_list_due_by_takes_an_instant_as_due_does(repo, tmp_path, capsys, monkeypatch):
    """A loop that sets a due to the minute asked what was due in the next
    two hours, and `--due-by` took a day only (dogfood, 2026-12-17). It
    takes a datetime as `--due` does, and hours or minutes from now; an
    entry is due by then when it falls past due by then, so a date counts at
    its day's end, and past due counts."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T10:00:00Z")    # far from any real today
    monkeypatch.delenv("TZ", raising=False)     # UTC: TZ set means the host's zone, and Windows has no tzset
    def task(name, due):
        return _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", name,
                    "--due", due, "--body", f"stub {name}")
    late, soon = task("late", "2026-01-10T09:00Z"), task("soon", "2026-01-10T11:30Z")
    later, today = task("later", "2026-01-10T12:30Z"), task("today", "2026-01-10")
    for by, want in (("2h", [late, soon]), ("90m", [late, soon]), ("30m", [late]),
                     ("2026-01-10T12:30Z", [late, soon, later]), ("2026-01-10T12:30", [late, soon, later]),
                     ("2026-01-11T00:00Z", [late, soon, later, today]), ("0d", [late, soon, later, today])):
        assert run("list", "--due-by", by, "--json", store_dir=tmp_path) == 0
        assert sorted(r["id"] for r in json.loads(capsys.readouterr().out)) == sorted(want), by


def test_a_due_with_an_hour_reads_in_hours_or_minutes_within_a_day(repo, tmp_path, capsys,
                                                                     monkeypatch):
    """A pre-registration due at 16:30Z read `due today` from midnight on,
    and nothing said when its data would be in (2026-11-03). Within a day
    of a due with an hour, `list` and the summary count hours, or minutes
    under an hour, on both sides of it (the user, 2026-11-09). A date, or a
    time a day or more away, reads in days."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00Z")
    want = {"soon": ("2026-01-10T15:00Z", "due in 3h"),
            "close": ("2026-01-10T12:40Z", "due in 40m"),
            "now": ("2026-01-10T12:00:30Z", "due in <1m"),
            "late": ("2026-01-10T11:20Z", "overdue 40m"),
            "later": ("2026-01-10T08:00Z", "overdue 4h"),
            "tomorrow": ("2026-01-11T09:00Z", "due in 21h"),
            "on the day": ("2026-01-10", "due today"),
            "far": ("2026-01-12T12:00Z", "due in 2d")}
    ids = {name: _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", name,
                      "--due", due, "--body", "stub").splitlines()[0] for name, (due, _) in want.items()}
    assert run("list", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert run("summary", store_dir=tmp_path) == 0
    summary = capsys.readouterr().out
    for name, (_, words) in want.items():
        assert f"({words})" in next(ln for ln in out.splitlines() if ids[name] in ln), name
        assert f"  {words} [task] item:{name} " in summary, (name, summary)


def test_supersede_sets_and_clears_due(repo, tmp_path, capsys):

    tid = _add(tmp_path, capsys, "--kind", "task", "--type", "item", "--name", "t", "--body", "stub")
    assert run("supersede", tid, "--due", "2026-10-01T22:30Z", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert store.heads(store.load(tmp_path))[0].due == "2026-10-01T22:30:00+00:00"
    assert run("supersede", tid, "--due", "", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert store.heads(store.load(tmp_path))[0].due is None


def test_due_on_a_kind_without_status_is_refused_by_name(tmp_path, capsys):
    assert run("add", "--kind", "note", "--type", "project", "--due", "2026-10-01",
               "--body", "b", store_dir=tmp_path) == 1
    assert "status bit" in capsys.readouterr().err
    assert store.load(tmp_path) == []


def test_from_json_takes_due(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(
        '{"kind": "task", "target": {"type": "project", "name": null}, "body": "b", '
        '"due": "2026-10-01"}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 0
    assert store.load(tmp_path)[0].due == "2026-10-01"


_DOCS = [Path(cli.__file__).parent / "data" / "skill" / f for f in ("SKILL.md", "adoption.md", "catalogs.md", "wrap.md", "mechanics.md")] \
    + [Path(__file__).parent.parent / f for f in ("README.md", "docs/guide.md", "docs/reference.md")]


def _doc_flags(text):
    """(command, --flag) for each flag a code span names after a verb: the
    words `symbion <verb> [<arc verb>] … --flag`, or a table row's `<verb> …`.
    A fenced block is read line by line. An inline span may wrap within its
    paragraph, so it is read as one line; a table row is its own paragraph.
    A quoted argument is one word, and is read again as a line of its own:
    `--checked "pytest --count 50"` names no `--count`, and a toml string
    that runs `symbion list --json` names its flag. A span whose quotes do
    not pair is split on spaces."""
    verbs = {"init", "add", "list", "show", "resolve", "supersede", "commit", "rename",
             "tags", "summary", "schema", "context", "arc", "skill"}
    arcverbs = {"create", "seed", "list", "todo", "rename", "archive", "unarchive", "describe",
                "reconcile", "phases", "move"}
    lines = [ln for f in re.findall(r"```.*?```", text, re.S) for ln in f.strip("`").splitlines()]
    for para in re.split(r"\n\s*\n", re.sub(r"```.*?```", "\n\n", text, flags=re.S)):
        rows = [ln for ln in para.splitlines() if ln.lstrip().startswith("|")]
        for unit in rows + ["\n".join(ln for ln in para.splitlines() if ln not in rows)]:
            lines += re.findall(r"`([^`]+)`", unit)
    pairs = set()
    while lines:
        line = lines.pop()
        try:
            words = shlex.split(line.replace("|", " "))
        except ValueError:
            words = line.replace("|", " ").split()
        lines += [w for w in words if " " in w]
        for i, w in enumerate(words):
            if w not in verbs or (i and not words[i - 1].endswith("symbion")):
                continue
            cmd = (w, words[i + 1]) if w == "arc" and words[i + 1:i + 2] and \
                words[i + 1] in arcverbs else (w,)
            for f in words[i + 1:]:
                m = re.match(r"\[?(--[a-z][a-z-]*)", f)
                if m:
                    pairs.add((cmd, m.group(1)))
    return pairs


def test_the_doc_scan_reads_a_code_span_that_wraps_across_lines():
    """A rewrap that breaks a span across lines left its flag unchecked, and
    its two backticks paired with the wrong neighbours, so the next span in
    the paragraph went unread too (2026-09-29)."""
    assert _doc_flags("Close it with `resolve <id>\n--bogus`, then `list --all`.") == \
        {(("resolve",), "--bogus"), (("list",), "--all")}
    # A table row never wraps: an odd backtick in one must not pair with the next row.
    assert _doc_flags("| `a` ` | odd |\n| `list --all` | x |") == {(("list",), "--all")}


def test_the_doc_scan_reads_a_quoted_argument_as_one_word():
    assert _doc_flags('`symbion add check --checked "pytest --count 50"`') == \
        {(("add",), "--checked")}
    assert _doc_flags("""`x = "set -e; symbion list --json | jq"`""") == {(("list",), "--json")}
    # catalogs.md's reading catalog: `out=$(symbion` hid its flags (80fc24f).
    assert _doc_flags("""`x = 'out=$(symbion list --all) && y'`""") == {(("list",), "--all")}


@pytest.mark.parametrize("doc", _DOCS, ids=lambda p: p.name)
def test_every_flag_a_doc_names_is_one_the_parser_takes(doc, tmp_path, capsys):
    """SKILL.md documented `arc reconcile --json` from 2026-09-04 to 09-24;
    the parser never had it, and the agent who tried it hit `unrecognized
    arguments`. Each doc is read through `-h` of the command
    it names, so a flag that exists only on another verb still fails."""
    pairs = _doc_flags(doc.read_text())
    assert len(pairs) >= {"SKILL.md": 8, "README.md": 3, "guide.md": 10, "reference.md": 18, "catalogs.md": 6}.get(doc.name, 1), \
        f"the scan read {len(pairs)} pairs: the pattern broke, not the docs"
    parser = cli._build_parser(frozenset(), frozenset(), frozenset(), tmp_path,
                               K.DEFAULT_KINDS)

    def verb(cmd):          # the verb's own parser: -h text also names other options' flags
        p = parser
        for word in cmd:
            p = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction)).choices[word]
        return p
    missing = [f"{' '.join(cmd)} {flag}" for cmd, flag in sorted(pairs)
               if flag != "--dir" and flag not in verb(cmd)._option_string_actions]
    assert missing == []


@pytest.mark.parametrize("doc", _DOCS, ids=lambda p: p.name)
def test_every_link_a_doc_makes_names_a_file_and_heading_there(doc):
    """The skill rewrite renamed catalogs.md's headings, and reference.md's
    links to them led nowhere until 2026-10-16. A heading's
    anchor is GitHub's: lowercase, punctuation but `-` and `_` dropped,
    spaces as hyphens."""
    def anchors(md):
        return {re.sub(r"[^\w\- ]", "", m.strip().lower()).replace(" ", "-")
                for m in re.findall(r"(?m)^#+\s+(.*)$", md.read_text(encoding="utf-8"))}
    bad = []
    for path, frag in re.findall(r"\]\(([^)#\s:]*)(?:#([^)\s]+))?\)", doc.read_text(encoding="utf-8")):
        to = doc.parent / path if path else doc      # `(#anchor)`: this doc
        if not to.exists() or frag and to.suffix == ".md" and frag not in anchors(to):
            bad.append(f"{path}#{frag}" if frag else path)
    assert bad == []


def test_version_runs_outside_any_repo(tmp_path, monkeypatch, capsys):
    """`--version` answers before the store resolves, so it works where
    no repo is (checking which symbion is installed is a first step)."""
    from importlib.metadata import version
    monkeypatch.chdir(tmp_path)
    for flag in ("--version", "-V"):
        assert cli.main([flag]) == 0
        out = capsys.readouterr().out
        assert out.startswith(f"symbion {version('symbion')} from "
                              f"{Path(cli.__file__).parent}"), out


def test_python_dash_m_symbion_runs_the_cli(tmp_path):
    """`python -m symbion` said "No module named symbion.__main__", and a diff
    of two runs, that error on both sides, read as the same text (2026-10-15)."""
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])}
    r = subprocess.run([sys.executable, "-m", "symbion", "-V"], cwd=tmp_path, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.startswith("symbion "), (r.stdout, r.stderr)


def test_version_names_the_commit_only_of_a_tracked_checkout(tmp_path):
    """The metadata version never moves in a checkout, so a checkout adds
    its commit. A package dir inside some OTHER repo (a venv in a project)
    is untracked there, and that repo's HEAD is not symbion's build."""
    r = tmp_path / "r"
    (r / "pkg").mkdir(parents=True)
    (r / "pkg" / "cli.py").write_text("x")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c0")
    sha = subprocess.run(["git", "-C", str(r), "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    assert cli._version(r / "pkg").endswith(f"(git {sha})")
    (r / "pkg" / "cli.py").write_text("y")
    assert cli._version(r / "pkg").endswith(f"(git {sha}-dirty)")

    venv = r / "venv"
    venv.mkdir()
    (venv / "cli.py").write_text("x")
    assert "(git" not in cli._version(venv)


def test_an_edit_before_a_commit_keeps_the_earlier_version(tmp_path, capsys):
    """An edit by the row's own author before `symbion commit` rewrote the
    row in place: `show` gave an appended correction no date or author, and
    trial agents asked to keep the first wording kept no version of it
    (2026-10-26). Every edit keeps the version it replaces."""
    nid = _add(tmp_path, capsys, "task", "--target", "project", "--body", "v1")
    assert run("supersede", nid, "--append", "--body", "v2", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert out.strip() == nid and "edited in place" not in err, err
    assert run("show", _earlier(tmp_path, capsys, nid), "--all", "--json",
               store_dir=tmp_path) == 0
    assert json.loads(capsys.readouterr().out)[0]["body"] == "v1"
    assert run("show", nid, store_dir=tmp_path) == 0
    assert "-- user added below, " in capsys.readouterr().out


def test_a_serve_on_the_store_links_ids_at_a_terminal_and_summary_names_it(tmp_path, capsys,
                                                                           tty):
    """The user, 2026-10-01: a running GUI gives links, for the person and
    for an agent to hand them. At a terminal each id `list`, `show` and
    `context` print opens its row's page (OSC 8); `summary` names the URL
    and a row's page. Only the serve on this store counts, and a pipe's
    line never changes."""
    import os
    from symbion.gui import servers
    store_dir = tmp_path / "store"
    nid = _add(store_dir, capsys, "task", "--target", "project", "--body", "b")
    url, page = "http://127.0.0.1:1111", f"http://127.0.0.1:1111/notes?id={nid}"
    # An imperative: as a URL alone, a briefing agent never linked a row.
    # The tail, said: an agent spliced a full id from a tail and another
    # entry's date, and the link read "no entry" (2026-11-24).
    line = (f"  symbion serve: {url}; when you point the user at an entry, link it: "
            f"{url}/notes?id=<id, or its 10-character tail>")

    assert run("summary", store_dir=store_dir) == 0               # no serve yet
    assert "symbion serve" not in capsys.readouterr().out
    assert run("summary", "--json", store_dir=store_dir) == 0
    assert json.loads(capsys.readouterr().out)["gui"] is None
    assert run("context", "--json", store_dir=store_dir) == 0
    assert json.loads(capsys.readouterr().out)["gui"] is None

    servers.record(url, store_dir)
    other = servers._dir() / "other.json"                         # started earlier, elsewhere
    other.write_text(json.dumps({"pid": os.getpid(), "url": "http://127.0.0.1:2222",
                                 "store": str(tmp_path.resolve()), "started": 0}))
    assert run("summary", store_dir=store_dir) == 0
    assert line in capsys.readouterr().out.splitlines()
    assert run("summary", "--json", store_dir=store_dir) == 0
    assert json.loads(capsys.readouterr().out)["gui"] == url
    # a client that shows an object's rows links them without a second process
    assert run("context", "--target", "project", "--json", store_dir=store_dir) == 0
    assert json.loads(capsys.readouterr().out)["gui"] == url
    assert run("list", store_dir=store_dir) == 0                  # a pipe: no link
    assert url not in capsys.readouterr().out

    tty()
    for verb in (("list",), ("show", nid), ("context", "--target", "project")):
        assert run(*verb, store_dir=store_dir) == 0
        raw = _ANSI.sub("", capsys.readouterr().out)              # the OSC 8 link stays
        assert f";{page}\x1b\\{nid[-10:]}\x1b]8;;\x1b\\" in raw, (verb, raw)
        assert raw.count(page) == 1, ("the id alone, not its whole line", verb, raw)
        assert "127.0.0.1:2222" not in raw, (verb, raw)      # an id may hold 2222
    # the summary's ids too, and a person reads the URL, not an agent's errand
    # (the user, 2026-10-26)
    assert run("summary", store_dir=store_dir) == 0
    raw = _ANSI.sub("", capsys.readouterr().out)
    assert f";{page}\x1b\\{nid}\x1b]8;;\x1b\\" in raw, raw
    assert f"  symbion serve: {url}" in raw.splitlines() and "link it" not in raw, raw


def test_a_row_on_a_file_counts_the_commits_that_changed_it_since(tmp_path, repo, capsys,
                                                                 monkeypatch):
    """`add` stamps the file's content, a supersede keeps that stamp (a tag
    added later is no re-reading of the file), and the reads count from it.
    The writes are dated before every commit: in one second, an unstamped
    row counted no commit and read as stamped."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00+00:00")
    _declare(tmp_path, '[catalogs]\nfile = "git ls-files"\n')
    (repo / "f").write_text("seen")             # the row is written over this edit
    run("add", "note", "--target", "file:f", "--body", "on f", store_dir=tmp_path)
    run("add", "note", "--target", "item:x", "--body", "on x", store_dir=tmp_path)
    capsys.readouterr()

    def since():
        run("list", "--json", store_dir=tmp_path)
        return {r["target"]["name"]: r["commits_since"] for r in json.loads(capsys.readouterr().out)}

    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "carries it")
    assert since() == {"f": 0, "x": None}
    (repo / "f").write_text("later")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "later")
    assert since() == {"f": 1, "x": None}

    _commit(tmp_path, capsys)
    run("list", "--type", "file", "--json", store_dir=tmp_path)
    nid = json.loads(capsys.readouterr().out)[0]["id"]
    assert run("supersede", nid, "--add-tag", "priority", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert since() == {"f": 1, "x": None}, "the revision keeps the stamp"

    run("list", store_dir=tmp_path)
    lines = capsys.readouterr().out.splitlines()
    assert any("file:f" in ln and "commits_since=1" in ln for ln in lines), lines
    assert not any("item:x" in ln and "commits_since" in ln for ln in lines), lines
    run("context", "--target", "file:f", "--json", store_dir=tmp_path)
    assert json.loads(capsys.readouterr().out)["notes"][0]["commits_since"] == 1


def test_a_seeded_row_stamps_its_file_as_add_does(tmp_path, repo, capsys, monkeypatch):
    """`arc seed` built its rows with no stamp, so a box counted every commit
    dated after it, the one carrying its own seed-time edit included (the
    0.3.0 review, 2026-10-05). A sweep and named seeds both stamp. The seed
    is dated before the commit: in one second, an unstamped row counted 0."""
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00+00:00")
    _declare(tmp_path, '[catalogs]\nfile = "git ls-files"\n')
    (repo / "g").write_text("g")
    _git(repo, "add", "g")
    (repo / "f").write_text("seen")             # the seed is written over this edit
    for how in (["--scope", "file"], ["--scope", "file", "--name", "g"]):
        run("arc", "create", "--name", "a" + str(len(how)), "--scope", "file", store_dir=tmp_path)
        aid = capsys.readouterr().out.strip()
        assert run("arc", "seed", aid, *how, store_dir=tmp_path) == 0
        capsys.readouterr()
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "carries it")
    capsys.readouterr()
    run("list", "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert sorted((r["target"]["name"], r["commits_since"]) for r in rows) == \
        [("f", 0), ("g", 0), ("g", 0)], rows


def test_a_revision_of_an_unstamped_row_counts_from_the_row_it_revises(tmp_path, repo, capsys):
    """A row written before stamping counts the commits dated after it. Its
    revision is written later, but an amendment or a tag is no re-reading of
    the file: counted from the revision's own date, the count fell to 0."""
    _declare(tmp_path, '[catalogs]\nfile = "git ls-files"\n')
    rid = "20200101-000000-000000-abc"
    with store.notes_path(tmp_path).open("a") as fh:
        fh.write(json.dumps({"id": rid, "kind": "task", "target": {"type": "file", "name": "f"},
                             "created_at": "2020-01-01T00:00:00+00:00", "author": "t",
                             "body": "on f", "status": "open"}) + "\n")
    (repo / "f").write_text("later")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "changes f")
    _commit(tmp_path, capsys)

    def since():
        run("list", "--json", store_dir=tmp_path)
        return [r["commits_since"] for r in json.loads(capsys.readouterr().out)]

    assert since() == [2], "c0 and `changes f`, both after 2020"
    run("supersede", rid, "--append", "--body", "more", store_dir=tmp_path)
    run("supersede", rid, "--add-tag", "priority", store_dir=tmp_path)
    capsys.readouterr()
    assert since() == [2]


def test_commit_wrap_marks_the_commit_in_the_trailer_block(tmp_path, capsys, monkeypatch):
    """`--wrap` says this commit is a session's end: its message is the handoff
    the next session reads, and `Wrap: <author>` beside `Rows:` is how summary
    finds it. One trailer block: a second `-m` paragraph would leave `Rows:`
    outside it, and `committed()` would stop reading it."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("SYMBION_AUTHOR", "ada")
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--wrap", "-m", "the gist\n\nthe day, in a paragraph",
               store_dir=tmp_path) == 0
    assert "committed: entries 1 by ada" in capsys.readouterr().out
    msg = subprocess.run(["git", "-C", str(tmp_path), "log", "-1", "--format=%B"],
                         capture_output=True, text=True).stdout
    assert msg.strip() == "the gist\n\nthe day, in a paragraph\n\nRows: ada 1\nWrap: ada", msg


def test_commit_wrap_with_nothing_pending_commits_the_message_alone(tmp_path, capsys,
                                                                    monkeypatch):
    """A session that changed only the repo still hands off: with nothing
    pending, `--wrap` commits its message alone, and the next summary prints
    it. It exited 1 with `nothing to commit`, and the previous wrap stood
    (2026-10-13). A plain commit with nothing pending still exits 1."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("SYMBION_AUTHOR", "ada")
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    run("commit", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "-m", "plain", store_dir=tmp_path) == 1
    assert "nothing to commit" in capsys.readouterr().out
    assert run("commit", "--wrap", "-m", "the gist\n\nthe day", store_dir=tmp_path) == 0
    assert "committed: the message alone, no entries or files" in capsys.readouterr().out
    msg = subprocess.run(["git", "-C", str(tmp_path), "log", "-1", "--format=%B"],
                         capture_output=True, text=True).stdout
    assert msg.strip() == "the gist\n\nthe day\n\nWrap: ada", msg
    run("summary", store_dir=tmp_path)
    assert "last wrap by ada" in capsys.readouterr().out


def test_commit_reads_its_message_from_stdin_with_m_dash(tmp_path, capsys, monkeypatch):
    """wrap.md's `-m "$(cat <<'EOF' … EOF)"` broke in bash 3.2, macOS's
    /bin/bash: one apostrophe in the body was a syntax error, and a mixed one
    committed a mangled message at exit 0 (2026-10-13). A heredoc on stdin is
    never inside `$( )`. Blank stdin is refused, as `--body-file -` refuses."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("SYMBION_AUTHOR", "ada")
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(" \n"))
    assert run("commit", "--wrap", "-m", "-", store_dir=tmp_path) == 2
    assert "stdin" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO("it's the gist\n\n`x` and $HOME\n"))
    assert run("commit", "--wrap", "-m", "-", store_dir=tmp_path) == 0
    msg = subprocess.run(["git", "-C", str(tmp_path), "log", "-1", "--format=%B"],
                         capture_output=True, text=True).stdout
    assert msg.strip() == "it's the gist\n\n`x` and $HOME\n\nRows: ada 1\nWrap: ada", msg


def test_commit_wrap_without_a_message_is_refused(tmp_path, capsys, monkeypatch):
    """A wrap's message is the handoff; `update notes` would hand the next
    session nothing. Nothing is committed."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    run("add", "--kind", "note", "--type", "project", "--body", "x", store_dir=tmp_path)
    capsys.readouterr()
    assert run("commit", "--wrap", store_dir=tmp_path) == 2
    assert "--wrap needs -m" in capsys.readouterr().err
    assert subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "-q", "--verify", "HEAD"],
                          capture_output=True).returncode != 0


def test_undo_takes_back_only_your_own_last_write_and_says_what_it_was(tmp_path, capsys,
                                                                        monkeypatch):
    """`undo ID` by the rule `commit` takes rows by: this session's write, or
    with no session, a write of your author's that no session made."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    nid = _add(tmp_path, capsys, "task", "--target", "project", "--body", "v1")
    assert run("undo", nid[-10:], store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"undone: the add of {nid} by ") and \
        out.rstrip().endswith("; the store reads as it did before it"), out
    nid = _add(tmp_path, capsys, "task", "--target", "project", "--body", "v1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    assert run("undo", nid, store_dir=tmp_path) == 1
    assert f"undo: the last write is not yours: it was the add of {nid}" in \
        capsys.readouterr().err
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    nid = _add(tmp_path, capsys, "note", "--target", "project", "--author", "ann", "--body", "stub")
    assert run("undo", nid, "--author", "bob", store_dir=tmp_path) == 1
    capsys.readouterr()
    assert run("undo", nid, "--author", "ann", store_dir=tmp_path) == 0
    assert run("show", nid, store_dir=tmp_path) == 1


def test_doc_is_a_built_in_type_over_the_stores_docs(repo, tmp_path, capsys):
    """A row's long detail lives in a file under the store's docs/, and the
    row names it, `--ref doc:NAME`, in every store (the user, 2026-10-14).
    With none written yet, the write says to write it first, not to declare
    a resolver. A name is its path within docs/ (`doc:docs/x.md` said docs
    twice, the user, 2026-10-15), and one typed as git prints it still
    finds it. The project's own file at that path is not the row's: no
    blob is stamped."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    (store_dir / "docs").rmdir()                 # a clone's: git keeps no empty dir
    assert run("context", "--target", "doc:recipe", store_dir=store_dir) == 1
    assert "the store has no file under docs/ yet" in capsys.readouterr().err
    assert run("add", "note", "--target", "item:x", "--ref", "doc:recipe", "--body", "b",
               store_dir=store_dir) == 1
    err = capsys.readouterr().err
    assert "the store has no file under docs/ yet: write " in err
    assert "then name it with doc:NAME" in err, err
    (store_dir / "docs").mkdir(exist_ok=True)
    (store_dir / "docs" / "release-recipe.md").write_text("# recipe\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "release-recipe.md").write_text("the project's, not the store's\n")
    for where in (["--target", "doc:recipe"],
                  ["--target", "item:x", "--ref", "doc:docs/release-recipe.md"]):
        assert run("add", "note", *where, "--body", "b", store_dir=store_dir) == 0
    capsys.readouterr()
    on, ref = store.load(store_dir)
    assert on.target.name == ref.refs[0].name == "release-recipe.md"
    assert on.target_blob is None
    run("schema", store_dir=store_dir)
    assert "  doc " in (out := capsys.readouterr().out) and "built in catalog: " in out, out


def test_a_catalogs_doc_entry_replaces_the_built_in(repo, tmp_path, capsys):
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    (store_dir / "symbion.toml").write_text('[catalogs]\ndoc = "printf \'wiki/a\\\\n\'"\n')
    assert run("add", "note", "--target", "doc:a", "--body", "b", store_dir=store_dir) == 0
    assert store.load(store_dir)[0].target.name == "wiki/a"
    run("schema", store_dir=store_dir)
    assert "built in" not in capsys.readouterr().out.split("\n  doc", 1)[1].splitlines()[0]


def test_a_doc_miss_names_the_repo_file_it_matches(repo, tmp_path, capsys):
    """`--ref doc:scripts/search.py`, for a script at the repo's
    docs/scripts/, minted a doc target that holds nothing, and the note said
    only `taken as typed` (2026-11-05). A doc miss names each repo file the
    name matches, as `file:` would resolve it; a miss in both stays bare."""
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    (store_dir / "symbion.toml").write_text(    # init's: untracked files too
        '[catalogs]\nfile = "git ls-files --cached --others --exclude-standard"\n')
    (store_dir / "docs" / "plan.md").write_text("# plan\n")
    (repo / "docs" / "scripts").mkdir(parents=True)
    (repo / "docs" / "scripts" / "search.py").write_text("x\n")
    for name in ("scripts/search.py", "docs/scripts/search.py"):
        assert run("add", "note", "--target", "item:x", "--ref", f"doc:{name}",
                   "--body", name, store_dir=store_dir) == 0
        err = capsys.readouterr().err
        assert ("'scripts/search.py' matches nothing in the doc catalog; taken as typed; "
                "the repo has file:docs/scripts/search.py, and doc: names only the "
                "store's docs/\n") in err, err
    assert run("add", "note", "--target", "item:x", "--ref", "doc:nowhere.md",
               "--body", "c", store_dir=store_dir) == 0
    assert "'nowhere.md' matches nothing in the doc catalog; taken as typed\n" in \
        capsys.readouterr().err


def test_a_body_rewrite_that_drops_added_below_text_refuses_unless_told(tmp_path, capsys):
    """`supersede --body`, meant to correct one sentence, replaced a resolved
    row's report and the resolution added below it, at exit 0 (dogfood,
    2026-10-15), and an agent recast questions the same way, told only
    after the write (2026-12-02). A rewrite that loses an added-below
    section, as `show` marks them, refuses and writes nothing; --drop-added
    writes it and names the loss; one that keeps it with an edit says nothing."""
    nid = _add(tmp_path, capsys, "bug", "--target", "project", "--author", "ada",
               "--body", "The parser drops the last line of every file it reads.")
    _commit(tmp_path, capsys)
    assert run("resolve", nid, "--author", "bob", "--body",
               "Fixed in the reader: the loop now flushes its buffer at EOF.",
               store_dir=tmp_path) == 0
    _commit(tmp_path, capsys)
    assert run("supersede", nid, "--author", "bob", "--body",
               "The parser drops the last line of every file it reads.\n\n"
               "Fixed in the reader: the loop now flushes its buffer at end of file.",
               store_dir=tmp_path) == 0
    assert "added-below" not in capsys.readouterr().err
    before = (tmp_path / "notes.jsonl").read_text()
    assert run("supersede", nid, "--author", "bob", "--body",
               "The parser drops the final line of every file it reads.",
               store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert (f"error: --body replaces the whole text of {nid[-10:]}, and this one drops 1 section "
            f"added below it (`show` marks each); nothing was written. --append adds below "
            f"and keeps them") in err, err
    assert (tmp_path / "notes.jsonl").read_text() == before
    assert run("supersede", nid, "--author", "bob", "--drop-added", "--body",
               "The parser drops the final line of every file it reads.",
               store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert ("note: --body replaced the whole text, dropping 1 added-below section, as "
            "--drop-added allowed") in err, err


def test_a_rewrite_that_also_adds_below_says_it_edited_the_text_above(tmp_path, capsys):
    """A correction rewrote a decision's first paragraph and added a second,
    and `show` printed the new wording above `-- sam added below --`, so the
    rewrite read as the original (a fresh agent, 2026-10-14)."""
    nid = _add(tmp_path, capsys, "decision", "--target", "project", "--author", "ada",
               "--body", "We keep json.loads over literal_eval, since the config is JSON.")
    assert run("supersede", nid, "--author", "sam", "--body",
               "We keep yaml.safe_load over literal_eval, since the config is JSON.\n\n"
               "Corrected: the first wording named json.loads.", store_dir=tmp_path) == 0
    capsys.readouterr()
    run("show", nid, store_dir=tmp_path)
    assert "-- sam edited the text above and added below, " in capsys.readouterr().out
    run("supersede", nid, "--append", "--author", "kim", "--body", "and more", store_dir=tmp_path)
    capsys.readouterr()
    run("show", nid, store_dir=tmp_path)
    assert "\n    -- kim added below, " in capsys.readouterr().out, "an append edits nothing"


def test_context_prints_an_open_pre_registration_as_not_yet_checked(repo, tmp_path, capsys):
    """`list` read `to check, registered at <sha>`, and `context` read
    `checked at <sha>` for the same open prediction (a fresh agent,
    2026-10-14). A resolved one has run."""
    pid = _add(tmp_path, capsys, "prediction", "--target", "item:p", "--checked", "the sweep",
               "--body", "x rises")
    run("context", "--target", "item:p", store_dir=tmp_path)
    out = capsys.readouterr().out
    assert "    to check, registered at " in out and "    checked at " not in out, out
    run("resolve", pid, "--result", "x rose", store_dir=tmp_path)
    capsys.readouterr()
    run("context", "--target", "item:p", store_dir=tmp_path)
    assert "    checked at " in capsys.readouterr().out


def test_option_stores_answers_in_order_and_shows_them(tmp_path, capsys):
    """A question's answers are data, the default first (the user,
    2026-10-16), printed wherever its measurements would be, with ` | `
    between them since an answer may hold a comma."""
    assert run("add", "question", "--target", "project", "--body", "Ship it?",
               "--option", "ship", "--option", "hold, for now", "--option", "ask",
               store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    assert store.load(tmp_path)[0].options == ("ship", "hold, for now", "ask")
    assert run("show", nid, store_dir=tmp_path) == 0
    assert "    options: ship | hold, for now | ask\n" in capsys.readouterr().out
    assert run("list", store_dir=tmp_path) == 0
    assert "    options: ship | hold, for now | ask\n" in capsys.readouterr().out
    with pytest.MonkeyPatch.context() as mp:                  # and at a terminal
        mp.setattr(sys.stdout, "isatty", lambda: True)
        assert run("show", nid, store_dir=tmp_path) == 0
    assert "options: ship | hold, for now | ask" in _ANSI.sub("", capsys.readouterr().out)
    assert run("show", nid, "--json", store_dir=tmp_path) == 0
    assert json.loads(capsys.readouterr().out)[0]["options"] == ["ship", "hold, for now", "ask"]
    run("add", "-h", store_dir=tmp_path)                      # --from-json names the keys
    assert "options" in capsys.readouterr().out


def test_an_answered_question_names_its_pick(tmp_path, capsys):
    """`list` clips the body, which holds the answer: once a line below the
    question is one option alone, the options line names that pick, as the
    GUI's card does (the user, 2026-11-11). The question runs past the clip,
    so a terminal's `list --grep` finds the pick in that line, not the body."""
    ask = "Ship it? " + "The question goes on at length. " * 12
    assert run("add", "question", "--target", "project", "--body", ask,
               "--option", "ship", "--option", "hold, for now", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    assert run("resolve", nid, "--body", "hold, for now", store_dir=tmp_path) == 0
    capsys.readouterr()
    for args in (["list", "--status", "resolved"], ["show", nid]):
        assert run(*args, store_dir=tmp_path) == 0
        out = capsys.readouterr().out
        assert "    answered: hold, for now\n" in out and "options:" not in out, args
    with pytest.MonkeyPatch.context() as mp:                  # and at a terminal
        mp.setattr(sys.stdout, "isatty", lambda: True)
        for args in (["show", nid], ["list", "--status", "resolved", "--grep", "for now"]):
            assert run(*args, store_dir=tmp_path) == 0
            out = _ANSI.sub("", capsys.readouterr().out)
            assert "answered: hold, for now" in out and "options:" not in out, args


def test_a_resolve_that_names_no_option_says_the_question_reads_unanswered(
        tmp_path, capsys, monkeypatch):
    """A resolve that relayed the user's pick as a paraphrase left the
    question reading unanswered, and only a `show` caught it (2026-11-21).
    A note says so and names the undo; once a session, as free text may be
    meant, and never on a pick."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    ids = []
    for q in ("one?", "two?", "three?"):
        run("add", "question", "--target", "project", "--body", q, "--option", "ship",
            "--option", "hold", store_dir=tmp_path)
        ids.append(capsys.readouterr().out.strip())
    assert run("resolve", ids[0], "--body", "ship", store_dir=tmp_path) == 0
    assert "reads unanswered" not in capsys.readouterr().err
    assert run("resolve", ids[1], "--body", "the user said to ship it", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert (f"note: {ids[1][-10:]} reads unanswered: no line this resolve or another writer added "
            f"is one option's words (ship | hold). If the answer is one of them, "
            f"`symbion undo {ids[1][-10:]}`") in err, err
    # After another write the undo refuses, so the note names the reopen, which works (2026-12-18)
    assert f"after another write, which undo cannot reach past, `symbion supersede {ids[1][-10:]} " \
        f"--status open`, then resolve again" in err, err
    run("add", "note", "--target", "project", "--body", "a later write", store_dir=tmp_path)
    assert run("undo", ids[1][-10:], store_dir=tmp_path) == 1
    assert run("supersede", ids[1], "--status", "open", store_dir=tmp_path) == 0
    assert run("resolve", ids[1], "--body", "ship", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert run("show", ids[1], store_dir=tmp_path) == 0
    assert "    answered: ship\n" in capsys.readouterr().out
    assert run("resolve", ids[2], "--body", "neither, in prose", store_dir=tmp_path) == 0
    assert "reads unanswered" not in capsys.readouterr().err, "once a session"
    # Two options with a line each: the reason was false, and its undo looped (audit, 2026-11-28)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    run("add", "question", "--target", "project", "--body", "four?", "--option", "ship",
        "--option", "hold", store_dir=tmp_path)
    q = capsys.readouterr().out.strip()
    run("supersede", q, "--append", "--body", "hold", "--author", "human", store_dir=tmp_path)
    capsys.readouterr()
    assert run("resolve", q, "--body", "ship", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert (f"note: {q[-10:]} reads unanswered: more than one option has a line of its own "
            f"(ship | hold), so none reads as the answer\n") in err and "undo" not in err, err


def test_option_refuses_a_fourth_and_any_kind_but_question(tmp_path, capsys):
    assert run("add", "question", "--target", "project", "--body", "?", "--option", "a",
               "--option", "b", "--option", "c", "--option", "d", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "at most three" in err and "in prose" in err and "Traceback" not in err, err
    assert run("add", "task", "--target", "project", "--body", "?", "--option", "a",
               store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "options on kind 'task': only a question takes answers" in err \
        and "Traceback" not in err, err
    # `--option ""` on add is an empty answer, not supersede's clear (review, 2026-10-17)
    assert run("add", "question", "--target", "project", "--body", "?", "--option", "",
               store_dir=tmp_path) == 1
    assert "option 1 is empty" in capsys.readouterr().err
    assert store.load(tmp_path) == []


def test_the_askers_new_text_names_the_options_it_keeps(tmp_path, capsys, monkeypatch):
    """`supersede` without --option keeps a question's options, and the GUI
    draws them as the user's answer buttons: an asker's later appends moved its
    ask while the first version's options stayed on offer (dogfood,
    2026-11-19). The asker's text edit names them and the version that set
    them. Quiet on someone else's answer, with --option, on an edit with no
    text, once closed, and with no options left."""
    def edit(m, *args):
        monkeypatch.setenv("SYMBION_NOW", f"2026-01-10T10:{m:02d}:00+00:00")  # far from any real today
        assert run("supersede", nid, *args, store_dir=tmp_path) == 0, args
        return capsys.readouterr().err
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T10:00:00+00:00")
    assert run("add", "question", "--target", "project", "--body", "Ship it?",
               "--option", "ship", "--option", "hold", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    said = f"note: question {nid[-10:]} still offers the user the options set "
    assert said + "2026-01-10 10:00:00Z: ship | hold. " in edit(1, "--append", "--body", "Or half?")
    assert said + "2026-01-10 10:00:00Z: " in edit(2, "--replace", "half", "a half")
    for m, args in enumerate((["--append", "--body", "hold", "--author", "human"],
                              ["--add-tag", "x"], ["--due", "2026-02-01"],
                              ["--append", "--body", "Half or all?", "--option", "half",
                               "--option", "all"],
                              ["--status", "resolved", "--append", "--body", "Done."]), 3):
        assert said not in edit(m, *args), args
    assert said + "2026-01-10 10:06:00Z: half | all. " in edit(8, "--status", "open",
                                                               "--prepend", "--body", "All?")
    assert said not in edit(9, "--append", "--body", "In prose.", "--option", "")
    assert said not in edit(10, "--append", "--body", "Still prose.")


def test_the_kept_options_note_comes_once_a_session(tmp_path, capsys, monkeypatch):
    """An hourly loop appended readings to one question and got the same
    note each time, acting on none (2026-11-29). In a
    session the note comes once for a question's options; new options, or a
    new session, hear it again."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    assert run("add", "question", "--target", "project", "--body", "Ship it?",
               "--option", "ship", "--option", "hold", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    said = f"note: question {nid[-10:]} still offers the user the options set "

    def append(text, *more):
        assert run("supersede", nid, "--append", "--body", text, *more, store_dir=tmp_path) == 0
        return capsys.readouterr().err
    assert said in append("Reading 1.")
    assert said not in append("Reading 2.")
    assert said not in append("Reading 3.", "--option", "ship", "--option", "wait")
    assert said in append("Reading 4.")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s2")
    assert said in append("Reading 5.")


def test_the_askers_pick_below_someone_elses_words_reads_answered(tmp_path, capsys):
    """Once someone else wrote below a person's question, the GUI draws the
    person the answer row, and their pick read `options:` on every surface,
    with a note that took it for a changed ask (the user, 2026-11-28)."""
    assert run("add", "question", "--target", "project", "--body", "Which port?", "--option",
               "80", "--option", "8080", "--author", "ada", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    assert run("supersede", nid, "--append", "--body", "Which do you want?", store_dir=tmp_path) == 0
    capsys.readouterr()
    assert run("supersede", nid, "--append", "--body", "80", "--author", "ada",
               store_dir=tmp_path) == 0
    assert "still offers the user the options" not in capsys.readouterr().err
    assert run("show", nid, store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "    answered: 80\n" in out and "options:" not in out, out


def test_add_help_gives_the_option_cap_the_write_enforces(tmp_path, capsys):
    """An answer over 60 characters was refused at the write, and `add -h`
    gave no limit (2026-10-26, a skill trial)."""
    assert run("add", "-h", store_dir=tmp_path) == 0
    assert "one line of at most 60 characters" in " ".join(capsys.readouterr().out.split())
    assert run("add", "question", "--target", "project", "--body", "?", "--option", "a" * 61,
               store_dir=tmp_path) == 1
    assert "over 60 characters" in capsys.readouterr().err


def test_a_refused_add_says_first_that_nothing_was_written(tmp_path, capsys, monkeypatch):
    """`add: option 2 is over 60 characters: …` at exit 1 read as a warning
    beside a `commit` in the same call that exited 0; only the missing id
    showed that nothing was written (2026-11-01). A refusal leads with the
    outcome; a --from-json one ends with it, after each failing line."""
    assert run("add", "question", "--target", "project", "--body", "?", "--option", "a",
               "--option", "b" * 61, store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert err.startswith("add: nothing was written: option 2 is over 60 characters"), err
    monkeypatch.setattr("sys.stdin", io.StringIO('{"kind": "nope", "target": {"type": "project"}}\n'))
    assert run("add", "--from-json", "-", store_dir=tmp_path) == 1
    assert capsys.readouterr().err.splitlines()[-1] == "add: nothing was written"
    assert store.load(tmp_path) == []


def test_a_long_options_line_clips_in_the_list_and_prints_whole_in_show(tmp_path, capsys):
    opts = [f"{c} " * 29 + c for c in "abc"]                 # three answers of 59 characters
    run("add", "question", "--target", "project", "--body", "?",
        *(f for o in opts for f in ("--option", o)), store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    run("list", store_dir=tmp_path)
    (line,) = [ln for ln in capsys.readouterr().out.splitlines() if "options:" in ln]
    assert len(line) < 200 and line.endswith("…"), line
    run("show", nid, store_dir=tmp_path)
    assert f"    options: {' | '.join(opts)}\n" in capsys.readouterr().out
    run("list", "-h", store_dir=tmp_path)
    assert "and each option" in capsys.readouterr().out     # --grep says it searches them
    store.ensure_store(tmp_path)
    run("schema", store_dir=tmp_path)
    assert "--option gives each answer, the default first" in capsys.readouterr().out


def test_a_write_names_the_options_a_renamed_kind_drops(tmp_path, capsys):
    """A legacy row's field its kind cannot hold leaves the head on the next
    write; the note says which (review, 2026-10-17: `options` printed as
    "has no  bit")."""
    store.ensure_store(tmp_path)
    (tmp_path / "symbion.toml").write_text('[kinds]\nask = { status = true }\n')
    with open(store.notes_path(tmp_path), "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": "legacy-1", "kind": "ask", "created_at": "2020-01-01T00:00:00",
                            "target": {"type": "project", "name": None}, "author": "sam",
                            "body": "?", "status": "open", "options": ["a", "b"]}) + "\n")
    assert run("supersede", "legacy-1", "--add-tag", "t", store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "kind 'ask' is not a question, so" in err and "drops options" in err, err
    assert store.heads(store.load(tmp_path))[0].options is None


def test_supersede_option_replaces_clears_and_survives_add_tag(tmp_path, capsys):
    """An option list is one datum, ordered, so a correction gives it whole;
    `--option ""` alone clears it, as `--due ""` clears a due."""
    run("add", "question", "--target", "project", "--body", "?", "--option", "a",
        store_dir=tmp_path)
    qid = capsys.readouterr().out.strip()
    head = lambda: store.heads(store.load(tmp_path))[0]
    assert run("supersede", qid, "--option", "x", "--option", "y", store_dir=tmp_path) == 0
    assert head().options == ("x", "y")
    # --add-tag alone takes a tags-only path; an option beside it must not drop there
    assert run("supersede", qid, "--add-tag", "t", "--option", "z", store_dir=tmp_path) == 0
    assert (head().options, set(head().tags)) == (("z",), {"t"})
    assert run("supersede", qid, "--option", "", store_dir=tmp_path) == 0
    assert head().options is None
    assert run("supersede", qid, "--option", "", "--option", "a", store_dir=tmp_path) == 1
    assert "option 1 is empty" in capsys.readouterr().err
    assert run("resolve", qid, "--option", "a", store_dir=tmp_path) == 2   # argparse: unrecognized


def test_a_question_changing_kind_is_told_how_to_drop_its_answers(tmp_path, capsys):
    """A park, question to idea, was refused over its answers, and the error
    named no way past them (dogfood, 2026-10-26)."""
    run("add", "question", "--target", "project", "--body", "?", "--option", "a",
        store_dir=tmp_path)
    qid = capsys.readouterr().out.strip()
    assert run("supersede", qid, "--kind", "idea", store_dir=tmp_path) == 1
    assert 'drops them with `--option ""`' in capsys.readouterr().err
    assert run("supersede", qid, "--kind", "idea", "--option", "", store_dir=tmp_path) == 0
    assert store.heads(store.load(tmp_path))[0].kind == "idea"


def test_a_move_off_the_status_bit_names_what_the_entry_loses(tmp_path, capsys):
    """A bug moved to a note in place leaves the open views with no resolve,
    and its due date and arc box go with the status (the user, 2026-11-05)."""
    run("arc", "create", "--name", "fixes", store_dir=tmp_path)
    arc = capsys.readouterr().out.strip()
    run("add", "bug", "--target", "project", "--body", "b", "--due", "2026-12-01",
        "--arc-id", arc, store_dir=tmp_path)
    nid = capsys.readouterr().out.strip()
    assert run("supersede", nid, "--kind", "note", store_dir=tmp_path) == 0
    out, err = capsys.readouterr()
    assert out.strip() == nid
    assert (f"note: the move to 'note' drops status open, due 2026-12-01, its box on arc "
            f"{arc}: it leaves the open views with no resolve") in err, err
    assert f"Its earlier version {_earlier(tmp_path, capsys, nid)} keeps them" in err

    capsys.readouterr()
    assert run("supersede", nid, "--kind", "task", store_dir=tmp_path) == 0
    assert "note: the move to" not in capsys.readouterr().err, "a move onto it loses nothing"
    assert store.heads(store.load(tmp_path))[0].status == "open"


def test_list_grep_reads_options(tmp_path, capsys):
    run("add", "question", "--target", "project", "--body", "Ship it?",
        "--option", "ship", "--option", "hold for a check", store_dir=tmp_path)
    run("add", "note", "--target", "project", "--body", "nothing", store_dir=tmp_path)
    capsys.readouterr()
    run("list", "--grep", "hold", "--json", store_dir=tmp_path)
    assert [r["body"] for r in json.loads(capsys.readouterr().out)] == ["Ship it?"]


def test_a_bad_symbion_now_stops_every_command(tmp_path, capsys, monkeypatch):
    store.ensure_store(tmp_path)
    monkeypatch.setenv("SYMBION_NOW", "2026-10-22T19:47:54")
    assert run("list", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert "SYMBION_NOW" in err and "2026-10-22T19:47:54Z" in err      # names the form


def test_a_write_under_symbion_read_only_says_so_without_a_traceback(tmp_path, capsys,
                                                                     monkeypatch):
    store.ensure_store(tmp_path)
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    assert run("add", "note", "--target", "project", "--body", "b", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: read-only") and "SYMBION_READ_ONLY" in err


def test_json_rows_give_their_stamps_in_utc(tmp_path, capsys, east_of_utc):
    """An adoption import keeps a row's local offset, and a row
    from before offsets were stamped has none: a consumer's string sort of
    `created_at` misordered them (2026-10-22). JSON gives each in UTC; the
    file keeps what was written."""
    from datetime import datetime, timezone
    for body in ("offset", "naive"):
        run("add", "note", "--target", "item:x", "--body", body, store_dir=tmp_path)
    f = tmp_path / store.NOTES_FILE
    rows = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    rows[0]["created_at"], rows[1]["created_at"] = "2026-10-22T23:00:00+09:00", "2026-09-01T09:00:00"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    capsys.readouterr()
    assert run("list", "--json", store_dir=tmp_path) == 0
    got = {r["body"]: (r["created_at"], r["raised_at"]) for r in json.loads(capsys.readouterr().out)}
    naive = datetime.fromisoformat("2026-09-01T09:00:00").astimezone().astimezone(timezone.utc)
    assert got == {"offset": ("2026-10-22T14:00:00+00:00",) * 2,
                   "naive": (naive.isoformat(),) * 2}
    assert "2026-10-22T23:00:00+09:00" in f.read_text(encoding="utf-8")


def test_context_and_arc_todo_read_a_checks_state_as_list_does(repo, tmp_path, capsys):
    """`context` printed a check two commits old with no state, and its JSON
    and arc todo's had none: "behind 2, not tests pass" held for `list` and
    `show` only (audit 2026-10-28)."""
    s = tmp_path / "s"
    run("arc", "create", "--name", "a", store_dir=s)
    arc = capsys.readouterr().out.strip()
    for kind in ("check", "prediction"):
        assert run("add", kind, "--target", "project", "--checked", "pytest", "--result", "pass",
                   "--arc-id", arc, store_dir=s) == 0
    capsys.readouterr()
    for i in (1, 2):
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"c{i}")
    assert run("context", "--target", "project", store_dir=s) == 0
    assert capsys.readouterr().out.count("state=behind distance=2") == 2
    assert run("context", "--target", "project", "--json", store_dir=s) == 0
    rows = json.loads(capsys.readouterr().out)["notes"]
    assert [(d["state"], d["distance"]) for d in rows] == [("behind", 2)] * 2
    assert run("arc", "todo", arc, "--json", store_dir=s) == 0
    (box,) = json.loads(capsys.readouterr().out)          # the open prediction
    assert (box["state"], box["distance"]) == ("behind", 2)


def test_a_byte_that_is_not_utf8_names_its_file_and_line(tmp_path, capsys):
    """One Latin-1 byte in notes.jsonl stopped every command with `'utf-8'
    codec can't decode byte 0xe9 in position 490`, naming no file or line
    (audit 2026-10-28)."""
    for body in ("one", "two"):
        run("add", "note", "--target", "project", "--body", body, store_dir=tmp_path)
    p = tmp_path / "notes.jsonl"
    p.write_bytes(p.read_bytes().replace(b'"two"', b'"tw\xe9"'))
    capsys.readouterr()
    assert run("list", store_dir=tmp_path) == 1
    err = capsys.readouterr().err
    assert f"{p} line 2 is not UTF-8 (byte 0xe9)" in err, err


def test_supersede_refuses_tag_beside_add_or_rm_tag(tmp_path, capsys):
    """`--tag alpha --add-tag priority --rm-tag alpha` exited 0 with tags
    ['alpha']: --tag replaced them, and the other two were dropped unsaid
    (audit 2026-10-28)."""
    assert run("add", "task", "--target", "project", "--body", "x", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    for extra in (["--add-tag", "priority"], ["--rm-tag", "alpha"]):
        assert run("supersede", nid, "--tag", "alpha", *extra, store_dir=tmp_path) == 1, extra
        assert "--tag replaces the tags" in capsys.readouterr().err
    assert len(store.load(tmp_path)) == 1, "nothing written"


def test_dir_equals_expands_a_tilde(tmp_path):
    """The shell expands `--dir ~/x` and not `--dir=~/x`, so init planned a
    store at `<cwd>/~/x` (audit 2026-10-28)."""
    for argv, name in ((["--dir=~/x", "list"], "x"), (["list", "--dir", "~/y"], "y")):
        d, rest = cli._extract_dir(argv)     # Windows keeps the `/` after the home: one path still
        assert (Path(d), rest) == (Path.home() / name, ["list"])


def test_from_json_with_a_path_it_cannot_read_says_so(tmp_path, capsys):
    """A missing path or a directory printed a FileNotFoundError or an
    IsADirectoryError traceback (audit 2026-10-28)."""
    for path in (tmp_path / "missing.jsonl", tmp_path):
        assert run("add", "--from-json", str(path), store_dir=tmp_path / "s") == 1
        err = capsys.readouterr().err
        assert err.startswith("--from-json: [Errno") and "Traceback" not in err, err


def test_an_empty_author_is_refused_by_every_write(tmp_path, capsys):
    """`--author ""`: add refused it, resolve and supersede stored `unknown`,
    and arc create stored "" (audit 2026-10-28). One rule: refused."""
    assert run("add", "task", "--target", "project", "--body", "x", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    for argv in (["add", "task", "--target", "project", "--body", "y"],
                 ["resolve", nid], ["supersede", nid, "--body", "z"],
                 ["arc", "create", "--name", "a"]):
        assert run(*argv, "--author", " ", store_dir=tmp_path) == 1, argv
        assert "author" in capsys.readouterr().err, argv
    assert len(store.load(tmp_path)) == 1 and store.load_arcs(tmp_path) == []


def test_a_control_character_in_a_name_or_tag_is_refused(tmp_path, capsys):
    """A newline in a target name or a tag was stored, and split `list`'s
    line so the id printed on a line of its own (audit 2026-10-28)."""
    assert run("add", "task", "--target", "project", "--body", "x", store_dir=tmp_path) == 0
    nid = capsys.readouterr().out.strip()
    for argv in (["add", "task", "--target", "item:a\nb", "--body", "x"],
                 ["add", "task", "--target", "project", "--ref", "item:x\ty", "--body", "x"],
                 ["add", "task", "--target", "project", "--tag", "a\nb", "--body", "x"],
                 ["supersede", nid, "--add-tag", "a\rb"]):
        assert run(*argv, store_dir=tmp_path) in (1, 2), argv
        assert "control character" in capsys.readouterr().err, argv
    assert len(store.load(tmp_path)) == 1


def test_a_list_another_session_swept_does_not_cost_this_ones(tmp_path, monkeypatch):
    """Two sessions starting at once sweep one cache: a file the other took
    between the listing and its stat raised, and `except OSError` skipped
    this session's gotcha list (audit 2026-10-28)."""
    store.ensure_store(tmp_path)
    store.add(tmp_path, kind="note", target={"type": "doc", "name": "plan.md"}, author="ann",
              tags=["gotcha"], body="a trap")
    cache = Path.home() / ".cache" / "symbion" / "gotchas"
    cache.mkdir(parents=True)
    real = Path.iterdir
    monkeypatch.setattr(Path, "iterdir",
                        lambda p: [*real(p), p / "gone"] if p == cache else real(p))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    assert run("summary", "--hook", store_dir=tmp_path) == 0
    assert "a trap" in (cache / "s1").read_text(encoding="utf-8")


def test_one_write_reads_its_earlier_entries_names_beside_the_catalog(tmp_path, capsys):
    """The write keeps one pool of the catalog's names plus its own, not one
    rebuilt per name (1,000 names against 50k took 5 s, audit 2026-10-28):
    a later entry still finds an earlier one's new name, and says where."""
    run("add", "note", "--target", "project", "--body", "x", store_dir=tmp_path)
    with open(tmp_path / "symbion.toml", "a") as f:
        f.write('[catalogs]\nthing = "echo beta"\n')
    rows = tmp_path / "rows.jsonl"
    rows.write_text("".join(json.dumps({"kind": "note", "target": {"type": "thing", "name": n},
                                        "body": n}) + "\n" for n in ("alpha-long", "alpha", "bet")))
    capsys.readouterr()
    assert run("add", "--from-json", str(rows), store_dir=tmp_path) == 0
    err = capsys.readouterr().err
    assert "'alpha' resolved to 'alpha-long' (unique substring, from an earlier entry" in err, err
    assert "'bet' resolved to 'beta' (unique substring in the thing catalog)" in err, err
    assert [n.target.name for n in store.load(tmp_path)][1:] == ["alpha-long", "alpha-long", "beta"]


@pytest.mark.parametrize("deadline", [None, 1.5, 0])
def test_the_gotcha_list_drops_a_churn_count_its_walk_ran_out_of_time_for(repo, tmp_path,
                                                                          monkeypatch, deadline):
    """The hook counts each gotcha file's commits; a long history ran past
    Claude Code's 10 s (audit 2026-10-28). Past HOOK_HISTORY_TIMEOUT the
    line goes without its count, and the list is still written. The count
    takes only what HOOK_DEADLINE leaves: the pull's budgets and its stacked
    past 10 s (audit pass 2), and one the pull spent asks git nothing."""
    if deadline is not None:
        monkeypatch.setattr(cli, "HOOK_DEADLINE", deadline)
    s = tmp_path / "s"
    store.ensure_store(s)
    with open(s / "symbion.toml", "a") as f:
        f.write('[catalogs]\nfile = "git ls-files"\n')
    (repo / "trap.py").write_text("v1")
    _git(repo, "add", "trap.py")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c1")
    assert run("add", "note", "--target", "file:trap.py", "--tag", "gotcha", "--body", "a trap",
               store_dir=s) == 0
    (repo / "trap.py").write_text("v2")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "c2")
    asked = []

    def slow(argv, timeout, input=None):
        asked.append(timeout)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(gitref, "run_timed", slow)
    gitref._HISTORY.clear()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    assert run("summary", "--hook", store_dir=s) == 0
    line = (Path.home() / ".cache" / "symbion" / "gotchas" / "s1").read_text(encoding="utf-8")
    assert "a trap" in line and "since" not in line, line       # ", N commits since" is the count
    if deadline is None:
        assert cli.HOOK_HISTORY_TIMEOUT in asked
    else:
        assert asked == [] if deadline == 0 else 0 < max(asked) <= deadline, asked


def test_a_stamp_that_will_not_parse_stops_no_view(tmp_path, capsys, monkeypatch):
    """`age` and `age_days` read a stamp bare, while store.written_at sorts a
    bad one oldest: one hand-edited `created_at` on a gotcha or priority row
    made `summary --hook` exit 1 with no summary, and a tty `list` stop after
    its first row (audit pass 2, 2026-10-28)."""
    store.ensure_store(tmp_path)
    store.add(tmp_path, kind="note", target={"type": "doc", "name": "plan.md"},
              tags=["gotcha"], body="a trap")
    store.add(tmp_path, kind="task", target={"type": "project", "name": None},
              tags=["priority"], body="starred")
    f = tmp_path / store.NOTES_FILE
    rows = [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines()]
    for r in rows:
        r["created_at"] = "2026-10-01 12:00:00 UTC"
    f.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"session_id": "s1"}')))
    assert run("summary", "--hook", store_dir=tmp_path) == 0
    assert "starred" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "a trap" in (Path.home() / ".cache" / "symbion" / "gotchas" / "s1").read_text(
        encoding="utf-8")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert run("list", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "a trap" in out and "starred" in out


def test_list_all_prints_an_amendment_under_the_head_alone(tmp_path, capsys):
    """Each superseded version re-walked its chain for its `added` line, k²
    clips for k versions: `list --all --limit 0` took 7.2 s on a long-lived
    store, 3.1 s without (audit pass 2, 2026-10-28). The head's line says it."""
    run("add", "task", "--target", "item:x", "--body", "a long question " * 20,
        store_dir=tmp_path)
    tid = capsys.readouterr().out.strip()
    for who, body in (("human", "the answer"), ("user", "noted")):
        run("supersede", tid, "--append", "--author", who, "--body", body, store_dir=tmp_path)
    capsys.readouterr()
    assert run("list", "--all", store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert out.count("human added") == 1, out


def _phased_arc(tmp_path, capsys, *bodies):
    """An arc with phases next and later, and one task per body in it; (arc, ids)."""
    run("arc", "create", "--name", "board", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("arc", "phases", aid, "next", "later", store_dir=tmp_path)
    capsys.readouterr()
    ids = []
    for b in bodies:
        run("add", "task", "--target", "project", "--arc", aid, "--body", b,
            store_dir=tmp_path)
        ids.append(capsys.readouterr().out.strip().splitlines()[0])
    capsys.readouterr()
    return aid, ids


def test_arc_phases_sets_and_clears(tmp_path, capsys):
    aid, (a,) = _phased_arc(tmp_path, capsys, "phase one")
    assert store.load_arcs(tmp_path)[0].phases == ("next", "later")
    # No NAME reads: twice a call meant as a read cleared a board (2026-12-18)
    run("arc", "move", a, "--phase", "later", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "phases", aid, store_dir=tmp_path) == 0
    cap = capsys.readouterr()
    assert cap.out == "next 0 open, later 1 open, done 0\n" and "not committed" not in cap.err, cap
    act = store.load_arcs(tmp_path)[0]
    assert act.phases == ("next", "later") and act.placement[0]["phase"] == "later"
    assert run("arc", "phases", aid, "x", "--clear", store_dir=tmp_path) == 2
    assert "--clear takes no NAME" in capsys.readouterr().err
    assert store.load_arcs(tmp_path)[0].phases == ("next", "later")
    assert run("arc", "phases", aid, "--clear", store_dir=tmp_path) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == aid
    assert store.load_arcs(tmp_path)[0].phases is None
    assert run("arc", "phases", "nope", "x", store_dir=tmp_path) == 1
    assert run("arc", "phases", aid, "Done", store_dir=tmp_path) == 1
    assert "reserved" in capsys.readouterr().err
    assert run("arc", "phases", aid, store_dir=tmp_path) == 0
    cap = capsys.readouterr()
    assert cap.out == "" and f"{aid} has no phases" in cap.err, cap
    assert run("arc", "phases", "nope", store_dir=tmp_path) == 1


def test_arc_move_takes_an_id_tail_and_prints_the_placement(tmp_path, capsys):
    aid, (a, b) = _phased_arc(tmp_path, capsys, "move one", "move two")
    assert run("arc", "move", b.split("-")[-1], "--phase", "later", store_dir=tmp_path) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == f"{b} phase later position 1"
    assert "not committed" in cap.err
    assert run("arc", "move", b, "--phase", "next", "--before", a.split("-")[-1],
               store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == f"{b} phase next position 1"
    run("arc", "phases", aid, "--clear", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "move", a, "--top", store_dir=tmp_path) == 0
    assert capsys.readouterr().out.strip() == f"{a} position 1"
    assert run("arc", "move", "nosuch", store_dir=tmp_path) == 1


def test_arc_move_of_a_resolved_box_names_supersede(tmp_path, capsys):
    aid, (a,) = _phased_arc(tmp_path, capsys, "to finish")
    run("resolve", a, "--body", "finished", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "move", a, store_dir=tmp_path) == 1
    # "resolved" alone would match: the way out is the reopen command
    assert f"supersede {a} --status open" in capsys.readouterr().err


def test_arc_move_before_after_top_are_exclusive(tmp_path, capsys):
    aid, (a, b) = _phased_arc(tmp_path, capsys, "excl one", "excl two")
    assert run("arc", "move", a, "--top", "--before", b, store_dir=tmp_path) == 2


def test_add_help_says_external_on_a_pre_registration_carries_to_its_resolve(tmp_path, capsys,
                                                                           monkeypatch):
    """A store held both stamp forms for one kind of bet, as nothing said
    which a registration should carry (dogfood, 2026-12-18). `add -h` says
    it, and the resolve does stay external, stamped with its own time."""
    assert run("add", "-h", store_dir=tmp_path) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "On a pre-registration judged outside the repo, give it here: its resolve then " \
        "stays external, stamped with the resolve's own time" in out, out
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T04:00:00Z")
    pid = _add(tmp_path, capsys, "--kind", "prediction", "--type", "project", "--checked", "c",
               "--body", "x rises", "--external")
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00Z")
    assert run("resolve", pid, "--result", "held", store_dir=tmp_path) == 0
    capsys.readouterr()
    head = next(n for n in store.heads(store.load(tmp_path)) if n.id == pid)
    assert head.provenance == {"external": True, "at": "2026-01-10T12:00:00+00:00"}


def test_arc_phases_help_says_what_phases_are(tmp_path, capsys):
    assert run("arc", "phases", "-h", store_dir=tmp_path) == 0
    assert "columns of an arc's board, left to right" in capsys.readouterr().out


def test_arc_todo_help_says_board_order_phase_and_position(tmp_path, capsys):
    assert run("arc", "todo", "-h", store_dir=tmp_path) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "in board order" in out and "[task, doing]" in out and "from 1 within the phase" in out


def test_arc_move_to_done_refuses_and_names_resolve(tmp_path, capsys):
    aid, (a,) = _phased_arc(tmp_path, capsys, "to done")
    for name in ("done", "DONE"):
        assert run("arc", "move", a, "--phase", name, store_dir=tmp_path) == 1
        assert f"resolve {a}" in capsys.readouterr().err


def test_arc_phases_names_the_resolved_placements_it_drops(tmp_path, capsys):
    aid, (a,) = _phased_arc(tmp_path, capsys, "placed then done")
    run("arc", "move", a, "--phase", "later", store_dir=tmp_path)
    run("resolve", a, "--body", "finished", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "phases", aid, "next", store_dir=tmp_path) == 0
    assert "dropped 1 placement of resolved boxes" in capsys.readouterr().err


def test_todo_reads_in_board_order_with_phases(tmp_path, capsys):
    aid, (a, b, c) = _phased_arc(tmp_path, capsys, "todo one", "todo two", "todo three")
    run("arc", "move", a, "--phase", "later", store_dir=tmp_path)
    run("arc", "move", c, "--top", store_dir=tmp_path)
    capsys.readouterr()
    assert run("arc", "todo", aid, store_dir=tmp_path) == 0
    lines = capsys.readouterr().out.splitlines()[1:]
    assert [l.split()[-1] for l in lines] == [c, b, a]
    assert lines[0].startswith("[task, next] ") and lines[2].startswith("[task, later] ")


def test_todo_json_carries_phase_position_by_at(tmp_path, capsys):
    aid, (a, b) = _phased_arc(tmp_path, capsys, "json one", "json two")
    run("arc", "move", b, "--phase", "later", store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert [(r["id"], r["phase"], r["position"]) for r in rows] == [(a, "next", 1), (b, "later", 1)]
    assert rows[0]["by"] is None and rows[0]["at"] is None, "a box never placed"
    assert rows[1]["by"] and rows[1]["at"]


def test_todo_without_placements_keeps_write_order(tmp_path, capsys):
    run("arc", "create", "--name", "plain", "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    ids = []
    for b in ("flat one", "flat two", "flat three"):
        run("add", "task", "--target", "project", "--arc", aid, "--body", b, store_dir=tmp_path)
        ids.append(capsys.readouterr().out.strip().splitlines()[0])
    assert run("arc", "todo", aid, store_dir=tmp_path) == 0
    lines = capsys.readouterr().out.splitlines()[1:]
    assert [l.split()[-1] for l in lines] == ids
    assert all(l.startswith("[task] ") for l in lines)
    run("arc", "todo", aid, "--json", store_dir=tmp_path)
    rows = json.loads(capsys.readouterr().out)
    assert [(r["phase"], r["position"], r["by"], r["at"]) for r in rows] == \
        [(None, 1, None, None), (None, 2, None, None), (None, 3, None, None)]


def test_show_names_a_box_arc_and_phase(tmp_path, capsys):
    aid, (a, b) = _phased_arc(tmp_path, capsys, "show one", "show two")
    run("arc", "move", b, "--phase", "later", store_dir=tmp_path)
    capsys.readouterr()
    run("add", "note", "--target", "project", "--body", "no arc here", store_dir=tmp_path)
    n = capsys.readouterr().out.strip().splitlines()[0]
    assert run("show", b, store_dir=tmp_path) == 0
    line = capsys.readouterr().out.splitlines()[0]
    assert f" arc={aid} phase=later " in line + " "
    assert run("show", n, store_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "arc=" not in out and "phase=" not in out
    # a superseded version reads its head's column, not the first
    assert run("resolve", b, "--body", "finished", store_dir=tmp_path) == 0
    capsys.readouterr()
    run("list", "--all", "--limit", "0", "--arc", aid, store_dir=tmp_path)
    old = next(l for l in capsys.readouterr().out.splitlines() if "superseded ->" in l)
    assert "phase=done" in old


def test_a_boxes_target_survives_its_arc_label_at_80_columns(tmp_path, capsys, tty):
    """The person's row gave the arc's id, name and phase first and the target what
    was left: targets cut to one letter. The label gives way, the target stays."""
    run("arc", "create", "--name", "a campaign with a rather long name for its id",
        "--scope", "item", store_dir=tmp_path)
    aid = capsys.readouterr().out.strip()
    run("arc", "phases", aid, "next", "later", store_dir=tmp_path)
    target = "a-rather-long-target-name-of-forty-chars"
    run("arc", "seed", aid, "--scope", "item", "--name", target,
        store_dir=tmp_path)
    capsys.readouterr()
    tty()
    assert run("list", "--arc", aid, store_dir=tmp_path) == 0
    (row,) = [l for l in _screen(capsys.readouterr().out) if "item:" in l]
    assert f"item:{target}" in row and len(row) <= 80, row
    assert "arc " + aid not in row, "no room: the label gives way"


def test_a_boxes_row_names_its_arc_id_and_phase_when_there_is_room(tmp_path, capsys, tty):
    aid, _ = _phased_arc(tmp_path, capsys, "room one")
    tty()
    assert run("list", "--arc", aid, store_dir=tmp_path) == 0
    (row,) = [l for l in _screen(capsys.readouterr().out) if "project" in l]
    assert row.endswith(f"arc {aid} · next"), row


def test_arc_list_names_the_phases_holding_open_boxes(tmp_path, capsys):
    aid, (a, b, c) = _phased_arc(tmp_path, capsys, "cnt one", "cnt two", "cnt three")
    run("arc", "move", b, "--phase", "later", store_dir=tmp_path)
    run("arc", "move", c, "--phase", "later", store_dir=tmp_path)
    capsys.readouterr()
    run("arc", "list", store_dir=tmp_path)
    assert "board  later 2" in capsys.readouterr().out
