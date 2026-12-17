# Warnings on the id line

**Date:** 2026-12-01
**Status:** Built (42d8db9).
**Relates to:** the count on the id line (2026-11-26, `_IdsLast` in cli.py), which this
extends, and reverses in part.

## The need

An agent's shell gives a write one stream for stdout and stderr, and agents pipe a
write through `2>&1 | tail -1` to keep its id. The id prints last, so every note above
it is dropped. Since 2026-11-26 the id's line ends `(N lines of notes above)`, but the
habit holds, and a dropped note cannot be read again: a rerun writes a twin.

The cost is highest for a warning. On 2026-11-30 a resolve stored a commit ref that git
did not know. symbion printed `git does not know commit ...`, the tail dropped it, and
the session reported that symbion said nothing.

On 2026-11-26 the user chose the count over naming each note on the id line. On
2026-12-01 the user reversed that: the choice was made without seeing what a dropped
warning costs.

## Goals

- A warning that a write printed reaches an agent that kept only the last line.
- Nothing changes where the streams are apart: a terminal, a `$(...)` capture, a
  stderr kept separately, a Windows or OpenBSD pipe.
- The id stays the line's first field.

Not a goal: changing the habit. Not a goal: carrying every note.

## Approaches

- **A, chosen: warnings move to the id line, the rest stays counted.** Works in any
  one-stream shell, with or without a hook.
- **B: each note's first line on the id line.** No classification, but the warning
  sits behind advice on a long line.
- **C: a PostToolUse hook re-delivers the dropped notes from a session cache.** Carries
  every note, but needs the hook, adds work to a call that runs every turn, and does
  nothing for a script.

## The design

- **Two classes of note.** A *warning* says the write stored or did something other
  than what was typed, or that the stored row is likely wrong: an unknown commit or
  cited id, a future time, a catalog miss, a name resolved to another, a new item or
  tag that may be a typo, a field, ref or section dropped, an identical entry so
  nothing was written, a gotcha the hook will not print or will clip, `read X as Y`,
  a supersede applied to the chain's head, a due date already past, a question that
  reads unanswered, a verdict with no `--checked`, an entry on an archived arc. A
  *notice* is advice for the next write or the session: length, the lead hint, open
  neighbours, options still offered, a dirty tree, a whole-result resolve, not
  committed.
- **`_warn(text)`** prints a warning. Outside `_IdsLast` it prints `note: TEXT` to
  stderr, as today. Under `_IdsLast` it holds the text, and `release` prints it on the
  last id's line instead of above it. Both streams go to one reader there, so moving
  it loses it for no one.
- **News ids are copied.** The block for entries written by someone else stays above;
  the id line adds `N new from others: ID, ID`.
- **The line:** `ID  note: A; note: B; 2 new from others: X, Y  (N lines of notes
  above)`. A held warning's newlines become spaces. No length cap: each note already
  merges a batch into one line and caps its own list. (2026-12-16: three did not. A
  past due date, a time ahead of the clock and a new item each warned once per row;
  each is now one line per batch.)
- **Verbs:** add, resolve, supersede and arc seed, the ones `_IdsLast` wraps.
- **A tool that reads notes from a transcript** finds one after an id on the same line,
  not only at a line's start.

## Left to the builder

The exact list of `_warn` call sites, from the classes above. How the news ids reach
`release`. Whether the twin case, which prints its id and returns, needs its own path.

## Checks

- A one-stream write with an unknown commit ref ends with the id and the warning on
  one line, and the warning is printed nowhere above it.
- A terminal write and a split-stream write print as before.
- Each new test fails on a copy with the change broken.
- Whether it helps: over the weeks after release, the share of id-line warnings that
  agents act on, against the share for the same warnings printed above.
