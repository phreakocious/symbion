import os
import shutil
import subprocess
import pytest
from symbion import catalog, config, gitref
from symbion import kinds as K
from symbion.config import Config


def _run(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a],
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "p"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for i in range(2):
        (r / f"f{i}").write_text("x")
        _run(r, "add", "-A")
        _run(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"c{i}")
    return r


def test_symbolic_refs_freeze_to_a_full_object_id(repo):
    cfg = Config(project_root=repo)
    head = _run(repo, "rev-parse", "HEAD")
    assert gitref.canonical_commit(cfg, "HEAD") == head
    assert gitref.canonical_commit(cfg, "main") == head
    assert gitref.canonical_commit(cfg, head[:7]) == head


def test_a_tree_id_is_rejected_not_stored_as_a_commit(repo):
    """Plain `rev-parse --verify` accepts HEAD^{tree} and returns a tree id,
    which would be stored as a commit and never match anything."""
    cfg = Config(project_root=repo)
    tree = _run(repo, "rev-parse", "HEAD^{tree}")
    assert gitref.canonical_commit(cfg, tree) == tree, "miss falls back to input"
    assert gitref.canonical_commit(cfg, "HEAD^{tree}") == "HEAD^{tree}"


def test_a_commit_shows_as_author_date_parents_message_and_diff(repo, monkeypatch):
    """The viewer's parts. A name that is not hex runs no git: a target name
    is typed text, and `--output=PATH` among a log's revisions wrote a file."""
    cfg = Config(project_root=repo)
    (repo / "g").write_text("y\n")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "--author=Ada <ada@example.com>", "-m", "add g\n\nwhy g")
    author, date, parents, message, diff = gitref.commit_show(
        cfg, _run(repo, "rev-parse", "HEAD"))
    assert (author, message) == ("Ada", "add g\n\nwhy g")
    assert parents == [_run(repo, "rev-parse", "HEAD~1")]
    assert date[:4].isdigit() and "T" in date
    assert diff.startswith("diff --git a/g b/g")
    assert gitref.commit_show(cfg, _run(repo, "rev-parse", "HEAD"), patch=False)[4] == ""
    assert gitref.commit_show(cfg, "deadbeef") is None
    calls = []
    # a failed answer, not None: with None, a call crashed before the assert below
    monkeypatch.setattr(gitref, "_git", lambda *a, **k: calls.append(a)
                        or subprocess.CompletedProcess(a, 1, "", ""))
    assert gitref.commit_show(cfg, "--output=x") is None
    assert gitref.forge_links(cfg, "--output=x") == {}
    assert calls == []


@pytest.mark.parametrize("url, page, prs", [
    ("git@github.com:o/r.git", "https://github.com/o/r/commit/S",
     "https://github.com/o/r/pulls?q=is%3Apr+S"),
    ("ssh://git@gitlab.com:2222/g/sub/r.git", "https://gitlab.com/g/sub/r/-/commit/S", None),
    ("https://codeberg.org/o/r/", "https://codeberg.org/o/r/commit/S", None),
    ("git@bitbucket.org:o/r.git", "https://bitbucket.org/o/r/commits/S", None),
    ("git@git.sr.ht:~o/r", "https://git.sr.ht/~o/r/commit/S", None),
    ("git@example.com:o/r.git", None, None),
])
def test_a_forge_link_is_built_from_origin(repo, url, page, prs):
    cfg = Config(project_root=repo)
    sha = _run(repo, "rev-parse", "HEAD")
    _run(repo, "remote", "add", "origin", url)
    _run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    links = gitref.forge_links(cfg, sha)
    assert links.get("commit") == (page and page.replace("S", sha))
    assert links.get("prs") == (prs and prs.replace("S", sha))


def test_a_forge_link_never_carries_the_remotes_user_or_token(repo, monkeypatch):
    cfg = Config(project_root=repo)
    sha = _run(repo, "rev-parse", "HEAD")
    monkeypatch.setitem(gitref.FORGES, "example.com", ("{base}/commit/{sha}", None))
    _run(repo, "remote", "add", "origin", "https://user:token@example.com/o/r.git")
    _run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert gitref.forge_links(cfg, sha) == {"host": "example.com",
                                            "commit": f"https://example.com/o/r/commit/{sha}"}


def test_a_commit_no_remote_branch_holds_has_no_forge_link(repo):
    """Its page would 404: a commit not pushed yet, or with no origin."""
    cfg = Config(project_root=repo)
    first, head = _run(repo, "rev-parse", "HEAD~1"), _run(repo, "rev-parse", "HEAD")
    assert gitref.forge_links(cfg, head) == {}
    _run(repo, "remote", "add", "origin", "git@github.com:o/r.git")
    _run(repo, "update-ref", "refs/remotes/origin/main", first)
    assert gitref.forge_links(cfg, head) == {}
    assert gitref.forge_links(cfg, first)["commit"].endswith(first)
    assert gitref.forge_links(cfg, "--contains") == {}


def test_clean_check_at_head_is_current(repo):
    cfg = Config(project_root=repo)
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert prov["dirty"] is False
    assert gitref.check_state(cfg, prov) == ("current", 0)


def test_dirty_check_at_head_is_never_current(repo):
    """The dirty case SATISFIES sha == HEAD, so without precedence it renders
    `current` — vouching for a verification against a tree state that was
    never committed."""
    (repo / "scratch").write_text("uncommitted")
    cfg = Config(project_root=repo)
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert prov["dirty"] is True
    state, _ = gitref.check_state(cfg, prov)
    assert state == "unverifiable"


def test_an_untracked_instruction_file_alone_leaves_the_stamp_clean(repo):
    """An untracked CLAUDE.md, CLAUDE.local.md, AGENTS.md or GEMINI.md, which an
    agent harness loads and no verdict reads, made each check in its repo
    `unverifiable (dirty tree)` for good (2026-12-15). Alone, in any dir,
    they leave the stamp clean. A tracked one edited, an untracked dir, or
    any other path beside them still dirties it, and lists them too."""
    cfg = Config(project_root=repo)
    (repo / "sub").mkdir()
    (repo / "sub" / "x").write_text("x")
    _run(repo, "add", "sub/x")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "sub")
    for name in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "sub/GEMINI.md"):
        (repo / name).write_text("rules")
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert prov["dirty"] is False and "dirty_paths" not in prov, prov
    assert gitref.check_state(cfg, prov)[0] == "current"
    (repo / "other").write_text("y")
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert prov["dirty"] is True and set(prov["dirty_paths"]) == {
        "AGENTS.md", "CLAUDE.local.md", "CLAUDE.md", "other", "sub/GEMINI.md"}, prov
    (repo / "other").unlink()
    (repo / "new").mkdir()
    (repo / "new" / "CLAUDE.md").write_text("rules")      # status shows `new/`, a dir
    assert gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])["dirty"] is True
    (repo / "new" / "CLAUDE.md").unlink()
    _run(repo, "add", "CLAUDE.md")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "rules")
    (repo / "CLAUDE.md").write_text("rules, edited")
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert prov["dirty"] is True and "CLAUDE.md" in prov["dirty_paths"], prov


def test_no_stamp_reads_unstamped_and_a_stamp_without_a_commit_unverifiable(repo):
    """A row from a store that predates stamping has no provenance: nothing
    about it is suspect, it is only unplaced against the tree. A stamp that
    names no commit (a provenance command's own object) still claims a run
    symbion cannot place."""
    cfg = Config(project_root=repo)
    assert gitref.check_state(cfg, None) == ("unstamped", None)
    assert gitref.check_state(cfg, {}) == ("unstamped", None)
    assert gitref.check_state(cfg, {"runs": 3}) == ("unverifiable", None)


def test_a_stamp_is_a_commit_id_never_a_ref(repo):
    """An unborn branch once stamped the literal `HEAD`, and `cat-file -e`
    resolves a ref as readily as a sha, so the row read `behind 0` for good.
    An abbreviated id (a configured provenance command may print one) read
    `behind 0` at HEAD for the same reason: it never equalled the full id."""
    cfg = Config(project_root=repo)
    for ref in ("HEAD", "main"):
        assert gitref.check_state(cfg, {"sha": ref, "dirty": False}) == ("unverifiable", None)
    head = _run(repo, "rev-parse", "HEAD")
    assert gitref.check_state(cfg, {"sha": head[:12], "dirty": False}) == ("current", 0)


def test_an_uppercase_stamp_reads_as_its_commit(repo):
    """git takes a commit id in either case. A second, lowercase-only hex
    pattern once shadowed the first, and an uppercase stamp read
    unverifiable and its commit page empty."""
    cfg = Config(project_root=repo)
    head = _run(repo, "rev-parse", "HEAD").upper()
    assert gitref.check_state(cfg, {"sha": head, "dirty": False}) == ("current", 0)
    assert gitref.commit_show(cfg, head, patch=False) is not None


def test_staleness_distance_is_exactly_one_after_one_commit(repo):
    """Asserting `> 0` after fifty commits passes on any non-zero
    implementation and catches no off-by-one."""
    cfg = Config(project_root=repo)
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    (repo / "next").write_text("y")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c2")
    assert gitref.check_state(cfg, prov) == ("behind", 1)


def test_missing_commit_is_unverifiable(repo):
    cfg = Config(project_root=repo)
    assert gitref.check_state(cfg, {"sha": "0" * 40, "dirty": False}) \
        == ("unverifiable", None)


def test_a_stamp_sha_that_is_not_a_string_is_unverifiable(repo):
    """A provenance command's object is the project's schema, stored as
    printed: `{"sha": 123}` made the hex check raise TypeError, and every
    `list` showing that row printed a traceback."""
    cfg = Config(project_root=repo)
    for sha in (123, 1.5, True, ["abc1234"], {"a": 1}):
        assert gitref.check_state(cfg, {"sha": sha}) == ("unverifiable", None), sha


def test_commit_that_exists_but_is_not_an_ancestor_of_head_is_diverged(repo):
    """A commit reachable in the repo (so cat-file -e succeeds) with neither
    it nor HEAD an ancestor of the other — a branch tip never merged back,
    beside a main that moved on — is a distinct line of development, not
    `unverifiable`'s rev-parse failure, not `current`, and not `ahead`.

    BOTH sides need their own commit. A topic branch off a main that has not
    moved is `ahead` by every definition git has, and the fixture that left
    main where it was asserted `diverged` about it — passing on the code that
    collapsed the two states."""
    cfg = Config(project_root=repo)
    _run(repo, "checkout", "-q", "-b", "topic")
    (repo / "topic_only").write_text("z")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "topic-commit")
    topic_sha = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "main")
    (repo / "main_only").write_text("m")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "main-commit")
    assert gitref.check_state(cfg, {"sha": topic_sha, "dirty": False}) == ("diverged", None)


def test_a_stamp_no_branch_or_tag_holds_is_dangling(repo):
    """An amend after a check left its stamp on a commit only the reflog
    keeps, and it read `diverged`: the word for a run on another live
    branch, which says look there, where this one says re-run (2026-10-06).
    A tag keeps the commit, so it holds the stamp as a branch does. Refs
    change under a serve that keeps one HEAD, so a cached relation must not
    keep the answer."""
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--amend", "-m", "c1'")
    assert gitref.check_state(cfg, prov) == ("dangling", None)
    _run(repo, "tag", "kept", prov["sha"])
    assert gitref.check_state(cfg, prov) == ("diverged", None)
    # The ahead side: a checkout that lags a tip only `main` held.
    tip = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    _run(repo, "checkout", "-q", "HEAD~1")
    assert gitref.check_state(cfg, tip) == ("ahead", 1)
    _run(repo, "branch", "-q", "-D", "main")
    assert gitref.check_state(cfg, tip) == ("dangling", None)


def _env_git(repo, env, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True,
                          check=True, env={**os.environ, **env}).stdout.strip()


def _raw_date(repo, rev="HEAD"):
    return _run(repo, "show", "-s", "--format=%ad", "--date=raw", rev)


def _later(repo):
    """A committer date a minute past HEAD's: within one second, an amend
    that changes no file makes the same sha."""
    ct = _run(repo, 'show', '-s', '--no-show-signature', '--format=%ct', 'HEAD')
    return {"GIT_COMMITTER_DATE": f"{int(ct) + 60} +0000"}


def _amend(repo):
    _env_git(repo, _later(repo), "commit", "-q", "--amend", "--no-edit", "--allow-empty")
    return _run(repo, "rev-parse", "HEAD")


def test_an_amend_with_no_change_reads_rewritten_same_tree_current(repo):
    """After a rewrite, agents typed old-to-new sha maps into checks by hand.
    An amend keeps the author date and subject, which find the new commit."""
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    new = _amend(repo)
    assert new != prov["sha"]
    assert gitref.check_state(cfg, prov) == ("rewritten", 0)
    assert gitref.successor(cfg, prov) == gitref.Successor(new, "current", 0, True)


def test_an_amend_that_changes_a_file_reads_rewritten_tree_differs(repo):
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    (repo / "f0").write_text("changed")
    _run(repo, "add", "-A")
    new = _amend(repo)
    (repo / "f2").write_text("x")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", "c2")
    assert gitref.check_state(cfg, prov) == ("rewritten", 1)
    assert gitref.successor(cfg, prov) == gitref.Successor(new, "behind", 1, False)


def test_a_reworded_commit_stays_dangling(repo):
    """The subject is half the key: a reword leaves nothing to match. The
    commit has an author date of its own: the fixture's two share a second,
    and a date-only key found two and read dangling for the wrong reason."""
    cfg = Config(project_root=repo)
    (repo / "f0").write_text("z")
    _commit_at(repo, "c2", "1700000000 +0000")
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    _run(repo, "commit", "-q", "--amend", "-m", "other")
    assert gitref.check_state(cfg, prov) == ("dangling", None)


def test_two_live_matches_leave_it_dangling(repo):
    """Two copies (a cherry-pick to two branches) are no answer to which
    one the run became."""
    cfg = Config(project_root=repo)
    old = _run(repo, "rev-parse", "HEAD")
    prov = {"sha": old, "dirty": False}
    (repo / "f0").write_text("changed")
    _run(repo, "add", "-A")
    _amend(repo)
    twin = _env_git(repo, {"GIT_AUTHOR_DATE": _raw_date(repo, old)},
                    "commit-tree", f"{old}^{{tree}}", "-p", "HEAD", "-m", "c1")
    _run(repo, "branch", "twin", twin)
    assert gitref.check_state(cfg, prov) == ("dangling", None)


def test_a_re_author_reads_rewritten(repo):
    """What `filter-repo --mailmap` writes: a new author, the date and
    subject kept."""
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    new = _env_git(repo, {"GIT_AUTHOR_NAME": "o", "GIT_AUTHOR_EMAIL": "o@o",
                          "GIT_AUTHOR_DATE": _raw_date(repo)},
                   "commit-tree", "HEAD^{tree}", "-p", "HEAD~1", "-m", "c1")
    _run(repo, "update-ref", "refs/heads/main", new)
    assert gitref.check_state(cfg, prov) == ("rewritten", 0)


def test_a_pruned_stamp_follows_by_its_stored_key(repo):
    """Once git prunes the old commit, only the stamp holds its key."""
    gitref._RELATIONS.clear()
    cfg = Config(project_root=repo)
    stamp = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    _amend(repo)
    _run(repo, "reflog", "expire", "--expire=now", "--all")
    _run(repo, "gc", "--prune=now", "-q")
    assert subprocess.run(["git", "-C", str(repo), "cat-file", "-e", stamp["sha"]],
                          capture_output=True).returncode != 0
    assert gitref.check_state(cfg, stamp) == ("rewritten", 0)
    assert gitref.successor(cfg, stamp).same_tree is True
    bare = {"sha": stamp["sha"], "dirty": False}
    assert gitref.check_state(cfg, bare) == ("unverifiable", None)


def _prune(repo):
    _run(repo, "reflog", "expire", "--expire=now", "--all")
    _run(repo, "gc", "--prune=now", "-q")


def test_a_stamp_pruned_while_a_serve_keeps_its_head_follows_its_key(repo):
    """The relation is kept per HEAD, and a serve keeps one HEAD: once git
    pruned the stamp's commit, its `diverged` stood."""
    gitref._RELATIONS.clear()
    cfg = Config(project_root=repo)
    stamp = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    _run(repo, "branch", "backup")
    _amend(repo)
    assert gitref.check_state(cfg, stamp) == ("diverged", None)
    _run(repo, "branch", "-q", "-D", "backup")
    _prune(repo)
    assert gitref.check_state(cfg, stamp) == ("rewritten", 0)


def test_a_bare_stamp_read_first_leaves_a_keyed_one_its_successor(repo):
    """One scope asks each stamp's successor once, and a bare stamp of the
    same pruned sha found none."""
    cfg = Config(project_root=repo)
    stamp = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    _amend(repo)
    _prune(repo)
    with gitref.heads_once():
        assert gitref.check_state(cfg, {"sha": stamp["sha"], "dirty": False}) == \
            ("unverifiable", None)
        assert gitref.check_state(cfg, stamp) == ("rewritten", 0)


def test_a_command_stamps_own_date_falls_back_to_gits_key(repo):
    """A [provenance] command may write its own author_date: git's raw date
    is the lookup's, so the commit's own is read while git has it."""
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False,
            "author_date": "2026-01-10T12:00:00Z", "subject": "c1"}
    _amend(repo)
    assert gitref.check_state(cfg, prov) == ("rewritten", 0)


def test_a_dirty_stamp_on_an_amended_commit_stays_unverifiable(repo):
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": True}
    _amend(repo)
    assert gitref.check_state(cfg, prov) == ("unverifiable", None)


def _commit(repo, *paths, msg="c"):
    _run(repo, "add", *(paths or ["-A"]))
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _run(repo, "rev-parse", "HEAD")


def _dirty_stamp(cfg):
    return gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])


def test_a_dirty_check_follows_the_commit_that_holds_its_tree(repo):
    """A check written on uncommitted changes read `unverifiable (dirty
    tree)` for good, so an agent committed first and wrote after, and its
    check took a commit no run saw (2026-11-26). Once a commit holds the
    write's exact tree, a file new at the write included, the row names it.
    In one process, the read before the commit and the one after differ."""
    cfg = Config(project_root=repo)
    (repo / "f0").write_text("y")
    (repo / "new").write_text("n")
    prov = _dirty_stamp(cfg)
    assert prov["dirty"] and prov["dirty_tree"]
    assert gitref.check_state(cfg, prov) == ("unverifiable", None)
    c = _commit(repo)
    assert gitref.check_state(cfg, prov) == ("committed", 0)
    assert gitref.committed_as(cfg, prov) == gitref.Successor(c, "current", 0, None)
    (repo / "f1").write_text("z")
    _commit(repo)
    assert gitref.check_state(cfg, prov) == ("committed", 1)
    assert gitref.committed_as(cfg, prov)[:3] == (c, "behind", 1)


def test_a_dirty_check_follows_only_a_commit_of_its_exact_tree(repo):
    """The fix committed in two commits: the first leaves out a file new at
    the write, and reads unverifiable; the second holds the tree. An edit
    between the write and the commit matches nothing."""
    cfg = Config(project_root=repo)
    (repo / "f0").write_text("y")
    (repo / "new").write_text("n")
    prov = _dirty_stamp(cfg)
    _commit(repo, "f0", msg="part 1")
    assert gitref.check_state(cfg, prov) == ("unverifiable", None)
    second = _commit(repo, msg="part 2")
    assert gitref.check_state(cfg, prov) == ("committed", 0)
    assert gitref.committed_as(cfg, prov).sha == second
    (repo / "f1").write_text("at the write")
    later = _dirty_stamp(cfg)
    (repo / "f1").write_text("edited after the write")
    _commit(repo)
    assert gitref.check_state(cfg, later) == ("unverifiable", None)


def test_a_dirty_check_amended_into_its_own_commit_follows_the_amend(repo):
    """`commit --amend` folds the change into the stamp's commit: the old
    object still exists, and the amend is in STAMP..HEAD."""
    cfg = Config(project_root=repo)
    (repo / "f0").write_text("y")
    prov = _dirty_stamp(cfg)
    _run(repo, "add", "-A")
    new = _amend(repo)
    assert gitref.check_state(cfg, prov) == ("committed", 0)
    assert gitref.committed_as(cfg, prov).sha == new


def test_a_dirty_stamp_without_a_tree_reads_as_before_at_no_git_call(repo, monkeypatch):
    """Every dirty stamp written before the design, and one whose hash
    failed or was refused."""
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": True}
    calls, real = [], gitref._git
    monkeypatch.setattr(gitref, "_git", lambda *a, **k: calls.append(a) or real(*a, **k))
    assert gitref.check_state(cfg, prov) == ("unverifiable", None)
    assert calls == []


def _git_dir_files(repo):
    return {p: p.read_bytes() for p in (repo / ".git").rglob("*") if p.is_file()}


def test_the_tree_hash_leaves_the_repos_git_dir_as_it_was(repo):
    """The hash runs in a copy of the index with a throwaway object
    directory. With a split index, `git add` there left a new sharedindex
    file in the repo's .git until it ran with core.splitIndex=false
    (2026-11-26)."""
    _run(repo, "config", "core.splitIndex", "true")
    _run(repo, "update-index", "--split-index")
    (repo / "f0").write_text("y")
    (repo / "new").write_text("n")
    before = _git_dir_files(repo)
    tree = gitref._dirty_tree(Config(project_root=repo))
    assert _git_dir_files(repo) == before
    _commit(repo)
    assert tree == _run(repo, "rev-parse", "HEAD^{tree}")


def test_the_tree_hash_keeps_a_same_size_edit_made_in_the_index_second(repo):
    """git re-reads an entry whose mtime is not older than the index's. A
    copy of the index dated now trusted the stat of a same-size edit made in
    that second, and the tree lacked an edit `git status` showed (10 of 10
    runs, 2026-11-26). Built here by hand, in a past second, so a copy dated
    now is not racy: the entry, the edit and the index share that mtime,
    and ctime is not trusted."""
    _run(repo, "config", "core.trustctime", "false")
    when = 1_000_000_000 * 10**9
    os.utime(repo / "f0", ns=(when, when))
    _run(repo, "update-index", "--refresh")          # the entry takes that mtime
    (repo / "f0").write_text("y")                    # the size of "x"
    os.utime(repo / "f0", ns=(when, when))
    os.utime(repo / ".git" / "index", ns=(when, when))
    cfg = Config(project_root=repo)
    assert gitref._dirty_paths(cfg) == ["f0"]
    tree = gitref._dirty_tree(cfg)
    _commit(repo)
    assert tree == _run(repo, "rev-parse", "HEAD^{tree}")


def _submodule(repo, tmp_path):
    sub = tmp_path / "sub"
    subprocess.run(["git", "init", "-q", str(sub)], check=True)
    (sub / "s").write_text("s")
    _commit(sub)
    _run(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub")
    _commit(repo)
    (repo / "sub" / "s").write_text("edited inside")


@pytest.mark.parametrize("case", ["assume-unchanged", "skip-worktree", "sparse", "submodule",
                                  "filter"])
def test_the_tree_hash_refuses_where_add_skips_an_edit_or_writes_to_git(repo, tmp_path, case):
    """`git add -A` skips an assume-unchanged or skip-worktree path's edit,
    and an out-of-cone one's, so the tree matched a commit that lacks an
    edit the run saw (2026-11-26). A gitlink holds the submodule's commit,
    not its edits. A clean filter may write: git-lfs kept a copy of the file
    under .git/lfs."""
    (repo / "f0").write_text("y")
    if case in ("assume-unchanged", "skip-worktree"):
        _run(repo, "update-index", f"--{case}", "f1")
    elif case == "sparse":
        _run(repo, "sparse-checkout", "set", "--cone")
    elif case == "submodule":
        _submodule(repo, tmp_path)
    else:
        (repo / ".gitattributes").write_text("*.bin filter=demo\n")
        _run(repo, "config", "filter.demo.clean", "cat")
        _commit(repo)
        (repo / "f0").write_text("unfiltered")
        assert gitref._dirty_tree(Config(project_root=repo)), "a filter on no dirty path"
        (repo / "a.bin").write_text("filtered")
    assert gitref._dirty_tree(Config(project_root=repo)) is None


def test_a_hash_that_raises_or_runs_past_its_cap_stamps_without_a_tree(repo, monkeypatch):
    """A failure stamps without `dirty_tree`, as a failed `tree` does: the
    write lands. Past DIRTY_TREE_BYTES of changed and new files no hash
    runs: `add -A` reads each file in full, and 150 MB of new files
    took a write 4.2 s (2026-11-26)."""
    import tempfile
    cfg = Config(project_root=repo)
    (repo / "f0").write_text("y")

    def no_temp(*a, **k):
        raise OSError("no temp dir")
    with monkeypatch.context() as m:
        m.setattr(tempfile, "TemporaryDirectory", no_temp)
        prov = _dirty_stamp(cfg)
    assert prov["dirty"] and "dirty_tree" not in prov
    monkeypatch.setattr(gitref, "DIRTY_TREE_BYTES", 1)
    (repo / "f0").write_text("yy")
    assert gitref._dirty_tree(cfg) is None
    monkeypatch.setattr(gitref, "DIRTY_TREE_BYTES", 2)
    assert gitref._dirty_tree(cfg)


def test_unmatched_dirty_stamps_in_one_scope_walk_the_history_once(repo, monkeypatch):
    """Each unmatched row walked STAMP..HEAD, and 200 took `list` from 0.16 s
    to 2.5 s (2026-11-26). In a scope, one walk lists HEAD's trees; a row
    whose tree is in none asks git nothing more. A matched row still finds
    its commit."""
    cfg = Config(project_root=repo)
    head = _run(repo, "rev-parse", "HEAD")
    rows = [{"sha": head, "dirty": True, "dirty_tree": f"{i:040x}"} for i in range(20)]
    (repo / "f0").write_text("y")
    held = _dirty_stamp(cfg)
    c = _commit(repo)
    logs, real = [], gitref._git
    monkeypatch.setattr(gitref, "_git", lambda c_, *a, **k: (
        logs.append(a) if a[:1] == ("log",) else None) or real(c_, *a, **k))
    with gitref.heads_once():
        assert {gitref.check_state(cfg, p) for p in rows} == {("unverifiable", None)}
        assert len(logs) == 1, logs
        assert gitref.committed_as(cfg, held).sha == c


def test_the_tree_hash_reads_a_linked_worktrees_own_index(repo, tmp_path):
    """In a linked worktree `.git` is a file: the index and the objects are
    where `git rev-parse --git-path` says."""
    wt = tmp_path / "wt"
    _run(repo, "worktree", "add", "-q", str(wt))
    (wt / "f0").write_text("y")
    before = _git_dir_files(repo)
    tree = gitref._dirty_tree(Config(project_root=wt))
    assert _git_dir_files(repo) == before
    _commit(wt)
    assert tree == _run(wt, "rev-parse", "HEAD^{tree}")


def test_a_stamp_still_on_a_backup_branch_reads_diverged(repo):
    """The old line is live: the lookup is for a stamp no branch holds."""
    cfg = Config(project_root=repo)
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    _run(repo, "branch", "backup")
    _amend(repo)
    assert gitref.check_state(cfg, prov) == ("diverged", None)


def test_a_successor_made_after_an_earlier_read_is_found_next_scope(repo):
    """A serve keeps one HEAD while an agent rewrites a branch in another
    worktree: the next page must see the new commit."""
    cfg = Config(project_root=repo)
    _run(repo, "checkout", "-q", "-b", "topic")
    (repo / "t").write_text("t")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", "topic")
    x, raw, later = _run(repo, "rev-parse", "HEAD"), _raw_date(repo), _later(repo)
    _run(repo, "checkout", "-q", "main")
    _run(repo, "branch", "-q", "-D", "topic")
    prov = {"sha": x, "dirty": False}
    with gitref.heads_once():
        assert gitref.check_state(cfg, prov) == ("dangling", None)
    copy = _env_git(repo, {"GIT_AUTHOR_DATE": raw, **later},
                    "commit-tree", f"{x}^{{tree}}", "-p", "main", "-m", "topic")
    _run(repo, "branch", "topic2", copy)
    with gitref.heads_once():
        assert gitref.check_state(cfg, prov)[0] == "rewritten"


def test_a_line_break_character_in_any_subject_leaves_the_lookup_whole(repo):
    """The walk reads every live commit's subject. str.splitlines() also
    splits at U+2028, so one such subject on any branch broke the record and
    raised, or dropped the record (review, 2026-10-26; store.jsonl_lines keeps
    the same lesson)."""
    cfg = Config(project_root=repo)
    _run(repo, "commit", "-q", "--allow-empty", "-m", "a\u2028b")
    prov = {"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False}
    _amend(repo)
    assert gitref.check_state(cfg, prov) == ("rewritten", 0)


def test_a_subject_that_is_not_utf8_neither_fails_a_stamp_nor_the_lookup(repo):
    """Old imported histories hold such bytes; git's output decoded strictly
    raised at the write and at every read of a dangling check."""
    cfg = Config(project_root=repo)
    tree, parent = _run(repo, "rev-parse", "HEAD^{tree}"), _run(repo, "rev-parse", "HEAD")

    def forge(committed):            # as filter-repo keeps them: the message's bytes
        raw = (f"tree {tree}\nparent {parent}\nauthor t <t@t> 1700000000 +0000\n"
               f"committer t <t@t> {committed} +0000\n\ncaf\xe9 latin-1\n").encode("latin-1")
        sha = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w",
                              "--stdin"], input=raw, capture_output=True, check=True)
        _run(repo, "update-ref", "refs/heads/main", sha.stdout.decode().strip())
        return sha.stdout.decode().strip()
    old = forge(1700000000)
    stamp = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert stamp["sha"] == old
    forge(1700000060)
    assert gitref.check_state(cfg, stamp) == ("rewritten", 0)
    assert gitref.check_state(cfg, {"sha": old, "dirty": False}) == ("rewritten", 0)


def test_the_subject_readers_take_any_commit_text(repo):
    """`subjects`, `recent` and `oneline` decoded strictly and split at
    U+2028: a latin-1 subject raised in `list` and the GUI's commit picker,
    and a line break character cut a record in two."""
    cfg = Config(project_root=repo)
    _run(repo, "commit", "-q", "--allow-empty", "-m", "a\u2028b")
    mid, tree = _run(repo, "rev-parse", "HEAD"), _run(repo, "rev-parse", "HEAD^{tree}")
    raw = (f"tree {tree}\nparent {mid}\nauthor t <t@t> 1900000000 +0000\n"
           f"committer t <t@t> 1900000000 +0000\n\ncaf\xe9 latin-1\n").encode("latin-1")
    top = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
                         input=raw, capture_output=True, check=True).stdout.decode().strip()
    _run(repo, "update-ref", "refs/heads/main", top)
    want = {top: "caf\ufffd latin-1", mid: "a\u2028b"}
    assert gitref.subjects(cfg, [top, mid]) == want
    assert gitref.recent(cfg, 2) == want
    assert gitref.oneline(cfg, "HEAD", 2) == [f"{s[:7]} {want[s]}" for s in (top, mid)]


def _sign_and_show(repo, key):
    """Commits in `repo` can be signed with `-S`, and git shows a signature
    wherever it is not told otherwise."""
    if not shutil.which("ssh-keygen"):
        pytest.skip("ssh-keygen signs the commit")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    for k, v in (("gpg.format", "ssh"), ("user.signingkey", f"{key}.pub"),
                 ("log.showSignature", "true")):
        _run(repo, "config", k, v)


def test_a_signature_shown_by_config_is_no_file_and_no_commit(repo, tmp_path):
    """The two reads that took a signature's line as data: `commit` said it
    took `1 file: No signature\\ndocs/a.md`, and the walk behind each entry's
    `commits since` split it as a commit's header (2026-12-25)."""
    _sign_and_show(repo, tmp_path / "k")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("x\n")
    _run(repo, "add", "docs")
    _run(repo, "commit", "-q", "-S", "-m", "a file")
    assert gitref.committed(repo) == "committed: 1 file: docs/a.md"
    sha = _run(repo, "rev-parse", "HEAD")
    hist, _ = gitref._file_history(Config(project_root=repo), ["docs/a.md"], sha)
    assert [c[0] for c in hist["docs/a.md"]] == [sha]


def test_a_signature_shown_by_config_reaches_no_stamp_and_no_lookup(repo, tmp_path):
    """With log.showSignature, git prints `No signature` and the like on
    stdout before a signed commit's format line: a stamp stored it as its
    author date, and the walk raised."""
    _sign_and_show(repo, tmp_path / "k")
    _run(repo, "commit", "-q", "-S", "--allow-empty", "-m", "signed")
    cfg = Config(project_root=repo)
    stamp = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert stamp["author_date"] == _run(repo, "-c", "log.showSignature=false", "show", "-s",
                                        "--format=%ad", "--date=raw", "HEAD")
    assert gitref.subjects(cfg, [stamp["sha"]]) == {stamp["sha"]: "signed"}
    assert list(gitref.recent(cfg, 1).values()) == ["signed"]
    assert gitref.oneline(cfg, "HEAD", 1) == [f"{stamp['sha'][:7]} signed"]
    _amend(repo)
    assert gitref.check_state(cfg, stamp) == ("rewritten", 0)
    assert gitref.check_state(cfg, {"sha": stamp["sha"], "dirty": False}) == ("rewritten", 0)


def test_a_scope_asks_git_little_for_rewritten_stamps(repo, monkeypatch):
    """Listed newest first, each older stamp lowered the index's bound and
    rebuilt it, and the printer asked each stamp's successor a second time:
    a list of rewritten checks took twice as long as at the base (2026-10-26)."""
    cfg = Config(project_root=repo)
    day, stamps = 86400, []
    base = int(_run(repo, "show", "-s", "--format=%ct", "HEAD"))
    for i, ago in enumerate((30, 20, 10)):              # three commits, ten days apart
        at = {"GIT_AUTHOR_DATE": f"{base - ago * day} +0000",
              "GIT_COMMITTER_DATE": f"{base - ago * day} +0000"}
        (repo / f"s{i}").write_text("s")
        _run(repo, "add", "-A")
        _env_git(repo, at, "commit", "-q", "-m", f"s{i}")
        stamps.append({"sha": _run(repo, "rev-parse", "HEAD"), "dirty": False})
    parent = _run(repo, "rev-parse", "HEAD~3")
    for p in stamps:                                    # a rebase: new committer dates
        parent = _env_git(repo, {"GIT_AUTHOR_DATE": _raw_date(repo, p["sha"]), **_later(repo)},
                          "commit-tree", f"{p['sha']}^{{tree}}", "-p", parent,
                          "-m", _run(repo, "show", "-s", "--format=%s", p["sha"]))
    _run(repo, "update-ref", "refs/heads/main", parent)
    calls, real = [], gitref._git
    monkeypatch.setattr(gitref, "_git", lambda c, *a, **k: calls.append(a[0]) or real(c, *a, **k))
    with gitref.heads_once():
        for p in reversed(stamps):                      # newest first, as `list` reads
            assert gitref.check_state(cfg, p)[0] == "rewritten"
            assert gitref.successor(cfg, p) is not None
    assert calls.count("log") <= 2, calls
    assert calls.count("show") == len(stamps), calls


def test_a_stamp_this_checkout_has_not_reached_is_ahead_not_diverged(repo):
    """The stamp is a DESCENDANT of HEAD: the same line of development, read
    from a checkout that lags it. `merge-base --is-ancestor sha HEAD` fails
    there too, so it read `diverged` — "another line of development" about
    the one line. Measured 2026-09-28: a project keeping `main` in its own
    worktree stamped a dated baseline there, and every checkout behind it
    read that baseline as diverged."""
    cfg = Config(project_root=repo)
    behind = _run(repo, "rev-parse", "HEAD")
    for i in (2, 3):
        (repo / f"f{i}").write_text("x")
        _run(repo, "add", "-A")
        _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"c{i}")
    tip = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", behind)
    assert gitref.check_state(cfg, {"sha": tip, "dirty": False}) == ("ahead", 2)


def test_a_git_error_reads_unverifiable_not_diverged(repo):
    """`merge-base --is-ancestor` exits 1 for "not an ancestor" and 128 when
    git cannot answer. Reading every nonzero exit as "not an ancestor" showed
    a commit object missing between the stamp and HEAD as `diverged`, another
    line of development, about the one line (2026-09-29)."""
    cfg = Config(project_root=repo)
    stamp, mid = _run(repo, "rev-parse", "HEAD~1"), _run(repo, "rev-parse", "HEAD")
    (repo / "f2").write_text("x")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c2")
    prov = {"sha": stamp, "dirty": False}
    assert gitref.check_state(cfg, prov) == ("behind", 2)      # the path is reached
    obj = repo / ".git" / "objects" / mid[:2] / mid[2:]
    obj.chmod(0o644)                  # git writes it read-only; Windows refuses that unlink
    obj.unlink()
    # This process keeps what git answered: the two commits still relate so.
    assert gitref.check_state(cfg, prov) == ("behind", 2)
    gitref._RELATIONS.clear()                                  # a fresh process
    assert gitref.check_state(cfg, prov) == ("unverifiable", None)


def test_rows_read_against_one_head_ask_git_once_per_stamp(repo, monkeypatch):
    """A GUI page of 75 check badges ran about 93 git calls, three quarters
    of its render (2026-10-01): four a row, HEAD among them every time. Read
    against one HEAD, each distinct stamp costs one call, and a second read
    at that HEAD costs none."""
    cfg = Config(project_root=repo)
    first = _run(repo, "rev-parse", "HEAD")
    for i in (2, 3):
        (repo / f"f{i}").write_text("x")
        _run(repo, "add", "-A")
        _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"c{i}")
    second = _run(repo, "rev-parse", "HEAD~1")
    calls = []
    real = gitref._git
    monkeypatch.setattr(gitref, "_git", lambda c, *a: calls.append(a[0]) or real(c, *a))
    provs = [{"sha": s, "dirty": False} for s in (first, second, first, second, first)]
    head = gitref.head_sha(cfg)
    assert [gitref.check_state(cfg, p, head) for p in provs] == \
        [("behind", 2), ("behind", 1), ("behind", 2), ("behind", 1), ("behind", 2)]
    assert calls == ["rev-parse", "rev-list", "rev-list"], calls
    calls.clear()
    assert gitref.check_state(cfg, provs[0], gitref.head_sha(cfg)) == ("behind", 2)
    assert calls == ["rev-parse"], calls


def test_a_catalog_miss_says_when_the_path_is_on_the_default_branch(repo, capsys):
    """A catalog runs in the checkout you are in, so a row about a file only
    the default branch holds missed the catalog and was taken as typed, with
    only the generic note — indistinguishable from a typo (2026-09-28).

    The other two shapes stay quiet, and they are why the probe tests the
    worktree too: a path that IS here but that a FILTERING catalog
    (`git ls-files '*.py'`) leaves out is not missing from this worktree, and
    a name on no branch at all is an ordinary miss."""
    base = _run(repo, "rev-parse", "HEAD")
    (repo / "only_main.py").write_text("x")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "main-only")
    _run(repo, "checkout", "-q", "-b", "wip", base)
    assert not (repo / "only_main.py").exists()

    cfg = Config(project_root=repo, catalogs={"file": "true"})
    assert gitref.only_on_default_branch(cfg, "only_main.py") == "main"
    assert gitref.only_on_default_branch(cfg, "f0") is None, "in this worktree"
    assert gitref.only_on_default_branch(cfg, "nowhere.py") is None, "on no branch"

    catalog.match(cfg, "file", "only_main.py", ["f0", "f1"])
    err = capsys.readouterr().err
    assert "taken as typed; it is on main, not in this worktree" in err, err
    catalog.match(cfg, "file", "nowhere.py", ["f0", "f1"])
    err = capsys.readouterr().err
    assert "taken as typed\n" in err and "worktree" not in err, err


def test_the_default_branch_is_listed_once_a_tip(repo, monkeypatch):
    """A GUI card asked `cat-file -e` once for each target that is no file in
    this worktree, and an item's title or a host name never is: most of a
    page's build (2026-11-17). The answers come from one listing of the
    branch's tip and match cat-file's, a directory's and a submodule's too."""
    base = _run(repo, "rev-parse", "HEAD")
    (repo / "d").mkdir()
    (repo / "d" / "x.py").write_text("x")
    (repo / "only_main.py").write_text("x")
    _run(repo, "add", "-A")
    _run(repo, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "main-only")
    _run(repo, "checkout", "-q", "-b", "wip", base)

    cfg = Config(project_root=repo)
    names = ["only_main.py", "./only_main.py", "only_main.py/", "d", "d/", "d/x.py",
             "d/../only_main.py", "sub", "f0", "nowhere.py", "an item's title"]
    want = {n: None if (repo / n).exists() or subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", f"main:{n}"],
                capture_output=True).returncode else "main" for n in names}
    assert [n for n in names if want[n]] == ["only_main.py", "./only_main.py", "d", "d/", "d/x.py"]
    asked, real = [], gitref._run
    monkeypatch.setattr(gitref, "_run", lambda root, args, *a: asked.append(args[0]) or real(root, args, *a))
    with gitref.heads_once():
        assert {n: gitref.only_on_default_branch(cfg, n) for n in names} == want
    assert asked == ["rev-parse", "ls-tree"], asked

    asked.clear()
    assert gitref.only_on_default_branch(cfg, "only_main.py") == "main"
    assert asked == ["rev-parse"], "the same tip, listed once"
    m = repo.parent / "m"
    _run(repo, "worktree", "add", "-q", str(m), "main")
    (m / "later.py").write_text("x")
    _run(m, "add", "-A")
    _run(m, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "later")
    asked.clear()
    assert gitref.only_on_default_branch(cfg, "later.py") == "main"
    assert asked == ["rev-parse", "ls-tree"], "a new tip, listed again"

    asked.clear()
    assert gitref.only_on_default_branch(Config(project_root=repo, default_branch="gone"),
                                         "later.py") is None
    assert asked == ["rev-parse"], "no such branch: nothing to list"

    def ls_tree_fails(root, args, *a):
        asked.append(args[0])
        return subprocess.CompletedProcess(args, 128, "", "") if args[0] == "ls-tree" \
            else real(root, args, *a)
    monkeypatch.setattr(gitref, "_BRANCH_PATHS", {})
    monkeypatch.setattr(gitref, "_run", ls_tree_fails)
    asked.clear()
    assert gitref.only_on_default_branch(cfg, "later.py") is None
    monkeypatch.setattr(gitref, "_run", lambda root, args, *a: asked.append(args[0]) or real(root, args, *a))
    assert gitref.only_on_default_branch(cfg, "later.py") == "main"
    assert asked == ["rev-parse", "ls-tree"] * 2, "a failed listing is not kept"


def test_a_catalog_miss_names_the_worktree_that_holds_the_path(repo, capsys, monkeypatch):
    """A catalog lists the checkout you stand in, so `file:spec.md`,
    committed only in a linked `feat` worktree, read as a typo from the main
    checkout (2026-10-13). The note names that worktree from the cwd, and its
    branch; from the linked one, a file only the main checkout holds."""
    wt = repo.parent / "app-feat"
    _run(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
    (wt / "spec.md").write_text("x")
    _run(wt, "add", "-A")
    _run(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "spec")
    monkeypatch.chdir(repo)
    catalog.match(Config(project_root=repo, catalogs={"file": "true"}), "file", "spec.md", ["f0"])
    assert "taken as typed; it is in ../app-feat (feat)\n" in capsys.readouterr().err
    (repo / "draft.md").write_text("x")             # untracked: on no branch
    monkeypatch.chdir(wt)
    cfg = Config(project_root=repo, work_root=wt, catalogs={"file": "true"})
    catalog.match(cfg, "file", "draft.md", ["f0"])
    assert "taken as typed; it is in ../p (main)\n" in capsys.readouterr().err
    catalog.match(cfg, "file", "nowhere.md", ["f0"])
    assert "taken as typed\n" in capsys.readouterr().err


def test_a_catalog_miss_says_when_the_path_is_a_gitignored_file_here(repo, capsys):
    """`git ls-files --others --exclude-standard` drops an ignored file, so a
    task on a gitignored CLAUDE.md got the typo's note, and the agent spent a
    sentence of its report explaining it (2026-10-12).

    Both halves are probed: an ignored pattern with no file behind it is an
    ordinary miss, and a file a filtering catalog leaves out is not ignored."""
    (repo / ".gitignore").write_text("CLAUDE.md\n*.log\n")
    (repo / "CLAUDE.md").write_text("x")
    cfg = Config(project_root=repo, catalogs={"file": "true"})

    catalog.match(cfg, "file", "CLAUDE.md", ["f1"])
    err = capsys.readouterr().err
    assert "taken as typed; it is a gitignored file in this worktree" in err, err
    for plain in ("absent.log", "f0"):
        catalog.match(cfg, "file", plain, ["f1"])
        err = capsys.readouterr().err
        assert "taken as typed\n" in err and "gitignored" not in err, (plain, err)


def test_provenance_is_stamped_only_for_verdict_kinds(repo):
    cfg = Config(project_root=repo)
    assert gitref.provenance_stamp(cfg, K.Kind()) is None
    assert gitref.provenance_stamp(cfg, K.Kind(status=True)) is None
    assert gitref.provenance_stamp(cfg, K.Kind(status=True, verdict=True))["sha"]


def test_a_head_stamp_carries_its_commits_author_date_subject_and_tree(repo):
    """A rewrite keeps a commit's author date and subject, and they find its
    successor. Read from git, they are gone once git prunes the old commit,
    so the stamp keeps them, and the tree for the same-tree test. HEAD's
    author date differs from its committer date, as after a rebase."""
    (repo / "f0").write_text("z")
    _env_git(repo, {"GIT_AUTHOR_DATE": "1700000000 +0000"}, "commit", "-qam", "c2")
    p = gitref.provenance_stamp(Config(project_root=repo), K.DEFAULT_KINDS["check"])
    assert p["author_date"] == "1700000000 +0000" \
        == _run(repo, "show", "-s", "--format=%ad", "--date=raw", "HEAD")
    assert p["subject"] == "c2"
    assert p["tree"] == _run(repo, "rev-parse", "HEAD^{tree}")


def test_provenance_override_runs_in_project_root(repo):
    """The override runs with cwd=project_root: a relative-path read only
    resolves if the command's cwd is set correctly."""
    (repo / "marker.json").write_text('{"sha": "deadbeef", "dirty": false}')
    cfg = Config(project_root=repo, provenance_command="cat marker.json")
    assert gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"]) == {"sha": "deadbeef", "dirty": False}


@pytest.mark.parametrize("printed", ["not-json", "", "[]", '"a string"'])
def test_a_provenance_override_that_prints_no_object_refuses(repo, printed):
    """Output that was not JSON stamped `provenance: null` at exit 0, and the
    row read `unverifiable` for good; a JSON non-object was stored as-is. An
    object with no "sha" is a project's own schema (design spec): kept."""
    cfg = Config(project_root=repo, provenance_command=f"echo '{printed}'")
    with pytest.raises(ValueError, match=r"provenance command .* printed .*not a JSON object"):
        gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    cfg = Config(project_root=repo, provenance_command="""echo '{"schema": 7}'""")
    assert gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"]) == {"schema": 7}


def test_a_provenance_override_that_fails_refuses_whatever_it_printed(repo):
    """A command that printed a stamp and then exited 1 stamped the row at
    exit 0: a catalog's exit status is checked first, this one's was not
    (2026-10-09 review)."""
    cfg = Config(project_root=repo,
                 provenance_command="""echo '{"sha": "x"}'; echo broke >&2; exit 1""")
    with pytest.raises(ValueError, match=r"provenance command .* exited 1: broke"):
        gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])


def test_provenance_override_timeout_raises_catalog_error(repo):
    """Proves the override is routed through catalog.run_configured and not a
    bare subprocess.run: a bare subprocess.run on the override has no
    timeout at all, so it would hang for the full 5s and never raise;
    run_configured's bounded timeout is what turns the hang into
    CatalogError."""
    cfg = Config(project_root=repo, provenance_command="sleep 5", command_timeout=1)
    with pytest.raises(catalog.CatalogError):
        gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])


def test_branch_commits_returns_commits_since_default_branch(repo):
    cfg = Config(project_root=repo, default_branch="main")
    _run(repo, "checkout", "-q", "-b", "topic")
    (repo / "topic_file").write_text("z")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "topic1")
    topic_head = _run(repo, "rev-parse", "HEAD")
    assert gitref.branch_commits(cfg, "topic") == {topic_head}


@pytest.mark.parametrize("ref, base", [("no-such-ref", "main"), ("topic", "master")])
def test_branch_commits_refuses_a_ref_git_cannot_read(repo, ref, base):
    """A failed rev-list returned an empty set, so `context --branch
    no-such-ref`, or any branch in a repo whose default is not the
    configured `main`, read `0 notes` at exit 0 (doc claims audit,
    2026-09-27). The error names the range and where the base comes from."""
    _run(repo, "branch", "topic")
    cfg = Config(project_root=repo, default_branch=base)
    with pytest.raises(ValueError, match=rf"git cannot list {base}\.\.{ref}: .*--since"):
        gitref.branch_commits(cfg, ref)
    assert gitref.branch_commits(cfg, "topic", since="topic") == set(), "a real empty range"


def test_subjects_maps_sha_to_subject_line(repo):
    cfg = Config(project_root=repo)
    head = _run(repo, "rev-parse", "HEAD")
    assert gitref.subjects(cfg, [head]) == {head: "c1"}


def test_subjects_batch_with_one_missing_sha_still_resolves_the_valid_ones(repo):
    """A batch with one unresolvable sha (rebased away, squashed, shallow
    clone) must not blank the subjects of the other, valid shas in the same
    call — `git log --no-walk` without --ignore-missing exits 128 with EMPTY
    stdout on a batch containing any bad sha, which would silently return {}
    for the whole batch."""
    cfg = Config(project_root=repo)
    head = _run(repo, "rev-parse", "HEAD")
    parent = _run(repo, "rev-parse", "HEAD~1")
    bogus = "0" * 40
    result = gitref.subjects(cfg, [head, bogus, parent])
    assert result == {head: "c1", parent: "c0"}


def test_subjects_never_reads_a_stored_name_as_an_option(repo, tmp_path):
    """A commit target is stored as typed when git does not know it, and
    `--output=PATH` among the shas made every `list` write the log there."""
    cfg = Config(project_root=repo)
    head = _run(repo, "rev-parse", "HEAD")
    planted = tmp_path / "planted"
    assert gitref.subjects(cfg, [f"--output={planted}", head]) == {head: "c1"}
    assert not planted.exists()


def test_subjects_asks_git_in_batches_and_finds_every_sha(repo, monkeypatch):
    """A Windows command line holds at most 32,767 characters: 800 shas
    raised WinError 206 there (2026-10-16). Each batch keeps
    --ignore-missing, and a set, as `list` passes, is taken."""
    cfg = Config(project_root=repo)
    for i in range(3):
        (repo / f"g{i}").write_text("y")
        _run(repo, "add", "-A")
        _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"g{i}")
    shas = _run(repo, "rev-list", "HEAD").split()
    calls, real = [], gitref._git
    monkeypatch.setattr(gitref, "_git", lambda *a, **k: calls.append(a) or real(*a, **k))
    monkeypatch.setattr(gitref, "SHA_BATCH", 2)
    got = gitref.subjects(cfg, {*shas, "0" * 40})
    assert set(got) == set(shas)
    assert [len(a) - a.index("--end-of-options") - 1 for a in calls] == [2, 2, 2]


def test_a_list_that_grows_with_the_store_stays_off_the_command_line(repo, monkeypatch):
    """A Windows command line holds at most 32,767 characters, and a store's
    paths past that raised WinError 206 there (2026-10-16). hash-object
    and the file history read their paths on stdin; rev-list, which drops
    --ignore-missing for revisions on stdin, asks in batches. A name that
    opens with a quote is hashed as itself (not on Windows, which refuses it)."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    names = ["alpha.txt", "beta.txt"] + ([] if os.name == "nt" else ['"q" gamma.txt'])
    for n in names:
        (repo / n).write_text("v0")
    _run(repo, "add", "-A")
    _commit_at(repo, "v0", "2030-01-01T00:00:00+00:00")
    rows = [_file_row(cfg, n, f"2030-01-02T00:00:0{i}+00:00") for i, n in enumerate(names)]
    for n in names:
        (repo / n).write_text("v1")
    _commit_at(repo, "v1", "2030-01-03T00:00:00+00:00")
    _run(repo, "checkout", "-q", "-b", "side")
    for i in range(5):
        (repo / "alpha.txt").write_text(f"side {i}")
        _commit_at(repo, f"side {i}", "2030-01-04T00:00:00+00:00")
    side = _run(repo, "rev-list", "main..side").split()
    _run(repo, "checkout", "-q", "main")
    calls, real = [], gitref._git
    monkeypatch.setattr(gitref, "_git", lambda *a, **kw: calls.append(a[1:]) or real(*a, **kw))
    monkeypatch.setattr(gitref, "SHA_BATCH", 2)
    assert gitref.target_blobs(cfg, "file", names) == \
        {n: _run(repo, "hash-object", "--", n) for n in names}
    assert gitref.commits_since(cfg, rows) == {r.id: 1 for r in rows}
    assert gitref.unmerged(cfg, [*side, "0" * 40]) == {s: "side" for s in side}
    asked = [a for a in calls if a[0] in ("hash-object", "log")]
    assert asked and not [a for a in asked if any(n in arg for arg in a for n in names)], asked
    assert [sum(bool(gitref._HEX.fullmatch(x)) for x in a) for a in calls
            if a[0] == "rev-list"] == [2, 2, 2]


def test_recent_lists_the_newest_commits_on_head_newest_first(repo):
    """The fixture's two commits share a second, so a sort either way kept
    git's order: the third is a minute on."""
    cfg = Config(project_root=repo)
    head, parent = _run(repo, "rev-parse", "HEAD"), _run(repo, "rev-parse", "HEAD~1")
    (repo / "f0").write_text("y")
    _commit_at(repo, "c2", _later(repo)["GIT_COMMITTER_DATE"])
    tip = _run(repo, "rev-parse", "HEAD")
    assert gitref.recent(cfg, 1) == {tip: "c2"}
    assert list(gitref.recent(cfg, 30).items()) == [(tip, "c2"), (head, "c1"), (parent, "c0")]


def test_recent_is_empty_where_git_has_no_commits(tmp_path):
    """Outside any repo, and on an unborn HEAD: no error, no commits."""
    assert gitref.recent(Config(project_root=None), 5) == {}
    subprocess.run(["git", "init", "-q", str(tmp_path / "e")], check=True)
    assert gitref.recent(Config(project_root=tmp_path / "e"), 5) == {}


def test_uncommitted_counts_appended_rows_exactly(tmp_path):
    """`git status --porcelain` cannot do this: 200 appended notes are still
    one changed path."""
    from symbion import store
    store.ensure_store(tmp_path)
    store.add(tmp_path, kind="note", target={"type": "project", "name": None}, body="committed")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-q", "-m", "base"], check=True)
    for i in range(3):
        store.add(tmp_path, kind="note", target={"type": "project", "name": None})
    assert gitref.uncommitted(tmp_path) == (3, False)


def test_uncommitted_is_zero_on_a_clean_store(tmp_path):
    """The direction that catches a probe stuck saying 'dirty', or reading
    every row as pending: a committed row is there."""
    from symbion import store
    store.ensure_store(tmp_path)
    store.add(tmp_path, kind="note", target={"type": "project", "name": None}, body="committed")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t",
                    "-c", "user.email=t@t", "commit", "-q", "-m", "base"], check=True)
    assert gitref.uncommitted(tmp_path) == (0, False)


def test_the_reads_never_rewrite_an_index(tmp_path, repo):
    """A porcelain `git diff` or `git status` rewrites the index, under
    index.lock, when a tracked file's stat data is stale, and a `git add`
    beside it refuses: a `symbion commit` failed so while the GUI polled
    (2026-10-16). In a scratch repo, 4 of 400 adds refused beside a
    `git diff --numstat` loop, 0 beside plumbing. `--no-optional-locks`
    stops `status`, not `diff`."""
    from symbion import cli, store
    s = tmp_path / "s"
    store.ensure_store(s)
    (s / "docs").mkdir(exist_ok=True)
    (s / "docs" / "x.md").write_text("x\n")
    _run(s, "add", "-A")
    _run(s, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    for r in (s, repo):
        for f in [*r.iterdir(), s / "docs" / "x.md"]:
            if f.is_file():
                os.utime(f, (0, 0))          # stale stat data, the same bytes
    before = {r: os.stat(r / ".git" / "index") for r in (s, repo)}
    assert store.pending_rows(s) == []
    assert gitref.uncommitted(s) == (0, False)
    assert cli._ignored_paths(s, "archive") == []
    assert gitref._dirty_paths(Config(project_root=repo)) == []
    assert gitref.diff_text(Config(project_root=repo), "HEAD~1", "--", "f0") == ""
    assert gitref.store_changes(s) == ([], set())
    for r, st in before.items():
        now = os.stat(r / ".git" / "index")
        assert (now.st_ino, now.st_mtime_ns) == (st.st_ino, st.st_mtime_ns), r.name


def test_store_changes_lists_deletions_both_rename_halves_and_untracked_files(tmp_path):
    """`commit --take` checks a PATH against this list. A rename's old name
    went unlisted by `git diff --name-only`, and taking the new name alone
    committed a copy (2026-12-09)."""
    from symbion import store
    s = tmp_path / "s"
    store.ensure_store(s)
    for name in ("a.md", "c.md", "sub/b.md"):
        (s / name).parent.mkdir(exist_ok=True)
        (s / name).write_text("v1\n")
    _run(s, "add", "-A")
    _run(s, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
    assert gitref.store_changes(s) == ([], set())
    _run(s, "mv", "a.md", "a2.md")
    (s / "c.md").unlink()
    (s / "sub" / "b.md").write_text("v2\n")
    (s / "dir").mkdir()
    (s / "dir" / "n e w.md").write_text("new\n")
    assert gitref.store_changes(s) == (
        ["a.md", "a2.md", "c.md", "dir/n e w.md", "sub/b.md"], {"dir/n e w.md"})


def test_the_registry_reads_changed_staged_or_new_with_rows(tmp_path):
    """arcs.jsonl is rewritten in place, so its flag is a boolean: changed in
    the work tree, staged, or untracked and not empty. Every other test read
    it False."""
    from symbion import store
    store.ensure_store(tmp_path)
    arcs = tmp_path / store.ARCS_FILE
    commit = ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m")
    _run(tmp_path, "add", "-A")
    _run(tmp_path, *commit, "base")
    seen = [gitref.uncommitted(tmp_path)[1]]
    arcs.write_text('{"id": "a"}\n')
    seen.append(gitref.uncommitted(tmp_path)[1])            # changed
    _run(tmp_path, "add", "-A")
    seen.append(gitref.uncommitted(tmp_path)[1])            # staged
    _run(tmp_path, *commit, "arc")
    seen.append(gitref.uncommitted(tmp_path)[1])            # committed
    _run(tmp_path, "rm", "-q", "--cached", store.ARCS_FILE)
    _run(tmp_path, *commit, "untrack")
    seen.append(gitref.uncommitted(tmp_path)[1])            # untracked, a row in it
    arcs.write_text("")
    seen.append(gitref.uncommitted(tmp_path)[1])            # untracked, empty
    assert seen == [False, True, True, False, True, False]


def test_a_stash_is_not_an_unpushed_commit(tmp_path):
    """`--all` counts refs/stash: one stash read as 2 unpushed, and the GUI's
    push button stayed after every push, which sent nothing."""
    from symbion import store
    store.ensure_store(tmp_path)
    bare = tmp_path / "origin.git"
    git = lambda *a, cwd=tmp_path: subprocess.run(                     # noqa: E731
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True)
    git("init", "-q", "--bare", str(bare))
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("remote", "add", "origin", str(bare))
    git("push", "-q", "origin", "HEAD")
    store.add(tmp_path, kind="note", target={"type": "project", "name": None})
    git("stash", "-q")
    assert gitref.unpushed(tmp_path) == 0


def test_uncommitted_counts_untracked_notes_file(tmp_path):
    """Before any commit exists, notes.jsonl is untracked — `git diff`
    ignores untracked files entirely, so the count must come from the whole
    line count, not the numstat diff."""
    from symbion import store
    store.ensure_store(tmp_path)
    for i in range(3):
        store.add(tmp_path, kind="note", target={"type": "project", "name": None})
    assert gitref.uncommitted(tmp_path) == (3, False)


# ---- linked worktree: HEAD/branch/dirty are per-worktree, project_root isn't ----
#
# Every fixture above creates a plain repo where the current worktree IS the
# main worktree, so project_root and "the checkout HEAD actually belongs to"
# are the same path and this class of bug is invisible to them. These add a
# SECOND, linked worktree with a commit and a dirty file the main checkout
# does not have, so project_root (still correctly the main checkout) and the
# root that ref/state resolution needs (the linked checkout) provably differ.
#
# Measured 2026-09-04 from a real linked worktree of this repo: `symbion add
# --kind check --type commit --name HEAD` stored the MAIN checkout's HEAD
# while the linked worktree's actual HEAD differed.

@pytest.fixture
def linked(repo):
    """A linked worktree of `repo`, branched off HEAD, carrying one commit
    `repo` does not have."""
    wt = repo.parent / "wt1"
    _run(repo, "worktree", "add", "-q", "-b", "topic", str(wt), "HEAD")
    (wt / "topic_only").write_text("z")
    _run(wt, "add", "-A")
    _run(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "topic-commit")
    return wt


def test_canonical_commit_resolves_head_in_the_current_worktree_not_main(repo, linked):
    """HEAD is per-worktree. gitref must resolve it against the worktree the
    caller is actually in, not the main checkout that `project_root`
    (correctly) always names."""
    main_head = _run(repo, "rev-parse", "HEAD")
    linked_head = _run(linked, "rev-parse", "HEAD")
    assert linked_head != main_head, "fixture must diverge, or this proves nothing"
    cfg = Config(project_root=repo, work_root=linked)
    assert gitref.canonical_commit(cfg, "HEAD") == linked_head


def test_provenance_stamp_records_the_current_worktrees_sha_and_dirtiness(repo, linked):
    """`dirty` is the single worst field to get wrong here: a stamp reading
    `dirty: false` while the actual tree is dirty vouches for a verification
    that never happened. Dirtying only the linked worktree and asserting the
    main checkout stays clean proves the flag was read from the linked tree,
    not a shared/global one."""
    linked_head = _run(linked, "rev-parse", "HEAD")
    cfg = Config(project_root=repo, work_root=linked)
    prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert prov["sha"] == linked_head
    assert prov["dirty"] is False

    (linked / "scratch").write_text("uncommitted")
    dirty_prov = gitref.provenance_stamp(cfg, K.DEFAULT_KINDS["check"])
    assert dirty_prov["dirty"] is True
    assert _run(repo, "status", "--porcelain") == "", \
        "main checkout must stay clean -- otherwise this isn't testing the linked tree"


def test_store_path_still_derives_from_the_main_worktree(repo, linked, monkeypatch):
    """This must not regress: the store is a sibling of the MAIN checkout
    even when resolved from inside a linked worktree. This is what stops the
    work_root fix from breaking the thing it's built on top of."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    root = config.project_root(cwd=linked)
    assert root == repo
    assert config.store_dir(root) == repo.parent / f"{repo.name}-notes"


# ---- commits_since: has a row's file changed since the row saw it ----
def _commit_at(repo, msg, when, *extra):
    env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-am", msg, *extra],
                   env={**os.environ, **env}, check=True, capture_output=True)


def _file_row(cfg, name, created_at, stamp=True):
    from symbion import store
    blob = gitref.target_blob(cfg, "file", name) if stamp else None
    return store.Note(id=f"r-{created_at}", kind="note", created_at=created_at, author="t",
                      body="", target=store.Target(type="file", name=name), target_blob=blob)


def _since(cfg, row):
    return gitref.commits_since(cfg, [row])[row.id]


def test_target_blob_is_the_blob_git_would_commit_and_only_for_a_file_here(repo):
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files", "host": "true"})
    (repo / "f0").write_text("edited")
    assert gitref.target_blob(cfg, "file", "f0") == _run(repo, "hash-object", "f0")
    assert gitref.target_blob(cfg, "item", "f0") is None, "an item is no path"
    assert gitref.target_blob(cfg, "file", "gone.py") is None
    assert gitref.target_blob(cfg, "host", "/etc/hosts") is None, "outside the checkout"


def test_the_commit_that_carries_what_the_row_saw_is_not_counted(repo):
    """The row is written over an uncommitted edit. By date, the commit that
    carries that edit counts against the row; anchored on the stamped
    content, it is the row's own starting point."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    (repo / "f0").write_text("edited")
    row = _file_row(cfg, "f0", "2030-01-04T00:00:00+00:00")
    _commit_at(repo, "carries the edit", "2030-01-05T00:00:00+00:00")
    assert _since(cfg, row) == 0
    (repo / "f0").write_text("later")
    _commit_at(repo, "later", "2030-01-06T00:00:00+00:00")
    assert _since(cfg, row) == 1


def test_a_merged_commit_dated_before_the_row_counts_and_the_merge_does_not(repo):
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    (repo / "f0").write_text("a\nb\nc\nd\ne\n")
    _commit_at(repo, "base", "2030-01-01T00:00:00+00:00")
    _run(repo, "checkout", "-q", "-b", "side")
    (repo / "f0").write_text("a\nb\nc\nd\nE\n")
    _commit_at(repo, "side", "2030-01-02T00:00:00+00:00")
    _run(repo, "checkout", "-q", "main")
    row = _file_row(cfg, "f0", "2030-01-03T00:00:00+00:00")
    (repo / "f0").write_text("A\nb\nc\nd\ne\n")   # both sides change f0, so the merge's
    _commit_at(repo, "main", "2030-01-03T12:00:00+00:00")   # file matches neither parent
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "merge", "-q", "--no-ff", "--no-edit", "side"], check=True,
                   capture_output=True, env={**os.environ,
                                             "GIT_COMMITTER_DATE": "2030-01-04T00:00:00+00:00"})
    assert _since(cfg, row) == 2, "main's commit and side's; by date, side's is before the entry"
    # git's answers are kept per HEAD (gitref._HISTORY): a new one asks again
    (repo / "f0").write_text("A\nb\nc\nd\nE\nf\n")
    _commit_at(repo, "after the merge", "2030-01-05T00:00:00+00:00")
    assert _since(cfg, row) == 3


def test_without_a_commit_holding_the_stamp_the_count_falls_back_to_dates(repo):
    """An unstamped row (written before stamping), and a stamped one whose
    content was edited again before any commit took it."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    (repo / "f0").write_text("seen")
    stamped = _file_row(cfg, "f0", "2030-01-03T00:00:00+00:00")
    unstamped = _file_row(cfg, "f0", "2030-01-03T00:00:00+00:00", stamp=False)
    (repo / "f0").write_text("edited again")
    _commit_at(repo, "after", "2030-01-04T00:00:00+00:00")
    assert _since(cfg, stamped) == 1
    assert _since(cfg, unstamped) == 1
    (repo / "f0").write_text("and again")         # a new HEAD is a new walk
    _commit_at(repo, "after that", "2030-01-05T00:00:00+00:00")
    assert _since(cfg, stamped) == 2
    assert _since(cfg, unstamped) == 2
    assert _since(cfg, _file_row(cfg, "f1", "2030-01-03T00:00:00+00:00", stamp=False)) == 0


def test_a_history_walk_past_its_timeout_reads_as_no_count(repo, monkeypatch):
    """The session hook counts each gotcha file's commits with no limit: a
    300k-commit history took 45.7 s, past Claude Code's 10 s for a hook
    (audit 2026-10-28). With a timeout, a walk that runs past it gives no
    count, and the hook drops that clause."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    row = _file_row(cfg, "f0", "2030-01-04T00:00:00+00:00")
    (repo / "f0").write_text("later")
    _commit_at(repo, "later", "2030-01-06T00:00:00+00:00")
    gitref._HISTORY.clear()
    asked = []

    def slow(argv, timeout, input=None):
        asked.append(timeout)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(gitref, "run_timed", slow)
    assert gitref.commits_since(cfg, [row], timeout=0.5) == {row.id: None}
    assert asked == [0.5]
    assert _since(cfg, row) == 1, "no timeout: the walk as before"


def test_commits_since_is_none_where_the_target_is_no_file_here(repo):
    from symbion import store
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    item = store.Note(id="i", kind="note", created_at="2030-01-01T00:00:00+00:00",
                      author="t", body="", target=store.Target(type="item", name="f0"))
    gone = _file_row(cfg, "gone.py", "2030-01-01T00:00:00+00:00")
    assert gitref.commits_since(cfg, [item, gone]) == {"i": None, gone.id: None}


def test_a_row_written_on_a_branch_counts_mains_commits_once_merged(repo):
    """The row is written on a side branch, and read on main after the merge.
    Its anchor and main's commit are on two lines: which one a log lists
    first says nothing about ancestry, so the count must not come from order."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    (repo / "f0").write_text("a\nb\nc\nd\ne\n")
    _commit_at(repo, "base", "2030-01-01T00:00:00+00:00")
    _run(repo, "checkout", "-q", "-b", "side")
    (repo / "f0").write_text("a\nb\nc\nd\nE\n")
    _commit_at(repo, "side", "2030-01-03T00:00:00+00:00")
    row = _file_row(cfg, "f0", "2030-01-03T01:00:00+00:00")
    _run(repo, "checkout", "-q", "main")
    (repo / "f0").write_text("A\nb\nc\nd\ne\n")
    _commit_at(repo, "main", "2030-01-02T00:00:00+00:00")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "merge", "-q", "--no-ff", "--no-edit", "side"], check=True,
                   capture_output=True, env={**os.environ,
                                             "GIT_COMMITTER_DATE": "2030-01-04T00:00:00+00:00"})
    assert _since(cfg, row) == 1, "main's commit; side's is the anchor"


def test_a_linear_history_counts_without_a_rev_list(repo, monkeypatch):
    """Each stamped row's anchor took a `rev-list`: a page of rows on busy
    files paid one git call per row. With no merge above the anchor, the
    walk's own order is the answer."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    row = _file_row(cfg, "f0", "2030-01-01T00:00:00+00:00")
    for i in range(3):
        (repo / "f0").write_text(f"v{i}")
        _commit_at(repo, f"v{i}", f"2030-01-0{i + 2}T00:00:00+00:00")
    seen = []
    real = gitref._git
    monkeypatch.setattr(gitref, "_git", lambda cfg, *a, **k: seen.append(a[0]) or real(cfg, *a, **k))
    assert _since(cfg, row) == 3
    assert "rev-list" not in seen, seen


def test_an_ancestor_dated_after_the_anchor_is_not_counted(repo):
    """Committer dates need not follow ancestry (a skewed clock, a rebase):
    here a merged branch's commit is dated after the row, yet is an ancestor
    of the commit the row saw. By date it counts; by ancestry it does not."""
    cfg = Config(project_root=repo, catalogs={"file": "git ls-files"})
    (repo / "f0").write_text("a\nb\nc\nd\ne\n")
    _commit_at(repo, "base", "2030-01-01T00:00:00+00:00")
    _run(repo, "checkout", "-q", "-b", "side")
    (repo / "f0").write_text("a\nb\nc\nd\nE\n")
    _commit_at(repo, "skewed", "2030-01-10T00:00:00+00:00")
    _run(repo, "checkout", "-q", "main")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "merge", "-q", "--no-ff", "--no-edit", "side"], check=True,
                   capture_output=True, env={**os.environ,
                                             "GIT_COMMITTER_DATE": "2030-01-02T00:00:00+00:00"})
    (repo / "f0").write_text("A\nb\nc\nd\nE\n")
    _commit_at(repo, "seen", "2030-01-03T00:00:00+00:00")
    row = _file_row(cfg, "f0", "2030-01-03T12:00:00+00:00")
    (repo / "f0").write_text("A\nB\nc\nd\nE\n")
    _commit_at(repo, "after", "2030-01-04T00:00:00+00:00")
    assert _since(cfg, row) == 1, "only `after`"


def test_a_read_only_serve_asks_git_each_question_once(repo, monkeypatch):
    """The public demo serves a frozen snapshot from a slow box. A page there
    asked git about 60 questions a render, 59 distinct over 5 renders, and took
    5 s; answered once a process, 2 s (2026-10-22). Read-only, each distinct
    question runs once; otherwise every time."""
    cfg = Config(project_root=repo)
    gitref._asked.cache_clear()
    runs, real = [], subprocess.run
    monkeypatch.setattr(gitref.subprocess, "run",
                        lambda *a, **k: runs.append(a[0]) or real(*a, **k))
    for _ in range(2):
        gitref._git(cfg, "rev-parse", "HEAD")
    assert len(runs) == 2
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    heads = [gitref._git(cfg, "rev-parse", "HEAD") for _ in range(2)]
    gitref._git(cfg, "rev-parse", "--short", "HEAD")              # another question
    assert len(runs) == 4
    assert heads[0].returncode == 0 and heads[0].stdout == heads[1].stdout


def test_a_read_only_serve_keeps_a_bounded_number_of_answers(repo, monkeypatch):
    """Each distinct name a demo visitor typed at `/object` kept its git
    answers for the process's life (audit 2026-11-02). Past the cap the least
    recently asked goes first: the first question runs again, a recent one
    does not."""
    cfg = Config(project_root=repo)
    gitref._asked.cache_clear()
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    runs = []
    monkeypatch.setattr(gitref.subprocess, "run",
                        lambda a, **k: runs.append(a) or subprocess.CompletedProcess(a, 0, "", ""))
    gitref._git(cfg, "rev-parse", "first")
    for i in range(5000):
        gitref._git(cfg, "rev-parse", f"q{i}")
    gitref._git(cfg, "rev-parse", "q4999")
    gitref._git(cfg, "rev-parse", "first")
    assert len(runs) == 5002
    gitref._asked.cache_clear()


def test_doc_files_are_the_tracked_and_new_not_ignored_and_read_only_the_tracked(
        repo, monkeypatch):
    """The Docs page lists them, by their endings in any case. The public
    demo shows only what git tracks: the leak scan read those."""
    cfg = Config(project_root=repo)
    gitref._asked.cache_clear()
    (repo / "sub").mkdir()
    for name in ("README.md", "sub/Guide.MD", "secret.md", "notes.txt"):
        (repo / name).write_text("x\n")
    (repo / ".gitignore").write_text("secret.md\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    assert sorted(gitref.doc_files(cfg)) == ["README.md", "sub/Guide.MD"]
    assert sorted(gitref.doc_files(cfg, ("md", "txt"))) == ["README.md", "notes.txt",
                                                            "sub/Guide.MD"]
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    assert gitref.doc_files(cfg) == ["README.md"]
    assert gitref.doc_files(repo / "nowhere") == []
