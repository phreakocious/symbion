# `symbion summary --waiting`: only what waits on the reader (2026-12-27)

## Why

An agent in an hourly loop asks one thing of the store at each tick: did the user
answer? The whole summary says so in its first block and then prints everything
else that is open, so ticks skipped it. They searched by the user's name and a time
window instead, or grepped the summary's text, and an answer once waited hours.

## Design

`symbion summary --waiting` prints, and nothing else:

- each open entry whose newest word is someone else's: the `wait on you` block, by
  its rule (`summary.waits`), without the cap;
- each entry the reader raised or closed that someone else has since closed, or
  written to, and the reader has not written on after that;
- `nothing waits on you` when there is neither. Silence would read as a failure.

An entry leaves the list when the reader writes on it, open or closed: a closed one
takes `supersede ID --append`. So a tick whose output was cut or lost loses no
answer, and the same command says the same thing twice.

**The closed part does not use the summary's floor.** There, a `closed by` line goes
once anyone writes under the reader's name, which under one agent name is any
session, minutes later. An hourly tick would have read `nothing waits on you` over an
answer. Here the floor is the session's start when that is the earlier. With no
session it is the summary's. An entry this session closed in the user's words is
not listed: it knows.

**For a person** (`$SYMBION_AUTHOR` unset, no agent's shell), `you` is the store's
`git config user.name` and the rule is the browser's (`summary.asks`): open
questions, and their own entries, whose newest word is someone else's. By the
agent's rule every task an agent ever wrote waits on the person. No closed part: an
agent closing the person's task asks nothing of them.

## Approaches not taken

- **What is new since the last look.** Shorter, but an answer printed once is lost
  with that output: the failure this is for.
- **Document `list --author NAME --since 70m`.** No code, but it needs the name the
  user writes under, of which there can be two, and a window that fits the tick.

## Not in it

- What asks nothing: a note or a decision the user wrote, a parked idea, a
  pre-registration. A write's own news (`N new from others`) names those, and
  `list --author NAME --since WHEN` lists them.
- `--json`: `summary --full --json` holds the open ones under `waiting`; its `closed`
  keeps the summary's floor.
- A pull. In a shared store an answer from the other side needs `symbion pull` first,
  as every read does.
