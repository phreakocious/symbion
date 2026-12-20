from __future__ import annotations

import asyncio
import re

import pytest

pytest.importorskip("nicegui")

from nicegui import ui                      # noqa: E402
from nicegui.testing import User            # noqa: E402
from nicegui.testing.user_interaction import UserInteraction   # noqa: E402

from symbion import api, store              # noqa: E402
from symbion.gui.notes import changes, diff_blocks, edited, preview, render_note   # noqa: E402

from _cards import _until, bodies, button, not_see, part, parts, template   # noqa: E402

pytestmark = pytest.mark.usefixtures("tmp_store")


async def test_renders_body_kind_and_tags(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "project", "name": None},
                      "checked": "the suite", "result": "412 passed",
                      "body": "ran on a clean tree", "tags": ["release"]},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("ran on a clean tree")   # markdown body
    assert part(user, "note-kind").text == "check"  # kind chip: "check" is also in "checked:"
    await user.should_see("412 passed")            # check result
    await user.should_see("#release")              # tag chip
    await user.should_see("ada")                   # author


async def test_check_badge_says_why_it_is_unverifiable(user: User, repo, tmp_path):
    """check_state collapses three causes into 'unverifiable'; the badge must
    say which, or a dirty stamp reads like a squashed sha."""
    ctx = api.resolve(str(tmp_path))
    n = store.add(tmp_path, kind="check", target={"type": "project", "name": None},
                  checked="x", result="y", author="t",
                  provenance={"sha": "0" * 40, "dirty": True})

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("unverifiable")
    await user.should_see("dirty tree")


async def test_a_row_with_no_body_leads_with_its_target(user: User, repo, tmp_path):
    """A seeded box has no text: its target is what it says, and the card
    led with an empty line and put the target in a chip below. Both
    directions: a row with a body keeps its target chip and no headline."""
    ctx = api.resolve(str(tmp_path))
    bare = store.add(ctx.store_dir, kind="task", target={"type": "item", "name": "alpha"},
                     author="ada")       # add refuses a bodiless task off an arc
    said = api.add(ctx, {"kind": "task", "target": {"type": "item", "name": "beta"},
                         "body": "words"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, bare, lambda: None, author="ada", show_target=True)

    @ui.page("/u")
    def page_u():
        render_note(ctx, said, lambda: None, author="ada", show_target=True)

    await user.open("/t")
    await user.should_see("alpha")
    [lead] = parts(user, "note-headline")
    assert lead.props["href"] == "/object?type=item&name=alpha"
    assert len(parts(user, "note-target")) == 1, "the headline, not a chip too"
    await user.open("/u")
    await user.should_see("words")
    await not_see(user, "note-headline")
    assert len(parts(user, "note-target")) == 1


async def test_a_row_with_no_body_on_its_own_page_leads_with_its_arc(user: User, repo, tmp_path):
    """On the object's own page the target is the page: the arc is what is
    left to say, by its name, and the arc chip would say it twice."""
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "Audit for accuracy", "d", "item", author="ada")
    [n] = api.seed(ctx, act.id, "item", ["alpha"], author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada", show_target=False)

    await user.open("/t")
    await user.should_see("Audit for accuracy")
    [lead] = parts(user, "note-headline")
    assert lead.props["href"] == f"/arc?id={act.id}"
    await not_see(user, "note-arc")


async def test_a_check_with_no_stamp_reads_unstamped(user: User, repo, tmp_path):
    from datetime import datetime, timedelta
    ctx = api.resolve(str(tmp_path))
    five = (datetime.now().astimezone() - timedelta(days=5, hours=1)).isoformat(timespec="seconds")
    n = store.add(tmp_path, kind="check", target={"type": "project", "name": None},
                  checked="x", result="y", author="t", created_at=five)

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("unstamped — 5d ago")
    await user.should_not_see("unverifiable")
    await user.should_see(f"written {store.shown(five)}, before symbion stamped checks: "
                          f"no commit is known for it")              # the tooltip


async def test_an_external_check_badge_reads_external(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "item", "name": "dns"},
                      "checked": "dig", "result": "ok", "external": True}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("external — <1d ago")
    await user.should_not_see("current")
    # "external — 1d ago" was vague with no tooltip (the user, 2026-10-07).
    await user.should_see(f"ran {store.shown(n.provenance['at'])}, against something outside "
                          f"the repo: no commit makes it stale, only time")


async def test_tag_chip_is_a_link_into_the_filtered_view(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b", "tags": ["priority"]}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    # By marker, not by text: the star button's tooltip also says "#priority",
    # and find() returns a SET -- popping it is a coin flip between the two.
    link = parts(user, "tag-priority").pop()
    assert link.props["href"] == "/notes?tag=priority"


async def test_a_clean_check_badge_reads_current(user: User, repo, tmp_path):
    """The other direction of the badge. Only ever asserting 'unverifiable'
    would pass on a render_note that can report nothing else."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "commit", "name": "HEAD"},
                      "checked": "x", "result": "y"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("current")
    await user.should_not_see("unverifiable")


async def test_a_check_whose_commit_was_amended_away_reads_dangling(user: User, repo, tmp_path):
    import subprocess
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "commit", "name": "HEAD"},
                      "checked": "x", "result": "y"}, author="ada")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--amend", "-m", "amended"], check=True, cwd=repo)

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("dangling")
    part(user, "check-state").hover()
    await user.should_see(f"stamped at {n.provenance['sha'][:7]}, which no branch or tag holds")


async def test_a_check_whose_commit_was_amended_without_change_reads_rewritten(user: User, repo,
                                                                               tmp_path):
    """The badge follows the commit the amend made, and its tip says how
    symbion knows: no branch holds the old one."""
    import os
    import subprocess

    def git(*a, **env):
        return subprocess.run(["git", *a], check=True, cwd=repo, capture_output=True, text=True,
                              env={**os.environ, **env}).stdout.strip()
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "commit", "name": "HEAD"},
                      "checked": "x", "result": "y"}, author="ada")
    later = f"{int(git('show', '-s', '--format=%ct')) + 60} +0000"   # else the same sha
    git("commit", "-q", "--amend", "--no-edit", GIT_COMMITTER_DATE=later)
    new, old = git("rev-parse", "HEAD"), n.provenance["sha"]

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see(f"rewritten — as {new[:7]}, same tree, current")
    part(user, "check-state").hover()
    await user.should_see(f"stamped at {old[:7]}; rewritten as {new[:7]}, "
                          f"matched by author date and subject")
    await user.should_see(f"{new[:7]}, this checkout's HEAD")
    await user.should_not_see(f"stamped at {new[:7]}")      # one run, one stamp


async def test_an_open_pre_registration_badge_reads_pending(user: User, repo, tmp_path):
    """Stamped at registration, before the run: `current` read as run."""
    (tmp_path / "symbion.toml").write_text(
        '[kinds]\nprediction = { status = true, verdict = true }\n')
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "prediction", "target": {"type": "item", "name": "p"},
                      "checked": "the sweep"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("pending")
    await user.should_not_see("current")


async def test_a_behind_badge_lists_the_commits_since_its_stamp(user: User, repo, tmp_path):
    """The badge lit up on hover and a click did nothing (the user's bug).
    Its tooltip now names the stamp and the commits `behind N` counts."""
    import subprocess
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "commit", "name": "HEAD"},
                      "checked": "x", "result": "y"}, author="ada")
    for i in range(10):
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", f"later {i}"],
                       check=True, cwd=repo)
    from symbion import gitref
    from symbion.gui.notes import TIP_COMMITS, check_tip
    state, distance = gitref.check_state(ctx.cfg, n.provenance)
    assert (state, distance) == ("behind", 10)
    tip = check_tip(ctx.cfg, n.provenance, state, distance).splitlines()
    assert tip[0] == f"stamped at {n.provenance['sha'][:7]}; HEAD is 10 commits past it:"
    assert [t.split(" ", 1)[1] for t in tip[1:-1]] == \
        [f"later {i}" for i in range(9, 9 - TIP_COMMITS, -1)]      # newest first
    assert tip[-1] == f"+{10 - TIP_COMMITS} more"

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("behind 10")
    await user.should_not_see(f"stamped at {n.provenance['sha'][:7]}")   # not yet: lazy
    part(user, "check-state").hover()
    await user.should_see(f"stamped at {n.provenance['sha'][:7]}")       # the tooltip


async def test_a_diverged_badge_names_the_branch_that_holds_it(user: User, repo, tmp_path):
    """A check run on another live branch read `diverged` in red, as a stamp
    to re-run does, and so did each of the demo store's newest checks (the
    user, 2026-10-22). It names the branch, in the colour `behind` takes."""
    import subprocess

    def git(*argv):
        subprocess.run(["git", *argv], check=True, cwd=repo, capture_output=True)
    git("checkout", "-q", "-b", "topic")
    git("commit", "-q", "--allow-empty", "-m", "on topic")
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "commit", "name": "HEAD"},
                      "checked": "x", "result": "y"}, author="ada")
    git("checkout", "-q", "main")
    git("commit", "-q", "--allow-empty", "-m", "on main")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    chip = part(user, "check-state")
    assert (chip.text, "sb-chip-notable" in chip.classes) == ("diverged — on topic", True)


def test_a_tip_names_the_stamp_or_nothing():
    from symbion.gui.notes import check_tip
    sha = "0123456789abcdef"
    assert check_tip(None, {"sha": sha}, "current", 0) == "stamped at 0123456, this checkout's HEAD"
    assert check_tip(None, {"sha": sha}, "diverged", None).startswith("stamped at 0123456, on another")
    assert check_tip(None, None, "unverifiable", None) == ""
    assert check_tip(None, {"external": True, "at": "x"}, "external", None) == ""


def test_a_tip_counts_one_commit_in_the_singular(monkeypatch):
    """`HEAD is 1 commits past it` (dogfood, 2026-10-14)."""
    from symbion import gitref
    from symbion.gui.notes import check_tip
    monkeypatch.setattr(gitref, "oneline", lambda *a: ["abc1234 later"])
    prov = {"sha": "0123456789abcdef"}
    assert check_tip(None, prov, "behind", 1).startswith("stamped at 0123456; HEAD is 1 commit past it:")
    assert check_tip(None, prov, "ahead", 1).startswith("stamped at 0123456; it is 1 commit past HEAD:")


async def test_an_id_cited_in_a_body_links_to_that_note(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    cited = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                          "body": "the cited entry"}, author="ada")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": f"settled by {cited.id}; the code `{cited.id}` stays text"},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)                         # rendered, as the browser gets it
    assert html.count(f'href="/notes?id={cited.id}"') == 1, html
    assert f"<code>{cited.id}</code>" in html


async def test_an_id_in_any_code_block_stays_text(user: User, repo, tmp_path):
    """`link_ids` masked only backtick code: an id inside a `~~~` fence or an
    indented code block rendered as link syntax (audit 2026-10-28)."""
    ctx = api.resolve(str(tmp_path))
    cited = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                          "body": "the cited entry"}, author="ada")
    body = (f"settled by {cited.id}.\n\n~~~\nfenced {cited.id}\n~~~\n\n"
            f"    indented {cited.id}\n\nand {cited.id} again")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": body}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)
    assert html.count(f'href="/notes?id={cited.id}"') == 2, html
    assert f"fenced {cited.id}" in html and f"indented {cited.id}" in html, html


async def test_a_cited_tail_of_a_row_links_to_it(user: User, repo, tmp_path):
    """The user, 2026-10-01: rows cite the 10-character tail, and only a
    full id linked. A tail links only to a row this store has: rows cite
    other stores' rows too."""
    ctx = api.resolve(str(tmp_path))
    cited = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                          "body": "the cited entry"}, author="ada")
    tail = cited.id[-10:]
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": f"see {tail} and 999999-fff; the code `{tail}` stays text"},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)
    assert html.count(f'href="/notes?id={cited.id}"') == 1, html
    assert "999999-fff" in html and "id=999999-fff" not in html, html
    assert f"<code>{tail}</code>" in html, html

    # A row written while the server runs: its tail links on the next render.
    later = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                          "body": "written later"}, author="ada")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": f"see {later.id[-10:]}"}, author="ada")
    await user.open("/t")
    (html,) = bodies(user)
    assert f'href="/notes?id={later.id}"' in html

    # The 17-character tail `show` takes is a cite too, as `show` reads one.
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": f"per {later.id[-17:]}"}, author="ada")
    await user.open("/t")
    (html,) = bodies(user)
    assert f'href="/notes?id={later.id}"' in html, html


async def test_a_cited_entry_that_is_resolved_reads_struck(user: User, repo, tmp_path):
    """The user, 2026-10-16: a link to a resolved entry is struck through,
    as a done item is. Its title says the word, so the strike is not the only
    sign. An open entry's link stays plain; a cite of an earlier version
    reads as its entry does now. Every title is the entry's kind, status and
    first words (the design critique, 2026-11-07)."""
    ctx = api.resolve(str(tmp_path))

    def task(body):
        return api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                             "body": body}, author="ada").id
    done, still, moved = task("done one"), task("still open"), task("edited, then done")
    quoted = task('say "hi" \\ there')          # a title is quoted markdown: escaped
    api.supersede(ctx, done, author="sam", status="resolved")
    earlier = api.supersede(ctx, moved, author="sam", body="edited").supersedes
    api.supersede(ctx, moved, author="sam", status="resolved")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": f"see {done[-10:]}, {still[-10:]}, {quoted[-10:]} and {earlier}"},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)
    anchors = dict(re.findall(r'<a href="/notes\?id=([^"]+)"([^>]*>.*?)</a>', html))

    def tip(t):    # the GUI's own tip, not the browser's slow title (the user, 2026-11-07)
        return f' data-tip="{t}" aria-description="{t}">'
    assert anchors[done] == tip("task · resolved · done one") + f"<s>{done[-10:]}</s>", html
    assert anchors[earlier] == tip("task · resolved · edited") + f"<s>{earlier}</s>", html
    assert anchors[still] == tip("task · open · still open") + still[-10:], html
    assert anchors[quoted] == tip("task · open · say &quot;hi&quot; \\ there") + quoted[-10:], html


async def test_a_tag_in_a_body_prints_as_text(user: User, repo, tmp_path):
    """A body is read at a terminal too, where `<pre>` is five characters.
    markdown2 passes raw tags through and DOMPurify keeps the legal ones: a
    `<pre>` in prose set the rest of a row in one unwrapped monospace line,
    and `<td>` and a `<repo>` placeholder vanished."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "a <td> cell; ../<repo>-notes; wrap it in <pre> tags; "
                              "the code `<pre>`; <https://example.org>"},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)
    assert "&lt;td&gt; cell" in html and "../&lt;repo&gt;-notes" in html, html
    assert "&lt;pre&gt; tags" in html, html
    assert "<pre" not in html and "<td" not in html, html
    assert "<code>&lt;pre&gt;</code>" in html, html          # escaped once, not twice
    assert '<a href="https://example.org">' in html, html


async def test_a_bare_url_in_a_body_is_a_link(user: User, repo, tmp_path):
    """The user, 2026-10-16: "external URLs in bodies should become
    clickable". A sentence's period and a bracket around the URL stay
    outside the link, its own balanced parentheses inside; a URL in code, or
    in a link already made, stays as it is."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "see https://example.org/a_b. (and https://example.org/x_(y)) "
                              "`https://in.code` [named](https://example.org/named) "
                              "<https://example.org/auto>"},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)
    assert '<a href="https://example.org/a_b">https://example.org/a_b</a>.' in html, html
    assert '<a href="https://example.org/x_(y)">https://example.org/x_(y)</a>)' in html, html
    assert "<code>https://in.code</code>" in html, html
    assert html.count("<a ") == 4, html


async def test_a_body_reads_as_it_does_at_a_terminal(user: User, repo, tmp_path):
    """The GUI read bodies with markdown2 and the terminal with CommonMark:
    a list right under a line of prose was a list on a tty and one run-on
    paragraph here, and `~~x~~` kept its tildes. One parser now. `_` still
    makes no emphasis, as markdown2's code-friendly kept it, and a fenced
    block in a language pygments knows is still coloured."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "Steps:\n1. a sample\n2. a test\n\n"
                              "~~gone~~ and __init__.py\n\n```python\nx = 1\n```\n\n"
                              "```nosuchlang\n<y>\n```"},
                author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (html,) = bodies(user)
    assert "<ol>" in html and "<li>a sample</li>" in html, html
    assert "<s>gone</s>" in html, html
    assert "__init__.py" in html and "<strong>" not in html, html
    assert '<pre class="codehilite"><code><span class="n">x</span>' in html, html
    assert '<code class="language-nosuchlang">&lt;y&gt;\n</code>' in html, html


async def test_a_compact_row_clips_a_long_verdict_and_a_full_one_does_not(
        user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    long = "pytest " + "--flag " * 40 + "END"
    n = api.add(ctx, {"kind": "check", "target": {"type": "project", "name": None},
                      "checked": long, "result": "ok"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada", compact=True)
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    short, full = sorted((e.text for e in parts(user, "note-verdict")), key=len)
    assert "END" not in short and "…" in short
    assert full == f"checked: {long}   →   result: ok"
    # A check's verdict is its content, not metadata: one with no body
    # showed only this line, dim, beside bodies in Text (user, 2026-10-01).
    assert all("sb-verdict" in e.classes for e in parts(user, "note-verdict"))


async def test_a_commit_chip_names_its_subject_on_hover(user: User, repo, tmp_path):
    """The user, 2026-10-30: a commit as a ref had no hover, and never had.
    A commit chip, a ref or the target, shows the commit's subject, filled
    on the first hover as a check's commits are: a git call per chip at
    render time doubled a board of checks. A name no commit here has says so."""
    import subprocess

    def git(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    first = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "c1")
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "commit", "name": git("rev-parse", "HEAD")},
                      "refs": [{"type": "commit", "name": first[:7]},
                               {"type": "commit", "name": "0" * 40}], "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada", show_target=True)

    await user.open("/t")
    tips = lambda m: [p.props.get("tip") for p in parts(user, m)]   # noqa: E731
    assert (tips("note-target"), tips("note-ref")) == ([""], ["", ""])    # not yet: lazy
    for p in (*parts(user, "note-target"), *parts(user, "note-ref")):
        p.hover()
    assert (tips("note-target"), tips("note-ref")) == \
        (["c1"], ["c0", "not a commit in this checkout"])
    # Asked on focus too: a tip held facts no keyboard reached (the GUI review, 2026-11-07).
    assert ':data-tip-key="c.key" @mouseenter="ask(c, i)" @focus="ask(c, i)">{{ c.t }}</a>' \
        in template()


async def test_a_card_does_only_what_it_offers(user: User, repo, tmp_path):
    """A card is one element, and every press comes back as one `act` event
    whose arguments the browser sends: a name the card does not offer, an
    index past its chips or of the wrong type, does nothing. An earlier
    version offers no star, edit or resolve."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "b"}, author="ada")
    before = (tmp_path / "notes.jsonl").read_bytes()

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada", actions=False)

    await user.open("/t")
    (card,) = user.find(marker="note-row").elements
    for args in (["star"], ["edit"], ["resolve"], ["answer", "x"], ["typed", "x"],
                 ["view", 0], ["view", "0"], ["tip", 99], ["tip", "x"], ["nope"], [], "star",
                 None, {}):
        UserInteraction(user, {card}, None).trigger("act", args)
    await asyncio.sleep(0.1)
    assert (tmp_path / "notes.jsonl").read_bytes() == before
    with pytest.raises(AssertionError):
        user.find(ui.dialog)                           # no edit dialog opened
    assert (card._props["card"]["star"], card._props["card"]["resolve"]) == (None, False)


async def test_icon_buttons_have_names_a_screen_reader_can_read(user: User, repo, tmp_path):
    """An icon-only button reads as its icon's ligature ("star_outline")."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    for marker, cls, name in (("note-star", "sb-star", "toggle priority"),
                              ("note-resolve", "sb-resolve", "resolve"),
                              ("note-edit", "sb-edit", "edit"), ("note-copy-id", "sb-copy", "copy id")):
        assert parts(user, marker), marker
        assert f'aria-label="{name}"' in button(cls), (cls, button(cls))


async def test_a_cards_icon_buttons_take_the_theme_colour(user: User, repo, tmp_path):
    """A NiceGUI button is Quasar's primary unless told otherwise, and that
    `text-primary` is `!important` in NiceGUI's last layer: the star, edit
    and copy-id buttons rendered accent over theme.py's body and muted
    (measured in serve, 2026-10-02). They carry no colour of their own; a
    starred row's star is `warning`."""
    ctx = api.resolve(str(tmp_path))
    for tags in ([], ["priority"]):
        api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "b", "tags": tags}, author="ada")
    rows = store.heads(store.load(tmp_path))

    @ui.page("/t")
    def page():
        for n in rows:
            render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    for cls in ("sb-edit", "sb-copy"):            # card.js draws them
        assert "color" not in button(cls), cls
    assert ":color=\"card.star ? 'warning' : undefined\"" in button("sb-star")
    stars = sorted(str(b.props.get("color")) for b in parts(user, "note-star"))
    assert stars == ["None", "warning"]


async def test_the_id_links_to_the_note_alone(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (link,) = parts(user, "note-id")
    assert link.props["href"] == f"/notes?id={n.id}"


async def test_a_cards_age_says_its_stamp_to_a_keyboard_and_a_screen_reader(user: User, repo,
                                                                            tmp_path):
    """The GUI review, 2026-11-07: an age kept its stamp in a tip on a div,
    which takes no focus. A keyboard reads it in the id link's tip, and a
    screen reader in text CSS makes after the age (Chrome's accessibility
    tree, checked in a browser), which the page's filter and find-in-page
    leave out, where a span's matched every card of that day."""
    from symbion.gui.theme import DARK_CSS
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (link,), (age,) = parts(user, "note-id"), parts(user, "note-age")
    assert f"written {age.props['tip']}\n" in link.props["tip"]
    assert re.search(r'class="[^"]*\bsb-age\b[^"]*" :data-tip="card\.age\.tip"', template())
    assert re.search(r'\.sb-age::after\s*\{\s*content:\s*", " attr\(data-tip\)', DARK_CSS)


async def test_a_non_project_target_links_to_the_object_view(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "item", "name": "src/x.py"},
                      "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada", show_target=True)

    await user.open("/t")
    link = parts(user, "note-target").pop()
    assert link.props["href"] == "/object?type=item&name=src%2Fx.py"


# ---- write surfaces ----
async def test_star_button_toggles_priority_through_retag(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b", "tags": ["keep"]}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-star").click()

    head = store.heads(store.load(tmp_path))[0]
    assert set(head.tags) == {"keep", "priority"}
    assert head.author == "ada", "a GUI write is the human's"


async def test_star_button_unstars_an_already_starred_note(user: User, repo, tmp_path):
    """The other direction. A star asserted only on the way in passes on a
    button that can only ever add the tag."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b", "tags": ["keep", "priority"]}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-star").click()

    assert set(store.heads(store.load(tmp_path))[0].tags) == {"keep"}


async def test_resolve_button_only_on_open_stateful_kinds(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    bug = api.add(ctx, {"kind": "bug",
                            "target": {"type": "project", "name": None},
                            "body": "broken"}, author="ada")
    decision = api.add(ctx, {"kind": "decision",
                             "target": {"type": "project", "name": None},
                             "body": "chose x"}, author="ada")

    @ui.page("/a")
    def page_a():
        render_note(ctx, bug, lambda: None, author="ada")

    @ui.page("/d")
    def page_d():
        render_note(ctx, decision, lambda: None, author="ada")

    fixed = api.add(ctx, {"kind": "bug", "target": {"type": "project", "name": None},
                          "body": "fixed"}, author="ada")
    fixed = api.supersede(ctx, fixed.id, author="ada", status="resolved")

    @ui.page("/r")
    def page_r():
        render_note(ctx, fixed, lambda: None, author="ada")

    await user.open("/a")
    assert parts(user, "note-resolve"), "an open bug resolves"

    await user.open("/d")
    assert not parts(user, "note-resolve"), "a decision carries no status"

    await user.open("/r")
    assert not parts(user, "note-resolve"), "a resolved bug is not open"


async def test_add_form_writes_through_api_as_its_author(user: User, repo, tmp_path):
    """A note carries no stamp: the check test beside it covers provenance."""
    ctx = api.resolve(str(tmp_path))
    from symbion.gui.notes import add_form

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-body").type("written in the gui")
    user.find(marker="note-add").click()

    rows = store.load(tmp_path)
    assert len(rows) == 1
    assert rows[0].author == "ada" and rows[0].body == "written in the gui"


async def test_a_check_added_in_the_gui_carries_provenance(user: User, repo, tmp_path):
    """api.add stamps provenance by kind. Without it a GUI check is a claim
    about a tree with no record of which tree."""
    ctx = api.resolve(str(tmp_path))
    from symbion.gui.notes import add_form

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-kind-select").click()
    user.find("check").click()
    user.find(marker="note-checked").type("the suite")
    user.find(marker="note-result").type("254 passed")
    user.find(marker="note-add").click()

    rows = store.load(tmp_path)
    assert len(rows) == 1, f"expected one entry, got {[r.kind for r in rows]}"
    assert rows[0].kind == "check"
    assert rows[0].provenance and rows[0].provenance.get("sha")


# ---- tags and arc on the write surfaces ----
def test_split_tags_accepts_every_way_a_person_types_a_list():
    from symbion.gui.notes import split_tags
    assert split_tags("gui, ux") == ["gui", "ux"]
    assert split_tags("#gui #ux") == ["gui", "ux"]
    assert split_tags("gui,ux  #seed") == ["gui", "ux", "seed"]
    assert split_tags("") == [] and split_tags(None) == []
    assert split_tags("  ,  # ") == [], "separators alone are not a tag"


async def test_a_hashtag_in_the_body_becomes_a_tag(user: User, repo, tmp_path):
    """The bug: '#gui' typed in the body was stored as prose and the
    note came back with tags=[]."""
    ctx = api.resolve(str(tmp_path))
    from symbion.gui.notes import add_form

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-body").type("#gui replace the nicegui art")
    user.find(marker="note-add").click()

    row = store.load(tmp_path)[0]
    assert row.tags == ("gui",)
    assert row.body == "replace the nicegui art", "the tag is a column, not prose"


async def test_a_body_with_no_hashtag_still_stores_its_prose(user: User, repo, tmp_path):
    """The other direction: the harvest must not eat ordinary bodies."""
    ctx = api.resolve(str(tmp_path))
    from symbion.gui.notes import add_form

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-body").type("no hashes here at all")
    user.find(marker="note-add").click()

    row = store.load(tmp_path)[0]
    assert row.body == "no hashes here at all"
    assert row.tags == ()


async def test_a_note_can_be_filed_under_an_arc_on_creation(
        user: User, repo, tmp_path):
    """The gap: nothing in the GUI set arc_id."""
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "theming", "d", "project", author="ada")
    from symbion.gui.notes import arc_options, add_form

    assert act.id in arc_options(ctx)

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-arc-select").click()
    user.find("theming").click()
    user.find(marker="note-body").type("filed under the arc")
    user.find(marker="note-add").click()

    row = store.load(tmp_path)[0]
    assert row.arc_id == act.id


def test_an_archived_arc_is_not_offered(repo, tmp_path):
    """Offering a closed ticket invites reopening one by accident."""
    ctx = api.resolve(str(tmp_path))
    from symbion.gui.notes import arc_options
    act = api.create_arc(ctx, "old", "d", "project", author="ada")
    assert act.id in arc_options(ctx)
    api.archive_arc(ctx, act.id, author="user")
    assert act.id not in arc_options(ctx)


def test_supersede_can_attach_an_existing_note_to_an_arc(repo, tmp_path):
    """What the edit dialog does. supersede refuses target and provenance;
    arc_id and tags are neither, so an already-written note is filable."""
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "theming", "d", "project", author="ada")
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "written before the arc existed"}, author="ada")
    assert n.arc_id is None

    out = api.supersede(ctx, n.id, author="ada", arc_id=act.id, tags=["gui"])
    assert out.arc_id == act.id
    assert out.tags == ("gui",)
    assert out.target == n.target, "target is still inherited"


async def test_a_project_target_filters_by_project(user: User, repo, tmp_path):
    """The other direction of the target link. `project` has no object page --
    /object redirects when name is empty -- so its chip filters the list by
    it, as a kind's chip does, and on that list it is a label. It linked to
    the entry itself, which the id does (a browser agent's review, 2026-11-11)."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada", show_target=True)

    @ui.page("/u")
    def page_u():
        render_note(ctx, n, lambda: None, author="ada", show_target=True,
                    base={"type": "project"})

    await user.open("/t")
    link = parts(user, "note-target").pop()
    assert (link.text, link.props["href"]) == ("project", "/notes?type=project")
    await user.open("/u")
    assert parts(user, "note-target").pop().props.get("href") is None


def test_a_clipped_body_shows_its_code_and_keeps_an_id_whole():
    """The clip is flat text: its code spans print with backticks and an id
    broke at its hyphen (a browser agent's review, 2026-11-11). Everything
    else is escaped, a hit marked, and a span the clip cut keeps its tick."""
    got = preview("run `a<b` on 123456-abc, then `cut", ["then"])
    assert got == ('run <code>a&lt;b</code> on <span class="sb-nobr">123456-abc</span>, '
                   '<mark>then</mark> `cut')


async def test_edit_dialog_corrects_a_check_verdict(user: User, repo, tmp_path):
    """The GUI half of the same gap: the edit dialog offered body, tags and
    arc, so the two fields that make a check queryable were unreachable from
    either surface."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "check", "target": {"type": "project", "name": None},
                      "checked": "the suit", "result": "412 pased",
                      "body": "ran it"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-checked")
    user.find(marker="edit-checked").elements.pop().set_value("the suite")
    user.find(marker="edit-result").elements.pop().set_value("412 passed")
    user.find(marker="edit-save").click()

    head = store.heads(store.load(tmp_path))[0]
    assert (head.checked, head.result) == ("the suite", "412 passed")
    assert head.body == "ran it"


async def test_edit_dialog_hides_the_verdict_fields_on_a_non_check(
        user: User, repo, tmp_path):
    """The other direction. Rendered unconditionally, every note would offer
    two fields that mean nothing on it -- and a save would then write
    checked=None onto rows that never had the field."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "prose"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-body")
    await user.should_not_see(marker="edit-checked")
    # the head is a label; the sentence under it is no uppercase label
    (what,) = user.find(marker="edit-what").elements
    assert what.text == "Its earlier version is kept." and "sb-stat-label" not in what.classes


PREREG = ('[kinds]\nprediction = { status = true, verdict = true }\n'
          'bug = { status = true }\nnote = {}\n')


def _declare(store_dir, text):
    store.ensure_store(store_dir)
    (store_dir / "symbion.toml").write_text(text)


def test_kind_class_is_by_label_as_in_the_terminal():
    """A kind the store declares takes the colour every declared kind shares,
    as a `list` row prints it, unless its `color` picks one: its own class
    then carries that, from the store's rule after the theme's."""
    from symbion.gui.notes import kind_class
    assert kind_class("bug") == "sb-kind-bug"
    assert kind_class("decision") == "sb-kind-decision"
    assert kind_class("anomaly") == "sb-kind-own sb-kind-anomaly"


async def test_add_form_lists_exactly_the_declared_kinds(user: User, repo, tmp_path):
    from symbion.gui.notes import add_form
    _declare(tmp_path, '[kinds]\nanomaly = { status = true }\nfact = {}\n')
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    sel = user.find(marker="note-kind-select").elements.pop()
    assert sel.options == ["anomaly", "fact"]
    assert sel.value == "anomaly", "no `note` declared: the first label is the default"


async def test_add_form_shows_the_verdict_fields_on_exactly_the_verdict_kinds(
        user: User, repo, tmp_path):
    from symbion.gui.notes import add_form
    _declare(tmp_path, PREREG)
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    sel = user.find(marker="note-kind-select").elements.pop()
    # note-checked starts hidden (default kind is "note", no verdict bit), and
    # User.find()'s only_visible=True default can never hand back a hidden
    # element -- so the handle is grabbed AFTER the field is made visible, not
    # before. The other direction still exercises the live handle, not find().
    sel.set_value("prediction")
    checked = user.find(marker="note-checked").elements.pop()
    assert checked.visible
    sel.set_value("bug")
    assert not checked.visible
    # the result as well: one tied to the status bit showed on a bug
    sel.set_value("prediction")
    result = user.find(marker="note-result").elements.pop()
    assert result.visible
    sel.set_value("bug")
    assert not result.visible


async def test_resolve_button_on_a_prediction_opens_the_dialog_instead_of_resolving(
        user: User, repo, tmp_path):
    """Both directions: the click does not resolve; saving with a result does."""
    _declare(tmp_path, PREREG)
    ctx = api.resolve(str(tmp_path))
    p = api.add(ctx, {"kind": "prediction", "checked": "pytest", "target": {"type": "project", "name": None},
                      "body": "falsified if"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, p, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-resolve").click()
    assert store.read_status(store.heads(store.load(tmp_path))[0]) == "open"
    user.find(marker="edit-save").click()                     # empty result: refused
    await _until(lambda: user.notify.contains("a result is required"))
    assert store.read_status(store.heads(store.load(tmp_path))[0]) == "open"
    user.find(marker="edit-result").elements.pop().set_value("HELD")
    user.find(marker="edit-save").click()
    head = store.heads(store.load(tmp_path))[0]
    assert (store.read_status(head), head.result, head.author) == ("resolved", "HELD", "ada")


async def test_resolve_button_on_a_status_only_kind_still_resolves_in_one_click(
        user: User, repo, tmp_path):
    _declare(tmp_path, PREREG)
    ctx = api.resolve(str(tmp_path))
    b = api.add(ctx, {"kind": "bug", "target": {"type": "project", "name": None},
                      "body": "broken"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, b, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-resolve").click()
    assert store.read_status(store.heads(store.load(tmp_path))[0]) == "resolved"


# ---- due ----
async def test_an_open_row_past_due_shows_it_and_a_resolved_one_does_not(
        user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    late = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                         "body": "late", "due": "2000-01-01"}, author="ada")
    done = store.supersede(tmp_path, late.id, status="resolved")

    @ui.page("/late")
    def page_late():
        render_note(ctx, late, lambda: None, author="ada")

    @ui.page("/done")
    def page_done():
        render_note(ctx, done, lambda: None, author="ada")

    await user.open("/late")
    chip = parts(user, "note-due").pop()
    assert chip.text.startswith("overdue ") and "sb-chip-bad" in chip.classes
    await user.open("/done")
    chip = parts(user, "note-due").pop()
    assert chip.text == "due 2000-01-01" and "sb-chip-bad" not in chip.classes


async def test_edit_dialog_keeps_an_untouched_datetime_due(user: User, repo, tmp_path):
    """A native date input cannot hold a datetime: it would render empty, and
    a save that only fixed a typo in the body would clear the due date."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "typo", "due": "2026-10-01T22:30Z"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-due")
    user.find(marker="edit-body").elements.pop().set_value("fixed")
    user.find(marker="edit-save").click()
    head = store.heads(store.load(tmp_path))[0]
    assert (head.body, head.due) == ("fixed", "2026-10-01T22:30:00+00:00")


async def _append_in_dialog(user: User, ctx, n, text: str, *, body: str | None = None,
                            meanwhile=None, keys: bool = False):
    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-append")
    if body is not None:
        user.find(marker="edit-body").elements.pop().set_value(body)
    user.find(marker="edit-append").type(text)
    if meanwhile and asyncio.iscoroutine(r := meanwhile()):
        await r
    if keys:
        user.find(marker="edit-card").trigger("keydown.capture.meta.enter")
    else:
        user.find(marker="edit-save").click()
    return store.heads(store.load(ctx.store_dir))[0]


async def test_an_edit_keeps_what_others_wrote_while_the_dialog_was_open(user: User, repo,
                                                                        tmp_path):
    """The dialog wrote its own copies of the body, tags, arc and due, read
    when it opened, so a star given in it took back an agent's addition and
    tag made meanwhile (a review, 2026-10-16). It sends what the person
    changed, onto the entry as it is at the save; a body both changed is
    refused, and the dialog stays open with the person's text."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first", "tags": ["a"]}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    async def open_dialog():
        await user.open("/t")
        part(user, "note-edit").click()
        await user.should_see(marker="edit-priority")
    arc = store.create_arc(tmp_path, "rig", "", "mixed").id
    await open_dialog()
    api.supersede(ctx, n.id, author="claude", append_body="the agent's addition",
                  arc_id=arc, due="2026-11-01", add_refs=["item:theirs"])
    api.retag(ctx, n.id, add=["agent-tag"], author="claude")
    user.find(marker="edit-priority").elements.pop().value = True
    user.find(marker="edit-refs").elements.pop().set_value(["item:mine"])
    user.find(marker="edit-save").click()
    head = store.chain_tip(store.load(tmp_path), n.id)
    assert head.body == "first\n\nthe agent's addition", head.body
    assert set(head.tags) == {"a", "agent-tag", "priority"}, head.tags
    assert (head.arc_id, head.due) == (arc, "2026-11-01")
    assert [f"{r.type}:{r.name}" for r in head.refs] == ["item:theirs", "item:mine"]

    await open_dialog()
    api.supersede(ctx, n.id, author="claude", append_body="a second addition")
    user.find(marker="edit-body").elements.pop().set_value("rewritten by ada")
    user.find(marker="edit-save").click()
    assert user.notify.contains("changed since this dialog opened"), user.notify.messages
    head = store.chain_tip(store.load(tmp_path), n.id)
    assert head.body.endswith("a second addition"), "nothing written over it"
    assert user.find(marker="edit-body").elements.pop().value == "rewritten by ada"


async def test_the_edit_dialog_may_cut_a_section_added_below(user: User, repo, tmp_path):
    """`--body` alone refuses to drop a section added below an entry's text
    (2026-12-08); the dialog shows the person the whole text, so a section
    they cut there is cut on purpose, and the save writes it."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "first"}, author="ada")
    n = api.supersede(ctx, n.id, author="claude", append_body="the agent's addition")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-body")
    user.find(marker="edit-body").elements.pop().set_value("first, and nothing after")
    user.find(marker="edit-save").click()
    assert store.chain_tip(store.load(tmp_path), n.id).body == "first, and nothing after"


async def test_the_edit_dialog_adds_text_after_the_body(user: User, repo, tmp_path):
    """Most edits add to a row, and the body's end was a scroll away (the
    user, 2026-10-01). A #tag in the added text is a tag, as in the body.
    ⌘ Enter saves, as it adds a note in the composer."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first"}, author="ada")
    head = await _append_in_dialog(user, ctx, n, "more #ux", keys=True)
    assert (head.body, list(head.tags)) == ("first\n\nmore", ["ux"])


async def test_the_edit_dialog_expands_to_the_window_and_back(user: User, repo, tmp_path):
    """The user, 2026-12-01: the body and append fields were small for a long
    entry. The expand button maximizes the dialog; pressed again, it shrinks."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "long"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-card")
    (dialog,) = user.find(marker="edit-dialog").elements
    (card,) = user.find(marker="edit-card").elements
    user.find(marker="dialog-grow").click()
    assert "maximized" in dialog.props and "sb-big" in card.classes
    user.find(marker="dialog-grow").click()
    assert "maximized" not in dialog.props and "sb-big" not in card.classes


async def test_an_edit_closed_unsaved_is_kept_until_a_save_or_a_discard(user: User, repo,
                                                                         tmp_path):
    """A click outside the edit dialog, or Esc, closed it and dropped what was
    typed (the GUI review, 2026-11-07). The text comes back when the dialog
    opens again, as the composer's draft does, and a save or a discard ends it."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "frist"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    def field(marker):
        return user.find(marker=marker).elements.pop()

    async def reopen():
        part(user, "note-edit").click()
        await user.should_see(marker="edit-append")

    await user.open("/t")
    await reopen()
    await user.should_not_see(marker="edit-kept")
    field("edit-body").set_value("first")
    user.find(marker="edit-append").type("half a thought")
    field("edit-dialog").close()
    await reopen()
    assert (field("edit-body").value, field("edit-append").value) == ("first", "half a thought")
    await user.should_see(marker="edit-kept")
    user.find(marker="edit-discard").click()
    assert (field("edit-body").value, field("edit-append").value) == ("frist", "")
    await user.should_not_see(marker="edit-kept")
    field("edit-dialog").close()
    await reopen()
    assert field("edit-append").value == "", "a discard ends the draft"
    user.find(marker="edit-append").type("the rest")
    field("edit-dialog").close()
    await reopen()
    user.find(marker="edit-save").click()
    assert store.chain_tip(store.load(tmp_path), n.id).body == "frist\n\nthe rest"
    await reopen()
    assert field("edit-append").value == "", "a save ends the draft"


async def test_a_resolved_entry_reopens_from_its_edit_dialog(user: User, repo, tmp_path):
    """Only an arc's box reopened, and undo reaches the last write alone: a
    resolve found wrong a day later took the CLI (the GUI review,
    2026-11-07). A prediction, which closes with its result, has no reopen."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "bug", "target": {"type": "project", "name": None},
                      "body": "b", "status": "resolved"}, author="ada")
    p = api.add(ctx, {"kind": "prediction", "target": {"type": "project", "name": None},
                      "body": "p", "checked": "c"}, author="ada")
    p = api.supersede(ctx, p.id, author="ada", status="resolved", result="held")

    @ui.page("/t")
    def page():
        for e in (n, p):
            render_note(ctx, store.chain_tip(store.load(tmp_path), e.id), lambda: None,
                        author="ada")

    await user.open("/t")
    parts(user, "note-edit")[0].click()
    await user.should_see(marker="edit-reopen")
    await user.should_not_see(marker="edit-resolve")
    user.find(marker="edit-reopen").elements.pop().value = True
    user.find(marker="edit-save").click()
    assert store.read_status(store.chain_tip(store.load(tmp_path), n.id)) == "open"
    await user.open("/t")
    parts(user, "note-edit")[1].click()
    await user.should_see(marker="edit-result")
    await user.should_not_see(marker="edit-reopen")


async def test_a_kept_body_edit_never_writes_over_a_body_changed_since(user: User, repo,
                                                                     tmp_path):
    """The kept body was an edit of the body as it then read. Saved over a
    body someone changed since, it would have written over their change: the
    save refuses it, as a body changed while the dialog is open is refused."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first"}, author="ada")

    @ui.page("/t")
    def page():                     # the entry as it is now, as a page draws it
        render_note(ctx, store.chain_tip(store.load(tmp_path), n.id), lambda: None,
                    author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-body")
    user.find(marker="edit-body").elements.pop().set_value("rewritten by ada")
    user.find(marker="edit-dialog").elements.pop().close()
    api.supersede(ctx, n.id, author="claude", append_body="the agent's addition")
    await user.open("/t")           # a reload: the tab keeps the draft
    part(user, "note-edit").click()
    await user.should_see(marker="edit-body")
    assert user.find(marker="edit-body").elements.pop().value == "rewritten by ada"
    user.find(marker="edit-save").click()
    assert user.notify.contains("changed since this dialog opened"), user.notify.messages
    head = store.chain_tip(store.load(tmp_path), n.id)
    assert head.body == "first\n\nthe agent's addition", head.body


async def test_the_added_text_lands_after_a_revision_made_meanwhile(user: User, repo,
                                                                     tmp_path):
    """The text goes after the current row's body, read under the lock, as
    `supersede --append` does: a body written from this dialog's copy lost
    a revision made since it opened."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first"}, author="ada")
    head = await _append_in_dialog(
        user, ctx, n, "more",
        meanwhile=lambda: api.supersede(ctx, n.id, author="sam", body="second"))
    assert head.body == "second\n\nmore"


async def test_an_edited_body_takes_the_added_text_after_it(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "frist"}, author="ada")
    head = await _append_in_dialog(user, ctx, n, "more", body="first")
    assert head.body == "first\n\nmore"


def _asked(ctx, author="sam"):
    return api.add(ctx, {"kind": "question", "target": {"type": "project", "name": None},
                         "body": "Which port?", "options": ["80", "8080"]}, author=author)


@pytest.mark.parametrize("text, resolve, kept", [("neither: it listens on 443", False, None),
                                                 ("neither: it listens on 443", True, None),
                                                 ("8080.", False, ("80", "8080"))])
async def test_words_added_in_the_dialog_answer_a_question_waiting_on_the_person(
        user: User, repo, tmp_path, text, resolve, kept):
    """Text added here on a question whose card takes the person's answer is
    that answer, as the card's field takes it: words that are none of the
    options drop them, with a resolve beside them too, since a reopen drew the
    buttons again; an option's words keep them."""
    ctx = api.resolve(str(tmp_path))
    n = _asked(ctx)

    def resolving():
        user.find(marker="edit-resolve").elements.pop().set_value(True)
    head = await _append_in_dialog(user, ctx, n, text, meanwhile=resolving if resolve else None)
    assert (head.body.endswith(text), head.options, store.read_status(head)) == \
        (True, kept, "resolved" if resolve else "open")


@pytest.mark.parametrize("asker, picked", [("ada", None), ("sam", "8080")])
async def test_words_added_where_the_card_takes_no_answer_keep_the_options(
        user: User, repo, tmp_path, asker, picked):
    """The person's own question, and one they have answered, take no answer
    on the card: text added in the dialog there is an edit."""
    ctx = api.resolve(str(tmp_path))
    n = _asked(ctx, author=asker)
    if picked:
        n = api.supersede(ctx, n.id, author="ada", append_body=picked)
    head = await _append_in_dialog(user, ctx, n, "and on the backup box?")
    assert (head.body.endswith("backup box?"), head.options) == (True, ("80", "8080"))


async def test_the_edit_dialog_moves_an_entry_and_its_refs(user: User, repo, tmp_path):
    """The dialog could not change what an entry is on (a tester,
    2026-10-15): its target and `also on` are fields here too."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": "item:a", "body": "first",
                      "refs": ["item:r1"]}, author="ada")

    def move():
        refs = user.find(marker="edit-refs").elements.pop()
        assert refs.value == ["item:r1"]
        refs.set_value(["item:r2"])
        assert user.find(marker="edit-on-type").elements.pop().value == "item"
        user.find(marker="edit-on-name").elements.pop().value = "b"

    head = await _append_in_dialog(user, ctx, n, "more", meanwhile=move)
    assert (head.target.name, [r.name for r in head.refs]) == ("b", ["r2"])


async def test_the_edit_dialog_sends_no_target_it_did_not_change(user: User, repo, tmp_path):
    """An entry whose target left the catalog stays editable, and its name
    is not resolved again: a resolve now would find `alpha2` by substring."""
    (tmp_path / "symbion.toml").write_text("""[catalogs]\nthing = 'printf "alpha\\n"'\n""")
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": "thing:alpha", "body": "first"}, author="ada")
    (tmp_path / "symbion.toml").write_text("""[catalogs]\nthing = 'printf "alpha2\\n"'\n""")
    ctx = api.resolve(str(tmp_path))
    head = await _append_in_dialog(user, ctx, n, "more")
    assert (head.target.name, head.body) == ("alpha", "first\n\nmore")


async def test_the_edit_dialog_stars_a_row_in_the_same_write(user: User, repo, tmp_path):
    """The user, 2026-10-02: "supersede should include a priority toggle
    for a single op". The switch holds `priority`, the tags field the rest."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first", "tags": ["ux"]}, author="ada")
    api.commit(ctx, "notes", everyone=True)   # an edit after a commit adds a row
    flip = lambda: user.find(marker="edit-priority").click()     # noqa: E731
    head = await _append_in_dialog(user, ctx, n, "more", meanwhile=flip)
    assert (head.body, list(head.tags)) == ("first\n\nmore", ["ux", "priority"])
    assert len(store.load(tmp_path)) == 2     # one write: the row and its edit


async def test_the_edit_dialog_harvests_only_the_tags_typed_in_it(user: User, repo, tmp_path):
    """A save harvested #words from the whole body: a CLI body's "rule #main"
    lost its `#` and gained a tag `main` on a one-typo fix, and a star-only
    save added the tag too (audit 2026-10-28). A #tag new to the body is one."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "the CSS rule #main hides it"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, store.chain_tip(store.load(tmp_path), n.id), lambda: None, author="ada")

    async def save(body=None):
        await user.open("/t")
        part(user, "note-edit").click()
        await user.should_see(marker="edit-body")
        if body is None:
            user.find(marker="edit-priority").click()
        else:
            user.find(marker="edit-body").elements.pop().set_value(body)
        user.find(marker="edit-save").click()
        head = store.chain_tip(store.load(tmp_path), n.id)
        return head.body, list(head.tags)

    assert await save() == ("the CSS rule #main hides it", ["priority"])
    assert await save("the CSS rule #main hides it.") == ("the CSS rule #main hides it.",
                                                         ["priority"])
    assert await save("the CSS rule #main hides it. #ux") == ("the CSS rule #main hides it.",
                                                             ["priority", "ux"])


async def test_the_edit_dialog_unstars_a_row(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first", "tags": ["priority", "ux"]}, author="ada")

    def flip():
        assert user.find(marker="edit-tags").elements.pop().value == "ux"
        user.find(marker="edit-priority").click()

    head = await _append_in_dialog(user, ctx, n, "more", meanwhile=flip)
    assert list(head.tags) == ["ux"]


async def test_the_edit_dialog_retires_a_plain_row_in_the_same_write(user: User, repo,
                                                                     tmp_path):
    """A note could not be retired from the GUI (the user, 2026-10-14): a
    row with no status leaves the default views by its `retired` tag, which
    only a typed tag reached. The switch holds `retired`, as `priority`'s
    does, on a kind with no status; a status row resolves instead."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "first", "tags": ["gotcha"]}, author="ada")
    api.commit(ctx, "notes", everyone=True)   # an edit after a commit adds a row

    async def flip():
        await user.should_not_see(marker="edit-resolve")
        user.find(marker="edit-retired").click()

    head = await _append_in_dialog(user, ctx, n, "gone since 2b1", meanwhile=flip)
    assert (head.body, list(head.tags)) == ("first\n\ngone since 2b1", ["gotcha", "retired"])
    assert len(store.load(tmp_path)) == 2     # one write: the row and its edit


async def test_the_edit_dialog_brings_a_retired_row_back(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "decision", "target": {"type": "project", "name": None},
                      "body": "first", "tags": ["retired", "ux"]}, author="ada")

    def flip():
        assert user.find(marker="edit-tags").elements.pop().value == "ux"
        user.find(marker="edit-retired").click()

    head = await _append_in_dialog(user, ctx, n, "holds again", meanwhile=flip)
    assert list(head.tags) == ["ux"]


async def test_the_edit_dialog_resolves_an_open_row_in_the_same_write(user: User, repo,
                                                                     tmp_path):
    """The user, 2026-10-13: "the supersede dialog should offer the resolve
    checkbox so you can do a resolve with a message in one shot"."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "first"}, author="ada")
    api.commit(ctx, "notes", everyone=True)

    async def flip():
        await user.should_not_see(marker="edit-retired")
        user.find(marker="edit-resolve").click()

    head = await _append_in_dialog(user, ctx, n, "done in 2b1", meanwhile=flip)
    assert (head.body, head.status) == ("first\n\ndone in 2b1", "resolved")
    assert len(store.load(tmp_path)) == 2


async def test_the_resolve_switch_on_a_pre_registration_needs_its_result(user: User, repo,
                                                                         tmp_path):
    """The store refuses a bare resolve of a status+verdict row: the switch
    asks for the result first, as the resolve ring's dialog does."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "prediction", "target": {"type": "project", "name": None},
                      "body": "p", "checked": "run x"}, author="ada")
    head = await _append_in_dialog(user, ctx, n, "more",
                                   meanwhile=lambda: user.find(marker="edit-resolve").click())
    await user.should_see("a result is required to resolve this kind")
    assert head.status == "open"            # an edit keeps the id: only the status says
    user.find(marker="edit-result").type("held")
    user.find(marker="edit-save").click()
    head = store.heads(store.load(ctx.store_dir))[0]
    assert (head.status, head.result) == ("resolved", "held")


async def test_edit_dialog_sets_and_clears_due(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                  "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, store.heads(store.load(tmp_path))[0], lambda: None, author="ada")

    for value, want in (("2026-10-01", "2026-10-01"), ("", None)):
        await user.open("/t")
        part(user, "note-edit").click()
        await user.should_see(marker="edit-due")
        user.find(marker="edit-due").elements.pop().set_value(value)
        user.find(marker="edit-save").click()
        assert store.heads(store.load(tmp_path))[0].due == want


async def test_a_picked_date_fills_the_due_field(user: User, repo, tmp_path):
    """Both due fields carry a calendar (the user, 2026-10-12): a date
    picked there is the row's due, in the add form and in the edit dialog."""
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")
        for n in store.heads(store.load(tmp_path)):
            render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-kind-select").elements.pop().set_value("task")
    user.find(marker="note-due-pick").elements.pop().set_value("2026-10-05")
    user.find(marker="note-body").type("picked")
    user.find(marker="note-add").click()
    assert store.load(tmp_path)[0].due == "2026-10-05"

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-due")
    user.find(marker="edit-due-pick").elements.pop().set_value("2026-11-01")
    user.find(marker="edit-save").click()
    assert store.heads(store.load(tmp_path))[0].due == "2026-11-01"


async def test_the_edit_dialog_moves_a_kind_and_names_what_the_move_drops(user: User, repo,
                                                                         tmp_path):
    """Only the CLI could change a kind (a user, 2026-11-05). The select offers
    the kinds the store allows, so no verdict kind for a bug, and names what
    the move drops before the save."""
    ctx = api.resolve(str(tmp_path))
    api.add(ctx, {"kind": "bug", "target": {"type": "project", "name": None},
                  "body": "b", "due": "2026-12-01"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, store.heads(store.load(tmp_path))[0], lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-kind")
    pick = user.find(marker="edit-kind").elements.pop()
    assert {"task", "note", "idea"} <= set(pick.options)
    assert not {"check", "prediction"} & set(pick.options)
    pick.set_value("note")
    await user.should_see("the move drops status open, due 2026-12-01")
    user.find(marker="edit-save").click()
    head = store.heads(store.load(tmp_path))[0]
    assert (head.kind, head.status, head.due) == ("note", None, None)


async def test_edit_dialog_offers_due_only_on_a_status_kind(user: User, repo, tmp_path):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "prose"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-body")
    await user.should_not_see(marker="edit-due")


async def test_add_form_takes_due_on_a_status_kind(user: User, repo, tmp_path):
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    sel = user.find(marker="note-kind-select").elements.pop()
    sel.set_value("task")
    due = user.find(marker="note-due").elements.pop()      # visible only now
    due.set_value("2026-10-01")
    user.find(marker="note-body").type("with a date")
    user.find(marker="note-add").click()
    assert store.load(tmp_path)[0].due == "2026-10-01"
    sel.set_value("note")
    assert not due.visible


async def test_add_form_puts_an_entry_on_more_objects(user: User, repo, tmp_path):
    """The form took one target (a tester, 2026-10-15). `also on` holds the
    entry's refs: it offers the objects this store's entries are on, and
    takes a new one typed."""
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))
    api.add(ctx, {"kind": "note", "target": "item:widget", "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    refs = user.find(marker="note-refs").elements.pop()
    assert "item:widget" in refs.options
    refs.set_value(["item:widget", "item:gadget"])
    user.find(marker="note-body").type("on three")
    user.find(marker="note-add").click()
    (row,) = [n for n in store.load(tmp_path) if n.body == "on three"]
    assert [(r.type, r.name) for r in row.refs] == [("item", "widget"), ("item", "gadget")]
    assert refs.value == [], "the form clears for the next entry"


async def test_a_catalog_refusal_shows_in_the_form(user: User, repo, tmp_path):
    """A closed catalog refuses a name it does not list, and the refusal is a
    CatalogError, which the form's `except ValueError` let through: save did
    nothing, and the traceback went to the serve's log."""
    from symbion.gui.notes import add_form
    (tmp_path / "symbion.toml").write_text(
        "[catalogs]\nhost = \"printf 'web1\\\\n'\"\n[resolvers]\nhost = \"closed\"\n")
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-refs").elements.pop().set_value(["host:db9"])
    user.find(marker="note-body").type("on a host the catalog lacks")
    user.find(marker="note-add").click()
    assert user.notify.contains("which is closed"), user.notify.messages
    assert store.load(tmp_path) == []

    n = api.add(ctx, {"kind": "note", "target": "host:web1", "body": "b"}, author="ada")

    @ui.page("/e")
    def edit_page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/e")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-refs")
    user.find(marker="edit-refs").elements.pop().set_value(["host:db8"])
    user.notify.messages.clear()
    user.find(marker="edit-save").click()
    assert user.notify.contains("which is closed"), user.notify.messages
    assert [x.id for x in store.load(tmp_path)] == [n.id], "the edit wrote nothing"


async def test_the_name_field_shows_each_name_with_its_description(user: User, repo, tmp_path):
    """A catalog line's description, after a tab, shows under its name."""
    from symbion.gui.notes import add_form
    (repo / "hosts.tsv").write_text("web1\tthe frontend\nweb2\n")
    (tmp_path / "symbion.toml").write_text('[catalogs]\nhost = "cat hosts.tsv"\n')
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "host", None, lambda: None, author="ada")

    await user.open("/t")
    name = user.find(marker="note-on-name").elements.pop()
    assert name._props["options"] == ["web1", "web2"]
    assert name._props["captions"] == {"web1": "the frontend"}


async def test_the_commit_picker_offers_the_newest_commits_with_their_subjects(
        user: User, repo, tmp_path, monkeypatch):
    """It listed bare shas (the user, 2026-10-15): now the newest commits on
    HEAD, then those rows name, each a short sha with its subject. A name git
    does not know shows as stored."""
    import subprocess
    from symbion.gui import notes

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), *a], capture_output=True,
                              text=True, check=True).stdout.strip()
    c0 = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "c1")
    c1 = git("rev-parse", "HEAD")
    git("commit", "-q", "--allow-empty", "-m", "c2")
    c2 = git("rev-parse", "HEAD")
    monkeypatch.setattr(notes, "RECENT_COMMITS", 2)
    ctx = api.resolve(str(tmp_path))
    api.add(ctx, {"kind": "note", "target": f"commit:{c0}", "body": "b"}, author="ada")
    api.add(ctx, {"kind": "note", "target": "commit:not-a-sha", "body": "b"}, author="ada")

    @ui.page("/t")
    def page():
        notes.add_form(ctx, "commit", None, lambda: None, author="ada")

    await user.open("/t")
    name = user.find(marker="note-on-name").elements.pop()
    assert name._props["options"] == [c2[:7], c1[:7], "not-a-sha", c0[:7]]
    assert name._props["captions"] == {c2[:7]: "c2", c1[:7]: "c1", c0[:7]: "c0"}


async def test_a_commit_form_reads_the_commits_once_and_stores_a_picked_sha_whole(
        user: User, repo, tmp_path, monkeypatch):
    """From the review of the commit picker (2026-10-16): a commit with an
    empty message showed its full sha, for the cut keyed on having a
    subject; a commit-typed form read the commits once per picker, 70 ms
    each; and no test saw a picked short sha stored as the full one."""
    import subprocess
    from symbion import gitref
    from symbion.gui import notes
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty",
                    "--allow-empty-message", "-m", ""], check=True)
    bare = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
    ctx = api.resolve(str(tmp_path))
    reads, real = [], gitref.recent
    monkeypatch.setattr(gitref, "recent", lambda *a: reads.append(a) or real(*a))

    @ui.page("/t")
    def page():
        notes.add_form(ctx, "commit", None, lambda: None, author="ada")

    await user.open("/t")
    assert len(reads) == 1, "the name field and also on share one read"
    name = user.find(marker="note-on-name").elements.pop()
    assert bare[:7] in name._props["options"] and bare not in name._props["options"]
    name.value = bare[:7]
    user.find(marker="note-body").type("on the bare commit")
    user.find(marker="note-add").click()
    (n,) = store.load(tmp_path)
    assert n.target.name == bare

    @ui.page("/e")
    def edit_page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/e")
    reads.clear()
    part(user, "note-edit").click()
    await user.should_see(marker="edit-refs")
    assert len(reads) == 1, "the edit dialog's pickers share one read too"


def test_the_name_menu_reads_a_caption_only_from_its_own_keys():
    """An option named like a member of every JS object (`item:constructor`)
    read `captions[o]` as an inherited function: the filter threw, and the
    menu showed `function Object() { [native code] }` as a caption. The
    `user` fixture runs no JS, so node runs suggest.js's own filter."""
    import base64
    import json
    import shutil
    import subprocess
    from pathlib import Path
    from symbion.gui import notes
    node = shutil.which("node")
    if not node:
        pytest.skip("no node to run suggest.js")
    src = base64.b64encode(Path(notes.__file__).with_name("suggest.js").read_bytes()).decode()
    script = """
    import("data:text/javascript;base64,%s").then(({default: c}) => {
      const ctx = {options: ["constructor", "toString", "__proto__", "web1"], needle: "web",
                   captions: {web1: "the frontend"}, tokens: false, text: ""};
      for (const [k, f] of Object.entries(c.methods)) ctx[k] = f.bind(ctx);
      const out = {web: c.computed.shown.call(ctx)};
      ctx.needle = "front";
      out.front = c.computed.shown.call(ctx);
      out.caps = ctx.options.map((o) => ctx.cap(o));
      console.log(JSON.stringify(out));
    });""" % src
    r = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout, [ln for ln in r.stderr.splitlines() if "Error" in ln]
    assert json.loads(r.stdout) == {"web": ["web1"], "front": ["web1"],
                                    "caps": ["", "", "", "the frontend"]}


async def test_also_on_offers_the_newest_commits_with_their_subjects(user: User, repo, tmp_path):
    """The label carries the subject after a newline: the menu shows it under
    the ref and typing matches it (NiceGUI filters on the label); a chip shows
    the first line (option-label)."""
    import subprocess
    from symbion.gui.notes import add_form
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    refs = user.find(marker="note-refs").elements.pop()
    assert refs.options[f"commit:{head}"] == f"commit:{head[:7]}\nc0"
    assert "split('\\n')[0]" in refs._props[":option-label"]
    # the menu's caption is the second line, the subject, not the ref again
    assert "caption lines=\"1\">\n            {{ String(props.opt.label).split('\\n')[1] }}" in \
        refs.slots["option"].template
    # a paragraph-long subject stretched the menu to the window's edge
    assert refs._props["popup-content-class"] == "sb-pick-menu"


# ---- the card layout (2026-10-01): age, short id ----

def test_a_rows_age_is_one_unit(east_of_utc):
    """A row's stamp to the second, with its zone, was the widest thing on
    its line; the full stamp is the tooltip now."""
    from datetime import datetime, timedelta, timezone
    from symbion.gui.notes import ago
    now = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    at = lambda **kw: (now - timedelta(**kw)).isoformat()   # noqa: E731
    assert [ago(at(seconds=5), now), ago(at(minutes=17), now), ago(at(hours=4), now),
            ago(at(days=3), now)] == ["now", "17m", "4h", "3d"]
    assert ago(at(days=90), now) == "2026-07-03"
    assert ago("not a stamp", now) == "not a stamp"
    # a stamp with no offset reads as local, as `store.written_at` reads it;
    # stores written before stamps carried one hold thousands of them
    naive = (now - timedelta(hours=4)).astimezone().replace(tzinfo=None).isoformat()
    assert ago(naive, now) == "4h"


def test_a_rows_id_shows_its_last_two_parts():
    """As rows cite one another: the date and time are the row's age."""
    from symbion.gui.notes import short_id
    assert short_id("20260102-030405-735180-a9c") == "735180-a9c"


# ---- the user's GUI rows of 2026-10-01 ----

async def test_the_resolve_box_comes_after_the_text(user: User, repo, tmp_path):
    """On the left it pushed an open row's text in past a closed row's."""
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "bug", "target": {"type": "project", "name": None},
                      "body": "broken"}, author="ada")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (row,) = user.find(marker="note-row").elements
    assert parts(user, "note-resolve")
    assert "sb-resolvable" in row.classes
    js = template()                                # card.js draws the main, then the ring
    assert js.index('<div class="sb-note-main">') < js.index('class="sb-resolve"')


async def test_the_copy_button_puts_the_whole_id_on_the_clipboard(user: User, repo, tmp_path,
                                                                 monkeypatch):
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                      "body": "cite me"}, author="ada")
    copied = []
    monkeypatch.setattr(ui.clipboard, "write", copied.append)

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-copy-id").click()
    await user.should_see(f"copied {n.id}")
    assert copied == [n.id]


async def test_a_tags_field_drops_its_hashes_when_left(user: User, repo, tmp_path):
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    tags = user.find(marker="note-tags")
    (field,) = tags.elements
    field.set_value("#ux, ##gui")           # type() takes NiceGUI's own inputs only
    tags.trigger("blur")
    assert field.value == "ux, gui"


async def test_the_tags_fields_offer_the_stores_tags_most_used_first(user: User, repo,
                                                                     tmp_path):
    """Tags should offer the ones in use as you type (the user, 2026-10-01).
    `tokens`: the menu completes the field's last word, not the whole text."""
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))
    for tags in (["ux"], ["gui", "ux"], ["perf"]):
        n = api.add(ctx, {"kind": "note", "target": {"type": "project", "name": None},
                          "body": "b", "tags": tags}, author="ada")

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    (tags,) = user.find(marker="note-tags").elements
    assert (tags.props["options"], tags.props["tokens"]) == (["ux", "gui", "perf"], True)
    part(user, "note-edit").click()
    await user.should_see(marker="edit-tags")
    (tags,) = user.find(marker="edit-tags").elements
    assert (tags.props["options"], tags.props["tokens"]) == (["ux", "gui", "perf"], True)


async def test_a_bang_in_the_body_picks_the_kind_and_leaves_the_body(user: User, repo, tmp_path):
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    (add,) = user.find(marker="note-add").elements
    assert add.text == "Add note"
    user.find(marker="note-body").type("!task fix the header #gui")
    assert user.find(marker="note-kind-select").elements.pop().value == "task"   # as typed
    # The button names the kind, so a request is not filed as a note unseen
    # (the user's row, 2026-10-02): a `note` reaches no open view.
    assert add.text == "Add task"
    user.find(marker="note-add").click()
    (row,) = store.heads(store.load(tmp_path))
    assert (row.kind, row.body, list(row.tags)) == ("task", "fix the header", ["gui"])


async def test_a_bang_alone_is_an_empty_note(user: User, repo, tmp_path):
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))

    @ui.page("/t")
    def page():
        add_form(ctx, "project", None, lambda: None, author="ada")

    await user.open("/t")
    user.find(marker="note-body").type("!task")
    user.find(marker="note-add").click()
    await user.should_see("empty entry")
    assert not store.heads(store.load(tmp_path))


@pytest.mark.parametrize("form", ["composer", "edit"])
async def test_an_entry_with_nothing_to_say_is_refused_in_the_guis_words(user: User, repo,
                                                                          tmp_path, form):
    """The rule for an entry with no body is the store's, and the GUI said it
    in CLI flags: a check added with nothing typed, or an edit that emptied a
    body, read "give --body TEXT" (audit, 2026-11-12)."""
    from symbion.gui.notes import add_form
    ctx = api.resolve(str(tmp_path))
    if form == "composer":
        @ui.page("/t")
        def page():
            add_form(ctx, "project", None, lambda: None, author="ada")

        await user.open("/t")
        user.find(marker="note-kind-select").elements.pop().set_value("check")
        user.find(marker="note-add").click()
        await user.should_see("empty entry")
        assert not store.heads(store.load(tmp_path))
    else:
        n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                          "body": "first"}, author="ada")
        assert (await _append_in_dialog(user, ctx, n, "", body="")).body == "first"
        await user.should_see("no text")
    assert not any("--" in m for m in user.notify.messages), user.notify.messages


def test_a_search_snippet_shows_a_match_past_a_long_word():
    """A word longer than the snippet's lead filled it before the match (audit,
    2026-11-12): it reads `summary.excerpt`, as `list --grep` does."""
    from symbion.gui.notes import snippet
    assert "needle2" in snippet("See /" + "seg/" * 60 + " then needle2 after the path.",
                                ["needle2"])


async def test_a_since_chip_lists_the_commits_it_counts(user: User, repo, tmp_path):
    """"2 commits since" asks the reader to look at them, as `behind N` does,
    so the tip lists them, newest first, filled on hover."""
    import subprocess
    from symbion import gitref
    from symbion.gui.notes import since_tip
    (tmp_path / "symbion.toml").write_text('[catalogs]\nfile = "git ls-files"\n')
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "note", "target": {"type": "file", "name": "f"}, "body": "b"},
                author="ada")
    shas = []
    for i in range(2):
        (repo / "f").write_text(f"v{i}")
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam",
                        f"edit {i}"], check=True, cwd=repo)
        shas.append(gitref.head_sha(ctx.cfg))
    assert since_tip(ctx.cfg, n).splitlines() == [
        "f changed in 2 commits since this entry:",
        f"{shas[1][:7]} edit 1", f"{shas[0][:7]} edit 0"]

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada",
                    since=gitref.commits_since(ctx.cfg, [n])[n.id])

    await user.open("/t")
    await user.should_see("2 commits since")
    await user.should_not_see("edit 1")                     # not yet: lazy
    part(user, "note-since").trigger("mouseenter")
    await user.should_see("edit 1")


def test_a_diff_compares_whole_markdown_blocks():
    """By block, as the body renders: a fence with a blank line in it is one
    block, so the diff never cuts one in half."""
    old = "keep this\n\n```\na\n\nb\n```\n\nlast words"
    new = "keep this\n\n```\na\n\nB\n```\n\nlast words"
    assert [(op, t.strip()) for op, t in diff_blocks(old, new)] == [
        ("=", "keep this"), ("-", "```\na\n\nb\n```"), ("+", "```\na\n\nB\n```"),
        ("=", "last words")]
    # The last block ends without its newline: it is still the block it was.
    assert diff_blocks("a", "a\n\nb") == [("=", "a"), ("+", "b")]


def test_a_rewrite_that_shares_letters_but_not_words_is_a_replacement():
    """Two texts in one language share a third of their letters by chance:
    rewrites at 0.3 or more by letters fell to 0.05 to 0.26 by words."""
    old = "the upload test fails about once in twenty runs on CI"
    assert not edited(old, "Fixed in 1234abc: a retry around the upload, now green on CI")
    assert edited(old, "the upload test fails about once in fifty runs on CI")
    # The old body whole inside the new one: seams mark both ends, not a diff.
    assert not edited(old, f"a new lead\n\n{old}\n\nand a new end")


def test_changes_names_an_options_change(tmp_path):
    """The peek lists what each version changed; untaught, a corrected
    option list read as no change."""
    store.ensure_store(tmp_path)
    q = store.add(tmp_path, kind="question", target={"type": "project", "name": None},
                  body="?", author="sam", options=["a", "b"])
    same = store.supersede(tmp_path, q.id, author="ada", tags=["t"])
    assert "options" not in changes(q, same)
    new = store.supersede(tmp_path, same.id, author="ada", options=["a", "c"])
    assert "options" in changes(same, new)


def test_a_card_age_reads_the_stopped_clock(monkeypatch):
    from symbion.gui.notes import ago
    monkeypatch.setenv("SYMBION_NOW", "2026-01-10T12:00:00Z")    # far from any real today
    assert ago("2026-01-08T12:00:00+00:00") == "2d"


async def test_reveal_starts_no_process_when_read_only(user: User, monkeypatch):
    """The reveal button runs a process on the machine that serves the page,
    and the editor button links a path there: on the public demo neither may
    act (the spec, 2026-10-22)."""
    from pathlib import Path
    from symbion.gui import notes

    def no_process(*a, **k):
        raise AssertionError("a read-only serve started a process")
    monkeypatch.setattr(notes.subprocess, "run", no_process)
    monkeypatch.setattr(notes, "_reveal_cmd", lambda path: ["true"])
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")

    @ui.page("/t")
    def page():
        notes.file_buttons(Path("/x/y.md"))

    await user.open("/t")
    (editor,) = user.find(marker="file-editor").elements
    assert "href" not in editor.props
    user.find(marker="file-reveal").click()
    await user.should_see("Read-only demo:")


def test_a_read_only_viewer_reads_only_files_git_tracks(repo, tmp_path, monkeypatch):
    """The public demo's viewer served any viewable file under the checkout,
    a gitignored one included (a reviewer, 2026-10-22). Read-only, it reads
    what git tracks: what the leak scan read."""
    import subprocess
    from symbion.gui.notes import view_path
    (repo / ".gitignore").write_text("secret.md\n")
    (repo / "README.md").write_text("# tracked\n")
    subprocess.run(["git", "add", ".gitignore", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c1"],
                   cwd=repo, check=True)
    (repo / "secret.md").write_text("canary\n")
    ctx = api.resolve(str(tmp_path))
    assert view_path(ctx, "secret.md", "file") is not None        # a local serve reads it
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    assert view_path(ctx, "secret.md", "file") is None
    assert view_path(ctx, "README.md", "file")[0].name == "README.md"


def test_a_read_only_viewer_reads_only_docs_the_store_tracks(repo, tmp_path, monkeypatch):
    """The tracked rule skipped the store's own docs/: a gitignored file
    there, a token say, read under SYMBION_READ_ONLY (audit 2026-11-02)."""
    import subprocess
    from symbion.gui.notes import view_path
    (tmp_path / ".gitignore").write_text("docs/local.md\n")
    (tmp_path / "docs" / "kept.md").write_text("# tracked\n")
    subprocess.run(["git", "add", ".gitignore", "docs/kept.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "c1"], cwd=tmp_path, check=True)
    (tmp_path / "docs" / "local.md").write_text("canary\n")
    ctx = api.resolve(str(tmp_path))
    assert view_path(ctx, "local.md", "doc") is not None          # a local serve reads it
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    assert view_path(ctx, "local.md", "doc") is None
    assert view_path(ctx, "kept.md", "doc")[0].name == "kept.md"


def test_a_read_only_viewer_asks_git_once_for_every_file(repo, tmp_path, monkeypatch):
    """A commit page draws a view button per file, and read-only asked
    `ls-files --error-unmatch` per file, on the event loop: 2,006 git calls
    for a 2,000-file commit (audit 2026-11-02). One `ls-files` answers all."""
    import subprocess
    from symbion.gui.notes import view_path
    names = [f"d/f{i}.md" for i in range(20)]
    (repo / "d").mkdir()
    for name in names:
        (repo / name).write_text("x\n")
    subprocess.run(["git", "add", "d"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c1"],
                   cwd=repo, check=True)
    (repo / "d" / "new.md").write_text("x\n")
    ctx = api.resolve(str(tmp_path))
    monkeypatch.setenv("SYMBION_READ_ONLY", "1")
    runs, real = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: runs.append(a[0]) or real(*a, **k))
    assert all(view_path(ctx, name, "file") for name in names)
    assert view_path(ctx, "d/new.md", "file") is None
    assert len(runs) == 1, runs


@pytest.mark.parametrize("where", ["its page", "a list", "the peek"])
async def test_a_saved_edit_draws_the_page_again(user: User, repo, tmp_path, caplog, where):
    """The dialog's close deletes it, and the slot its save runs in: the
    redraw after a save raised, and the card kept its old text until a
    reload (audit, 2026-11-08). The other edit tests pass a refresh that
    does nothing; this one saves on build_page's routes."""
    from symbion.gui.pages import build_page
    from _cards import _emit, cards
    ctx = api.resolve(str(tmp_path))
    n = api.add(ctx, {"kind": "task", "target": {"type": "project", "name": None},
                      "body": "do the thing"}, author="ada")
    build_page(ctx, author="ada")
    await user.open(f"/notes?id={n.id}" if where == "its page" else "/")
    if where == "the peek":
        UserInteraction(user, {user.client.layout}, None).trigger("sbPeek", {"id": n.id})
        await asyncio.sleep(0.2)
    card = [c for c in cards(user) if c.props["data-id"] == n.id][-1]    # the peek's is the later
    _emit(user, card, "edit")
    await user.should_see(marker="edit-append")
    user.find(marker="edit-append").type("one more line")
    user.find(marker="edit-save").click()
    # The save reloads the page, and the User opens it again in a background
    # task: on a loaded CPU that took past a fixed 0.5 s (2026-11-20).
    await _until(lambda: any("one more line" in b for b in bodies(user)))
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == []


@pytest.mark.parametrize("how", ["archived", "gone"])
async def test_an_entry_in_an_arc_the_select_lacks_opens_its_edit_dialog(user: User, repo,
                                                                         tmp_path, how):
    """The arc select offers unarchived arcs, and NiceGUI refuses a value no
    option holds: an entry in an archived arc, or in an arc no row has, had
    no edit dialog (audit, 2026-11-08). Its own arc is an option, and a save
    leaves the entry in it."""
    ctx = api.resolve(str(tmp_path))
    act = api.create_arc(ctx, "old campaign", "d", "item", author="ada")
    n = api.add(ctx, {"kind": "task", "target": {"type": "item", "name": "one"},
                      "body": "do the thing", "arc_id": act.id}, author="ada")
    if how == "archived":
        api.archive_arc(ctx, act.id, author="user")
    else:
        store.arcs_path(tmp_path).write_text("", encoding="utf-8")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    part(user, "note-edit").click()
    await user.should_see(marker="edit-append")
    (arc,) = user.find(marker="edit-arc").elements
    assert (arc.value, arc.options[act.id]) == (
        act.id, "old campaign (archived)" if how == "archived" else act.id)
    user.find(marker="edit-append").type("more")
    user.find(marker="edit-save").click()
    head = store.chain_tip(store.load(tmp_path), n.id)
    assert (head.body, head.arc_id) == ("do the thing\n\nmore", act.id)


async def test_a_card_names_the_agent_that_wrote_under_another_name(user: User, repo, tmp_path,
                                                                     monkeypatch):
    ctx = api.resolve(str(tmp_path))
    monkeypatch.setenv("CLAUDECODE", "1")
    n = store.add(tmp_path, kind="note", target={"type": "item", "name": "x"}, author="ada",
                  body="the lead")
    monkeypatch.setattr(store, "_now_iso", lambda: "2099-01-01T00:00:01+00:00")
    n = store.supersede(tmp_path, n.id, author="ada", append_body="relayed")

    @ui.page("/t")
    def page():
        render_note(ctx, n, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("relayed")
    card = user.find(marker="note-row").elements.pop()
    assert card._props["card"]["by"]["t"] == "ada via claude"
    assert part(user, "seam").text.startswith("ada via claude added")
    # An earlier version's card, as the history draws it (audit, 2026-11-21)
    old = next(m for m in store.load(tmp_path) if m.id == n.supersedes)

    @ui.page("/old")
    def old_page():
        render_note(ctx, old, lambda: None, author="ada", actions=False, diff_to=n, seams=())

    await user.open("/old")
    await user.should_see("the lead")
    assert part(user, "changes").text.startswith("ada via claude edited this")


async def test_a_card_names_who_raised_it_and_who_wrote_last(user: User, repo, tmp_path,
                                                            monkeypatch):
    """A card named its newest version's writer alone, and its id's tip that
    version's stamp as `written`: the person's own entry, amended by an agent,
    read as the agent's (the unslop review, 2026-11-30). It names both, in the
    CLI's words (summary.who), and the tip both stamps, as `show` does."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
    ctx = api.resolve(str(tmp_path))
    n = store.add(tmp_path, kind="task", target={"type": "item", "name": "x"}, author="ada",
                  body="the ask")
    monkeypatch.setattr(store, "_now_iso", lambda: "2099-01-01T00:00:01+00:00")
    head = store.supersede(tmp_path, n.id, author="claude", append_body="an answer")
    own = store.add(tmp_path, kind="task", target={"type": "item", "name": "x"}, author="ada",
                    body="untouched")
    mine = store.supersede(tmp_path, own.id, author="ada", append_body="my own edit")
    relayed = store.add(tmp_path, kind="task", target={"type": "item", "name": "x"}, author="ada",
                        body="relayed")
    monkeypatch.setenv("CLAUDECODE", "1")     # an agent writes under ada's name: `ada via claude`
    relayed = store.supersede(tmp_path, relayed.id, author="ada", append_body="an agent's line")

    @ui.page("/t")
    def page():
        render_note(ctx, head, lambda: None, author="ada")
        render_note(ctx, mine, lambda: None, author="ada")
        render_note(ctx, relayed, lambda: None, author="ada")

    await user.open("/t")
    await user.should_see("my own edit")
    by_id = {c._props["data-id"]: c._props["card"] for c in user.find(marker="note-row").elements}
    amended, self_edited = by_id[head.id], by_id[mine.id]
    assert amended["by"]["t"] == "ada" and "author=ada" in amended["by"]["h"]
    assert amended["last"]["t"] == "last by claude" and "author=claude" in amended["last"]["h"]
    tip = amended["sid"]["tip"]
    assert f"written {store.shown(n.created_at)}" in tip, tip
    assert f"changed {store.shown(head.created_at)}" in tip, tip
    assert self_edited["by"]["t"] == "ada" and self_edited["last"] is None
    # the writer stamp, not the name alone, says another wrote (audit, 2026-12-16)
    assert by_id[relayed.id]["last"]["t"] == "last by ada via claude", by_id[relayed.id]["last"]
    assert f"written {store.shown(own.created_at)}" in self_edited["sid"]["tip"]
