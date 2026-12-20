"""The lock must span the whole read-modify-write, not just the write.

The harness issues parallel tool calls, so several symbion processes in one
message is the normal case. The append race below fails with no lock; the
pool tests fail against an implementation that loads outside the lock, and
the fork test is guarded by supersede's fast-forward as well."""
import multiprocessing as mp
import threading
import pytest
from symbion import store

pytestmark = pytest.mark.usefixtures("tmp_store")


def _supersede(args):
    path, note_id = args
    store.supersede(path, note_id, body="racer")


def test_concurrent_supersede_does_not_fork_the_chain(tmp_path):
    a = store.add(tmp_path, kind="bug", target={"type": "project", "name": None})
    with mp.Pool(2) as pool:
        pool.map(_supersede, [(str(tmp_path), a.id)] * 2)
    hs = store.heads(store.load(tmp_path))
    assert len(hs) == 1, f"chain forked into {len(hs)} heads"


@pytest.mark.skipif(store.fcntl is None, reason="the seam is flock; Windows locks with msvcrt")
def test_an_append_that_waited_on_the_lock_keeps_the_one_before_it(tmp_path, monkeypatch):
    """A stale read loses an update: two appends that both read v1 leave the
    head with one of them. A parks between its read and its write, inside
    the lock; it goes on only once B reaches the lock, or has written."""
    a = store.add(tmp_path, kind="note", target={"type": "project", "name": None}, body="v1")
    in_window, go, b_waits = threading.Event(), threading.Event(), threading.Event()
    rewrite, flock = store._rewrite_notes_unlocked, store.fcntl.flock

    def parked(*args, **kw):
        if threading.current_thread() is first:
            in_window.set()
            assert go.wait(10)
        return rewrite(*args, **kw)

    def seen(fd, op):
        if threading.current_thread() is second and op == store.fcntl.LOCK_EX:
            b_waits.set()
        return flock(fd, op)
    monkeypatch.setattr(store, "_rewrite_notes_unlocked", parked)
    monkeypatch.setattr(store.fcntl, "flock", seen)
    first = threading.Thread(target=store.supersede, args=(tmp_path, a.id), kwargs={"append_body": "from A"})
    second = threading.Thread(target=store.supersede, args=(tmp_path, a.id), kwargs={"append_body": "from B"})
    first.start()
    assert in_window.wait(10)
    second.start()
    while not b_waits.is_set() and second.is_alive():      # at the lock, or (with none) written
        b_waits.wait(0.01)
    go.set()
    first.join(10)
    second.join(10)
    (head,) = store.heads(store.load(tmp_path))
    assert "from A" in head.body and "from B" in head.body, head.body


def _create(args):
    path, name = args
    store.create_arc(path, name, "", "item")


def _rename(args):
    path, old, new = args
    return store.rename_target(path, "item", old, new)[0]


def test_concurrent_rename_target_does_not_double_count(tmp_path):
    """rename_target's own heads()-scan must happen INSIDE the one lock
    spanning its whole sweep, not before it, or two concurrent renames of the
    same name each see all N notes as still unrenamed and each reports N --
    double-counting work that only happened once. (Per-note forking is
    already prevented by supersede()'s own fast-forward regardless; this
    tests the AGGREGATE's atomicity as one transaction, not the per-note
    write.)"""
    n = 30
    for _ in range(n):
        store.add(tmp_path, kind="note", target={"type": "item", "name": "old"})
    with mp.Pool(2) as pool:
        counts = pool.map(_rename, [(str(tmp_path), "old", "new")] * 2)
    assert sum(counts) == n, f"expected exactly {n} total renames, got {counts}"
    heads = store.heads(store.load(tmp_path))
    names = {h.target.name for h in heads if h.target.type == "item"}
    assert names == {"new"}, f"chain forked or left stragglers: {names}"


def test_concurrent_arc_creation_loses_nothing(tmp_path):
    """The registry is the one file with no supersede history to reconstruct
    from, so a lost rewrite is unrecoverable. Exercises create_arc:
    a registry loaded outside the lock lets two racing creates
    both read the same registry snapshot and one rewrite clobbers the other."""
    with mp.Pool(2) as pool:
        pool.map(_create, [(str(tmp_path), "alpha"), (str(tmp_path), "beta")])
    names = {a.name for a in store.load_arcs(tmp_path)}
    assert names == {"alpha", "beta"}, f"registry rewrite dropped one: {names}"
