# Adopting symbion in an existing project

A bootstrap reads this in full before it writes its first entry. `SKILL.md` covers
everything after; nothing here is needed again once the sources are retired.

The store starts empty and the project does not. A bootstrap fills it with a
working set, not a ledger: what a later session needs to not redo or misread
the work. Several hundred lines of scratch and a few hundred commits make two
or three dozen entries, and some scratch items turn out to be closed already.

**One store per repo, unless the repos change together.** A `check` stamps one
repo's HEAD, and a `commit` target lives in one repo. The hub the user works
from, and each satellite the work is about, get a store each when the work
stays in one repo at a time; the hub's store keeps only what is about the hub.
A project `SessionStart` hook in the hub running `symbion --dir ../<sat>-notes
summary` shows the satellite's store there, and the same `--dir` writes to it.
Repos whose changes go together (one change starts in one repo and ends in
another) share one store that lists them under `[repos]` (`catalogs.md`).

1. **A `file` catalog first.** Entries attach to files, one not yet committed
   included, through `file = "git ls-files --cached --others
   --exclude-standard"` under `[catalogs]` in the store's `symbion.toml`. `init`
   writes it on; in a store made before 0.14, uncomment it and `file = "git"`
   under `[renames]`. Add a pathspec when entries will attach only to code. `symbion arc seed --scope file
   --dry-run` lists its names. Without it, every entry is `item` or `project`. A
   store with `[repos]` has a type per repo instead. Other types come at step
   5, once the candidates show them.

2. **Sources.** A project's open threads and lessons sit wherever its
   sessions left them, and each project leaves them somewhere new. A
   bootstrap sweeps for all of them. Places they have been:
   - untracked or gitignored scratch (`TODO.md`, `IDEAS.md`, `NEXT_SESSION.md`,
     `.superpowers/`), often the only copy: `git ls-files --others --directory`
     lists both, and dependency and build folders, which hold none;
   - tracked docs (`TODO.md`, `AGENTS.md`, `CLAUDE.md`, `NOTES.md`,
     `docs/audits/`): `git ls-files` lists them;
   - Claude Code memory;
   - retros and handoffs;
   - another store on the machine, where a session elsewhere wrote about this
     project before it had a store of its own;
   - a folder beside the repo that belongs to the project but sits outside
     it, which a tracked file comes from with nothing in the repo saying so.

   A project renamed, or carved from another, keeps sources under each earlier
   name (the git log or the README gives it): look in each place, and run each
   sweep below, under every name. Claude Code names a memory folder by its
   path with each character that is not a letter or a digit as `-`, so a
   name's folder is `ls -d ~/.claude/projects/*-"$(printf %s NAME | tr -c
   'A-Za-z0-9' -)"` (`my_app.v2` is `*-my-app-v2`). The glob also matches
   another project whose path ends in that name: `grep -h -m1 -o
   '"cwd":"[^"]*"' FOLDER/*.jsonl | sort -u` gives the paths a folder's sessions
   ran in, and one that is not this project's, now or earlier, is left out. A
   `memory` folder can be a symlink into another project's: `ls -ld` shows it,
   and `find` counts its files only with `-L`.

   Several of these sit outside the repo. A sandbox that reads only the
   workspace (Antigravity's auto mode) refuses them, and zsh reports a glob
   it cannot read, such as `../*-notes`, as `no matches found`: run those
   reads outside the sandbox (in agy, with `BypassSandbox`).

   What a source is decides what it gives. The only copy migrates, and step 7
   retires it. A tracked doc gets a pointer, never a copy, but a tracked TODO
   file is a list: its open items migrate, and step 7 retires it. Memory gives
   what no tracked file says. A retro or a handoff gives its open items, and any
   lesson that names a file and that no tracked file states. An agent
   instruction file that is gitignored, or whose every change the user
   reviews (a hook gates it, or the user said so), is the user's: its
   candidate rules go in as one arc, one `question` per rule.

   Two sweeps found sources nothing else did. The first covers the stores on
   the machine (`../*-notes`, and any a `.symbion` file names: `find ..
   -maxdepth 2 -name .symbion` lists those files), for the project's name and
   the names it goes by (a host, a domain). Each line names what it counted; a
   zero means only that the pattern matched nothing.

   ```bash
   for s in ../*-notes; do
     [ -f "$s/notes.jsonl" ] || { printf '%s: not a store\n' "$s"; continue; }
     n=$(symbion --dir "$s" list --all --grep '\b(<name>|<host>)\b' --json | jq length)
     printf '%s: %s\n' "$s" "${n:-failed, see above}"
   done
   ```

   The bootstrap reads each store that answers non-zero without `--json`, and,
   even at zero, each file under a store's `docs/` that a note above its line names. An
   entry there that names this project comes over, with that entry as its
   source; one that only shares a file name with this repo stays where it is. The
   second lists the sibling paths tracked files name, absolute and relative,
   and the siblings that share the repo's name. A `../` path is relative to
   its file. That sweep counts per file: read one file's lines with
   `git grep -n -F '../' -- FILE`, and skip a data file (a run's output, a
   fixture).

   ```bash
   r=$(git rev-parse --show-toplevel)
   d=$(dirname "$r" | sed 's/[][\.*^$(){}?+|]/\\&/g')
   git grep -h -o -I -E "$d/[^/\"' )\`]+" -- :/ | grep -v -x -F "$r" | sort | uniq -c
   git grep -c -I -F '../' -- :/
   ls -d "$r"*
   ```

   A tracked file generated from a folder there gets a `note` naming its
   source and the command that regenerates it.

3. **The git log since the last handoff strikes; it does not mint.** A
   bootstrap checks each open scratch item against HEAD (greps the function,
   runs the command it names) before it becomes an entry. A closed item gets no
   entry unless its body carries a lesson the commit does not. A commit body can
   carry an open item nothing else does (an assertion added and never run):
   the bootstrap mints that one.

4. **Kinds.** The schema table's descriptions map most items. Three do not map
   by their look:
   - A verification not run today is a `note` on its commit, pointing at the
     report. symbion stamps a `check` when it is written, so a late one reads
     `current` against today's HEAD.
   - What needs the user's call, not work, is a `question`; `resolve <id>
     --body "decided: …"` closes it with the answer. On a question with
     options, the chosen option's words go on a line of their own.
   - A bootstrap reads a `task` from a scratch file against the rest of that
     file: a ruling in its preamble goes into the task as the
     counter-position, or the bootstrap does not mint the task.

   The defaults fit most projects. A project mints a kind of its own when a
   class of entries recurs that no default's description fits. Stores in use added
   `anomaly` (a reading nobody can explain yet, resolved by the explanation;
   `status`); `measurement` began the same way, in several stores, before it
   became a default. A kind adds only a name and its description: the bits are
   all symbion acts on, but for `question`, the one kind that takes `--option`.
   The name pays when someone filters by it (`list
   --kind`), or when it gives a class its own place at session start, which
   deals one open entry of each kind in turn. A topic is a tag, not a kind.
   `[kinds]` replaces the defaults, so a new kind goes in beside the defaults
   the project keeps, with a `when` line: `symbion schema` prints it to every
   writer choosing a kind, and the web page shows it beside the kind, in the
   sidebar and the help. A label renamed once entries use it needs the one-time
   `sed` the starter `symbion.toml` gives.

5. **Target types.** `item:` takes any name, and a near spelling of one is a
   second item. When several candidates are members of one kind of object (a
   host, a test, a metric, a board), that kind earns a catalog type of its
   own. Its names then match one list, a misspelling gets a `did you mean`,
   `arc seed` makes one task per member, and `arc reconcile` notices a member
   that left the list.

   The list usually exists already, somewhere the project keeps it. Catalogs
   in use print:
   - the hosts in an inventory file (`grep -E '^[a-z]' inventory.txt`);
   - the keys of a JSON file the project generates (`jq -r '.runs | keys[]'
     out/runs.json`);
   - a registry in the project's code (`python3 -c 'import m;
     print(*m.REGISTRY, sep="\n")'`);
   - the directories that hold a marker file (`git ls-files '*/agent.yaml' |
     sed 's#/agent.yaml##'`);
   - test ids (`catalogs.md`, "Seed");
   - a fixed list typed in place, for hardware serials (`printf '%s\n' A1 B2`);
   - a narrower or wider `file`: code only (`… '*.py' '*.sh'`), or a
     gitignored file entries attach to (`… --others --ignored --exclude-standard
     -- CLAUDE.md`).

   A resolver comes with a catalog whose names the built-in match gets wrong:
   - numbers, where a near value becomes a second target (`3.1416` is not a
     substring of `3.14159`);
   - names with aliases or formats (a domain with and without `www.`, a
     version as `v1.2` or `1.2.0`), which the resolver reduces to one form;
   - a set no list holds yet (people, places): a catalog over the names entries
     already use, whose resolver mints the canonical form at the first
     sighting.

   When the list holds every legal name (an inventory's hosts, a fixed set of
   services), `[resolvers] TYPE = "closed"` refuses a name it does not list,
   so a typo never becomes a second target. Leave `file` open: a closed `file`
   refuses an entry on a file not yet made.
   A gotcha on a host or a service never fires on its name: put the trap on the
   file where it bites (`catalogs.md`).

   When the list's names change by plan (a migration renames every metric),
   `[renames] TYPE` maps old to new, and reconcile follows them.

   A kind with a handful of members and no list stays `item`, and so does one
   whose list no command can print yet. A bootstrap runs `arc seed --scope TYPE
   --dry-run` on a new type before its first entry: the names it prints are the
   names entries will match. A long command lives in the store's `tools/`, run as
   `"$SYMBION_DIR"/tools/x.sh`. A pipe checks its producer with `out=$(…) &&`:
   `sh` is dash on Debian and Ubuntu, which refuses `set -o pipefail`.
   `catalogs.md` has the rules for catalogs, resolvers and renames.

6. **The candidate table.** A bootstrap shows the user a table of the
   candidates (kind, target, one line, source), step 7's `decision` among
   them, and waits for their go. An
   autonomous run with no user to ask writes, and puts the table in its final
   report. The bootstrap writes the entries as one `add --from-json -` (`add -h`
   lists the keys), and symbion writes none unless every line passes. Once
   committed, entries are append-only.

7. **Retiring the sources.** A bootstrap retires every source that migrated,
   in the same session, so no list survives in two places. A file to delete
   goes on a list the user runs at the end of this step. An edit in place (a
   `MEMORY.md` line, a shared file's section) the bootstrap makes itself.
   - **Scratch.** Untracked, or tracked with changes HEAD lacks (`git diff
     --quiet HEAD -- FILE` exits 1): a verbatim copy goes under
     `<store>/archive/` with `git add -f` (a scratch directory can carry its
     own `.gitignore` of `*`), and the file goes on the delete list. Tracked
     and unchanged: the delete list; git keeps it. First, the bootstrap fixes
     the tree's references to it, and carries its preamble (what the file was
     for) into the project `decision` that records the migration. A scratch
     file shared with other projects is still theirs: after the archive copy,
     the bootstrap replaces only this project's section, with a pointer naming
     each new entry.
   - **The handoff file.** Each item no entry, instruction or memory holds
     becomes an entry: a trap is its file's `gotcha`, and a practice that names
     the failure behind it is a `task` tagged `practice` on the instruction
     file it belongs in. The bootstrap copies the file to `<store>/archive/`
     and puts it on the delete list now, by hand: a tool that rewrites it at
     session end keeps the migrated threads in it. From then on the wrap's
     commit message is the handoff (`wrap.md`). With continuity 0.21.0 or
     later, sessions end with `/wrap -j`, which writes no handoff file. With an
     older continuity the file stays, its open-threads section replaced by one
     naming this store and the commands that read it. When it goes a week
     unchanged before a wrap, the session-start summary names it. If the user
     says no tool writes it now, its items go in, and the file is retired as
     above.
   - **Claude Code auto-memory** (`~/.claude/projects/<slug>/memory/`), where
     the project uses it. The bootstrap copies migrated topic files to
     `<store>/archive/claude-memory/`, puts them on the delete list, and
     removes their `MEMORY.md` lines. `MEMORY.md` then states the split: memory
     keeps how to work with the user and context no object holds; the rest is an
     entry. Auto-memory stays on. A memory dir copied when this repo was carved
     from another holds that project's files too, and a pair may have drifted:
     the bootstrap compares each pair with `cmp`, archives the superset, and
     lists only the subset copies for deletion. A memory dir that is a symlink
     into another project's is one copy that both load: what goes from it goes
     from both, so each file and `MEMORY.md` line there is the user's call, with
     both projects named.
   - **Entries in another store.** Each entry that moved gets `symbion --dir <store>
     resolve <id> --body "moved: <new id>"`, then `symbion --dir <store>
     commit`. A plain entry has no status: it takes `supersede <id> --add-tag
     retired --append --body …`. When both projects touch the object (a shared
     host), the migration's `decision` names the store that owns it.

   **The deletes are the user's to run.** An agent's own `rm` over migrated
   sources can be refused as irreversible, an `echo rm` dry run included, and
   one refusal forbids the delete by every other route. So the bootstrap runs
   `symbion commit` first: it names any path under `archive/` that a copied
   tree's own `.gitignore` hides, and the `git add -f` that takes it. The store's
   `.gitignore` leaves `__pycache__/` and `.DS_Store` out unnamed, so the counts
   below differ by those. Then it makes two checks for each copy:
   `cmp` against its archived twin says the copy is faithful, and `git -C
   <store> ls-tree -r --name-only HEAD archive/<src> | wc -l` against `find
   <src> -type f | wc -l` says the commit holds it. `cmp` alone passes on a
   copy git ignored, and `git ls-files` on one staged and never committed. The
   bootstrap ends the step on the list and one line to run, `rm -r -- <paths>`,
   with the word that the copies are archived and committed. Where the list
   holds tracked files, edited ones too, a second line commits their deletion in
   the project:
   `git commit -m "<files> moved to the symbion store" -- <tracked paths>`.

   Last, it writes at least one `check --external` on the migration: what the
   check covers is the store, not the repo.
