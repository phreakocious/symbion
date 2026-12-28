import io
import json
import os
import re
import subprocess
import time

from datetime import datetime, timedelta, timezone
from itertools import pairwise
from types import SimpleNamespace

import pytest

from symbion import cli, store, summary
from symbion.config import Config

pytestmark = pytest.mark.usefixtures("tmp_store")


def _run(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a],
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A real git repo with two real commits -- for --commit/--branch, a
    hand-built sha string proves nothing about canonical_commit's actual
    rev-parse behavior or branch_commits' actual rev-list output."""
    r = tmp_path / "p"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    for i in range(2):
        (r / f"f{i}").write_text("x")
        _run(r, "add", "-A")
        _run(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", f"c{i}")
    return r


def test_flatten_collapses_newlines_and_tabs():
    """A 200-char body can be 200 newlines, so truncation alone does not bound
    the output. Flatten first."""
    assert summary.flatten("a\nb\tc\rd") == "a b c d"


def test_body_is_flattened_before_truncation(tmp_path):
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "project", "name": None},
              body="x\n" * 500, tags=["priority"])
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert text.count("\n") < 30, "line cap bypassed by embedded newlines"


def test_counts_stay_exact_when_the_listing_is_capped(tmp_path):
    cfg = Config(project_root=tmp_path)
    for i in range(25):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": f"a{i}"},
                  tags=["priority"])
    data = summary.summary(tmp_path, cfg)
    assert data["open"]["bug"] == 25, "the cap must hide entries, never change a count"
    assert len(data["priority"]) == 10
    assert data["priority_elided"] == 15


def test_full_lifts_the_caps(tmp_path):
    cfg = Config(project_root=tmp_path)
    for i in range(25):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": f"a{i}"},
                  tags=["priority"])
    # past the heads and arcs caps too: starred rows alone reached only one cap
    for i in range(summary.HEAD_CAP + 3):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": f"b{i}"}, body="b")
    for i in range(summary.ARC_CAP + 2):
        store.create_arc(tmp_path, f"arc {i}", "", "item")
    capped = summary.summary(tmp_path, cfg)
    assert (len(capped["heads"]), len(capped["arcs"])) == (summary.HEAD_CAP, summary.ARC_CAP)
    data = summary.summary(tmp_path, cfg, full=True)
    assert len(data["priority"]) == 25
    assert (len(data["heads"]), len(data["arcs"])) == (summary.HEAD_CAP + 3, summary.ARC_CAP + 2)


def test_a_null_status_row_leaves_the_open_count_and_is_reported(tmp_path):
    """store.add() normalizes status=None to "open" before it ever reaches
    disk, so a note minted through add() can never carry a null status --
    reaching this means writing the row the way a hand-written migration
    does: straight into notes.jsonl, bypassing add(). A sibling row with an
    explicit "resolved" status must NOT be counted, or the implementation
    could pass this by counting every bug regardless of status.

    The open count drops it AND the summary names it: hidden from the
    headline, never hidden from the reader."""
    cfg = Config(project_root=tmp_path)
    store.ensure_store(tmp_path)

    def raw(note_id, status):
        return json.dumps({
            "id": note_id, "kind": "bug",
            "target": {"type": "project", "name": None},
            "created_at": "2020-01-01T00:00:00", "author": "claude",
            "body": "", "status": status,
        }) + "\n"

    with open(store.notes_path(tmp_path), "a", encoding="utf-8") as f:
        f.write(raw("legacy-null", None))
        f.write(raw("legacy-resolved", "resolved"))
    d = summary.summary(tmp_path, cfg)
    assert d["open"]["bug"] == 0, "a guessed 'open' inflates the headline count"
    assert d["no_status"] == 1
    # The count alone was permanent furniture: no command lists these rows,
    # so nothing consumed the line. Name the first id and the verb that
    # fixes it, as the unreadable line does.
    assert d["no_status_first"] == "legacy-null"
    text = summary.render_summary(d)
    assert "no status" in text
    assert "legacy-null" in text and "supersede" in text


def test_no_status_is_silent_when_every_row_carries_one(tmp_path):
    """The other direction: the line must not appear on a healthy store, or
    it becomes noise every session and stops being read."""
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "project", "name": None}, body="x")
    d = summary.summary(tmp_path, cfg)
    assert d["no_status"] == 0
    assert d["no_status_first"] is None
    assert "no status" not in summary.render_summary(d)


def test_priority_surfaces_a_starred_decision(tmp_path):
    """Filtering priority by `read_status(n) == "open"` is None for
    note/decision/check, so a starred decision could never surface --
    despite SKILL.md presenting `supersede <id> --add-tag priority` as how a
    human stars ANY note, decisions included, and the spec parking decisions
    out of the summary specifically because the user can ask to pull one."""
    cfg = Config(project_root=tmp_path)
    d = store.add(tmp_path, kind="decision", target={"type": "project", "name": None},
                  body="chose x")
    store.supersede(tmp_path, d.id, tags=["priority"])
    data = summary.summary(tmp_path, cfg)
    assert len(data["priority"]) == 1
    assert data["priority"][0]["kind"] == "decision"


def test_priority_excludes_a_resolved_starred_bug(tmp_path):
    """The other direction: closing a starred item must still drop it."""
    cfg = Config(project_root=tmp_path)
    a = store.add(tmp_path, kind="bug", target={"type": "project", "name": None},
                  tags=["priority"])
    store.supersede(tmp_path, a.id, status="resolved")
    data = summary.summary(tmp_path, cfg)
    assert len(data["priority"]) == 0


def test_standalone_tasks_exclude_arc_members(tmp_path):
    cfg = Config(project_root=tmp_path)
    act = store.create_arc(tmp_path, "x", "", "item")
    store.seed_arc(tmp_path, act.id, "item", ["in-arc"])
    store.add(tmp_path, kind="task", target={"type": "item", "name": "standalone"})
    assert summary.summary(tmp_path, cfg)["open"]["task"] == 1


def test_ceiling_holds_for_a_large_store(tmp_path):
    """This fires at every session start, so the ceiling has to hold under
    real load, not just for a handful of rows. 50 arcs and 200
    tagged-priority bugs (names/bodies carrying newlines) together must
    still render under it, with exact counts behind the capped listings --
    the cap hides rows, it never changes a number.

    Raised 30 -> 35 on 2026-09-11 when the open heads moved in here. The
    startup output still SHRANK: the hook stopped printing `symbion schema`
    the same day, which was ~14 lines, against at most 9 added here.
    Raised 35 -> 45 on 2026-09-24 for the pre-registration block: only a store
    that declares a status+verdict kind pays it. 45 -> 56 the same day for the
    due block, paid only while a row is past due or due within DUE_DAYS."""
    cfg = Config(project_root=tmp_path)
    _declare(tmp_path, '[kinds]\nbug = { status = true }\ntask = { status = true }\n'
                       'prediction = { status = true, verdict = true }\n')
    for i in range(30):
        store.add(tmp_path, kind="prediction", target={"type": "item", "name": f"p{i}"},
                  checked="x", body=f"line1\nline2 {i}")
    for i in range(15):
        store.add(tmp_path, kind="task", target={"type": "item", "name": f"late{i}"},
                  due="2000-01-01", body=f"line1\nline2 {i}")
    for i in range(50):
        act = store.create_arc(tmp_path, f"act-{i}\nwith\nnewlines", "", "item")
        store.seed_arc(tmp_path, act.id, "item", [f"x{i}"])
    for i in range(200):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": f"a{i}"},
                  tags=["priority"] if i % 2 else [], body=f"line1\nline2\nline3 body {i}")
    data = summary.summary(tmp_path, cfg)
    text = summary.render_summary(data)
    assert text.count("\n") + 1 <= 56, "ceiling must hold at scale, not just for a small store"
    assert data["open"] == {"bug": 200, "task": 15, "prediction": 30}
    assert (len(data["due"]), data["due_elided"]) == (summary.DUE_CAP, 15 - summary.DUE_CAP)
    assert len(data["priority"]) == 10
    assert data["priority_elided"] == 90
    assert len(data["arcs"]) == 10
    assert data["arcs_elided"] == 40
    assert len(data["heads"]) == summary.PREREG_CAP + summary.HEAD_CAP
    assert data["heads_elided"] == (100 - summary.HEAD_CAP) + (30 - summary.PREREG_CAP)


def test_name_and_target_are_truncated_not_just_flattened(tmp_path):
    """flatten() bounds newlines, not width: a control-char-free 10,000-char
    name sails through flatten() unchanged and renders one line 10,000+
    characters wide -- the line-COUNT ceiling holds while the output is
    unusable. Both the arc name and the freeform item target name must
    be truncated after flatten(), the same as body.

    The arc name is 10,000 chars but mostly SPACES (not control
    characters, so flatten() alone would not shorten it) rather than a
    uniform run of letters, specifically so the derived arc id
    (create_arc's slugify collapses one contiguous run of non-alnum
    characters to a single dash) stays short. That isolates this test to
    the name-truncation fix under review; the separately uncapped
    slugify-length behavior in store.py is not in scope here."""
    cfg = Config(project_root=tmp_path)
    long_name = "n" + " " * 9998 + "n"           # 10,000 chars; slug -> "n-n"
    long_target = "z" * 10000                     # freeform item target, no slug involved
    store.create_arc(tmp_path, long_name, "", "item")
    store.add(tmp_path, kind="bug", target={"type": "item", "name": long_target},
              tags=["priority"])
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    longest = max(len(line) for line in text.splitlines())
    assert longest <= 200, f"name/target must be truncated, not just flattened: {longest}"


def test_name_and_body_together_render_the_real_bound_not_200(tmp_path):
    """The prior test only maxed out the target name, with an empty body --
    it never combined the two, so its `<=200` assertion held by accident of
    scenario rather than by anything the code guarantees. A maxed target
    name AND a near-max body together exceed 200: the real per-line bound is
    NAME_CHARS + BODY_CHARS plus the fixed surrounding text (kind, target
    type, brackets, spacing, id) -- computed here, not a round number."""
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "z" * 10000},
              body="b" * 250, tags=["priority"])
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    longest = max(len(line) for line in text.splitlines())
    overhead = len("  priority [bug] item:")   # "  priority [" + kind + "] " + target_type + ":"
    id_width = len("20260101-000000-000000-000")   # new_id()'s format is fixed-width
    expected = overhead + summary.NAME_CHARS + len("  ") + summary.BODY_CHARS + len("  ") + id_width
    assert longest == expected, f"expected the computed bound {expected}, got {longest}"
    assert longest > 200, "the old <=200 ceiling does not hold once name and body are both maxed"


def test_context_target_routes_to_heads_for(tmp_path):
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="note", target={"type": "item", "name": "widget"}, body="on widget")
    store.add(tmp_path, kind="note", target={"type": "item", "name": "other"}, body="on other")
    data = summary.context(tmp_path, cfg, target="item:widget")
    assert len(data["notes"]) == 1
    assert data["notes"][0]["target"]["name"] == "widget"


def test_context_commit_canonicalizes_then_queries(repo, tmp_path):
    """Proves the composition: canonical_commit resolves the ref ("HEAD") to
    a full sha, then query matches notes stored against that sha -- not
    against the literal ref string the caller typed. A decoy note on a
    different (real) commit proves this is an actual filter, not a query
    that would just as happily return everything."""
    cfg = Config(project_root=repo)
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    head = _run(repo, "rev-parse", "HEAD")
    parent = _run(repo, "rev-parse", "HEAD~1")
    store.add(store_dir, kind="note", target={"type": "commit", "name": head}, body="reviewed")
    store.add(store_dir, kind="note", target={"type": "commit", "name": parent}, body="decoy")
    data = summary.context(store_dir, cfg, commit="HEAD")
    assert [n["target"]["name"] for n in data["notes"]] == [head]


def test_context_branch_filters_heads_by_branch_commits(repo, tmp_path):
    cfg = Config(project_root=repo, default_branch="main")
    store_dir = tmp_path / "store"
    store.ensure_store(store_dir)
    main_head = _run(repo, "rev-parse", "main")
    _run(repo, "checkout", "-q", "-b", "topic")
    (repo / "topic_file").write_text("z")
    _run(repo, "add", "-A")
    _run(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "topic1")
    topic_head = _run(repo, "rev-parse", "HEAD")
    store.add(store_dir, kind="note", target={"type": "commit", "name": topic_head}, body="on topic")
    store.add(store_dir, kind="note", target={"type": "commit", "name": main_head}, body="on main")
    data = summary.context(store_dir, cfg, branch="topic")
    names = {n["target"]["name"] for n in data["notes"]}
    assert names == {topic_head}, "must include only commits unique to the branch, not shared ancestors"


def test_context_bare_returns_open_items_and_decisions(tmp_path):
    cfg = Config(project_root=tmp_path)
    open_bug = store.add(tmp_path, kind="bug", target={"type": "project", "name": None})
    store.add(tmp_path, kind="bug", target={"type": "project", "name": None}, status="resolved")
    decision = store.add(tmp_path, kind="decision", target={"type": "project", "name": None}, body="chose x")
    note = store.add(tmp_path, kind="note", target={"type": "project", "name": None})
    data = summary.context(tmp_path, cfg)
    ids = {n["id"] for n in data["notes"]}
    assert ids == {open_bug.id, decision.id, note.id}, "a plain kind (no bits) is context too"


def test_render_labels_the_task_count_as_standalone(tmp_path):
    """The count excludes arc members by design (see the test above),
    so a bare "1 open task(s)" beside an arc at 0/4 reads as a
    contradiction. The line names what is counted: outside arcs."""
    cfg = Config(project_root=tmp_path)
    a = store.create_arc(tmp_path, "x", "", "item")
    store.add(tmp_path, kind="task", target={"type": "item", "name": "standalone"})
    store.add(tmp_path, kind="task", target={"type": "item", "name": "in-arc"}, arc_id=a.id)
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert "open outside arcs:" in text and "task 1" in text


def test_render_aligns_the_progress_column_on_the_longest_id():
    """The id column was a hardcoded 28; a long arc id such as
    `cold-bootstrap-in-example-project` overflowed it in every summary."""
    d = summary.empty_summary()
    d["arcs"] = [{"id": "short", "done": 1, "total": 2, "name": "S"},
                       {"id": "cold-bootstrap-in-example-project", "done": 12, "total": 12, "name": "L"}]
    lines = summary.render_summary(d).splitlines()[1:]
    assert len({ln.index(" 1/2") if "1/2" in ln else ln.index(" 12/12") for ln in lines}) == 1


def test_arcs_sort_by_open_count_then_id(tmp_path):
    """The key is (-open, id). Created beta-first so insertion order alone would
    put beta ahead of alpha, and named so id order alone would put zebra last:
    each half of the key is falsifiable on its own."""
    cfg = Config(project_root=tmp_path)
    for name, n_items in (("beta", 2), ("alpha", 2), ("zebra", 3)):
        a = store.create_arc(tmp_path, name, "", "item")
        for i in range(n_items):
            store.add(tmp_path, kind="task", target={"type": "item", "name": f"{name}{i}"},
                      status="open", arc_id=a.id)
    rows = summary.summary(tmp_path, cfg)["arcs"]
    assert [r["id"] for r in rows] == ["zebra", "alpha", "beta"]
    assert [r["open"] for r in rows] == [3, 2, 2]


def test_summary_reports_unreadable_rows_with_the_first_error(tmp_path):
    """load() skips a row it cannot read, and the CLI never said so: a store
    whose rows all fail to read summarized as an EMPTY store. The hook line
    is where that has to show."""
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="note", target={"type": "project", "name": None})
    with open(tmp_path / "notes.jsonl", "a") as f:
        f.write("{not json\n")
    d = summary.summary(tmp_path, cfg)
    assert d["unreadable"] == 1
    assert d["unreadable_first"].startswith("line 2: ")
    assert "1 entry unreadable, first: line 2: " in summary.render_summary(d)


def test_summary_is_silent_about_unreadable_rows_when_there_are_none(tmp_path):
    """The normally-true direction: a stuck count would read as broken."""
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="note", target={"type": "project", "name": None})
    d = summary.summary(tmp_path, cfg)
    assert d["unreadable"] == 0 and d["unreadable_first"] is None
    assert "unreadable" not in summary.render_summary(d)
    assert summary.empty_summary()["unreadable"] == 0


def test_summary_counts_open_questions_and_renders_zero(tmp_path):
    """Questions are the user's queue (spec: ad-hoc tags reinvented this
    twice). The zero case is asserted because it is the
    normally-true one: a stuck 0 would read as broken."""
    cfg = Config(project_root=tmp_path)
    d = summary.summary(tmp_path, cfg)
    assert d["open"]["question"] == 0
    assert "question 0" in summary.render_summary(d)
    store.add(tmp_path, kind="question", target={"type": "project", "name": None}, body="which?")
    store.add(tmp_path, kind="question", target={"type": "project", "name": None},
              status="resolved")
    d = summary.summary(tmp_path, cfg)
    assert d["open"]["question"] == 1
    assert "question 1" in summary.render_summary(d)


def test_an_open_idea_does_not_pin_an_arc_on_the_hook_line(tmp_path):
    cfg = Config(project_root=tmp_path)
    a = store.create_arc(tmp_path, "x", "", "item")
    store.add(tmp_path, kind="idea", target={"type": "item", "name": "i"}, arc_id=a.id)
    assert summary.summary(tmp_path, cfg)["arcs"][0]["total"] == 0


def test_context_default_set_excludes_ideas_and_includes_questions(tmp_path):
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="idea", target={"type": "project", "name": None})
    q = store.add(tmp_path, kind="question", target={"type": "project", "name": None})
    assert {d["id"] for d in summary.context(tmp_path, cfg)["notes"]} == {q.id}


def test_summary_names_the_vocabulary_change_for_an_unmigrated_store(tmp_path):
    """The retired-kind hint's only path to a screen is the unreadable line;
    this is the end-to-end assertion that it gets there."""
    cfg = Config(project_root=tmp_path)
    store.ensure_store(tmp_path)
    with open(tmp_path / "notes.jsonl", "a") as f:
        f.write(json.dumps({"id": "old-1", "kind": "followup",
                            "target": {"type": "item", "name": "x"},
                            "created_at": "2020-01-01T00:00:00", "author": "claude",
                            "body": "", "status": "open"}) + "\n")
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert "'followup'" in text and "vocabulary changed" in text
    # The remedy is the actionable half and it sits at the END of the hint:
    # BODY_CHARS truncated it mid-word, which is why ERROR_CHARS exists.
    assert "or declare it under [kinds] in symbion.toml" in text


from symbion import kinds as K


def _declare(store_dir, text):
    store.ensure_store(store_dir)
    (store_dir / "symbion.toml").write_text(text)


def test_summary_counts_every_non_parked_status_kind_under_its_label(tmp_path):
    _declare(tmp_path, '[kinds]\nanomaly = { status = true }\nshelf = { status = true, parked = true }\n'
                       'fact = {}\naudit = { verdict = true }\n')
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="anomaly", target={"type": "project", "name": None})
    store.add(tmp_path, kind="shelf", target={"type": "project", "name": None})
    d = summary.summary(tmp_path, cfg)
    assert d["open"] == {"anomaly": 1}
    assert "open_bugs" not in d
    assert summary.render_summary(d).splitlines()[0] == \
        "symbion: open outside arcs: anomaly 1; 1 parked, 1 with no due date (oldest 0d: " \
        "list --kind shelf --undated)", "a parked kind is counted apart"


def test_the_parked_count_names_those_with_no_due_date_and_the_oldest(tmp_path, monkeypatch):
    """No session start shows a reader's own parked entry before its date, so
    one with none never shows; agents filed them past add's note, and a review
    found most open ideas undated (2026-11-20). The header counts them, ages
    the oldest from its first version, and names the list that shows them."""
    cfg = Config(project_root=tmp_path)
    t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    p = {"type": "project", "name": None}
    old = store.add(tmp_path, kind="idea", target=p, body="old", created_at=t0.isoformat())
    monkeypatch.setattr(store, "_now_iso", lambda: (t0 + timedelta(days=3)).isoformat())
    store.supersede(tmp_path, old.id, body="old, edited")
    store.add(tmp_path, kind="idea", target=p, body="dated", due="2026-12-01",
              created_at=(t0 + timedelta(days=5)).isoformat())
    new = store.add(tmp_path, kind="idea", target=p, body="new",
                    created_at=(t0 + timedelta(days=10)).isoformat())
    store.add(tmp_path, kind="idea", target=p, body="done", status="resolved",
              created_at=(t0 - timedelta(days=30)).isoformat())
    d = summary.summary(tmp_path, cfg, _now=t0 + timedelta(days=12, hours=1))
    assert (d["parked"], d["parked_undated"], d["parked_undated_days"]) == (3, 2, 12)
    assert summary.render_summary(d).splitlines()[0].endswith(
        "; 3 parked, 2 with no due date (oldest 12d: list --kind idea --undated)")
    for n in (old, new):
        store.supersede(tmp_path, store.chain_tips(store.load(tmp_path))(n.id).id, due="2026-12-01")
    d = summary.summary(tmp_path, cfg, _now=t0 + timedelta(days=12, hours=1))
    assert summary.render_summary(d).splitlines()[0].endswith("; 3 parked")


def test_the_header_counts_pending_pre_registrations_with_no_due_date(tmp_path):
    """A pending pre-registration with no due date never opens the summary,
    and one that closes on a count sat pending for over two months under
    '+N more open' (2026-12-04). The header counts them, ages the
    oldest, and names the list that shows them."""
    cfg = Config(project_root=tmp_path)
    t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    p = {"type": "project", "name": None}
    for body, due, days in (("after the tenth release", None, 0), ("by the cut", "2026-12-01", 2),
                            ("on the next box", None, 5)):
        store.add(tmp_path, kind="prediction", target=p, body=body, checked="the count",
                  status="open", due=due, created_at=(t0 + timedelta(days=days)).isoformat())
    store.add(tmp_path, kind="prediction", target=p, body="judged", checked="the run",
              status="resolved", result="held", created_at=(t0 - timedelta(days=9)).isoformat())
    d = summary.summary(tmp_path, cfg, _now=t0 + timedelta(days=20, hours=1))
    assert (d["prereg_undated"], d["prereg_undated_days"]) == (2, 20)
    assert summary.render_summary(d).splitlines()[0].endswith(
        "; 2 pending pre-registrations with no due date (oldest 20d: "
        "list --kind prediction --undated)")
    assert summary.empty_summary()["prereg_undated"] == 0


def test_summary_open_counts_rows_outside_arcs_only(tmp_path):
    cfg = Config(project_root=tmp_path)
    a = store.create_arc(tmp_path, "x", "", "item")
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "in"}, arc_id=a.id)
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "out"})
    d = summary.summary(tmp_path, cfg)
    assert d["open"]["bug"] == 1
    assert d["arcs"][0]["total"] == 1, "the arc still counts its own bug"


def test_open_rows_in_an_archived_or_unknown_arc_count_outside_arcs(tmp_path):
    """summary kept only active arcs and dropped every row with an arc_id, so
    an open row in an archived arc, or under an id that names no arc, showed
    nowhere: no count, no line, no +N, while `list --status open` held it.
    A row is on an arc's checklist only while that arc is active."""
    cfg = Config(project_root=tmp_path)
    live = store.create_arc(tmp_path, "live", "", "item")
    gone = store.create_arc(tmp_path, "gone", "", "item")
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "a"}, arc_id=live.id)
    archived = store.add(tmp_path, kind="bug", target={"type": "item", "name": "b"},
                         arc_id=gone.id)
    ghost = store.add(tmp_path, kind="bug", target={"type": "item", "name": "c"},
                      arc_id="nosuch")
    store.archive_arc(tmp_path, gone.id)
    d = summary.summary(tmp_path, cfg)
    assert d["open"]["bug"] == 2
    assert {h["id"] for h in d["heads"]} == {archived.id, ghost.id}
    assert [r["id"] for r in d["arcs"]] == [live.id]


def test_summary_line_reads_the_same_shape_on_a_default_store(tmp_path):
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "project", "name": None})
    line = summary.render_summary(summary.summary(tmp_path, cfg)).splitlines()[0]
    assert line == "symbion: open outside arcs: bug 1, task 0, question 0, prediction 0"


def test_summary_line_with_no_status_kinds_declared(tmp_path):
    _declare(tmp_path, '[kinds]\nfact = {}\n')
    cfg = Config(project_root=tmp_path)
    d = summary.summary(tmp_path, cfg)
    assert d["open"] == {}
    assert "no status kinds" in summary.render_summary(d).splitlines()[0]


def test_empty_summary_carries_the_open_map():
    assert summary.empty_summary()["open"] == {}


def test_context_default_view_is_open_non_parked_rows_plus_plain_heads(tmp_path):
    """Both directions on one fixture: an open bug, a note head and a decision
    head are in; an open idea, a check and a resolved task are out."""
    cfg = Config(project_root=tmp_path)
    b = store.add(tmp_path, kind="bug", target={"type": "project", "name": None})
    n = store.add(tmp_path, kind="note", target={"type": "project", "name": None}, body="fact")
    d = store.add(tmp_path, kind="decision", target={"type": "project", "name": None})
    store.add(tmp_path, kind="idea", target={"type": "project", "name": None})
    store.add(tmp_path, kind="check", target={"type": "project", "name": None}, result="ok")
    store.add(tmp_path, kind="task", target={"type": "project", "name": None}, status="resolved")
    assert {r["id"] for r in summary.context(tmp_path, cfg)["notes"]} == {b.id, n.id, d.id}


def test_schema_on_a_table_less_store_is_the_defaults(tmp_path):
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "project", "name": None})
    d = summary.schema(tmp_path, cfg)
    assert d["declared"] is False
    assert [k["label"] for k in d["kinds"]] == list(K.DEFAULT_KINDS)
    by = {k["label"]: k for k in d["kinds"]}
    assert by["bug"] == {"label": "bug", "status": True, "parked": False, "verdict": False,
                         "when": K.DEFAULT_KINDS["bug"].when, "rows": 1}
    assert by["task"]["rows"] == 0
    assert [t["type"] for t in d["targets"]] == ["commit", "item", "project", "arc"]


def test_schema_rows_counts_superseded_rows_too(tmp_path):
    """A rename has to rewrite every row under the label, heads or not."""
    cfg = Config(project_root=tmp_path)
    b = store.add(tmp_path, kind="bug", target={"type": "project", "name": None})
    store.supersede(tmp_path, b.id, status="resolved")
    assert {k["label"]: k["rows"] for k in summary.schema(tmp_path, cfg)["kinds"]}["bug"] == 2


def test_schema_on_a_declared_store_lists_exactly_the_table_and_the_catalogs(tmp_path):
    _declare(tmp_path, '[kinds]\nanomaly = { status = true, when = "off the curve" }\n'
                       '[catalogs]\nfile = "git ls-files"\n')
    cfg = Config(project_root=tmp_path, catalogs={"file": "git ls-files"})
    d = summary.schema(tmp_path, cfg)
    assert d["declared"] is True
    assert [k["label"] for k in d["kinds"]] == ["anomaly"]
    assert d["targets"][-1] == {"type": "file", "catalog": "git ls-files", "resolver": None}
    text = summary.render_schema(d)
    assert text.splitlines()[0].startswith("kinds  (symbion.toml [kinds])")
    assert "anomaly" in text and "status" in text and "off the curve" in text
    assert "file" in text and "catalog: git ls-files" in text
    assert "resolver:" not in text
    assert "absent" not in text


def test_schema_lists_a_resolver_beside_its_catalog(tmp_path):
    _declare(tmp_path, '[catalogs]\nnum = "cat names"\n[resolvers]\nnum = "bin/resolve"\n')
    cfg = Config(project_root=tmp_path, catalogs={"num": "cat names"}, resolvers={"num": "bin/resolve"})
    d = summary.schema(tmp_path, cfg)
    assert d["targets"][-1] == {"type": "num", "catalog": "cat names", "resolver": "bin/resolve"}
    assert all("resolver" in t for t in d["targets"])
    text = summary.render_schema(d)
    assert "catalog: cat names" in text and "resolver: bin/resolve" in text
    cfg = Config(project_root=tmp_path, catalogs={"num": "cat names"}, resolvers={"num": "closed"})
    text = summary.render_schema(summary.schema(tmp_path, cfg))
    assert "closed: a name the catalog does not list is refused" in text and "resolver:" not in text, \
        "`closed` is a keyword, not a command named closed"


def test_render_schema_says_the_defaults_are_defaults(tmp_path):
    cfg = Config(project_root=tmp_path)
    text = summary.render_schema(summary.schema(tmp_path, cfg))
    assert "absent = these defaults" in text.splitlines()[0]
    assert "status parked" in text and "verdict" in text and "plain" in text
    assert "built in" in text
    # The flag is --type; a heading of bare "targets" hid the list from a
    # human who went looking for types (2026-09-24).
    assert "targets  (--type; symbion.toml [catalogs])" in text.splitlines()


# ---- clip: the one truncation every capped field routes through ----
def test_clip_drops_emphasis_but_keeps_identifiers_and_globs():
    """`--body` is markdown, so `**bold**` arrives; the terminal showed the
    asterisks literal. Underscores inside a word and a lone glob star are
    NOT emphasis and must survive."""
    assert summary.clip("**This was measured** and *never* in arc_id '*.py'", 100) \
        == "This was measured and never in arc_id '*.py'"
    assert summary.clip("**Plan:** two steps", 100) == "Plan: two steps"
    # A star before a code span's closing backtick opens nothing.
    assert summary.clip("`30 * * * *` runs *hourly*", 100) == "`30 * * * *` runs hourly"
    assert summary.clip("It is **#2 by count** at **-3.5%**", 100) \
        == "It is #2 by count at -3.5%"
    # A closing pair is not the tail of a `***` marker inside the span.
    assert summary.clip("run **rc=0, down from 4 `***` lines to 0**, and", 100) \
        == "run rc=0, down from 4 `***` lines to 0, and"


def test_clip_keeps_two_globs_and_underscore_identifiers_intact():
    """Two glob stars in one body read as a `*…*` pair, and the preview
    printed the paths with their stars gone (2026-10-08, on a row deciding
    which files to delete). In row bodies `_x_` and `__x__` are identifiers
    (`__init__`, `_cache … type_`), not emphasis."""
    for s in ("rm logs/run-*.csv and out/*-clean.csv",
              "touched __init__.py, set _cache and type_ here",
              "`30 * * * *` and app.*.gz",
              "read each *.json under cache/*/ today",
              "zcat logs/*access* here",
              "f(*args) wrote tmp/*.log"):
        assert summary.clip(s, 100) == s


def test_clip_cuts_at_a_word_boundary_with_an_ellipsis_within_the_cap():
    s = "29 distinct test cases were counted in the suite"
    out = summary.clip(s, 30)
    assert out == "29 distinct test cases were…", out
    assert len(out) <= 30
    # No boundary in the back half: a hard cut, still visibly a cut, still capped.
    assert summary.clip("z" * 500, 100) == "z" * 99 + "…"
    # Under the cap: untouched, no ellipsis.
    assert summary.clip("short", 100) == "short"


def test_heads_and_priority_bodies_render_through_clip(tmp_path):
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "x"},
              body="**bold** " + "word " * 100)
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "y"},
              body="**starred**", tags=["priority"])
    data = summary.summary(tmp_path, cfg)
    head = next(h for h in data["heads"] if h["target"] == "item:x")
    assert head["body"].startswith("bold word") and head["body"].endswith("…")
    assert "**" not in head["body"] and len(head["body"]) <= summary.HEAD_CHARS
    assert data["priority"][0]["body"] == "starred"


def test_render_labels_the_priority_block_not_a_bare_star(tmp_path):
    """The header counts open rows OUTSIDE arcs; this block is every
    unresolved priority row, in an arc or not. `*` beside a header that
    disagreed with it read as a bug in the tool on first sight."""
    cfg = Config(project_root=tmp_path)
    aid = store.create_arc(tmp_path, "A", "", "item").id
    store.add(tmp_path, kind="task", target={"type": "item", "name": "in-arc"},
              arc_id=aid, tags=["priority"])
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert "task 0" in text.splitlines()[0]
    assert any(ln.startswith("  priority [task, arc a] item:in-arc") for ln in text.splitlines()), text
    assert not any(ln.startswith("  * ") for ln in text.splitlines())


def test_a_printed_row_the_header_leaves_out_says_why(tmp_path):
    """The header counts open non-parked rows outside active arcs; the due
    and `from` blocks print parked rows and arc rows too. A session summed
    the rows against the header and reported a counting bug (2026-10-12).
    A head never carries either label: it is what the header counts."""
    cfg = Config(project_root=tmp_path)
    aid = store.create_arc(tmp_path, "Release", "", "item").id
    for name, kind, arc in (("idea", "idea", None), ("boxed", "task", aid),
                            ("loose", "task", None)):
        store.add(tmp_path, kind=kind, target={"type": "item", "name": name},
                  author="human", arc_id=arc)
    data = summary.summary(tmp_path, cfg, reader="claude")
    assert data["open"]["task"] == 1
    lines = summary.render_summary(data).splitlines()
    assert any("[idea, parked] item:idea" in ln for ln in lines), lines
    assert any("[task, arc release] item:boxed" in ln for ln in lines), lines
    assert any("[task] item:loose" in ln for ln in lines), lines


def test_a_star_says_how_long_it_has_been_on(tmp_path, monkeypatch):
    """A star on a row with no status never expires, and the priority block
    filled with finished results starred while they were news (2026-09-24).
    Each star prints its age, counted from the oldest row of its chain that
    carries it, so a later edit does not make it read fresh. Under a day it
    says nothing."""
    cfg = Config(project_root=tmp_path)
    t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
    n = store.add(tmp_path, kind="decision", target={"type": "project", "name": None},
                  body="chose x", tags=["priority"], created_at=t0.isoformat())
    monkeypatch.setattr(store, "_now_iso", lambda: (t0 + timedelta(days=3)).isoformat())
    store.supersede(tmp_path, n.id, author="other", body="picked x")
    data = summary.summary(tmp_path, cfg, _now=t0 + timedelta(days=12, hours=1))
    assert data["priority"][0]["starred_days"] == 12
    assert "[decision, starred 12d ago]" in summary.render_summary(data)
    data = summary.summary(tmp_path, cfg, _now=t0 + timedelta(hours=1))
    assert "starred" not in summary.render_summary(data)


def test_a_star_prints_in_whichever_block_takes_the_row(tmp_path):
    """Each row prints once, in the waiting block, else the due block, else
    the priority block, and the first two dropped the star: a box another
    author starred read `due in 3d from <author> [bug, arc …]` (2026-10-15)."""
    cfg = Config(project_root=tmp_path)
    soon = (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()
    for name, author in (("asked", "lead"), ("mine", "claude")):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": name},
                  author=author, tags=["priority"], due=soon)
    data = summary.summary(tmp_path, cfg, reader="claude")
    assert [r["target"] for r in data["waiting"] + data["due"]] == ["item:asked", "item:mine"]
    assert data["priority"] == [] and all(
        r["starred_days"] == 0 for r in data["waiting"] + data["due"])
    lines = summary.render_summary(data).splitlines()
    assert any(ln.startswith("  due in 3d priority from lead [bug] item:asked ")
               for ln in lines), lines
    assert any(ln.startswith("  due in 3d priority [bug] item:mine ") for ln in lines), lines


def test_arc_rows_carry_an_age(tmp_path):
    """`0/10` on a 31-minute-old arc read as stalled, and a dead one reads
    the same. Age separates never-started from long-dead."""
    from datetime import datetime, timedelta
    cfg = Config(project_root=tmp_path)
    a = store.create_arc(tmp_path, "Fresh", "", "item")
    created = datetime.fromisoformat(a.created_at)
    data = summary.summary(tmp_path, cfg, _now=created + timedelta(days=12, hours=3))
    row = data["arcs"][0]
    assert row["created_at"] == a.created_at and row["age_days"] == 12
    line = summary.render_summary(data).splitlines()[1]
    assert re.search(r"\s12d\s", line.split("(last change")[0]), line   # the column, not the change
    assert summary.summary(tmp_path, cfg)["arcs"][0]["age_days"] == 0


def test_arc_rows_say_when_the_arc_last_changed(tmp_path):
    """An age alone made a quiet arc read like a moving one; the user asked to
    see which arcs have gone quiet (2026-11-08). The last change is the GUI's:
    the newest version of an entry filed in it, or a board move."""
    cfg = Config(project_root=tmp_path)
    a = store.create_arc(tmp_path, "Quiet", "", "item")
    created = datetime.fromisoformat(a.created_at)
    store.add(tmp_path, kind="task", target={"type": "item", "name": "x"}, arc_id=a.id,
              created_at=(created + timedelta(days=5)).isoformat())
    data = summary.summary(tmp_path, cfg, _now=created + timedelta(days=12, hours=3))
    assert data["arcs"][0]["last_change_days"] == 7
    assert summary.render_summary(data).splitlines()[1].endswith("Quiet  (last change 7d ago)")
    data = summary.summary(tmp_path, cfg, _now=created + timedelta(days=5, hours=3))
    assert summary.render_summary(data).splitlines()[1].endswith("(last change today)")


def test_age_days_reads_an_offset_free_stamp_as_local(east_of_utc):
    """Read as UTC, 9 hours east, the stamp is 20:00 local: a day younger."""
    from datetime import datetime, timedelta
    now = datetime(2026, 9, 20, 12, 0).astimezone()
    assert summary.age_days("2026-09-18T11:00:00", now) == 2
    assert summary.age_days((now + timedelta(days=1)).isoformat(), now) == 0


def test_context_default_view_drops_a_plain_head_tagged_retired(tmp_path):
    """The exit for a plain head: it has no status to resolve, so the tag is
    the retirement. Scoped to plain kinds: an open task tagged retired is still
    open work and stays in, and a note with any other tag stays in."""
    cfg = Config(project_root=tmp_path)
    p = {"type": "project", "name": None}
    kept = store.add(tmp_path, kind="note", target=p, body="gotcha", tags=["gotcha"])
    gone = store.add(tmp_path, kind="note", target=p, body="built at abc", tags=["retired"])
    t = store.add(tmp_path, kind="task", target=p, tags=["retired"])
    ids = {r["id"] for r in summary.context(tmp_path, cfg)["notes"]}
    assert kept.id in ids and t.id in ids
    assert gone.id not in ids


def test_every_elided_line_names_the_flag_that_lifts_it():
    """`+21 more open` with no way out sent a reader to `list --status open
    --json` and back (reported 2026-09-22 from an adopting project). list's
    own header already says `(--all)`; the summary uses the same idiom."""
    d = summary.empty_summary()
    keys = [k for k in d if k.endswith("_elided")]
    d.update({k: 2 for k in keys})          # every block that can elide
    elided = [l for l in summary.render_summary(d).splitlines() if re.match(r"\s*\+\d+ more", l)]
    assert len(elided) == len(keys), elided
    assert all(l.endswith("(--full)") for l in elided), elided


def test_summary_full_says_when_nothing_was_elided():
    """`summary --full` with nothing over a cap printed the same text as
    `summary`, so the flag read as dropped. One trailing line, only when
    --full was asked for and lifted nothing."""
    d = summary.empty_summary()
    d["full"] = True
    assert summary.render_summary(d).splitlines()[-1] == "  (--full: nothing was elided)"
    d["heads_elided"] = 0; d["arcs_elided"] = 1
    assert "nothing was elided" not in summary.render_summary(d)
    d["arcs_elided"] = 0; d["full"] = False
    assert "nothing was elided" not in summary.render_summary(d)


def test_summary_dict_carries_the_full_flag(tmp_path):
    cfg = Config(project_root=tmp_path)
    assert summary.summary(tmp_path, cfg, full=True)["full"] is True
    assert summary.summary(tmp_path, cfg)["full"] is False
    assert summary.empty_summary()["full"] is False


def test_summary_on_an_empty_store_names_the_first_verb(tmp_path):
    """A fresh store printed zero counts and named no verb (2026-09-22).
    The empty state IS the onboarding surface.
    Bounded by store state, not session: gone after the first row, absent
    on a missing store (which already says `run symbion init`)."""
    cfg = Config(project_root=tmp_path)
    store.ensure_store(tmp_path)
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert text.splitlines()[-1] == "  " + summary.FIRST_CONTACT
    assert "symbion add task --target project" in summary.FIRST_CONTACT \
        and "loads the symbion skill" in summary.FIRST_CONTACT
    # Where an agent's skill is known, the empty store names it too: the
    # parenthesis alone never said where (an agy session, 2026-11-11).
    d = summary.summary(tmp_path, cfg) | {"skill": "~/x/SKILL.md"}
    assert summary.render_summary(d).splitlines()[-2:] == [
        "  " + summary.FIRST_VERB,
        "  before a write: load the symbion skill (~/x/SKILL.md); "
        "`symbion schema` lists this store's kinds"]
    store.add(tmp_path, kind="task", target={"type": "project", "name": None}, body="x")
    assert summary.FIRST_VERB not in summary.render_summary(summary.summary(tmp_path, cfg))
    assert summary.FIRST_VERB not in summary.render_summary(summary.empty_summary())


def test_a_starred_row_is_not_listed_again_in_the_heads(tmp_path):
    """The priority block already prints it. Both directions: the starred
    row leaves the heads and the unstarred one stays."""
    cfg = Config(project_root=tmp_path)
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "starred"},
              tags=["priority"])
    store.add(tmp_path, kind="bug", target={"type": "item", "name": "plain"})
    data = summary.summary(tmp_path, cfg)
    assert [p["target"] for p in data["priority"]] == ["item:starred"]
    assert [h["target"] for h in data["heads"]] == ["item:plain"]
    assert data["heads_elided"] == 0


def test_open_preregistrations_are_not_pushed_off_by_newer_rows(tmp_path):
    """Newest-first under one cap hid an open prediction for many
    sessions. Pre-registrations get their own slots ahead of the rest; the
    rest stay capped, which is the other direction of the same claim."""
    cfg = Config(project_root=tmp_path)
    _declare(tmp_path, '[kinds]\nbug = { status = true }\n'
                       'prediction = { status = true, verdict = true }\n')
    for i in range(3):
        store.add(tmp_path, kind="prediction", target={"type": "item", "name": f"p{i}"},
                  checked="x")
    for i in range(summary.HEAD_CAP + 2):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": f"b{i}"})
    data = summary.summary(tmp_path, cfg)
    kinds = [h["kind"] for h in data["heads"]]
    assert kinds == ["prediction"] * 3 + ["bug"] * summary.HEAD_CAP
    assert data["heads_elided"] == 2
    assert "+2 more open (--full)" in summary.render_summary(data)


def test_heads_written_in_one_second_read_newest_first_by_file_order(tmp_path):
    """A batch writes its rows in one second. Gathered kind by kind, they
    were listed in the [kinds] table's order, not the order written."""
    cfg = Config(project_root=tmp_path)
    for kind in ("task", "bug"):            # bug written last, and listed before task in [kinds]
        store.add(tmp_path, kind=kind, target={"type": "item", "name": kind}, body=kind,
                  created_at="2026-01-10T12:00:00+00:00")
    assert [h["kind"] for h in summary.summary(tmp_path, cfg)["heads"]] == ["bug", "task"]


def test_a_kind_the_header_counts_cannot_be_missing_from_the_heads(tmp_path):
    """The header counts open rows per kind and the list was one newest-first
    cap over all of them, so a whole kind could be counted and unlisted:
    measured 2026-09-28 on an adopter store where a bootstrap wrote its two
    `question` rows first and both landed in `+6 more open`, though the kind
    exists for the user to see at session start. The heads are dealt one kind
    at a time now. Both directions: every counted kind appears, and the cap
    still holds."""
    cfg = Config(project_root=tmp_path)
    _declare(tmp_path, '[kinds]\nbug = { status = true }\ntask = { status = true }\n'
                       'question = { status = true }\n')
    for i in range(2):                      # the oldest rows in the store
        store.add(tmp_path, kind="question", target={"type": "item", "name": f"q{i}"})
    for i in range(7):
        store.add(tmp_path, kind="bug", target={"type": "item", "name": f"b{i}"})
        store.add(tmp_path, kind="task", target={"type": "item", "name": f"t{i}"})
    data = summary.summary(tmp_path, cfg)
    assert data["open"] == {"bug": 7, "task": 7, "question": 2}
    kinds = [h["kind"] for h in data["heads"]]
    assert kinds.count("question") == 2, kinds
    assert len(kinds) == summary.HEAD_CAP and data["heads_elided"] == 16 - summary.HEAD_CAP
    assert "+8 more open (--full)" in summary.render_summary(data)
    full = summary.summary(tmp_path, cfg, full=True)
    assert [h["id"] for h in full["heads"][:summary.HEAD_CAP]] == [h["id"] for h in data["heads"]], \
        "--full lifts the cap; it must not re-order what was already shown"


def test_the_due_block_lists_past_due_and_due_soon_open_rows_once(tmp_path):
    """Past due is louder than every other block, so it is not limited to
    rows outside arcs, and a parked row with a date surfaces too: a due date
    is an explicit ask to be reminded. Each row prints once. The other
    direction: far-off, resolved and undated rows stay out of the block."""
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone(timedelta(hours=9)))
    cfg = Config(project_root=tmp_path)
    aid = store.create_arc(tmp_path, "A", "", "item").id
    t = {"type": "item", "name": None}
    add = lambda name, **kw: store.add(tmp_path, target=t | {"name": name}, **kw).id
    in_arc = add("in-arc", kind="task", due="2026-09-22", arc_id=aid)
    starred = add("starred", kind="bug", due="2026-09-23", tags=["priority"])
    soon = add("soon", kind="task", due="2026-09-27")
    parked = add("parked", kind="idea", due="2026-09-24T09:00:00+09:00")
    far = add("far", kind="task", due="2026-10-30")
    done = add("done", kind="task", due="2026-09-01")
    store.supersede(tmp_path, done, status="resolved")
    add("undated", kind="task")

    data = summary.summary(tmp_path, cfg, _now=now)
    assert [(d["id"], d["phrase"]) for d in data["due"]] == [
        (in_arc, "overdue 2d"), (starred, "overdue 1d"),
        (parked, "overdue 3h"), (soon, "due in 3d")]
    assert data["due_elided"] == 0
    listed = {p["id"] for p in data["priority"]} | {h["id"] for h in data["heads"]}
    assert not listed & {d["id"] for d in data["due"]}, "a due entry prints once"
    assert far in {h["id"] for h in data["heads"]}
    text = summary.render_summary(data)
    assert text.splitlines()[1].startswith("  overdue 2d [task, arc a] item:in-arc"), \
        "the due block leads, right under the header"


def test_a_parked_row_reaches_the_due_block_on_its_date_not_a_week_before(tmp_path):
    """A parked entry's date is when to come back to it. "Park it, come back
    next week" with a date 5 days out put it in the summary that day, for 5 of
    5 fresh agents (2026-10-14). From its date on it shows until it is
    resolved or re-dated; a status entry keeps its week's notice."""
    from datetime import datetime, timezone
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    t = {"type": "item", "name": None}
    add = lambda name, **kw: store.add(tmp_path, target=t | {"name": name}, **kw).id
    add("later", kind="idea", due="2026-09-27")
    today = add("today", kind="idea", due="2026-09-24")
    past = add("past", kind="idea", due="2026-09-20")
    task = add("task", kind="task", due="2026-09-27")
    due = summary.due_soon(store.heads(store.load(tmp_path)), now)
    assert [n.id for n, _ in due] == [past, today, task]


def test_the_persons_line_is_the_header_the_soonest_due_row_and_the_gui(tmp_path):
    """The hook's systemMessage: one line, whatever the agent's text holds."""
    cfg = Config(project_root=tmp_path)
    t = {"type": "item", "name": "x"}
    store.add(tmp_path, kind="task", target=t, body="late\nsecond line")
    data = summary.summary(tmp_path, cfg)
    header = summary.render_summary(data).splitlines()[0]
    assert summary.one_line(data) == header, "no due entry, no serve: the header alone"
    store.add(tmp_path, kind="task", target=t, due="2000-01-01")
    data = summary.summary(tmp_path, cfg)
    assert summary.one_line(data) == (summary.render_summary(data).splitlines()[0]
                                      + f"; 1 entry {data['due'][0]['phrase']}")
    store.add(tmp_path, kind="task", target=t, due="2001-01-01")
    data = summary.summary(tmp_path, cfg) | {"gui": "http://127.0.0.1:1"}
    assert summary.one_line(data).endswith(
        f"; 2 entries due, the first {data['due'][0]['phrase']} · http://127.0.0.1:1")


def test_the_persons_line_counts_a_due_row_that_waits_on_the_reader(tmp_path):
    """A due row that waits on the reader sits in `waiting`, not `due`: the
    user's task 3 days overdue beside the agent's due in 5 read "1 entry due
    in 5d" (audit 2026-10-28)."""
    cfg = Config(project_root=tmp_path)
    t = {"type": "item", "name": "x"}
    day = lambda n: (datetime.now(timezone.utc).date() + timedelta(days=n)).isoformat()  # noqa: E731
    store.add(tmp_path, kind="task", target=t, author="human", due=day(-3))
    store.add(tmp_path, kind="task", target=t, author="claude", due=day(5))
    data = summary.summary(tmp_path, cfg, reader="claude")
    assert [r.get("phrase") for r in data["waiting"]] == ["overdue 3d"]
    assert summary.one_line(data).endswith("; 2 entries due, the first overdue 3d")


def test_the_due_block_is_capped_and_says_how_many_it_hid(tmp_path):
    cfg = Config(project_root=tmp_path)
    for i in range(summary.DUE_CAP + 3):
        store.add(tmp_path, kind="task", target={"type": "item", "name": f"t{i}"},
                  due="2000-01-01")
    data = summary.summary(tmp_path, cfg)
    assert len(data["due"]) == summary.DUE_CAP
    assert data["due_elided"] == 3
    assert "+3 more due (--full)" in summary.render_summary(data)
    assert len(summary.summary(tmp_path, cfg, full=True)["due"]) == summary.DUE_CAP + 3


def _versions(*versions):
    """A supersede chain of (author, body), oldest first: by_id and its head."""
    rows = [SimpleNamespace(id=f"r{i}", supersedes=f"r{i - 1}" if i else None, author=a,
                            created_at=f"2026-10-0{i + 1}T00:00:00+00:00", body=b, via=None)
            for i, (a, b) in enumerate(versions)]
    return {r.id: r for r in rows}, rows[-1]


def test_seams_mark_where_each_append_and_prepend_joins_the_heads_body():
    by_id, head = _versions(("ada", "lead"), ("sam", "lead\n\nmore"),
                            ("kim", "top\n\nlead\n\nmore"))
    got = summary.seams(by_id, head)
    assert got == [(5, "kim", "2026-10-03T00:00:00+00:00", True, False),
                   (9, "sam", "2026-10-02T00:00:00+00:00", False, False)]
    cuts = sorted(at for at, *_ in got)
    assert [head.body[a:b] for a, b in pairwise([0, *cuts, None])] == \
        ["top\n\n", "lead", "\n\nmore"]


def test_a_rewrite_drops_the_seams_whose_words_it_cut_and_an_unchanged_body_keeps_them():
    t2 = "2026-10-02T00:00:00+00:00"
    kept = _versions(("ada", "a"), ("sam", "a\n\nb"), ("kim", "a\n\nb"))
    assert summary.seams(*kept) == [(1, "sam", t2, False, False)]
    # A seam stays beside the kept words on either side of it.
    above = _versions(("ada", "one two three"), ("sam", "one two three\n\nfour five six seven"),
                      ("kim", "one two three\n\nFour five six seven"))
    assert summary.seams(*above) == [(13, "sam", t2, False, False)]
    below = _versions(("ada", "one two three"), ("sam", "one two three\n\nfour five six"),
                      ("kim", "one two THREE\n\nfour five six"))
    assert summary.seams(*below) == [(13, "sam", t2, False, False)]
    rewritten = _versions(("ada", "one two three"), ("sam", "one two three\n\nfour five six"),
                          ("kim", "One Two three\n\nFour Five six"))
    assert summary.seams(*rewritten) == []
    # One word in common is chance, not kept text.
    chance = _versions(("ada", "q one two"), ("sam", "q one two\n\nthe answer here"),
                       ("kim", "a fresh text with the rest new"))
    assert summary.seams(*chance) == []
    # An append that went on with the sentence has no seam to carry.
    inside = _versions(("ada", "filter as you type"), ("sam", "filter as you type, then search"),
                       ("kim", "Filter as you type, then search\n\nok"))
    assert summary.seams(*inside) == [(31, "kim", "2026-10-03T00:00:00+00:00", False, True)]
    # The edit took back what the seam marked.
    taken = _versions(("ada", "one two three"), ("sam", "one two three #gui\n"),
                      ("kim", "one two three"))
    assert summary.seams(*taken) == []
    after = _versions(("ada", "a"), ("sam", "x"), ("kim", "x\n\nc"))
    assert summary.seams(*after) == [(1, "kim", "2026-10-03T00:00:00+00:00", False, False)]
    # A body written into an empty row is its first text, not an amendment.
    assert summary.seams(*_versions(("ada", ""), ("sam", "b"))) == []


def test_a_seam_falls_only_at_a_line_break():
    """A `--replace` that extended the last sentence drew `-- added below --`
    mid-sentence, and a `--replace` copied from `show` was then refused
    (the user chose a seam only at a line break, 2026-11-09)."""
    t2 = "2026-10-02T00:00:00+00:00"
    assert summary.seams(*_versions(("ada", "the fix is done"),
                                    ("sam", "the fix is done and green"))) == []
    assert summary.seams(*_versions(("ada", "is done"), ("sam", "This is done"))) == []
    # The break may sit on either side of the join, behind spaces.
    assert summary.seams(*_versions(("ada", "one\n"), ("sam", "one\nmore"))) == \
        [(4, "sam", t2, False, False)]
    assert summary.seams(*_versions(("ada", "one"), ("sam", "one  \nmore"))) == \
        [(3, "sam", t2, False, False)]
    assert summary.seams(*_versions(("ada", "one"), ("sam", "top \none"))) == \
        [(5, "sam", t2, True, False)]
    # An edit that went on with the line before a seam: the seam keeps its break.
    assert summary.seams(*_versions(
        ("ada", "one two three"), ("sam", "one two three\n\nfour five six"),
        ("kim", "one two three and more\n\nfour five six"))) == [(22, "sam", t2, False, False)]
    # An edit that joined the two paragraphs left no break to mark.
    assert summary.seams(*_versions(
        ("ada", "one two three"), ("sam", "one two three\n\nfour five six"),
        ("kim", "one two three four five six"))) == []


def test_an_edit_that_also_writes_a_paragraph_below_gets_a_seam_before_it():
    """The user cut a sentence from an agent's question and answered below
    it in one save: read as a rewrite, the answer joined the question."""
    t2, t3 = "2026-10-02T00:00:00+00:00", "2026-10-03T00:00:00+00:00"
    by_id, head = _versions(("ada", "Pick a or b. Answer with resolve.\n"),
                            ("sam", "Pick a or b.\n\nb, since a misleads."))
    assert summary.seams(by_id, head) == [(12, "sam", t2, False, True)]
    # An edit in the middle, then a paragraph below.
    by_id, head = _versions(("ada", "teh first part\n\nsome more text"),
                            ("sam", "the first part\n\nsome more text\n\nan answer"))
    assert summary.seams(by_id, head) == [(30, "sam", t2, False, True)]
    # A fix inside the last paragraph writes no paragraph of its own.
    assert summary.seams(*_versions(("ada", "one two three\n\nteh end of it"),
                                    ("sam", "one two three\n\nthe end of it"))) == []
    assert summary.seams(*_versions(("ada", "one two three\n\nthe end ned"),
                                    ("sam", "one two three\n\nthe end end"))) == []
    # one line below it is no paragraph of its own either
    assert summary.seams(*_versions(("ada", "one two three four\n\nteh end of it"),
                                    ("sam", "one two three four\n\nthe end of it\nand a line"))) == []
    # The text below an earlier seam rewritten: the new seam takes its place.
    by_id, head = _versions(("ada", "one two three"), ("sam", "one two three\n\nfour five six"),
                            ("kim", "one two three\n\nseven eight nine"))
    assert summary.seams(by_id, head) == [(13, "kim", t3, False, True)]


def test_the_amendment_count_is_the_seams_below_the_body():
    """A question the user trimmed and answered in one save read `+1
    amendment` beside the two seams `show` marked (2026-10-11)."""
    assert summary._amendments(*_versions(
        ("ada", "one two three"), ("sam", "one two three\n\nfour five six"),
        ("kim", "One two three\n\nfour five six\n\nseven eight"))) == 2
    # Text above shows in the digest, and a newline is no text.
    assert summary._amendments(*_versions(("ada", "x"), ("sam", "top\n\nx\n"))) == 0


def test_one_link_that_adds_above_and_below_gets_a_seam_at_each_end():
    """A prepend, then an append to the same uncommitted row, rewrites it in
    place: one link added text at both ends, and read as a rewrite it lost
    both seams."""
    by_id, head = _versions(("ada", "lead"), ("sam", "x"), ("kim", "top\n\nx\n\nend"))
    t = "2026-10-03T00:00:00+00:00"
    assert summary.seams(by_id, head) == [(5, "kim", t, True, False), (6, "kim", t, False, False)]
    # A newline is not an amendment: a seam marks text on its side.
    by_id, head = _versions(("ada", "x"), ("sam", "top\n\nx\n"))
    assert summary.seams(by_id, head) == [(5, "sam", "2026-10-02T00:00:00+00:00", True, False)]
    by_id, head = _versions(("ada", "x"), ("sam", "\n\nx\n\nend"))
    assert summary.seams(by_id, head) == [(3, "sam", "2026-10-02T00:00:00+00:00", False, False)]


def test_clip_reads_a_head_and_the_whole_text_when_the_head_flattens_short():
    """clip strips emphasis from a head of the text, not the whole body: an
    entry with dozens of amendments cost the summary 0.2 s (2026-12-10). A
    head that flattens under the limit, a run of blank lines, reads it all."""
    assert summary.clip("**bold** " + "word " * 5000, 20) == "bold word word word…"
    assert summary.clip("a" + "\n" * 5000 + "tail words", 100) == "a tail words"
    # a `*` cut off from the word after it at the head's end read as a closing
    # one, and dropped an earlier opening star (audit, 2026-12-16)
    n = 60
    lead = "call f(*args) with the list; "
    fill = ("word " * 16 * n)[:16 * n + 1000 - len(lead) - 2]
    for gap in ("", " "):           # the star at the head's last char, and one char on
        body = lead + fill + gap + "x*y and more text after the cut " * 3
        assert summary.clip(body, n).startswith("call f(*args) with"), gap


def test_summary_names_the_last_wrap_and_the_repo_commits_since(tmp_path):
    """A wrap's commit message is the handoff: at session start the next
    session reads its gist and paragraph, who wrapped, how long ago, and how
    many repo commits landed after it. A plain commit is not a wrap, and the
    trailers are not prose."""
    r = tmp_path / "p"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    old = {**os.environ, "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}
    (r / "f").write_text("x")
    _run(r, "add", "-A")
    subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-m", "old"], check=True, env=old)
    cfg = Config(project_root=r)
    s = tmp_path / "store"
    store.ensure_store(s)
    store.add(s, kind="note", target={"type": "project", "name": None}, body="x", author="ada")
    assert summary.summary(s, cfg)["wrap"] is None
    assert "wrap" not in summary.render_summary(summary.summary(s, cfg))
    store.commit(s, "a plain commit", cfg)
    assert summary.summary(s, cfg)["wrap"] is None
    store.add(s, kind="note", target={"type": "project", "name": None}, body="y", author="ada")
    assert store.commit(s, "the gist\n\nthe day, in a paragraph", cfg, wrap="ada")
    (r / "g").write_text("y")
    _run(r, "add", "-A")
    _run(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "after")
    d = summary.summary(s, cfg)
    w = d["wrap"]
    assert w["gist"] == "the gist" and w["body"] == "the day, in a paragraph"
    assert w["author"] == "ada" and w["commits_since"] == 1
    assert w["at"].endswith("+00:00"), "a stamp in the entry's zone, not the committer's"
    text = summary.render_summary(d)
    assert "  last wrap by ada, just now, 1 commit since: the gist\n    the day, in a paragraph" in text
    assert "Rows:" not in text and "Wrap:" not in text
    assert summary.empty_summary()["wrap"] is None
    assert w["changed"] == []


def test_a_handoff_file_older_than_the_last_wrap_is_named(tmp_path, monkeypatch):
    """An adoption under an older handoff tool left NEXT_SESSION.md in the
    repo, and with nothing rewriting it, it held items no entry held for two
    months (2026-12-01, 12-05). The summary names this worktree's file when
    it last changed a week or more before the last wrap. Changed after that,
    a tool still keeps it. A linked worktree reads its own file, not the main
    one's, and a [repos] store, whose wrap may be another repo's, none. Read
    from another repo (`--dir`), the line said `here` of the store's project's
    file (audit, 2026-12-16): none there either."""
    r, wt = tmp_path / "p", tmp_path / "wt"
    r.mkdir()
    wt.mkdir()
    monkeypatch.chdir(r)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    cfg = Config(project_root=r)
    s = tmp_path / "store"
    store.ensure_store(s)
    store.add(s, kind="note", target={"type": "project", "name": None}, body="x", author="ada")
    h = r / "NEXT_SESSION.md"
    h.write_text("- an open item\n")
    old = time.time() - 10 * 86400
    os.utime(h, (old, old))
    assert summary.summary(s, cfg)["handoff_file"] is None, "no wrap yet: nothing to compare"
    assert store.commit(s, "the gist", cfg, wrap="ada")
    d = summary.summary(s, cfg)
    assert d["handoff_file"]["changed"][:10] == time.strftime("%Y-%m-%d", time.gmtime(old))
    assert "NEXT_SESSION.md here was last changed " in summary.render_summary(d)
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert summary.summary(s, cfg)["handoff_file"] is None, "another repo's file is not here"
    monkeypatch.chdir(wt)
    assert summary.summary(s, Config(project_root=r, work_root=wt))["handoff_file"] is None, \
        "the main worktree's file is not this worktree's"
    (wt / "NEXT_SESSION.md").write_text("- another\n")
    os.utime(wt / "NEXT_SESSION.md", (old, old))
    assert summary.summary(s, Config(project_root=r, work_root=wt))["handoff_file"]
    monkeypatch.chdir(r)
    assert summary.handoff_file(Config(project_root=r, repos={"p": r}),
                                {"at": d["wrap"]["at"]}) is None, "a [repos] store: none"
    for ago in (0, 6 * 86400):              # rewritten at the wrap, or 6 days before it
        os.utime(h, (time.time() - ago,) * 2)
        assert summary.summary(s, cfg)["handoff_file"] is None, ago
    h.unlink()
    assert summary.summary(s, cfg)["handoff_file"] is None
    assert summary.empty_summary()["handoff_file"] is None


def test_the_wrap_marks_each_entry_it_cites_that_changed_after_it(tmp_path, monkeypatch):
    """A handoff named a question to pick up first after the user had
    resolved it, and only a block above it said so (2026-10-16). Each entry
    the handoff cites that changed after the wrap gets a mark under it: what
    changed, by whom. An unchanged cite, another store's id and a second cite
    of one entry add nothing."""
    r = tmp_path / "p"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    cfg = Config(project_root=r)
    s = tmp_path / "store"
    store.ensure_store(s)

    def add(kind, body):
        return store.add(s, kind=kind, target={"type": "project", "name": None},
                         body=body, author="agent").id
    q, t, n = add("question", "ship it?"), add("task", "do it"), add("note", "a fact")
    assert store.commit(s, f"Next: the answer to {q[-10:]}\n\nRead first: {t[-10:]}, "
                           f"{n[-10:]}, {q[-10:]}, 999999-abc", cfg, wrap="agent")
    clock = (f"2099-01-01T00:00:{i:02d}+00:00" for i in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    store.supersede(s, q, author="human", status="resolved")
    store.supersede(s, q, author="agent", tags=["later"])       # not the close
    store.supersede(s, t, author="human", append_body="and this")
    d = summary.summary(s, cfg)
    assert [(c["id"], c["what"], c["by"]) for c in d["wrap"]["changed"]] == \
        [(q[-10:], "resolved", "human"), (t[-10:], "added to", "human")]
    assert f"    since the wrap: {q[-10:]} resolved by human" in summary.render_summary(d)


def test_the_wrap_mark_names_a_park_or_a_kind_change_first(tmp_path, monkeypatch):
    """A handoff's box moved from task to idea, out of its arc, and the mark
    read only `added to`, so the reader had to `show` it (2026-12-16). A
    move to a parked kind reads `parked as KIND`, any other kind change
    `kind changed to KIND`, before what happened to the body."""
    r = tmp_path / "p"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    cfg = Config(project_root=r)
    s = tmp_path / "store"
    store.ensure_store(s)

    def add(kind, body):
        return store.add(s, kind=kind, target={"type": "project", "name": None},
                         body=body, author="agent").id
    a, b, c = add("task", "box a"), add("task", "box b"), add("note", "fact c")
    assert store.commit(s, f"Next: {a[-10:]}, {b[-10:]}, {c[-10:]}", cfg, wrap="agent")
    clock = (f"2099-01-01T00:00:{i:02d}+00:00" for i in range(60))
    monkeypatch.setattr(store, "_now_iso", lambda: next(clock))
    store.supersede(s, a, author="agent", kind="idea", append_body="parked: later")
    store.supersede(s, b, author="agent", kind="bug")
    store.supersede(s, c, author="agent", kind="decision", tags=["x"])
    d = summary.summary(s, cfg)
    assert [(x["id"], x["what"]) for x in d["wrap"]["changed"]] == [
        (a[-10:], "parked as idea, added to"), (b[-10:], "kind changed to bug"),
        (c[-10:], "kind changed to decision, tags changed")]


def test_a_question_prints_its_options_under_its_row(tmp_path):
    """A question's answers are data (the user, 2026-10-16), so the body no
    longer names its default in its first 100 characters: the row prints
    the options under it, in every block, whole, where the body clips."""
    cfg = Config(project_root=tmp_path)
    body = "Should the fix ship as checked in one browser alone, or wait for a run in a second one before the cut?"
    store.add(tmp_path, kind="question", target={"type": "project", "name": None},
              body=body, author="human", options=["ship as checked", "wait for a second run"])
    data = summary.summary(tmp_path, cfg, reader="claude")
    (row,) = data["waiting"]
    assert row["options"] == ["ship as checked", "wait for a second run"]
    text = summary.render_summary(data)
    assert len(body) > summary.HEAD_CHARS and body not in text
    assert "\n    options: ship as checked | wait for a second run\n" in text + "\n", text


def _day(i):
    return f"2026-10-{i + 1:02d}T12:00:00+00:00"


def _untouched_store(s, active_after):
    """A task written on day 0, then one note on each of `active_after` days:
    days anyone wrote an entry, which are what an entry's age counts."""
    t = store.add(s, kind="task", target={"type": "item", "name": "old"}, body="old work",
                  author="claude", created_at=_day(0)).id
    for i in range(active_after):
        store.add(s, kind="note", target={"type": "item", "name": f"n{i}"}, body="x",
                  author="claude", created_at=_day(20 + i))
    return t


def test_an_entry_untouched_through_five_active_days_is_named(tmp_path):
    """The user, 2026-10-22: an open entry no one has touched while
    the store was worked on gets named, so the agent checks it and suggests a
    plan. Days with no write in the store do not count: by calendar days,
    most stores read wholly old because their projects sat idle."""
    cfg = Config(project_root=tmp_path)
    t = _untouched_store(tmp_path, summary.UNTOUCHED_DAYS)
    data = summary.summary(tmp_path, cfg)
    assert [(r["id"], r["active_days"]) for r in data["untouched"]] == [(t, summary.UNTOUCHED_DAYS)]
    assert t not in [h["id"] for h in data["heads"]], "each row prints once"


def test_calendar_days_without_a_write_do_not_age_an_entry(tmp_path):
    cfg = Config(project_root=tmp_path)
    _untouched_store(tmp_path, summary.UNTOUCHED_DAYS - 1)
    assert summary.summary(tmp_path, cfg)["untouched"] == []


def test_a_touch_restarts_the_count(tmp_path, monkeypatch):
    """An edit is a new version, stamped now."""
    cfg = Config(project_root=tmp_path)
    t = _untouched_store(tmp_path, summary.UNTOUCHED_DAYS)
    monkeypatch.setattr(store, "_now_iso", lambda: _day(30))
    store.supersede(tmp_path, t, author="claude", append_body="waits on the 8.0 release")
    assert summary.summary(tmp_path, cfg)["untouched"] == []


def test_untouched_leaves_out_what_another_block_or_the_date_covers(tmp_path, monkeypatch):
    """Starred, due-dated, waiting on the reader, an arc's box, parked, and a
    pre-registration each have a block or a date that already reaches them.
    The clock stops a month before the due date: once the real one came
    within 7 days of it, the row sat in the due block and no date rule ran."""
    monkeypatch.setenv("SYMBION_NOW", "2026-11-01T12:00:00+00:00")
    cfg = Config(project_root=tmp_path)
    act = store.create_arc(tmp_path, "x", "", "item")

    def old(kind="task", **kw):
        return store.add(tmp_path, kind=kind, target={"type": "item", "name": kind},
                         body="old", created_at=_day(0), **{"author": "claude", **kw}).id
    old(tags=["priority"])
    old(due="2026-12-01")
    old(author="human")
    old(arc_id=act.id)
    old(kind="idea")
    old(kind="prediction", checked="a run")
    for i in range(summary.UNTOUCHED_DAYS):
        store.add(tmp_path, kind="note", target={"type": "item", "name": f"n{i}"}, body="x",
                  author="claude", created_at=_day(20 + i))
    assert summary.summary(tmp_path, cfg, reader="claude")["untouched"] == []


def test_untouched_leaves_out_an_entry_an_open_question_cites(tmp_path, monkeypatch):
    """The question carries the ask already: a triage question citing the
    untouched entries stood beside this block's own ask to check each
    (2026-10-25). Its resolve brings them back at once."""
    cfg = Config(project_root=tmp_path)
    t = _untouched_store(tmp_path, summary.UNTOUCHED_DAYS)
    q = store.add(tmp_path, kind="question", target={"type": "project", "name": None},
                  body=f"Close {t[-10:]}?", author="claude",
                  created_at=_day(20 + summary.UNTOUCHED_DAYS - 1)).id
    assert summary.summary(tmp_path, cfg)["untouched"] == []
    monkeypatch.setattr(store, "_now_iso", lambda: _day(30))
    store.supersede(tmp_path, q, author="claude", status="resolved")
    assert [r["id"] for r in summary.summary(tmp_path, cfg)["untouched"]] == [t]


def test_a_summary_someone_runs_says_when_no_entry_is_untouched(tmp_path, monkeypatch, capsys):
    """The wrap checks the entries the summary lists as untouched, and with no
    such line a reader could not tell none from a block it had missed, or from
    entries an open question already holds (2026-12-22 to 12-25). Session start
    has no use for the line."""
    def text(*argv):
        assert cli.main(["--dir", str(tmp_path), "summary", *argv]) == 0
        return capsys.readouterr().out
    monkeypatch.setenv("SYMBION_AUTHOR", "claude")
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"{}")))
    store.ensure_store(tmp_path)
    store.add(tmp_path, kind="note", target={"type": "item", "name": "n"}, body="x",
              author="claude", created_at=_day(0))
    assert "untouched" not in text(), "no open entry, nothing to check"
    t = _untouched_store(tmp_path, summary.UNTOUCHED_DAYS - 1)
    none = "  untouched for 5 or more active days: none"
    assert f"{none}\n" in text()
    assert "untouched" not in text("--hook")
    store.add(tmp_path, kind="note", target={"type": "item", "name": "last"}, body="x",
              author="claude", created_at=_day(27))
    assert "none" not in text() and "untouched 5 active days" in text()
    q = store.add(tmp_path, kind="question", target={"type": "project", "name": None},
                  body=f"Close {t[-10:]}?", author="claude", created_at=_day(27)).id
    assert f"{none} but the 1 that open question {q[-10:]} names\n" in text()


def test_untouched_names_the_oldest_by_active_days_up_to_its_cap(tmp_path):
    cfg = Config(project_root=tmp_path)
    ids = [store.add(tmp_path, kind="bug", target={"type": "item", "name": f"b{i}"},
                     body="old", author="claude", created_at=_day(i)).id
           for i in range(summary.UNTOUCHED_CAP + 2)]
    for i in range(summary.UNTOUCHED_DAYS):
        store.add(tmp_path, kind="note", target={"type": "item", "name": f"n{i}"}, body="x",
                  author="claude", created_at=_day(20 + i))
    data = summary.summary(tmp_path, cfg)
    assert [r["id"] for r in data["untouched"]] == ids[:summary.UNTOUCHED_CAP]
    assert data["untouched_elided"] == 2
    assert {h["id"] for h in data["heads"]}.isdisjoint(ids), \
        "an elided untouched row is counted once, under +N more untouched"
    assert len(summary.summary(tmp_path, cfg, full=True)["untouched"]) == len(ids)
    text = summary.render_summary(data)
    assert f"{len(ids)} open entries untouched for 5 or more active days (days anyone wrote an " \
           f"entry here), the oldest {summary.UNTOUCHED_CAP} below: once" in text, \
        "`check each` is the rows printed, not the count"
    # A wrap read "check each" as the count too, and checked only that many (2026-11-26).
    assert "check each listed against the repo and the store: resolve one that is done or a " \
           "twin, citing what settled it; ask the user about the rest in one plan: " in text, text


def test_untouched_renders_its_ways_out_with_the_stores_parked_kind(tmp_path):
    cfg = Config(project_root=tmp_path)
    t = _untouched_store(tmp_path, summary.UNTOUCHED_DAYS)
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert "1 open entry untouched for 5 or more active days (days anyone wrote an entry " \
           "here): once the user's first task is done, or at the wrap, check it against the repo " \
           "and the store: resolve it if it is done or a twin, citing what settled it; else ask " \
           "the user, in a plan: park until a date, " in text, text
    assert "symbion supersede ID --kind idea --due DATE" in text
    # still valid but waiting on something: a resolved "keep these" left them
    # untouched, and the summary asked again each session (2026-10-26)
    assert "a date to come back to it, `symbion supersede ID --due DATE`" in text
    # An open plan question takes its entries off this list, so the next wrap's plan
    # would be a second question; plans piled up unanswered once (2026-11-04 to 11-12).
    assert "or the work, if it still stands. While an earlier plan question is open, add " \
           "to it (`symbion supersede ID --append`), not a second one" in text, text
    assert f"  untouched {summary.UNTOUCHED_DAYS} active days [task] item:old  old work  {t}" in text
    # a person at a terminal reads what it shows, not what an agent should do
    person = summary.render_summary(summary.summary(tmp_path, cfg), person=True)
    assert "  1 open entry untouched for 5 or more active days (days anyone wrote an entry " \
           "here)\n" in person, person
    assert f"  untouched {summary.UNTOUCHED_DAYS} active days [task] item:old  old work  {t}" \
        in person


def test_untouched_offers_no_park_in_a_store_with_no_parked_kind(tmp_path):
    cfg = Config(project_root=tmp_path)
    _declare(tmp_path, '[kinds]\ntask = { status = true }\nnote = {}\n')
    _untouched_store(tmp_path, summary.UNTOUCHED_DAYS)
    text = summary.render_summary(summary.summary(tmp_path, cfg))
    assert "untouched for" in text and "--kind" not in text, text
    assert "in a plan: a date to come back to it, " in text, text


def test_a_row_waiting_on_the_reader_past_its_cap_is_counted_there_alone(tmp_path, monkeypatch):
    cfg = Config(project_root=tmp_path)
    monkeypatch.setattr(summary, "WAITING_CAP", 0)
    store.add(tmp_path, kind="task", target={"type": "item", "name": "ask"}, body="old ask",
              author="human", created_at=_day(0))
    for i in range(summary.UNTOUCHED_DAYS):
        store.add(tmp_path, kind="note", target={"type": "item", "name": f"n{i}"}, body="x",
                  author="claude", created_at=_day(20 + i))
    data = summary.summary(tmp_path, cfg, reader="claude")
    assert data["waiting_elided"] == 1 and data["untouched"] == []


def test_every_block_with_an_elided_count_is_one_fit_can_trim():
    """A list block left out of `_TRIM` can push the hook's text past its cap
    (until this test, only a note in the store said so)."""
    assert {k.removesuffix("_elided") for k in summary.empty_summary() if k.endswith("_elided")} \
        == set(summary._TRIM)


def test_the_nudge_names_the_busiest_other_sides_and_counts_the_rest(tmp_path):
    rows = [{"id": f"20260110-12000{i}-000000-ab{i}", "kind": "task",
             "target": {"type": "project", "name": None}, "created_at": "2026-01-10T12:00:00+00:00",
             "author": "claude", "body": "x", "status": "open", "side": s}
            for i, s in enumerate("BCCDDDEEEE")]
    (tmp_path / "notes.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows),
                                          encoding="utf-8")
    cfg = Config(project_root=tmp_path)
    d = summary.summary(tmp_path, cfg, reader="claude", side="A")
    assert [(o["side"], o["rows"]) for o in d["others"]] == [("E", 4), ("D", 3), ("C", 2)]
    assert d["others_elided"] == 1 and d["heads"] == []
    text = summary.render_summary(d).splitlines()
    assert "  other side, E: 4 rows since the store began: symbion list --side E" in text
    assert "  +1 more other side (--full)" in text
    full = summary.summary(tmp_path, cfg, full=True, reader="claude", side="A")
    assert len(full["others"]) == 4 and full["others_elided"] == 0


@pytest.mark.parametrize("reader, writer, aged", [("A", "B", False), ("A", "A", True),
                                                  ("A", None, True), (None, "B", True)],
                         ids=["the-other-side", "the-readers-side", "no-side", "unshared"])
def test_only_the_readers_side_and_sideless_writes_age_an_entry(tmp_path, reader, writer, aged):
    """A partner writing daily must not age the reader's rows into the untouched block.
    Unshared, a store switched back off counts every day, sides and all."""
    cfg = Config(project_root=tmp_path)
    t = store.add(tmp_path, kind="task", target={"type": "item", "name": "old"}, body="old work",
                  author="claude", created_at=_day(0), side="A").id
    for i in range(summary.UNTOUCHED_DAYS):
        store.add(tmp_path, kind="note", target={"type": "item", "name": f"n{i}"}, body="x",
                  author="claude", created_at=_day(20 + i), side=writer)
    data = summary.summary(tmp_path, cfg, reader="claude", side=reader)
    assert [r["id"] for r in data["untouched"]] == ([t] if aged else [])


def test_a_cycled_chain_cited_by_an_open_question_keeps_the_summary(tmp_path):
    """Two rows that supersede each other (a hand edit) raised out of the
    summary's set of rows an open question asks about, and the session-start
    summary was gone (audit 2026-10-28); `show` of the question too."""
    cfg = Config(project_root=tmp_path)
    project = {"type": "project", "name": None}
    store.add(tmp_path, id="20261028-000000-000001-aaa", kind="note", target=project,
              supersedes="20261028-000000-000002-bbb")
    store.add(tmp_path, id="20261028-000000-000002-bbb", kind="note", target=project,
              supersedes="20261028-000000-000001-aaa")
    q = store.add(tmp_path, kind="question", target=project, body="what of 000001-aaa?",
                  status="open")
    assert summary.summary(tmp_path, cfg)["open"]["question"] == 1
    assert summary.links(store.load(tmp_path), q) == []


def _phased(tmp_path, moves):
    """An arc with phases next, doing, review and a box per (phase) in moves; the arc."""
    a = store.create_arc(tmp_path, "board", "", "item")
    store.set_phases(tmp_path, a.id, ["next", "doing", "review"])
    for i, ph in enumerate(moves):
        n = store.add(tmp_path, kind="task", target={"type": "item", "name": f"t{i}"},
                      arc_id=a.id)
        if ph:
            store.move_box(tmp_path, n.id, phase=ph, author="user")
    return a


def test_summary_arc_line_shows_phase_counts_past_the_first(tmp_path):
    cfg = Config(project_root=tmp_path)
    _phased(tmp_path, [None, "review", "review"])        # `doing` holds none: left out
    d = summary.summary(tmp_path, cfg)
    assert d["arcs"][0]["phases"] == [["review", 2]]
    assert "0/3" in (line := next(l for l in summary.render_summary(d).splitlines()
                                  if "board" in l))
    assert line.endswith("board  review 2  (last change today)"), line


def test_summary_arc_line_without_phases_is_unchanged(tmp_path):
    cfg = Config(project_root=tmp_path)
    a = store.create_arc(tmp_path, "flat", "", "item")
    store.add(tmp_path, kind="task", target={"type": "item", "name": "t"}, arc_id=a.id)
    d = summary.summary(tmp_path, cfg)
    assert "phases" not in d["arcs"][0]
    assert next(l for l in summary.render_summary(d).splitlines()
                if "flat" in l).endswith("flat  (last change today)")
    _phased(tmp_path, [None, None])               # all in the first phase: no counts either
    d = summary.summary(tmp_path, cfg)
    assert next(r for r in d["arcs"] if r["name"] == "board")["phases"] == []


def test_picked_is_the_one_option_on_a_line_of_its_own_below_the_question():
    from types import SimpleNamespace as Q
    opts = ["Leave it", "Move it"]

    def pick(body, options=opts, asked="Which?"):
        """`body` as the head of a question first written as `asked`."""
        first = Q(id="a", supersedes=None, body=asked, options=options, author="claude")
        head = Q(id="b", supersedes="a", body=body, options=options, author="human")
        return summary.picked(head, {"a": first, "b": head})
    assert pick("Which?\n\n-- below --\nmove it.") == "Move it"
    assert pick("Leave it\nor not?", asked="Leave it") is None    # the question's own first line
    assert pick("Which?\nLeave it\nMove it") is None              # two: no pick
    assert pick("Which?\nMove it to the hub") is None
    assert pick("Which?\nMove it", options=None) is None
    # A default the question stated on a line of its own read as its answer
    # (audit, 2026-11-12); an answer that repeats it is one
    asked = "Ship 0.16 today, or hold for the docs?\n\nMy default, if no answer by Friday:\nhold"
    assert pick(asked, ["ship", "hold"], asked) is None
    assert pick(asked + "\n\nhold.", ["ship", "hold"], asked) == "hold"
    assert pick(asked + "\n\nship", ["ship", "hold"], asked) == "ship"   # not two
    first = Q(id="a", supersedes=None, body=asked, options=["ship", "hold"])
    assert summary.picked(first, {"a": first}) is None
    assert summary.picked(Q(id="b", supersedes="a", body="Which?\nMove it", options=opts), None) is None
    # The asker's own later lines are its text: a default appended later is
    # no answer, and does not hide one given after it (audit, 2026-11-21)
    def chain(*versions):
        """Each (author, status, added text) as the next version of one question."""
        rows, body = [], "Ship 0.16 today?"
        for i, (who, status, more) in enumerate((("claude", "open", ""), *versions)):
            body += more
            rows.append(Q(id=str(i), supersedes=str(i - 1) if i else None, body=body,
                          options=["ship", "hold"], author=who, status=status, spec=Q(status=True)))
        return summary.picked(rows[-1], {r.id: r for r in rows})
    default = ("claude", "open", "\nMy default, if no answer by Friday:\nhold")
    assert chain(default) is None
    assert chain(default, ("human", "open", "\nship")) == "ship"
    assert chain(default, ("human", "open", "\nship"), ("claude", "open", "\nnoted")) == "ship"
    # ... but the version that resolves it relays the user's answer
    assert chain(("claude", "resolved", "\nhold")) == "hold"
    assert chain(("claude", "resolved", ""), ("claude", "resolved", "\nship")) is None
    # ... and so does the asker's one-line reply to someone else's newer words:
    # the GUI draws the asker an answer row then, and its pick read `options:`.
    # An explanation that ends on an option's line is no pick (the user,
    # 2026-11-28). An edit that changed no text is no one's word.
    asked = ("human", "open", "\nWhich one do you want?")
    assert chain(asked, ("claude", "open", "\nship")) == "ship"
    assert chain(asked, ("claude", "open", "\nShip means today. I would take:\nship")) is None
    assert chain(("human", "open", ""), ("claude", "open", "\nhold")) is None
    assert chain(asked, ("claude", "open", ""), ("claude", "open", "\nship")) == "ship"
