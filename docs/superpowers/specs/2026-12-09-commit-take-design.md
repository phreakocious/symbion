# Commit from another project's tree: an edit goes in when you name it (2026-12-09)

## Why

From another project's tree, `commit` must not take another writer's half-written
edit to a store file, and must let a session take its own. Since 2026-11-25 it
guessed the writer: an edit to a doc went in when this session "brought the doc
in", that is, when the commit that added the doc took an entry this session now
holds (`api.docs_brought`). The guess fails three ways:

- another session's edit to that doc goes in too;
- it lapses when the session marks do, after a week;
- an edit keeps an entry's id, so a session that appends to or resolves an older
  entry becomes its bringer, and its commit takes every edit to the docs that
  entry names, another session's half-written one included (reproduced
  2026-12-09, for an append and for a resolve).

symbion records neither who wrote an edit nor what a doc held when an entry named
it, so no rule over its own records can tell. The agent that made the edit knows.

## Design

- From another project's tree, `commit` takes its entries, `arcs.jsonl`, and the
  docs its entries name that no commit holds yet (unchanged). It leaves every other
  changed file and names it (unchanged).
- `commit --take PATH` (repeatable) takes that file's whole current change as
  well, whoever made it: naming a file cannot split two writers' edits in it.
  PATH that is absolute or starts with `./`, `../` or `~` is read from where you
  stand; any other PATH is read from the store's root. Its own rule, not a `file:`
  target's, which looks names up in a catalog.
- One change inventory serves the dry run, the commit and the left line: the
  store's changed paths by plumbing, `diff-index --no-renames HEAD` and the
  untracked files (a porcelain `git diff` rewrites the index, and renames hide an
  old path). A deleted path is a change and need not exist. A rename is two paths:
  name both, or a directory holding both. A directory takes every changed path
  under it, files in an untracked directory and deletions under a removed one
  included.
- `notes.jsonl` is never a `--take` path: entries go in by session, and `--all`
  takes every one. Naming it refuses; a directory skips it.
- Every PATH is checked before anything is staged. One outside the store, with no
  change to take, or naming `notes.jsonl` refuses the whole commit, exit 2,
  naming the path as resolved:

      error: --take /x/other/notes.md: not in the store ../p-notes
      error: --take docs/x.md: no change to take in ../p-notes
      error: --take notes.jsonl: entries go in by session; --all takes every entry

- `--take` means the same in the store's own tree and beside `--all`: it is
  checked as above and adds nothing they do not already take. `--dry-run --take`
  lists PATH under what it would commit. `--wrap` keeps its empty commit. The
  GUI's commit (`api.commit(author=...)`) takes no `--take` and keeps leaving
  every tracked edit.
- The left line, as `commit` prints it now, names the flag:

      left uncommitted, as the store is another project's: 2 files: docs/x.md, .gitignore; symbion --dir ../p-notes commit --take PATH takes one you changed, --all takes them all

  and the dry run's header does too:

      would leave, as the store is another project's: 2 files (--take PATH takes one you changed)

- The last line repeats the left files, at most three and then `+N more`. A
  commit's output is often cut to its last line or two by a pipe (measured
  2026-12-09), and a session that missed the left line left its edit uncommitted
  (2026-11-24). The left line moves below the news and archive lines, so only the
  push lines follow it, and each line that can end the output carries the tag:
  the unpushed line, `no remote: this store exists on one disk`, and each way a
  shared store's push ends (pushed, not pushed on an error or a stopped pull,
  timed out, failed). With none of them, as in a `local_only` store, the left line
  is the last line and carries no tag. With an origin:

      1 commit not on origin: symbion --dir ../p-notes push (left uncommitted above: docs/x.md, .gitignore; --take PATH takes one you changed)
- `api.docs_brought` goes, with its two `ponytail` limits and the sentence in
  mechanics.md that names them. `store.commit`'s `edits` carries the `--take`
  paths instead. The session marks stay: other readers use them.

## Text the user reads

- `commit -h`, new: `--take PATH`: "also take the whole current change to PATH, a
  file or directory in the store: from another project's tree a commit leaves
  every changed file but arcs.jsonl and the new docs its entries name. PATH is
  read from here when absolute or ./, ../ or ~, else from the store's root.
  Repeatable". `--all` loses "or first committed by this session".
- SKILL.md, Saving, the clause "(from another project's tree, only `arcs.jsonl`
  and the docs they name, new or first committed by this session)" becomes "(from
  another project's tree, only `arcs.jsonl` and the new docs they name: add
  `--take PATH` for a file you edited)": about as long as the clause the user kept
  on 2026-11-26, and it says what to do.
- mechanics.md, Store commits, and docs/guide.md say the same, and that symbion
  cannot tell who made an edit, so an edit goes in only when you name it, whole.

## Approaches considered

1. **Name the edit (`--take`): chosen.** No guess to explain; works for an edit
   made by a script or at a terminal. Costs one more call when a session edits a
   tracked file from another tree, and relies on the agent reading the left files,
   hence the last line.
2. **Record each doc edit in the agent hooks.** Exact for edits made by a tool,
   blind to one made by a shell command or a script, and code in every harness's
   hook.
3. **Stamp a doc's content hash on each entry that names it**, and take an edit
   that still matches. Automatic for "edit, then write an entry naming it", but an
   append to the same entry leaves the edit unless it names the doc again, and an
   entry that cites another session's half-written doc vouches for it.

## Not in scope

The store's own tree, where a commit takes every changed file. Which new docs a
commit takes. Stamping a doc's content on entries.

## Reverses

The 2026-11-25 decision that a commit from another project's tree takes an edit to
a doc this session brought in. The decision gets a dated note.

## Left to the builder

- The change inventory replaces `_commit_files`' porcelain read. The index test
  that held `docs_brought` (tests/test_gitref.py) holds the inventory instead.
- `docs_brought` leaves the API lists in tests/test_api.py and the docstrings of
  `api.commit`, `api.elsewhere`, `store.commit` and `cli._commit_files`.
- Tests, each watched failing on a broken copy: the reproduced sequence (an edit to
  an older entry no longer takes another session's edit, and the commit names it on
  its last line); `--take` takes a named edit, a deletion, both halves of a rename,
  and a directory; each refusal, with nothing staged and notes.jsonl's lines in
  their order; the dry run's listing; the last line with an origin, with no remote,
  in a `local_only` store, and on one shared-store push result; the GUI commit still
  leaving a tracked edit.
