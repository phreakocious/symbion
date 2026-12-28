"""The shared write path. `cli` and `gui` both enter here; neither imports the
other, and this module imports neither of them.

`store.add_many` validates kind, status and target type. It does NOT
canonicalize names or refs, stamp provenance, or resolve an author -- those
four lived in `cli.py`, which made the CLI the only client that applied them.
A second write client that imports `store` directly drops all four silently,
so they live here instead, and `gui/` is forbidden from importing store's
writers at all (tests/test_gui_seam.py).
"""
from __future__ import annotations

import difflib
import itertools
import math
import os
import re
import shlex
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import catalog, config, gitref, kinds as K, store


@dataclass(frozen=True)
class Ctx:
    """Everything a write needs that isn't the row itself. One per process:
    a serve holds one for its life, so an edited symbion.toml takes effect
    at `serve --restart` (measured 2026-10-14: a kind added while it ran left
    its open rows off the home page until then)."""
    store_dir: Path
    cfg: config.Config
    target_types: frozenset
    arc_scopes: frozenset
    seed_scopes: frozenset
    kinds: dict
    # The store came from SYMBION_DIR rather than `--dir` or the tree. Both
    # are per-invocation, but only the env one is set by a wrapper the caller
    # may not be thinking about, and `init` must not make it durable: see
    # cli._record_pointer.
    store_from_env: bool = False
    # The store was named and belongs to a project other than the cwd's
    # (config.store_owner), so both roots are that project's. The CLI says
    # so on stderr when that repo decided something in `consulted`.
    followed_owner: bool = False
    # What the project's repo decided in this command: `catalog` (a name
    # resolved), `commit` (one peeled), `stamp` (a verdict's HEAD). Warning
    # on every write was noise: one session's 6 writes on `item:` rows and a
    # commit each warned, and the repo decided none of them (2026-10-12).
    consulted: set = field(default_factory=set, compare=False)
    # The store the CWD's own tree names (config.tree_store), or None outside
    # a repo. `store_dir != tree_default` means the store was named rather
    # than stood in: two summaries read back to back in one session were
    # otherwise identical, and neither said which project it was about
    # (an adopter driving a satellite repo from a hub, 2026-09-28).
    tree_default: Path | None = None

    @property
    def input_types(self) -> frozenset:
        """The types a write or a read takes as input: the stored ones, and
        `file` in a store with [repos], which finds the repo that holds its
        name (the repos design)."""
        return self.target_types | ({"file"} if getattr(self.cfg, "repos", None) else set())


def resolve(dir_value=None, follow_owner=True) -> Ctx:
    """Lifted from cli.main() with no change in behavior. `dir_value` is an
    already-extracted `--dir` value: parsing argv stays in the CLI.

    Propagates `subprocess.CalledProcessError` when the process cwd is not
    inside a git repository AND nothing names the store -- the store is
    derived from the project, so there is nothing to open. cli.main() has a
    clause for it; a GUI caller needs one too. Outside a repo, a `.symbion`
    in the cwd or above it names the store (config.loose_pointer).

    A store NAMED by `--dir` or SYMBION_DIR needs no project: with none in
    the cwd and none claiming the store, both roots are None, reads degrade (gitref answers as for a departed sha), a configured
    command and a provenance stamp refuse by name. Measured 2026-09-20 from
    outside any repository: every `--dir` listing exited 1.

    A NAMED store that its own project claims (config.store_owner) resolves
    in that project when the cwd's tree does not name it too: the store is
    what `--dir` chose, the cwd is incidental. Measured 2026-09-23 from
    another project: symbion's `file` catalog ran there, and a name present in
    both trees would have resolved to the wrong file, silently.
    `follow_owner=False` is for `init`, which installs into the cwd's project
    and points it at the store.

    A cwd inside a store names that store, and resolves in its owner as a
    named one does. Measured 2026-09-23 inside a store: the store repo was
    taken for a project, so every bare command read `<name>-notes-notes`.
    With no owner the store repo is still not a project, so both roots are
    None rather than a catalog listing the store's own files."""
    from_env = dir_value is None and bool(os.environ.get("SYMBION_DIR"))
    pointed = None
    try:
        root = config.project_root()
        wroot = config.work_root()
    except subprocess.CalledProcessError:
        if dir_value is None and not from_env:
            # Outside a repo, a `.symbion` here or above names the store, as --dir does.
            dir_value = pointed = config.loose_pointer(Path.cwd())
            if pointed is None:
                raise
        root = wroot = None
    in_store = (dir_value is None and not from_env and store.is_store(root))
    store_dir = (Path(dir_value).resolve() if dir_value is not None
                 else root if in_store else config.store_dir(root, wroot))
    # What the CWD's own tree names, before follow_owner moves `root` -- so a
    # caller can say "this is not the store you get by standing here". The
    # tree, not config.store_dir: SYMBION_DIR names a store too, and a reader
    # who cannot see the environment is exactly who the label is for.
    tree_default = pointed if root is None else config.tree_store(root, wroot)
    followed = False
    if (follow_owner and (dir_value is not None or from_env or in_store)
            and (root is None or tree_default != store_dir)):
        # A store with [repos] is claimed by its repos: --dir from one of them
        # stands in it, and from anywhere else in none (the repos design).
        owner = None if config.lists_repos(store_dir) else config.store_owner(store_dir)
        if owner is not None:
            root = wroot = owner
            followed = True
        elif in_store:
            root = wroot = None
    try:
        cfg = config.load(store_dir, project_root=root, work_root=wroot)
    except tomllib.TOMLDecodeError as e:
        # cli.main()'s except clause reports this against store_dir, but
        # store_dir lives in THIS frame, not the caller's -- attach it so a
        # raise out of here doesn't leave the caller's own name unbound.
        e.store_dir = store_dir
        raise
    return Ctx(
        store_dir=store_dir,
        cfg=cfg,
        target_types=frozenset(store.BUILTIN_TARGET_TYPES | set(cfg.catalogs)),
        arc_scopes=frozenset(set(cfg.catalogs) | {"item", "project", "mixed"}),
        seed_scopes=frozenset(set(cfg.catalogs) | {"item"}),
        kinds=K.read_kinds(store_dir),
        store_from_env=from_env,
        followed_owner=followed,
        tree_default=tree_default,
    )


# ---- author resolution ----
def _git_user_name(cwd=None) -> str:
    """Isolated so both author rules (and their tests) can vary the identity
    without spawning git. `cwd` is the repo whose config answers."""
    # Keep this `subprocess.run` reached through the module: tests/test_cli.py
    # patches `cli.subprocess.run`, which is the same module object
    # only while this file says `import subprocess`. A `from subprocess import
    # run` edit here silently unhooks that patch point.
    if cwd is not None and not os.path.isdir(cwd):    # a store not made yet: the caller's
        cwd = None
    r = subprocess.run(["git", "config", "user.name"], cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8")
    return r.stdout.strip()


def author_default(store_dir=None) -> str:
    """The CLI rule: SYMBION_AUTHOR > "codex" if CODEX_THREAD_ID > "hermes" if
    HERMES_AGENT > "antigravity" if ANTIGRAVITY_CONVERSATION_ID > "pi" if
    AI_AGENT is pi > "claude" if CLAUDECODE > git user.name > "user". Each
    agent sets its marker in the shell it runs commands in, which makes CLI
    attribution self-configuring. Claude comes last: a Codex, a Hermes, an agy
    or a Pi launched from a Claude Code session inherits CLAUDECODE, and the
    innermost agent is the one writing. `@user` reads as `--author @user`:
    only `add` resolved it, and other verbs stored it (audit, 2026-12-16)."""
    name = os.environ.get("SYMBION_AUTHOR")
    return user_author(store_dir) if name == USER else name or shell_author(store_dir)


def shell_author(store_dir=None) -> str:
    """author_default without $SYMBION_AUTHOR: the agent whose shell runs
    this (store.agent_marker), else the store's git user, as `user_author`.
    A reader that differs from it was set by hand."""
    return store.agent_marker() or _git_user_name(store_dir) or "user"


USER = "@user"          # --author @user: the store's git user.name


def user_author(store_dir) -> str:
    """The person's name: the store's git user.name, else "user". The
    project's: a project that commits as its agent set its own user.name to
    the agent's, so an agent that wrote the user's words under `--author
    "$(git config user.name)"` signed them with its own name (the 0.16.0
    docs review, 2026-11-13)."""
    return _git_user_name(store_dir) or "user"


def gui_author(store_dir=None) -> str:
    """The GUI rule: SYMBION_AUTHOR > the store's git user.name > "user", the agent
    markers (CLAUDECODE, CODEX_THREAD_ID, HERMES_AGENT,
    ANTIGRAVITY_CONVERSATION_ID, AI_AGENT) deliberately NOT consulted.

    The explorer is the human's interface, so the identity is a property of
    the surface, not of the environment. `symbion serve` is launched from the
    agent's shell and inherits CLAUDECODE=1; without this, every human click
    is stored as author="claude" in an append-only file. The store's config,
    not the project's: a project that commits as its agent by design set its
    user.name to the agent's, and the person's answers in the GUI took it
    (dogfood, 2026-11-10). The store's is the clone's identity, a shared
    store's side. `@user` reads as `--author @user` (audit, 2026-12-16)."""
    name = os.environ.get("SYMBION_AUTHOR")
    return name if name and name != USER else user_author(store_dir)


# ---- name canonicalization at the I/O boundary ----
def check_name(typ: str, name) -> None:
    """A project target has no name and every other target has one. Every
    writer of a target or ref name passes here: add, --from-json, --ref,
    seed and rename. `project:foo` stored silently, and `context --target
    project:` never showed it (measured 2026-09-26: six rows in one adopter
    store, written for named subjects)."""
    if typ == "project":
        if name is not None:
            raise ValueError(f"a project target takes no name (got {name!r}); "
                             f"a named subject is item:{name}")
    elif not isinstance(name, str) or not name.strip():
        raise ValueError(f"target type {typ!r} needs a name: {typ}:NAME")
    elif c := store.control_char(name):
        raise ValueError(f"{typ}:{name!r} holds a control character ({c!r}): a newline "
                         f"split `list`'s one line per entry")
    elif typ == "commit" and name.startswith("-"):
        # A commit name reaches git among its arguments (2026-10-09).
        raise ValueError(f"commit:{name} starts with '-', which git reads as an option; "
                         f"a commit target is a sha or a ref")
    elif typ == "item" and _ROW_ID.fullmatch(name):
        # `--ref item:<row id>` meant "see this row" and minted an item by
        # that name at exit 0, three times in one session (2026-10-02).
        raise ValueError(f"item:{name} has the shape of an entry id: an item names an "
                         f"object, never an entry. Give this entry that entry's target, and "
                         f"cite its id in the body")


# A whole id or a cited tail (`…120000-123456-abc`, `123456-abc`): store.new_id.
_ROW_ID = re.compile(r"(?:…|\.\.\.)?(?:\d{8}-)?(?:\d{6}-)?\d{6}-[0-9a-f]{3}")


def kind_as_type(typ, kinds, what: str) -> str:
    """The tail of a refusal for a kind typed as a ref or target type:
    `--ref check:<id>` meant a row (reported 2026-09-30). Rows join
    through the object they share, and an id in the body is the pointer. A
    bare id, `--ref 123456-abc`, meant the same (2026-11-03, 11-07)."""
    if typ in kinds:
        said = f"{typ!r} is a kind"
    elif _ROW_ID.fullmatch(typ):
        said = f"{typ!r} is an entry's id"
    else:
        return ""
    return (f"; {said}: a {what} names an object, never an entry. Give this "
            f"entry that entry's target, and cite its id in the body")


def as_object(v):
    """`TYPE:NAME`, as every flag and `summary --json` spell an object, in the
    row shape {type, name}; anything else as given, for the caller's check."""
    if not isinstance(v, str):
        return v
    typ, _, name = v.partition(":")
    return {"type": typ, "name": name or None}


def check_target(ctx: Ctx, target) -> dict:
    """Shape, type and name of a target, {type, name} or TYPE:NAME, name
    NFC'd; as `check_refs`, no catalog runs."""
    t = as_object(target)
    if not isinstance(t, dict) or not isinstance(t.get("type"), str):
        raise ValueError(f"target is {{type, name}} or TYPE:NAME, not {t!r}")
    if t["type"] not in ctx.input_types:
        hint = config.catalog_hint(ctx.store_dir, t["type"])
        raise ValueError(f"unknown target type {t['type']!r} (choose from "
                         f"{', '.join(sorted(ctx.input_types))})"
                         + kind_as_type(t["type"], ctx.kinds, "target")
                         + (f"; {hint}" if hint else ""))
    check_name(t["type"], t.get("name"))
    return {"type": t["type"], "name": catalog.nfc(t.get("name"))}


def check_refs(target_types, refs, kinds=()) -> list[dict]:
    """Shape and type of refs, {type, name} or TYPE:NAME, name NFC'd; NO
    catalog runs, so a caller outside the lock can report a bad ref before
    locking. Resolution is `canonicalize_rows`', under the lock."""
    out = []
    for r in map(as_object, refs or ()):
        if not isinstance(r, dict) or not isinstance(r.get("type"), str):
            raise ValueError(f"each ref is {{type, name}} or TYPE:NAME, not {r!r}")
        if r["type"] not in target_types:
            # `--ref tools/x.py`: the whole path read as a type (2026-11-11).
            path = r.get("name") is None and "file" in target_types \
                and any(c in r["type"] for c in "/.")
            raise ValueError(f"unknown ref type {r['type']!r} (choose from "
                             f"{', '.join(sorted(target_types))})"
                             + kind_as_type(r["type"], kinds, "ref")
                             + (f"; a path takes its type: --ref file:{r['type']}" if path else ""))
        check_name(r["type"], r.get("name"))
        out.append({"type": r["type"], "name": catalog.nfc(r.get("name"))})
    return out


# ---- the write-time name rule, run by the store under its lock ----
def _canonicalizer(ctx: Ctx):
    """One write's name rule: `gitref.canon_name` (commit peeled, built-ins
    NFC) plus, for a catalog type, the catalog ONCE per write and a `pending`
    list of the names this write has already resolved for that type, unioned
    with the catalog so a repeated query never sees a duplicate candidate.
    The union is kept, not rebuilt per name: a dict, so `in` is O(1). 1,000
    names against a 50k-name catalog took 5 s under the lock."""
    pools: dict[str, dict] = {}                # the catalog's names, then this write's
    added: dict[str, set] = {}                 # this write's that no catalog listed
    pending: dict[str, list[str]] = {}
    listed: dict[str, list[str]] = {}          # file_target's: each repo's names, once

    def one(t):
        if t is None:
            return None
        typ, name = t["type"], t.get("name")
        if typ == "file" and (ctx.cfg.repos or gitref.is_path(name)):
            # The one write-side door for `file:` read from where you stand:
            # an add's target and refs, --from-json, supersede (the repos
            # design). A bare name in a store without repos stays the
            # catalog's, below.
            ctx.consulted.add("catalog")
            typ, got = gitref.file_target(ctx.cfg, name, pending, cache=listed)
            pending.setdefault(typ, []).append(got)
            return {"type": typ, "name": got}
        if name is not None and (typ == "commit" or typ in ctx.cfg.catalogs):
            ctx.consulted.add("commit" if typ == "commit" else "catalog")
        if name is None or typ in catalog.NON_CANONICAL_TYPES or typ not in ctx.cfg.catalogs:
            return {"type": typ, "name": gitref.canon_name(ctx.cfg, typ, name)}
        if typ not in pools:
            pools[typ], added[typ] = dict.fromkeys(catalog.pool(ctx.cfg, typ)), set()
        cands = pools[typ]
        got = catalog.canonical(ctx.cfg, typ, name, candidates=cands, earlier=added[typ])
        # No name a catalog lists has a `.` or `..` segment, unless it says
        # so (a `file:` one is a path, above): `--ref doc:../x.py` stored a
        # junk target at exit 0 (the user, 2026-10-19).
        if got not in cands and \
                (seg := next((s for s in got.split("/") if s in (".", "..")), None)):
            raise catalog.CatalogError(
                f"{typ}:{got} has a '{seg}' segment, which no name the {typ} catalog lists "
                f"has" + ("; a doc: name is its path within the store's docs/"
                          if typ == "doc" else ""))
        if got not in cands:
            cands[got] = None
            added[typ].add(got)
        return {"type": typ, "name": got}
    return one


def _entry(i: int, n: int) -> str:
    """`entry 2: `, the failing row of a batch of n; nothing for one row,
    where `entry 1:` named a batch that was never typed (2026-10-15)."""
    return f"entry {i}: " if n > 1 else ""


def canonicalize_rows(ctx: Ctx, rows) -> list[dict]:
    """`store.add_many` / `store.supersede` callback: target then refs, row
    by row, so a later row's query sees an earlier row's answer.

    A resolution error names its row (1-based): a `--from-json` batch of 45
    rows says WHICH one was ambiguous rather than leaving the caller to bisect.
    An ambiguous ref says it is a ref: it read as the target's error."""
    rows = list(rows)
    one = _canonicalizer(ctx)
    out = []
    for i, r in enumerate(rows, 1):
        r = dict(r)
        try:
            if "target" in r:
                r["target"] = one(r["target"])
            if r.get("refs"):
                try:
                    # After the name rule, so two spellings of one name keep one:
                    # `--ref X --ref X` stored X twice (2026-11-06).
                    r["refs"] = list({(x["type"], x["name"]): x
                                      for x in map(one, r["refs"])}.values())
                except catalog.AmbiguousName as e:
                    e.args = (f"ref {e}",) + e.args[1:]
                    raise
        except (catalog.AmbiguousName, catalog.CatalogError) as e:
            e.args = (f"{_entry(i, len(rows))}{e}",) + e.args[1:]
            raise
        out.append(r)
    return out


def rename_target(ctx: Ctx, target_type: str, old: str, new: str, *,
                  author: str, to_type: str | None = None) -> tuple[int, int, str]:
    """`store.rename_target` with `new` resolved the way `add` resolves a
    name (the store call takes it as typed). Returns (re-targeted,
    re-pointed, the name stored), so the caller can print what `new`
    became. `to_type` moves the object to another type: a 0.1.0 store holds
    `project:NAME` rows, which `check_name` now refuses, and they move to
    `item:NAME`."""
    to_type = to_type or target_type
    check_name(to_type, new)
    check_arc_targets(ctx, [{"type": to_type, "name": new}])     # as add refuses arc:nosuch
    stored = [new]

    def canon(n):
        stored[0] = canonicalize_names(ctx, to_type, [n])[0]
        return stored[0]
    moved, refs = store.rename_target(ctx.store_dir, target_type, old, new,
                                      author=author, canonicalize=canon,
                                      new_type=to_type, target_types=ctx.target_types)
    return moved, refs, stored[0]


def retype(ctx: Ctx, from_type: str, to_type: str, *, author: str) -> tuple[int, int]:
    """`store.retype`: every row and ref of `from_type` onto `to_type`, the
    names as stored. No catalog runs."""
    return store.retype(ctx.store_dir, from_type, to_type, author=author,
                        target_types=ctx.target_types)


def canonicalize_names(ctx: Ctx, target_type: str, names) -> list[str]:
    """`store.seed_arc` callback for EXPLICIT names; a sweep never calls it."""
    one = _canonicalizer(ctx)
    return [one({"type": target_type, "name": n})["name"] for n in names]


# ---- hashtags in a body ----
# `#` NOT preceded by a word char, `/`, `&` or `#`, then a LETTER. Requiring a
# letter is what keeps a markdown heading a heading: `# Title` has a space,
# `#0a0a0a` a digit. Neither can match.
_HASHTAG = re.compile(r"(?<![\w/&#])#([A-Za-z][\w-]*)")
_CODE = re.compile(r"```.*?```|`[^`\n]+`", re.S)
_HEX6 = re.compile(r"^[0-9a-fA-F]{6}$")


def harvest_hashtags(body: str, known=()):
    """`("#gui do the thing", ...)` -> `(["gui"], "do the thing")`, and
    `("fix the #gui reload", ...)` -> `(["gui"], "fix the gui reload")`.

    Tags are a COLUMN, not prose: leaving `#gui` in the body would store the
    same fact twice and let the two disagree. A tag with a word on each side
    of it on its line is a word of the sentence, so its word stays, without
    the `#`: dropped, it cut the sentence (the user, 2026-10-27).

    Code spans and fences are masked before scanning, so a `#include` or a
    `#!/bin/sh` inside backticks stays code.

    ponytail: a 6-letter hex like #eee8d5 is skipped as a colour, but
    #deadbeef and other long hexes still read as tags. The GUI shows the
    harvest in an editable field, so a wrong one is visible and removable
    rather than silent; tighten only if that proves annoying in practice.

    A name in `known` stays as written: an edit passes the old body's.
    """
    return _harvest(body, _HASHTAG,
                    lambda tag: None if _HEX6.match(tag) or tag in known else tag,  # a colour
                    inline=True)


# `!task` names the row's kind as `#gui` names a tag, with the same guards.
# Only a declared kind is taken, so `!important` in prose stays prose.
_BANG = re.compile(r"(?<![\w/&!])!([A-Za-z][\w-]*)")


def harvest_kind(body: str, kinds):
    """`("!task fix it", kinds)` -> `("task", "fix it")`: the first kind of
    `kinds` the body names, or None, and the body without every one. A name
    cut short counts while it starts one kind alone: `!b` is `bug`, and with
    `task` and `tame` declared, `!ta` is prose."""
    def kind(name):
        if name in kinds:
            return name
        hits = [k for k in kinds if k.startswith(name)]
        return hits[0] if len(hits) == 1 else None
    found, out = _harvest(body, _BANG, kind)
    return (found[0] if found else None), out


# What may open a line before a leading tag: a list item's or a quote's mark.
_LINE_MARK = re.compile(r"^\s*(?:[-*+>]|\d+[.)])\s")


def _harvest(body, rx, name_of, inline: bool = False):
    """Each distinct name `rx` finds outside code that `name_of` maps to a
    name (None skips it), and the body without them. With `inline`, one with
    a word on each side of it on its line keeps its word, less its mark."""
    masked = _CODE.sub(lambda m: " " * len(m.group(0)), body or "")
    spans, tags = [], []
    for m in rx.finditer(masked):
        tag = name_of(m.group(1))
        if not tag:
            continue
        spans.append(m.span())
        if tag not in tags:
            tags.append(tag)
    out = body or ""
    if not spans:
        return tags, out
    blank = list(masked)
    for start, end in spans:
        blank[start:end] = " " * (end - start)
    blank = "".join(blank)

    def worded(start, end):
        line_start = blank.rfind("\n", 0, start) + 1
        line_end = len(blank) if (e := blank.find("\n", end)) < 0 else e
        return bool(re.search(r"\w", _LINE_MARK.sub("", blank[line_start:start], count=1))
                    and re.search(r"\w", blank[end:line_end]))
    # A name goes with the space before it, so `#gui do it` reads `do it`.
    # The rest is the author's: a tidy over the whole body cut each run of
    # spaces in a fenced traceback to one.
    for start, end in reversed(spans):     # right-to-left keeps earlier spans valid
        if inline and worded(start, end):
            out = out[:start] + out[start + 1:]
            continue
        if out[start - 1:start] in (" ", "\t"):
            start -= 1
        out = out[:start] + out[end:]
    return tags, out.strip()


def _stamp(ctx: Ctx, kind: str, spec, external: bool = False, target=None) -> dict | None:
    """Provenance for a verdict kind -- or a refusal when there is no tree to
    stamp it from (the store was named from outside any git repository, see
    `resolve`). An unstamped check would read `unverifiable` forever and say
    nothing about why; a write that cannot keep its promise refuses by name.

    An external check (DNS, a host's log, a live database) read nothing in
    the tree, so HEAD and a dirty tree say nothing about it: it is stamped
    with when it ran, which `supersede` inherits like a sha, and needs no
    repo. Measured 2026-09-28: in a store whose checks mostly read the world,
    most verdict rows were this shape, and every one read `behind N` or `unverifiable`.

    In a store with [repos], the stamp is taken in the target's repo, and
    names it (`_stamp_repo`)."""
    if spec.verdict and external:
        return {"external": True, "at": store._now_iso()}
    if not spec.verdict:
        return None
    cfg, repo = ctx.cfg, None
    if cfg.repos:
        repo = _stamp_repo(ctx, target)
        if why := cfg.missing(repo):
            raise ValueError(f"{why}: a check on it is stamped with its HEAD")
        cfg = cfg.repo(repo)
    elif cfg.work_root is None:
        raise ValueError(f"kind {kind!r} is stamped with provenance at write, and "
                         f"{os.getcwd()} is in no git repository to stamp it from; "
                         f"run from inside the project")
    ctx.consulted.add("stamp")
    return gitref.provenance_stamp(cfg, spec, repo)


def _stamp_repo(ctx: Ctx, target) -> str:
    """The repo a verdict row is stamped in, in a store with [repos]: its
    target's (a repo's type, or the repo that holds a commit), else the one
    the cwd stands in. With neither, refused, as a stamp with no repo is.
    `target` is resolved: a new row's by the name rule under the lock
    (`_stamped`), a resolve's by the store."""
    cfg = ctx.cfg
    typ, name = (target or {}).get("type"), (target or {}).get("name")
    repo = typ if typ in cfg.repos else None
    if typ == "commit" and name:
        repo = gitref.holder(cfg, gitref.peel(cfg, name))
    repo = repo or cfg.here
    if repo is None:
        raise ValueError(f"a check is stamped with a repo's HEAD, and {os.getcwd()} is in "
                         f"none of this store's repos ({', '.join(cfg.repos)}), nor is its "
                         f"target; run it from one of them, or add it with --external if "
                         f"it read nothing in them")
    return repo


_HINT_CAP = 8


def no_arc(store_dir, arc_id: str) -> str:
    """A bare miss stopped at the miss (2026-09-22). A near miss gets its
    candidates, otherwise the legal values, and always the verb that lists
    them. One helper, so every site agrees.

    A rename keeps an arc's id (the design spec, 2026-09-04), so a miss is
    matched against each name as its slug too, and a shown id says its name
    where the name no longer slugs to it: `arcs: ID` led nobody from a new
    name back to its id (a GitHub issue, 2026-12-15)."""
    arcs = store.load_arcs(store_dir)
    ids = [a.id for a in arcs]
    by_id = {a.id: a for a in arcs}

    def named(i):
        a = by_id[i]
        says = [*(["archived"] if a.archived else ()),
                *([f"named {a.name!r}"] if store._slugify(a.name) != i else ())]
        return f"{i} ({', '.join(says)})" if says else i

    keys = {}                                   # an id or a name's slug -> the arcs' ids
    for a in arcs:
        for k in dict.fromkeys((a.id, store._slugify(a.name))):
            keys.setdefault(k, []).append(a.id)
    near = difflib.get_close_matches(store._slugify(arc_id), keys, n=3, cutoff=0.65)
    near = list(dict.fromkeys(i for k in near for i in keys[k]))
    if near:
        what = f"did you mean {', '.join(map(named, near))}?"
    elif ids:
        shown = ", ".join(map(named, ids[:_HINT_CAP]))
        more = f", +{len(ids) - _HINT_CAP} more" if len(ids) > _HINT_CAP else ""
        what = f"arcs: {shown}{more}"
    else:
        return f"no arc {arc_id!r}; no arcs yet (arc create)"
    return f"no arc {arc_id!r}; {what} (arc list)"


def check_arc(ctx: Ctx, arc_id):
    """An `arc_id` naming no arc was stored at exit 0, on a row no arc's
    progress line could reach (2026-09-26). An archived arc passes: a closing
    note may be filed there, and summary lists its open rows outside arcs."""
    if arc_id and arc_id not in {a.id for a in store.load_arcs(ctx.store_dir)}:
        raise ValueError(no_arc(ctx.store_dir, arc_id))
    return arc_id


def check_arc_targets(ctx: Ctx, targets) -> None:
    """An `arc:` target or ref names an arc, as `--arc-id` must: `--target
    arc:nosuch` stored a row on nothing (2026-09-27)."""
    for t in targets:
        if t and t.get("type") == "arc":
            check_arc(ctx, t.get("name"))


def check_measurements(m) -> None:
    """Flat: a name to a finite number or a non-empty string, as store.Note
    declares. json.loads reads NaN and Infinity, NaN equals nothing, and
    True is an int to Python, so each is refused by name rather than stored
    where a comparison across rows would trip on it."""
    if not isinstance(m, dict) or not m:
        raise ValueError(f"measurements is an object of names to numbers or strings, not {m!r}")
    for k, v in m.items():
        if not k.strip():
            raise ValueError(f"measurement name is empty: {m!r}")
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise ValueError(f"measurement {k!r} is a number or a string, not {v!r}")
        if isinstance(v, float) and not math.isfinite(v):
            raise ValueError(f"measurement {k!r} is {v}: it must be a finite number")
        if v == "":
            raise ValueError(f"measurement {k!r} is empty: an unset shell variable? "
                             f"omit it, or say what it measured")


def check_options(o) -> None:
    """A question's answers: one to three strings, each one line of at most
    60 characters (a button's label), no two alike. Refused by name, as
    check_measurements refuses; the kind rule is store.check_fields'. More
    than three is the user's rule (2026-10-16): such a question is asked in
    prose, and the person answers in text."""
    if not isinstance(o, (list, tuple)) or not o:
        raise ValueError(f"options is a list of one to three answers, not {o!r}")
    if len(o) > 3:
        raise ValueError("options holds at most three answers; a question with more is "
                         "asked in prose, and the person answers in text")
    for i, v in enumerate(o, 1):
        if not isinstance(v, str):
            raise ValueError(f"option {i} is a string, not {v!r}")
        if not v.strip():
            raise ValueError(f"option {i} is empty")
        if len(v.strip().splitlines()) > 1:        # \n, \r, \x85, U+2028 and the rest
            raise ValueError(f"option {i} holds a line break: an answer is one line")
        if len(v.strip()) > 60:
            # The length, so a shortened retry is no guess (2026-11-08).
            raise ValueError(f"option {i} is over 60 characters (it has {len(v.strip())}): "
                             f"a button's label, not a paragraph")
    seen = {}
    for v in o:
        if (k := v.strip().casefold()) in seen:
            raise ValueError(f"options repeat: {seen[k]!r} and {v!r}")
        seen[k] = v


def _stripped_options(o) -> list:
    check_options(o)
    return [v.strip() for v in o]


def fields_from_row(ctx: Ctx, row: dict, author: str) -> dict:
    """A `list --json`-shaped row -> `store.add_many` fields: shape checked,
    kind/type/status validated, names NFC'd (resolution happens under the
    lock, in `canonicalize_rows`), provenance stamped."""
    missing = sorted({"kind", "target"} - set(row))
    if missing:
        raise ValueError(f"missing {missing}")
    # Every key's type before anything reads one: a number crashed a reader
    # or was stored as given, and a string where a list goes was stored as
    # its letters (2026-10-06).
    for key in ("kind", "body", "status", "checked", "result", "arc_id", "due", "author"):
        if row.get(key) is not None and not isinstance(row[key], str):
            raise ValueError(f"{key} must be a string, not {row[key]!r}")
    if row.get("status") not in (None, *store.STATUSES):
        raise ValueError(f"status is open or resolved, not {row['status']!r}")
    for key in ("tags", "refs"):
        if not isinstance(row.get(key) or [], list):
            raise ValueError(f"{key} must be a list, not {row[key]!r}")
    if not all(isinstance(t, str) for t in row.get("tags") or ()):
        raise ValueError(f"tags must be strings, not {row['tags']!r}")
    refs = check_refs(ctx.input_types, row.get("refs"), ctx.kinds)
    spec = ctx.kinds.get(row["kind"])
    if spec is None:
        raise ValueError(f"unknown kind {row['kind']!r} (choose from {', '.join(ctx.kinds)}); "
                         f"kinds are declared in {ctx.store_dir / config.CONFIG_FILE} under [kinds]")
    t = check_target(ctx, row["target"])
    store.check_fields(row["kind"], spec, row)
    external = row.get("external", False)
    if not isinstance(external, bool):
        raise ValueError(f"external is true or false, not {external!r}")
    if external and not spec.verdict:
        raise ValueError(f"--external is not valid for kind {row['kind']!r}: it has no "
                         f"verdict bit, so it carries no provenance to stamp "
                         f"(`symbion schema` lists the verdict kinds)")
    if row.get("measurements") is not None:
        check_measurements(row["measurements"])
    options = _stripped_options(row["options"]) if row.get("options") is not None else None
    check_arc_targets(ctx, [t, *refs])
    # A note about a bodiless add went where `2>/dev/null` sent it (dogfood,
    # 2026-11-10): it is refused.
    if store.says_nothing(row):
        raise store.NoBody("no body: give --body TEXT or --body-file PATH; only a run's record "
                       "(--checked, --result, --measure) or an arc's box (--arc-id) may "
                       "go without one")
    # Only the add sets a pre-registration's --checked (supersede refuses it),
    # and a note after the write reached an `add && commit` too late (dogfood,
    # 2026-11-11): it is refused.
    if spec.status and spec.verdict and not (row.get("checked") or "").strip():
        raise ValueError(f"kind {row['kind']!r} needs --checked: it is a pre-registration, "
                         f"so --checked names the run that will judge it, and only its add "
                         f"can set it")
    # It read as a verdict that says nothing (dogfood, 2026-12-22). Only the
    # add: a stored one still takes every edit.
    if (spec.verdict and not spec.status and (row.get("checked") or "").strip()
            and not store.has_result(row.get("result")) and not row.get("measurements")):
        raise ValueError(f"kind {row['kind']!r} needs --result or --measure beside --checked: "
                         f"the entry says what ran and not what it found. A run not finished "
                         f"yet is a task until it ends")
    later = bool(ctx.cfg.repos) and spec.verdict and not external
    return dict(
        kind=row["kind"],
        target=t,
        body=row.get("body") or "", status=row.get("status"),
        checked=row.get("checked"), result=row.get("result"),
        measurements=row.get("measurements"), options=options,
        arc_id=check_arc(ctx, row.get("arc_id")), due=row.get("due"),
        tags=list(row.get("tags") or ()),
        author=row.get("author") or author,
        refs=refs,
        # In a store with [repos] the stamp names the target's repo, which the
        # name rule decides under the lock beside this write's other names:
        # `_stamped` takes it there.
        **({"_stamp_later": True} if later else
           {"provenance": _stamp(ctx, row["kind"], spec, external, t)}),
    )


_ITEM_NEEDS_NAMES = ("item scope requires at least one name: it has no catalog. "
                     "Other scopes sweep a command configured under [catalogs] in symbion.toml")


def seed_names(ctx: Ctx, scope: str, names) -> list[str]:
    """The UNLOCKED preview behind `arc seed --dry-run`: the names a real seed
    would resolve. A sweep is the catalog verbatim; explicit names resolve as
    `seed` will, minus the lock (nothing is written, so no race to close).

    Raises ValueError where cli._seed_names raised SystemExit: an exit is a
    CLI concept, and a GUI caller needs something it can put in a dialog."""
    for n in names or ():
        check_name(scope, n)
    if scope == "item":
        if not names:
            raise ValueError(_ITEM_NEEDS_NAMES)
        return [catalog.nfc(n) for n in names]
    ctx.consulted.add("catalog")
    if not names:
        return catalog.names(ctx.cfg, scope)
    return canonicalize_names(ctx, scope, [catalog.nfc(n) for n in names])


# ---- provenance reporting ----
def verdict_state(cfg, n, head: str | None = None) -> tuple[str, int | None]:
    """A verdict row's (state, distance). An open status+verdict row with
    no result is `pending`: its stamp is where it was registered, before the
    run, and `current` against that stamp read as run (2026-09-29). The
    result, not the open status, is the evidence of a run: two adopter
    stores keep finished verifications open under a two-bit kind, and those
    ran at their stamp. `resolve` restamps a pre-registration, and from then
    on it reads as any check does. `head` is gitref.head_sha's, for a
    caller that reads many rows against one HEAD."""
    if n.spec.status and store.read_status(n) == "open" and not store.has_result(n.result):
        return ("pending", None)
    return gitref.check_state(cfg, n.provenance, head)


def why_unverifiable(prov) -> str:
    """Which of the three causes `gitref.check_state` collapsed into
    ("unverifiable", None). Same precedence as check_state itself. Without
    this the GUI badge cannot say WHY, and a dirty stamp -- the check's own
    claim made against a tree nobody can reconstruct -- reads identically to
    a squashed sha."""
    if not store.stamp_sha(prov):                # no stamp at all is `unstamped`
        return "stamp names no commit"
    if prov.get("dirty"):
        return "dirty tree"
    return "commit unavailable"


def rewritten_words(s) -> str:
    """What follows `rewritten` or `committed` for a gitref.Successor: the
    commit the run's became, or the one that holds its tree, the tree test,
    and that commit's own state. An unknown tree gets no word, so it reads
    as neither answer (the rewritten-stamps design); `committed` has none,
    its tree is the same by construction."""
    tree = {True: ", same tree", False: ", tree differs"}.get(s.same_tree, "")
    rel = s.state if s.distance is None or s.state == "current" else f"{s.state} {s.distance}"
    return f"as {s.sha[:7]}{tree}, {rel}"


# The most a dropped file may weigh: NiceGUI's socket takes a message of up
# to 1 MB (python-socketio's default, which NiceGUI keeps), and the file
# viewer reads at most 500,000 characters (the drop design, 2026-10-15).
DROP_BYTES = 500_000


def object_path(ctx: Ctx, typ: str | None, name) -> Path | None:
    """The file a `typ:name` target names, resolved: under the store's docs/
    for `doc`, else under the type's checkout. None with no root or no name,
    or when the name leads out of its root (`..`, a symlink out): a name is
    typed text."""
    cfg = None if typ == "doc" else ctx.cfg.for_type(typ)
    root = ctx.store_dir / "docs" if cfg is None else cfg.work_root
    if not root or not name:
        return None
    root = Path(root).resolve()
    path = (root / name).resolve()
    return path if path.is_relative_to(root) else None


def as_dropped(path: Path) -> str | None:
    """A file's text as a browser reads a dropped one (TextDecoder): UTF-8,
    a leading BOM dropped, CRLF kept. None for a file that cannot be
    dropped: too big, or not UTF-8."""
    try:
        if path.stat().st_size > DROP_BYTES + 3:        # 3: a BOM
            return None
        return path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def known_files(ctx: Ctx, name: str, text: str) -> list[tuple[str, str]]:
    """Every (type, name) a catalog lists whose file has the base name `name`
    and holds `text`, read as a dropped file is. A browser gives a dropped
    file's name, never its path, so the content decides. A file two catalogs
    list (init's template pairs `file` with `test`) is one file, under the
    first type."""
    base = catalog.nfc(name)
    hits, seen = [], set()
    for typ in sorted(ctx.cfg.catalogs):
        try:
            names = catalog.names(ctx.cfg, typ, allow_empty=True)
        except catalog.CatalogError:
            continue                    # a broken catalog knows no file
        for n in names:
            if catalog.nfc(n).rsplit("/", 1)[-1] != base:
                continue
            path = object_path(ctx, typ, n)
            if path and path not in seen and path.is_file() and as_dropped(path) == text:
                seen.add(path)
                hits.append((typ, n))
    return hits


def _doc_name(name: str) -> str:
    """A doc's name as `save_doc` takes it, NFC'd: a path inside docs/ with
    no part that is empty or starts with a dot. A dropped `.gitignore`
    would change what git sees in docs/."""
    name = catalog.nfc((name or "").strip())
    if (not name or name.startswith("/") or "\\" in name
            or any(not p or p.startswith(".") for p in name.split("/"))):
        raise ValueError(f"cannot save a doc as {name!r}: name a path inside docs/, "
                         f"with no part that is empty or starts with a dot")
    return name


def save_doc(ctx: Ctx, name: str, text: str) -> str:
    """Write `text` to the store's docs/NAME and return NAME. It never
    overwrites: NAME holding the same text writes nothing, and other text
    refuses. The file is made exclusively, so two writers cannot both make
    one name."""
    if store.read_only():
        raise store.ReadOnly()
    if catalog.untrusted(ctx.store_dir):
        raise store.Untrusted()
    name = _doc_name(name)
    path = object_path(ctx, "doc", name)
    if path is None:                    # a symlink in docs/ that leads out
        raise ValueError(f"cannot save a doc as {name!r}: it leads out of docs/")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8", newline="") as f:
            f.write(text)
    except FileExistsError:
        if as_dropped(path) != text:
            raise ValueError(f"docs/{name} holds other text; give the doc another name") \
                from None
    return name


def free_doc_name(ctx: Ctx, name: str, text: str) -> str:
    """`name`, or the first `stem-2.ext`, `stem-3.ext` … that `save_doc`
    takes: free, or holding `text` already."""
    name = _doc_name(name)
    stem, dot, ext = name.rpartition(".")
    if not stem or "/" in ext:          # no extension: `notes` -> `notes-2`
        stem, dot, ext = name, "", ""
    for k in itertools.count(1):
        cand = name if k == 1 else f"{stem}-{k}{dot}{ext}"
        path = object_path(ctx, "doc", cand)
        if path is None:                # under a symlink out: every number is too
            raise ValueError(f"cannot save a doc as {cand!r}: it leads out of docs/")
        if not path.exists() or as_dropped(path) == text:
            return cand


def retag(ctx: Ctx, note_id: str, *, add=(), rm=(), author) -> store.Note:
    """Add and remove tags on a note, as one superseding row.

    `--add-tag` / `--rm-tag` were five inline lines in cli._dispatch with no
    function to call, so the GUI star button had nothing to reuse. They also
    read the NAMED row's tags while store.supersede fast-forwards to the chain
    tip, silently dropping any tag added between the two. This walks to the tip
    first, so the merge and the write agree about which row they are editing.

    A bare string is one tag, not its letters: `set("priority")` is six
    characters, and the GUI star button is exactly the caller that passes
    one."""
    add = [add] if isinstance(add, str) else add
    rm = [rm] if isinstance(rm, str) else rm
    notes = store.load(ctx.store_dir)
    cur = store.chain_tip(notes, note_id)
    tags = (set(cur.tags) | set(add)) - set(rm)
    return store.supersede(ctx.store_dir, cur.id, author=author, tags=sorted(tags))


# ---- writes ----
# `author` is keyword-only with NO default on every one of these. A write site
# that forgets it raises TypeError at the call rather than writing a plausible
# wrong row into an append-only file -- the bug (author="claude" on human
# work) that the research notebook symbion was extracted from stopped by
# convention, made structural here.

def add(ctx: Ctx, row: dict, *, author: str) -> store.Note:
    return add_many(ctx, [row], author=author)[0]


def add_fields(ctx: Ctx, fields) -> list:
    """Store-shaped rows -> notes, names resolved under the lock.

    A caller here has already bypassed `fields_from_row`'s own author
    stamping, so the per-row guard below is what stands between a forgotten
    author and a plausible-looking row on disk -- `store.add_many` defaults a
    missing one to "unknown" rather than raising."""
    for i, f in enumerate(fields, 1):
        if not (f.get("author") or "").strip():
            raise ValueError(f"{_entry(i, len(fields))}author is required")
    # A --from-json row's own `"author": "@user"`; the flag's resolves in the CLI.
    fields = [{**f, "author": user_author(ctx.store_dir)} if f.get("author") == USER else f
              for f in fields]
    return store.add_many(ctx.store_dir, fields, target_types=ctx.target_types,
                          canonicalize=lambda rows: _stamped(ctx, canonicalize_rows(ctx, rows)),
                          refuse_twins=True)


def _stamped(ctx: Ctx, rows) -> list[dict]:
    """Each row with its target file's content as it is now (gitref.target_blob),
    read after the name resolves: the file is the one the stored name names.
    In a store with [repos], a verdict row's stamp is taken here too, in the
    repo its target resolved to (fields_from_row leaves it for here)."""
    out = []
    for i, r in enumerate(rows, 1):
        r = dict(r)
        if r.pop("_stamp_later", False):
            try:
                r["provenance"] = _stamp(ctx, r["kind"], ctx.kinds[r["kind"]], False,
                                         r["target"])
            except ValueError as e:
                raise ValueError(f"{_entry(i, len(rows))}{e}") from None
        out.append(r | {"target_blob": gitref.target_blob(ctx.cfg, r["target"]["type"],
                                                          r["target"]["name"])})
    return out


def add_many(ctx: Ctx, rows, *, author: str) -> list:
    """Every row is built and validated before any is appended, so a bad row
    leaves nothing behind to supersede."""
    return add_fields(ctx, [fields_from_row(ctx, r, author) for r in rows])


def kind_losses(n: store.Note, kind: str, spec) -> list[str]:
    """What moving `n` to `kind` (bits `spec`) drops from the head, each with its
    value, for the CLI and the edit dialog to name; the earlier version keeps
    them. Empty when the move drops nothing."""
    if kind == n.kind:
        return []
    off = n.spec.status and not spec.status
    return [*([f"status {n.status}"] if off and n.status else []),
            *([f"due {n.due}"] if off and n.due else []),
            *([f"its box on arc {n.arc_id}"] if off and n.arc_id and not n.spec.parked else []),
            *(["its answer choices"] if n.options and kind != "question" else [])]


def supersede(ctx: Ctx, note_id: str, *, author: str, append_body: str | None = None,
              add_refs=None, rm_refs=None, prepend_body: str | None = None,
              add_measurements=None, rm_measurements=None, external: bool = False,
              replace_body=None, options_seen=None, drop_added=False, **fields) -> store.Note:
    """Target, provenance and target_blob are INHERITED from the superseded row
    and never re-resolved (a tag added later is no re-reading of the file), so
    an edit that names no target needs no canonicalization -- a departed
    target stays editable. `refs`, if given, is new input: checked here,
    resolved under the lock by `canonicalize_rows`, which sees only `fields`
    -- never the inherited target or refs.

    A `target` given moves the entry, and is new input as `refs` is. Its
    `target_blob` is stamped anew under the lock, as `add` stamps one: an
    entry's commits-since count starts from the file it is on. A misfiled
    entry had no fix that kept its id (a tester, 2026-10-15). Provenance and
    target_blob are stamps, never input: neither passes.

    ONE exception, and it is this function's, not the caller's: resolving an
    OPEN status+verdict row (a pre-registration) re-stamps provenance, so the
    original row keeps the commitment sha and the resolving row carries the
    sha the verdict was made at. Any other supersede -- a body edit on the
    same row, a corrected verdict on a check -- inherits, because a
    correction is about the same run. The result requirement itself is the
    store's (check_fields); this only adds the stamp. That stamp is external
    when the registration's was, or when `external` says the verdict read
    something outside the repo; `external` on any other row refuses.

    The tip is read outside the store lock, so two concurrent resolves of the
    same open pre-registration can both read it open and both re-stamp, the
    second landing as a stamped correction to an already-resolved row -- the
    same race shape as `retag`, and equally no data loss.

    `refs` replaces the entry's refs; `add_refs` and `rm_refs` edit them.
    `options_seen`: the `options` given apply only while the tip's are
    still these (store's `_supersede_unlocked`). `drop_added` lets a whole
    new `body` drop the sections added below the tip's text."""
    for key in ("provenance", "target_blob"):
        if key in fields:
            raise ValueError(
                f"supersede cannot set {key!r}: it is inherited from the "
                f"superseded entry and never re-resolved (add a new entry instead)")
    if "target" in fields:
        fields["target"] = check_target(ctx, fields["target"])
    if "refs" in fields:
        fields["refs"] = check_refs(ctx.input_types, fields["refs"], ctx.kinds)
    if add_refs:
        add_refs = check_refs(ctx.input_types, add_refs, ctx.kinds)
    if rm_refs:
        rm_refs = check_refs(ctx.input_types, rm_refs, ctx.kinds)
    check_arc_targets(ctx, [*([fields["target"]] if "target" in fields else ()),
                            *(fields.get("refs") or ()), *(add_refs or ())])
    check_arc(ctx, fields.get("arc_id"))
    if add_measurements:
        check_measurements(add_measurements)
    if fields.get("options") is not None:
        fields["options"] = _stripped_options(fields["options"])
    restamp = False
    if fields.get("status") == "resolved":
        tip = store.chain_tip(store.load(ctx.store_dir), note_id)
        restamp = tip.spec.status and tip.spec.verdict and store.read_status(tip) == "open"
        if restamp:
            fields["provenance"] = _stamp(ctx, tip.kind, tip.spec, external
                                         or bool((tip.provenance or {}).get("external")),
                                         {"type": tip.target.type, "name": tip.target.name})
    if external and not restamp:
        raise ValueError("--external stamps the resolve of an open pre-registration (a kind "
                         "with status and verdict); any other entry keeps the stamp it has, "
                         "or has none")

    def canonicalize(f):
        f = canonicalize_rows(ctx, [f])[0]
        if "target" in f:
            f["target_blob"] = gitref.target_blob(ctx.cfg, f["target"]["type"],
                                                  f["target"]["name"])
        return f
    return store.supersede(ctx.store_dir, note_id, author=author, append_body=append_body,
                           add_refs=add_refs, rm_refs=rm_refs, prepend_body=prepend_body,
                           replace_body=replace_body,
                           add_measurements=add_measurements, rm_measurements=rm_measurements,
                           canonicalize=canonicalize, options_seen=options_seen,
                           drop_added=drop_added, target_types=ctx.target_types, **fields)


def seed(ctx: Ctx, arc_id: str, target_type: str, names=None, *, author: str,
         kind: str = "task") -> list:
    """`names` empty → a SWEEP: the catalog verbatim (strict — empty is an
    error), resolver run zero times. Given → EXPLICIT: NFC'd here, resolved
    under the lock against the catalog plus the ones before them. `item`
    has no catalog and is never resolved."""
    for n in names or ():
        check_name(target_type, n)
    if target_type == "item":
        if not names:
            raise ValueError(_ITEM_NEEDS_NAMES)
        return store.seed_arc(ctx.store_dir, arc_id, "item", [catalog.nfc(n) for n in names],
                              author=author, kind=kind)
    ctx.consulted.add("catalog")
    stamp = lambda ns: gitref.target_blobs(ctx.cfg, target_type, ns)     # noqa: E731
    if not names:
        return store.seed_arc(ctx.store_dir, arc_id, target_type,
                              catalog.names(ctx.cfg, target_type), author=author, kind=kind,
                              stamp=stamp)
    return store.seed_arc(ctx.store_dir, arc_id, target_type, [catalog.nfc(n) for n in names],
                          author=author, kind=kind, stamp=stamp,
                          canonicalize=lambda ns: canonicalize_names(ctx, target_type, ns))


def create_arc(ctx: Ctx, name: str, description: str, scope: str,
                    *, author: str) -> store.Arc:
    return store.create_arc(ctx.store_dir, name, description, scope,
                                 author=author, legal_scopes=ctx.arc_scopes)


# Pass-throughs. They forward and nothing else, which looks like ceremony --
# but they are what makes "gui/ never touches store's writers" a property a
# test can check (tests/test_gui_seam.py) rather than a habit reviewers must
# remember. store.py has eleven writers; an allowlist can only be absolute if
# every legitimate GUI write has a door here.
def rename_arc(ctx: Ctx, arc_id: str, new_name: str, *, author: str) -> store.Arc:
    return store.rename_arc(ctx.store_dir, arc_id, new_name, author=author)


def archive_arc(ctx: Ctx, arc_id: str, *, author: str) -> store.Arc:
    return store.archive_arc(ctx.store_dir, arc_id, author=author)


def unarchive_arc(ctx: Ctx, arc_id: str, *, author: str) -> store.Arc:
    return store.unarchive_arc(ctx.store_dir, arc_id, author=author)


def describe_arc(ctx: Ctx, arc_id: str, description: str, *, author: str) -> store.Arc:
    return store.describe_arc(ctx.store_dir, arc_id, description, author=author)


def set_phases(ctx: Ctx, arc_id: str, names: list[str], *,
               author: str) -> tuple[store.Arc, int]:
    return store.set_phases(ctx.store_dir, arc_id, names, author=author)


def move_box(ctx: Ctx, entry_id: str, *, phase=None, before=None, after=None, top=False,
             author: str) -> store.Arc:
    return store.move_box(ctx.store_dir, entry_id, phase=phase, before=before, after=after,
                          top=top, author=author)


def reopen_and_place(ctx: Ctx, entry_id: str, *, phase=None, before=None, after=None,
                     top=False, author: str) -> tuple[store.Note, store.Arc]:
    """The GUI's only caller: a card dragged out of done."""
    return store.reopen_and_place(ctx.store_dir, entry_id, phase=phase, before=before,
                                  after=after, top=top, author=author)


def own_rows(ctx: Ctx, author: str | None = None, only=None):
    """keep() for the CLI's `commit`: this session's pending rows (store.own_rows);
    with `author` (`commit --author`), that author's rows no agent session wrote
    as well. In their place, a session that ran the summary's `--author NAME
    now` after its own writes left them, named as another session's (2026-11-23).
    `only`, entry ids (`commit --id` and `--tag`), narrows either to those."""
    mine = store.own_rows(ctx.store_dir, author_default(ctx.store_dir))
    theirs = store.own_rows(ctx.store_dir, author, sessionless=True) if author else lambda r: False
    return lambda r: (only is None or r.get("id") in only) and (mine(r) or theirs(r))


def undo(ctx: Ctx, note_id: str | None, *, author: str, apply: bool = True) -> dict:
    """Take back the store's last write if it is the caller's (store.undo),
    by the rule `own_rows` commits by: in an agent session, a write that
    session made; with none, a write no session made, of rows `author` wrote.
    # ponytail: an arc-only write carries no writer (an archive keeps the
    # arc's creator), so with no session any caller may undo one; record the
    # writer in the undo level if two people share a store without sessions."""
    key = store.session_key()

    def mine(last, rows):
        if key:
            return last.get("session") == key
        return not last.get("session") and all(r.get("author") == author for r in rows)
    return store.undo(ctx.store_dir, note_id, mine, apply)


def elsewhere(ctx: Ctx) -> bool:
    """The store is another project's (Ctx.followed_owner), and the cwd is in
    neither that project nor the store. A commit from there takes no file but
    the new docs its rows name and the paths `--take` names: a dogfood row's
    commit from another project took two files a session of the store's own
    had changed, and its push shipped them (2026-10-31). A store with [repos]
    has no one owner to follow: it is another's where the cwd is in no repo it
    lists and no `.symbion` there names it (2026-12-20). A store no project
    claims is never another's."""
    outside = ctx.followed_owner or (bool(ctx.cfg.repos) and ctx.cfg.here is None
                                     and ctx.tree_default != ctx.store_dir)
    return outside and not Path.cwd().resolve().is_relative_to(ctx.store_dir)


def _doc_paths(ctx: Ctx, rows) -> list[str]:
    """The docs/ files, store-relative, that `rows` name as target or ref. A
    name that leads out of docs/ names nothing: `doc:../notes.jsonl` would
    stage every pending row."""
    names = sorted({o.get("name") for r in rows
                    for o in (r.get("target") or {}, *(r.get("refs") or ()))
                    if isinstance(o, dict) and o.get("type") == "doc" and o.get("name")})
    root = ctx.store_dir.resolve()
    paths = (object_path(ctx, "doc", n) for n in names)
    return [p.relative_to(root).as_posix() for p in paths if p and p.is_file()]


def docs_named(ctx: Ctx, keep) -> list[str]:
    """The docs/ files that the pending rows a commit takes name (_doc_paths)."""
    rows = store.pending_rows(ctx.store_dir)
    return _doc_paths(ctx, filter(store.with_bases(rows, keep), rows))


def commit(ctx: Ctx, message: str, *, author: str | None = None,
           everyone: bool = False, wrap: bool = False, as_author: str | None = None,
           take=(), only=None) -> bool:
    """A commit is not off this disk until a push, and a bare `git push`
    needs an upstream: set it here when the store has an origin, so the
    push hint the CLI prints works on the first try. With `author` (the
    GUI), only that author's pending rows go in, and the new docs/ files
    they name: a doc saved from the GUI had no other way in. With `everyone`,
    every row and file; else the caller's own rows (store.own_rows) and every
    file, or from another project (`elsewhere`) the new docs/ files they name
    and the store paths in `take` (`commit --take`, checked by the CLI): an
    edit to a tracked file goes in only when named, as symbion cannot tell
    who made it. The GUI's commit takes no `take`. `as_author`
    (`commit --author`) takes that author's rows no agent session wrote as well
    as the caller's. `only`, entry ids (`commit --id` and `--tag`), narrows the
    caller's rows to those, and the files to the new docs they name and `take`:
    subagents share their lead's session, so its commit of one batch took the
    next one's half-written rows and docs (2026-12-21). An empty `only` takes no
    row (`commit --files-only`).
    # ponytail: arcs.jsonl still goes in whole; stage it by line, as
    # _stage_kept does the rows, if a batch's ticks must wait too.
    `wrap` marks the caller's session's end: the message is the
    next session's handoff."""
    keep = (None if everyone else (lambda r: r.get("author") == author) if author
            else own_rows(ctx, as_author, only))
    named = bool(author) or (not everyone and (only is not None or elsewhere(ctx)))
    docs = docs_named(ctx, keep) if named else []
    ok = store.commit(ctx.store_dir, message, ctx.cfg, keep=keep, files=not named,
                      wrap=(author or author_default(ctx.store_dir)) if wrap else None,
                      paths=docs, edits=() if author else tuple(take))
    gitref.set_upstream(ctx.store_dir)
    return ok


def discard(ctx: Ctx, *, author: str, apply: bool = True, expect=None) -> dict:
    """Throw away what the GUI's commit would take for `author`, and the arcs
    `author` made since the last commit (store.discard). `apply=False` says
    what would go and writes nothing; `expect` refuses a plan that moved."""
    return store.discard(ctx.store_dir, lambda r: r.get("author") == author, author,
                         apply, expect)


def push(ctx: Ctx, *, capture: bool = False,
         timeout: float | None = None) -> subprocess.CompletedProcess:
    """`git push` the store; a bare push needs an upstream, so it is set
    first. At a terminal git's progress, prompts and refusals are its own
    words. `capture` is for a caller with no terminal (the GUI): they come
    back as text, and git may not prompt, which would wait forever. A
    `timeout` implies `capture`, and a push past it is stopped with every
    process it started (gitref.run_timed): `subprocess.TimeoutExpired`."""
    if store.read_only():
        raise store.ReadOnly()
    gitref.set_upstream(ctx.store_dir)
    if timeout is not None:
        return gitref.run_timed(["git", "-C", str(ctx.store_dir), "push"], timeout)
    kw = dict(capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL,
              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}) if capture else {}
    return subprocess.run(["git", "-C", str(ctx.store_dir), "push"], **kw)


@dataclass
class Pulled:
    """What `pull` did, a field for each line it says. `upstream` is the
    branch it merged (origin/main), for the commands it names."""
    error: str | None = None
    merged: int = 0
    splits: list = field(default_factory=list)       # (kept_id, new_id)
    dropped: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    toml_changed: str | None = None                  # "<sha> by <author>"
    old_client: bool = False
    upstream: str | None = None
    recovered: str | None = None                     # a killed pull's rows, put back
    old_head: str | None = None                      # HEAD before the merge, or a cut-off pull's
    brought: list = field(default_factory=list)      # ids of the rows the merges since it added

    def notices(self, ctx: Ctx) -> list[str]:
        """The lines of a pull the person reads too, not only the agent, at a
        terminal and in the GUI alike: a changed symbion.toml names commands
        symbion runs."""
        s = shlex.quote(str(ctx.store_dir))
        return [*([f"symbion.toml changed in {self.toml_changed}: it names commands symbion "
                   f"runs, so read it:", f"  git -C {s} diff {self.old_head[:12]} HEAD -- "
                   f"symbion.toml"] if self.toml_changed else []),
                *([f"a clone runs an older symbion: it commits as {ctx.cfg.git_name}, and its "
                   f"edits keep the side they replace; upgrade it"] if self.old_client else [])]


def _merged_since(ctx: Ctx, p: Pulled) -> None:
    """What the merges since p.old_head brought that a pull says: a change
    to symbion.toml, which names commands symbion runs, a commit an older
    symbion made (authored `git_name`), and the rows they added."""
    s, new = ctx.store_dir, f"{p.old_head}..HEAD"
    if config.CONFIG_FILE in gitref._git(s, "diff", "--no-renames", "--name-only", "-z",
                                         p.old_head, "HEAD").stdout.split("\0"):
        p.toml_changed = gitref._git(s, "log", "-1", "--no-show-signature", "--format=%h by %an",
                                     new, "--", config.CONFIG_FILE).stdout.strip() or "the merge"
        store.distrust(s, p.old_head)        # a pull a kill cut off before merge_upstream did
    p.old_client = ctx.cfg.git_name in gitref._git(
        s, "log", "--no-show-signature", "--format=%an", new).stdout.split("\n")
    p.brought = [r["id"] for r in store.added_rows(gitref._git(
        s, "diff", *store.PATCH, "--no-renames", p.old_head, "HEAD", "--", store.NOTES_FILE).stdout)
        if r.get("id")]


def pull(ctx: Ctx, *, timeout: float = 10, until: float | None = None) -> Pulled:
    """Fetch the shared store's origin, outside the lock, then merge its
    upstream around the pending rows (store.merge_upstream). What the merge
    brought is said (_merged_since), and so is what a pull a kill cut off
    after its merge brought. `until` is store._lock's: session start's pull
    gives up on a store another command holds (store.Busy)."""
    s = ctx.store_dir
    store.require_store(s)
    if not store.shared(s):
        return Pulled(error="this store is not shared: pull merges a shared store's "
                            "upstream (shared = true in symbion.toml)")
    try:
        store.shared_side(s)             # a clone with no user.name is refused by name
    except store.NoSide as e:
        return Pulled(error=str(e))
    p = Pulled()
    try:
        # Before the fetch: a killed pull's rows go back offline, and when
        # its merge left nothing to merge.
        p.recovered, p.splits, p.dropped, p.old_head = store.recover_pull(s, until)
    except RuntimeError as e:
        p.error = str(e)
        return p
    if p.old_head:
        _merged_since(ctx, p)
    if "origin" not in gitref._git(s, "remote").stdout.split():
        p.error = "no remote: this store exists on one disk"
        return p
    gitref.ensure_merge_driver(s)
    gitref.set_upstream(s)
    if why := gitref.fetch(s, timeout):
        p.error = why
        return p
    ref = gitref._git(s, "rev-parse", "--symbolic-full-name", "@{u}").stdout.strip()
    p.upstream = ref.removeprefix("refs/remotes/") or None
    if not ref or not gitref.behind(s):
        return p
    try:
        m = store.merge_upstream(s, ref, until)
    except store.Busy:
        if not p.old_head:               # nothing put back to say: the caller says it skipped
            raise
        p.error = "skipped the merge: another symbion command holds the store"
        return p
    except RuntimeError as e:
        p.error = str(e)
        return p
    p.merged, p.conflicts = m["merged"], m["conflicts"]
    p.old_head = p.old_head or m["old_head"]
    p.splits += m["splits"]
    p.dropped += m["dropped"]
    p.recovered = p.recovered or m["recovered"]
    if p.merged:
        _merged_since(ctx, p)
    return p


@dataclass
class Synced:
    """What `sync` did: its pull, then its push, which a pull that stopped
    holds (pushed None). `carried` is the commits not on origin before it."""
    pulled: Pulled
    pushed: subprocess.CompletedProcess | None = None
    carried: int | None = None
    timed_out: bool = False                          # the push ran past its timeout


def sync(ctx: Ctx, *, timeout: float = 30) -> Synced:
    """A shared store's commit, once made, at a terminal or in the GUI: pull,
    then push, so what reaches origin has merged what origin held. A push
    past `timeout` seconds is stopped (push)."""
    s = Synced(pull(ctx))
    if s.pulled.error or s.pulled.conflicts:
        return s
    s.carried = gitref.unpushed(ctx.store_dir)
    try:
        s.pushed = push(ctx, timeout=timeout)
    except subprocess.TimeoutExpired:
        s.timed_out = True
    return s
