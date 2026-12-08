import os
import re
import subprocess
from pathlib import Path
import pytest
from symbion import catalog, config


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "myproj"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    (r / "f.txt").write_text("x")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init")
    return r


def test_project_root_is_the_checkout(repo):
    assert config.project_root(cwd=repo) == repo


def test_project_root_from_worktree_is_the_main_checkout(repo, tmp_path):
    wt = tmp_path / "myproj-wt1"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    # The whole point: a worktree must NOT get its own store.
    assert config.project_root(cwd=wt) == repo


def test_work_root_is_the_checkout(repo):
    assert config.work_root(cwd=repo) == repo


def test_work_root_from_worktree_is_the_worktree_itself(repo, tmp_path):
    """The opposite of project_root: HEAD/branch/dirty are per-worktree, so
    the root used to resolve them must be the CURRENT checkout, not the
    main one."""
    wt = tmp_path / "myproj-wt1"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    assert config.work_root(cwd=wt) == wt
    assert config.work_root(cwd=wt) != config.project_root(cwd=wt)


def test_store_dir_is_a_sibling_named_after_the_project(repo, monkeypatch):
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    assert config.store_dir(repo) == repo.parent / "myproj-notes"


def test_load_with_no_config_file_returns_defaults(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    cfg = config.load(store, project_root=repo)
    assert cfg.catalogs == {"doc": catalog.DOC_CATALOG}   # built in
    assert cfg.default_branch == "main"
    assert cfg.provenance_command is None
    assert cfg.command_timeout == 30
    # The store is recorded on the Config so run_configured can hand a
    # nested symbion the same one; nothing else knows it.
    assert cfg.store == store.resolve()


def test_load_reads_catalogs_and_renames(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(
        '[catalogs]\nfile = "git ls-files"\n\n[renames]\nfile = "git"\n')
    cfg = config.load(store, project_root=repo)
    assert cfg.catalogs == {"file": "git ls-files", "doc": catalog.DOC_CATALOG}
    assert cfg.renames == {"file": "git"}


def test_load_reads_command_timeout(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text("command_timeout = 5\n")
    cfg = config.load(store, project_root=repo)
    assert cfg.command_timeout == 5
    # Under a second is a timeout too: `<= 1` in place of `<= 0` passed (2026-11-19).
    (store / "symbion.toml").write_text("command_timeout = 0.5\n")
    assert config.load(store, project_root=repo).command_timeout == 0.5


def test_load_reads_the_git_identity_and_default_branch(repo, tmp_path):
    """No test read these back: dropping `git_name=` from `load` passed the
    whole suite (2026-11-19)."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    cfg = config.load(store, project_root=repo)
    assert (cfg.git_name, cfg.git_email, cfg.default_branch) == (
        "symbion-notes", "symbion-notes@local", "main")
    (store / "symbion.toml").write_text(
        'git_name = "n"\ngit_email = "n@n"\ndefault_branch = "trunk"\n')
    cfg = config.load(store, project_root=repo)
    assert (cfg.git_name, cfg.git_email, cfg.default_branch) == ("n", "n@n", "trunk")


# ---- work_root: separate from project_root, per-worktree by definition ----

def test_config_defaults_work_root_to_project_root_when_constructed_directly():
    """A Config built without naming work_root (every existing fixture in
    this suite does this) must behave exactly as before: the two roots
    coincide."""
    cfg = config.Config(project_root=Path("/x"))
    assert cfg.work_root == Path("/x")


def test_load_defaults_work_root_to_the_passed_in_work_root(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    wt = tmp_path / "myproj-wt1"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    cfg = config.load(store, project_root=repo, work_root=wt)
    assert cfg.project_root == repo
    assert cfg.work_root == wt


def test_load_without_a_work_root_argument_falls_back_to_project_root(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    cfg = config.load(store, project_root=repo)
    assert cfg.work_root == repo


def test_explicit_project_root_in_toml_also_pins_work_root(repo, tmp_path):
    """Precedence: pinning `project_root` by hand in symbion.toml means
    'operate on this tree' -- it pins work_root too, even though a
    different (correct, current-worktree) work_root was passed in
    programmatically."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    wt = tmp_path / "myproj-wt1"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    (store / "symbion.toml").write_text(f'project_root = "{repo.as_posix()}"\n')
    cfg = config.load(store, project_root=repo, work_root=wt)
    assert cfg.project_root == repo
    assert cfg.work_root == repo, "explicit project_root must pin work_root"


def test_a_relative_root_in_toml_is_read_from_the_store(repo, tmp_path, monkeypatch):
    """`project_root = "../repo"` resolved against the cwd, so a command run
    from the repo's subdirectory named a root that is not there; `[repos]`
    paths resolve against the store (audit 2026-10-28)."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(f'project_root = "../{repo.name}"\n'
                                        f'work_root = "../{repo.name}"\n')
    monkeypatch.chdir(tmp_path.parent)
    cfg = config.load(store, project_root=None)
    assert (cfg.project_root, cfg.work_root) == (repo.resolve(), repo.resolve())


def test_explicit_work_root_in_toml_overrides_the_pin(repo, tmp_path):
    """An explicit `work_root` in symbion.toml always wins, even over an
    explicit `project_root` pin -- someone who names both roots by hand
    means exactly what they wrote."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    wt = tmp_path / "myproj-wt1"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    (store / "symbion.toml").write_text(
        f'project_root = "{repo.as_posix()}"\nwork_root = "{wt.as_posix()}"\n')
    cfg = config.load(store, project_root=repo)
    assert cfg.project_root == repo
    assert cfg.work_root == wt


def test_load_reads_resolvers(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(
        '[catalogs]\nnum = "echo a"\n\n[resolvers]\nnum = "head -1"\n')
    cfg = config.load(store, project_root=repo)
    assert cfg.resolvers == {"num": "head -1"}


def test_load_without_resolvers_is_empty(repo, tmp_path):
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text('[catalogs]\nnum = "echo a"\n')
    assert config.load(store, project_root=repo).resolvers == {}
    assert config.Config(project_root=repo).resolvers == {}


def test_load_refuses_a_resolver_whose_type_has_no_catalog(repo, tmp_path):
    """The catalog declares the type; a resolver alone is a typo or a missing
    line. The matching key on the same file must still load."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(
        '[catalogs]\nnum = "echo a"\n\n[resolvers]\nother = "head -1"\n')
    with pytest.raises(ValueError) as e:
        config.load(store, project_root=repo)
    assert "other" in str(e.value)
    assert str(store / "symbion.toml") in str(e.value)
    (store / "symbion.toml").write_text(
        '[catalogs]\nnum = "echo a"\n\n[resolvers]\nnum = "head -1"\n')
    assert config.load(store, project_root=repo).resolvers == {"num": "head -1"}


def test_load_refuses_a_local_only_that_is_not_a_boolean(repo, tmp_path):
    """`local_only = "false"` is a non-empty string, which reads as true."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text('local_only = "false"\n')
    with pytest.raises(ValueError) as e:
        config.load(store, project_root=repo)
    assert "local_only" in str(e.value) and str(store / "symbion.toml") in str(e.value)
    (store / "symbion.toml").write_text("local_only = true\n")
    assert config.load(store, project_root=repo).local_only is True


def test_shared_is_a_known_bool_key(tmp_store):
    assert config.load(tmp_store, project_root=tmp_store).shared is False
    (tmp_store / "symbion.toml").write_text("shared = true\n")
    cfg = config.load(tmp_store, project_root=tmp_store)
    assert cfg.shared is True and cfg.unknown_keys == ()


def test_shared_with_local_only_is_refused(tmp_store):
    (tmp_store / "symbion.toml").write_text("shared = true\nlocal_only = true\n")
    with pytest.raises(ValueError) as e:
        config.load(tmp_store, project_root=tmp_store)
    assert "shared" in str(e.value) and "local_only" in str(e.value)


@pytest.mark.parametrize("line", ['provenance = "python3 stamp.py"', 'renames = ["git"]',
                                  'catalogs = "git ls-files"', 'resolvers = 1',
                                  "project_root = 5", "work_root = true",
                                  "default_branch = 1", "git_name = []", "git_email = 5",
                                  "stale_target_noun = []"])
def test_a_wrong_typed_key_is_named(tmp_store, line):
    """`provenance = "python3 stamp.py"` crashed every command, the hook
    included, on `'str' object has no attribute 'get'` (audit 2026-10-28)."""
    (tmp_store / "symbion.toml").write_text(line + "\n")
    key = line.split(" ")[0]
    with pytest.raises(ValueError, match=f"^{key} in .* is "):
        config.load(tmp_store, project_root=None)


def test_shared_must_be_a_bool(tmp_store):
    (tmp_store / "symbion.toml").write_text('shared = "yes"\n')
    with pytest.raises(ValueError, match="write true or false, unquoted"):
        config.load(tmp_store, project_root=tmp_store)


def test_load_names_each_key_no_reader_takes(repo, tmp_path):
    """`local_onyl = true` read as unset in silence, and `commit` still said
    "no remote" (2026-10-25). Every key symbion reads loads with none named."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(
        f"project_root = '{repo}'\nwork_root = '{repo}'\ndefault_branch = \"main\"\n"  # literal: C:\Users
        'local_only = true\ncommand_timeout = 5\ngit_name = "n"\ngit_email = "n@n"\n'
        'stale_target_noun = "x"\n[catalogs]\n[resolvers]\n[renames]\n[repos]\n'
        '[provenance]\ncommand = "x"\n[kinds]\nnote = {}\n')
    assert config.load(store, project_root=repo).unknown_keys == ()
    (store / "symbion.toml").write_text('local_onyl = true\n[provenance]\ncomand = "x"\n')
    assert config.load(store, project_root=repo).unknown_keys == ("local_onyl", "provenance.comand")


@pytest.mark.parametrize("toml, says", [
    ('command_timeout = "5"\n', "command_timeout"),
    ("command_timeout = 0\n", "command_timeout"),
    ("command_timeout = true\n", "command_timeout"),
    ("[catalogs]\nt = 5\n", "[catalogs]"),
    ('[catalogs]\nt = "x"\n[resolvers]\nt = ["x"]\n', "[resolvers]"),
    ("[renames]\nfile = true\n", "[renames]"),
    ("[provenance]\ncommand = 1\n", "[provenance]"),
])
def test_load_refuses_a_command_or_timeout_of_the_wrong_type(repo, tmp_path, toml, says):
    """`command_timeout = "5"` and `[catalogs] t = 5` reached subprocess as
    they were and ended in a TypeError traceback there (2026-10-09 review)."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(toml)
    with pytest.raises(ValueError) as e:
        config.load(store, project_root=repo)
    assert says in str(e.value) and str(store / "symbion.toml") in str(e.value)




def test_load_refuses_a_resolver_on_a_builtin_type(repo, tmp_path):
    """A `[resolvers]` key on a built-in type (`commit`, `item`, `project`,
    `arc`) loads silently today and never runs: `canonical` returns before
    ever consulting `cfg.resolvers` for those types. Refused at load, same as
    an orphan key, even when the same key is ALSO declared under [catalogs]."""
    store = tmp_path / "myproj-notes"
    store.mkdir()
    (store / "symbion.toml").write_text(
        '[catalogs]\ncommit = "echo x"\n\n[resolvers]\ncommit = "head -1"\n')
    with pytest.raises(ValueError) as e:
        config.load(store, project_root=repo)
    assert "commit" in str(e.value)
    assert str(store / "symbion.toml") in str(e.value)
    (store / "symbion.toml").write_text(
        '[catalogs]\nnum = "echo a"\n\n[resolvers]\nnum = "head -1"\n')
    assert config.load(store, project_root=repo).resolvers == {"num": "head -1"}


# ---- .symbion: the store pointer ----
# Measured 2026-09-11 in a throwaway repo: rename the repo DIRECTORY and the
# store is not lost, it is FORKED. `symbion summary` prints nothing and exits
# 0 -- which the guide's own table reads as "no store yet" -- and the next
# `symbion add` creates a second store beside the first and prints an ordinary
# id. Two histories, no warning. A pointer beside the project is the durable
# fix; SYMBION_DIR is per-invocation and nothing in the repo remembers it.

def test_store_dir_reads_the_pointer(repo, monkeypatch):
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").write_text("../elsewhere\n")
    assert config.store_dir(repo) == (repo.parent / "elsewhere").resolve()


def test_pointer_may_be_absolute(repo, tmp_path, monkeypatch):
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").write_text(f"{tmp_path / 'abs-store'}\n")
    assert config.store_dir(repo) == (tmp_path / "abs-store").resolve()


def test_pointer_expands_a_tilde(repo, monkeypatch):
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").write_text("~/some-store\n")
    assert config.store_dir(repo) == (Path.home() / "some-store").resolve()


def test_a_pointer_saved_with_a_bom_reads_as_its_path(repo, monkeypatch):
    """PowerShell 5.1's `Set-Content -Encoding utf8` writes a BOM, and the
    pointer read as a path starting U+FEFF: a missing store, whose message
    advised `init` (audit 2026-10-28)."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").write_bytes("\ufeff../elsewhere\r\n".encode("utf-8"))
    assert config.store_dir(repo) == (repo.parent / "elsewhere").resolve()


def test_symbion_dir_expands_a_tilde(repo, monkeypatch):
    """An env value from a settings file gets no shell to expand it."""
    monkeypatch.setenv("SYMBION_DIR", "~/env-store")
    assert config.store_dir(repo) == (Path.home() / "env-store").resolve()


def test_env_beats_the_pointer(repo, tmp_path, monkeypatch):
    """SYMBION_DIR stays the most specific step: a one-off invocation against
    another store must not be overridden by a file in the tree."""
    (repo / ".symbion").write_text("../elsewhere\n")
    monkeypatch.setenv("SYMBION_DIR", str(tmp_path / "env-store"))
    assert config.store_dir(repo) == (tmp_path / "env-store").resolve()


def test_a_blank_pointer_falls_through_to_the_default(repo, monkeypatch):
    """The falsifiable direction. An empty file must NOT resolve to the repo
    root itself (`root / ""` is `root`), which would make the project its own
    store and write notes.jsonl into the tracked tree."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").write_text("\n   \n")
    assert config.store_dir(repo) == repo.parent / "myproj-notes"


def test_pointer_takes_the_first_non_blank_line(repo, monkeypatch):
    """Same rule as the resolver protocol's stdout, so there is one convention
    to remember -- and a file with a trailing comment line still works."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").write_text("\n../elsewhere\n# why: renamed 2026-09-11\n")
    assert config.store_dir(repo) == (repo.parent / "elsewhere").resolve()


@pytest.mark.parametrize("target", ["a store", "nothing"])
def test_a_pointer_that_is_a_link_is_refused_with_the_fix(repo, monkeypatch, target, symlink):
    """`ln -s ../store .symbion` read as no pointer: the read raised, the
    except swallowed it, and the error named the sibling and said `run symbion
    init`, which would fork a second store (2026-10-03)."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    if target == "a store":
        (repo.parent / "elsewhere").mkdir()
    symlink(repo / ".symbion", "../elsewhere", directory=True)
    with pytest.raises(config.PointerError,
                       match=r"link to \.\./elsewhere.*echo \.\./elsewhere >") as e:
        config.store_dir(repo)
    # The fix names the pointer both times: a blank path passed (2026-11-19).
    rm, echo = re.search(r"rm (\S+) && echo \S+ > (\S+)$", str(e.value)).groups()
    assert rm == echo and rm.endswith("/.symbion"), str(e.value)


def test_a_pointer_that_is_a_directory_is_refused_by_name(repo, monkeypatch):
    """Read as a link, a directory raised readlink's bare OSError (2026-11-19)."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    (repo / ".symbion").mkdir()
    with pytest.raises(config.PointerError, match=r"^cannot read .*\.symbion \(.+\); "
                       r"\.symbion is a file whose first line names the store$"):
        config.store_dir(repo)


def test_no_pointer_is_still_the_sibling_default(repo, monkeypatch):
    """The other direction of the blank-pointer test: absent means absent, so
    stores adopted before this existed need no migration."""
    monkeypatch.delenv("SYMBION_DIR", raising=False)
    assert not (repo / ".symbion").exists()
    assert config.store_dir(repo) == repo.parent / "myproj-notes"


# ---- store_owner: the project a named store belongs to ----
# The inverse of the sibling rule, so `--dir <store>` from inside ANOTHER repo
# resolves in the store's project rather than the cwd's (measured 2026-09-23:
# from another repo, the store's `file` catalog ran in the wrong tree and came
# back empty).
# Every shape that must NOT claim a project, one case each.

def test_a_sibling_store_is_owned_by_its_project(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("SYMBION_DIR", str(tmp_path / "unrelated"))    # env is set aside
    assert config.store_owner(tmp_path / "myproj-notes") == repo


def test_a_pointer_naming_the_sibling_keeps_the_claim(repo, tmp_path):
    (repo / ".symbion").write_text("../myproj-notes\n")
    assert config.store_owner(tmp_path / "myproj-notes") == repo


@pytest.mark.parametrize("store_name", ["archive", "proj-notes"])
def test_a_store_a_pointer_names_is_owned_by_the_repo_that_points(repo, tmp_path, store_name):
    """A store whose name does not match its project (reached through
    `.symbion`) had no owner, so `--dir <store>` from another repo resolved
    check state there: 100 of 100 measurements `unverifiable`, stderr empty
    (measured 2026-09-24). The one sibling repo whose pointer names it owns it."""
    (repo / ".symbion").write_text(f"../{store_name}\n")
    assert config.store_owner(tmp_path / store_name) == repo


def test_a_store_two_repos_point_at_has_no_owner(repo, tmp_path):
    twin = tmp_path / "twin"
    twin.mkdir()
    subprocess.run(["git", "init", "-q", str(twin)], check=True)
    for r in (repo, twin):
        (r / ".symbion").write_text("../shared\n")
    assert config.store_owner(tmp_path / "shared") is None


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root reads a mode-0 file")
@pytest.mark.skipif(os.name == "nt", reason="chmod cannot make a file unreadable on Windows")
def test_a_sibling_with_an_unreadable_pointer_claims_nothing(repo, tmp_path):
    """One project's broken pointer must not break `--dir` for a store it
    does not name."""
    twin = tmp_path / "twin"
    twin.mkdir()
    subprocess.run(["git", "init", "-q", str(twin)], check=True)
    (twin / ".symbion").write_text("../archive\n")
    (twin / ".symbion").chmod(0)
    (repo / ".symbion").write_text("../archive\n")
    try:
        assert config.store_owner(tmp_path / "archive") == repo
    finally:
        (twin / ".symbion").chmod(0o644)


def test_a_pointer_only_in_a_linked_worktree_names_the_store(repo, tmp_path):
    """A project adopting symbion on a branch has `.symbion` in that branch's
    worktree before the main checkout has it, and symbion read only main's:
    `no store at <main>-notes; run symbion init`, the advice that forks a
    second store (2026-10-03). The path is the project's, so it resolves
    against the main checkout even from a worktree nested inside it. Main's
    own pointer still wins: worktrees share one store."""
    wt = repo / ".worktrees" / "wt"
    _git(repo, "worktree", "add", "-q", "-d", str(wt), "HEAD")
    (wt / ".symbion").write_text("../elsewhere-store\n")
    root, work = config.project_root(wt), config.work_root(wt)
    assert config.store_dir(root, work) == (tmp_path / "elsewhere-store").resolve()
    (repo / ".symbion").write_text("../main-store\n")
    assert config.store_dir(root, work) == (tmp_path / "main-store").resolve()


def test_a_linked_worktree_pointer_claims_nothing(repo, tmp_path):
    _git(repo, "worktree", "add", "-q", "-d", str(tmp_path / "wt"), "HEAD")
    (tmp_path / "wt" / ".symbion").write_text("../archive\n")
    assert config.store_owner(tmp_path / "archive") is None


@pytest.mark.parametrize("shape", ["no -notes suffix", "no sibling", "plain dir",
                                   "subdir of a repo", "linked worktree", "pointer elsewhere"])
def test_a_store_owner_is_none_unless_the_project_names_that_store(repo, tmp_path, shape):
    s = tmp_path / "myproj-notes"
    if shape == "no -notes suffix":
        s = tmp_path / "myproj"
    elif shape == "no sibling":
        s = tmp_path / "gone-notes"
    elif shape == "plain dir":
        (tmp_path / "plain").mkdir()
        s = tmp_path / "plain-notes"
    elif shape == "subdir of a repo":              # git walks up to myproj
        (repo / "sub").mkdir()
        s = repo / "sub-notes"
    elif shape == "linked worktree":               # its store is myproj's
        _git(repo, "worktree", "add", "-q", "-d", str(tmp_path / "wt"), "HEAD")
        s = tmp_path / "wt-notes"
    elif shape == "pointer elsewhere":
        (repo / ".symbion").write_text("../other-notes\n")
    assert config.store_owner(s) is None



def test_catalog_hint_is_none_with_no_commented_line(tmp_store):
    """Only a found line was tested: a hint naming no line passed (2026-11-19)."""
    (tmp_store / "symbion.toml").write_text('[catalogs]\nfile = "git ls-files"\n# tool = "x"\n')
    assert config.catalog_hint(tmp_store, "file") is None
    assert config.catalog_hint(tmp_store, "host") is None


def test_catalog_hint_gives_the_file_lines_a_toml_lacks(tmp_store):
    """A toml written by hand, with catalogs of its own and no `file` line,
    refused `file:` with no word of how to declare it (2026-12-06). A store
    over several repos has a type per repo instead: no `file` hint there."""
    p = tmp_store / "symbion.toml"
    p.write_text('[catalogs]\nwidget = "x"\n')
    assert config.catalog_hint(tmp_store, "file") == (
        f'for notes on files, add `file = "{config.FILE_CATALOG}"` under [catalogs] in {p}, '
        'and `file = "git"` under [renames]')
    p.write_text('[repos]\napp = "../app"\n[catalogs]\nwidget = "x"\n')
    assert config.catalog_hint(tmp_store, "file") is None
