"""`symbion serve` as a process: what the `user` fixture never runs, since it
builds the pages in-process and skips serve.main() and uvicorn entirely."""
import json
import os
import random
import re
import signal
import socket
import struct
import subprocess
import sys
import sysconfig
import time
import urllib.parse
import urllib.request
from importlib.metadata import version
from pathlib import Path

import pytest

pytest.importorskip("nicegui")

from symbion import gitref, store     # noqa: E402
from symbion.gui.theme import FAVICON  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_middleware(monkeypatch):
    """serve.main adds middleware to nicegui's global app: a real add reaches
    every later GUI test, and raises once an earlier test has started the app.
    _main_host records what it would add instead."""
    from symbion.gui import serve
    monkeypatch.setattr(serve.app, "add_middleware", lambda *a, **k: None)

# The console script beside this venv's python (test_hook.py says why not
# shutil.which): its `__main__` guard is half of what broke --reload.
SYMBION = str(Path(sysconfig.get_path("scripts")) / "symbion")
# Windows signals no process group: the child leads its own console group,
# and Ctrl+Break, which serve takes as Ctrl-C, is what reaches it there.
GROUP = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
         else {"start_new_session": True})
STOP = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM
CTRL_C = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT


def _kill(p):
    """The serve and whatever it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        os.killpg(p.pid, signal.SIGKILL)


def _free_port() -> int:
    """A port nothing holds on any address, below both OSes' ephemeral
    ranges, as a store's own port is. One from bind(127.0.0.1, 0) can be held
    by another user's connection on another address: the 127.0.0.1 bind
    passes it, and serve's any-address test bind refuses it (a CI macOS
    runner, 2026-10-03)."""
    for port in random.sample(range(20000, 30000), 500):
        with socket.socket() as s:
            try:
                s.bind(("", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in 20000-29999")


def _get_page(p, port):
    """(status, page) of the serve's `/` once it answers, or (None, None) if
    it exits or 30 s pass first."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and p.poll() is None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
                return r.status, r.read().decode()
        except OSError:
            time.sleep(0.3)
    return None, None


def test_reload_serves_a_page_from_the_console_script(tmp_path):
    """--reload died at startup with "You must call ui.run()" from its first
    commit: uvicorn's spawned worker re-runs only the parent's __main__, and
    the script's guard skips main() there. Then the re-exec that fixed it ran
    in the worker too, which started a second server on the same port."""
    store.ensure_store(tmp_path)
    port = _free_port()
    # NiceGUI reads PYTEST_CURRENT_TEST as "under test" and turns reload off.
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")      # where serve records itself
    records = tmp_path / "cache" / "symbion" / "serve"
    p = subprocess.Popen(
        [SYMBION, "--dir", str(tmp_path), "serve", "--reload", "--no-browser",
         "--port", str(port), "--author", "t"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **GROUP)
    status = page = None
    try:
        status, page = _get_page(p, port)
        # one record, the parent's: the reload worker serves, but never records
        running = [json.loads(f.read_text()) for f in records.glob("*.json")]
        if status == 200:
            # A raw socket: http.client reads no body after a HEAD, so only
            # the wire shows one sent.
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(b"HEAD / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                head = b""
                while chunk := s.recv(65536):
                    head += chunk
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=2) as r:
                icon = r.headers["content-type"], r.read()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/manifest.webmanifest",
                                        timeout=2) as r:
                manifest = r.headers["content-type"], json.loads(r.read())
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/palette?q=", timeout=5) as r:
                rows = r.headers["content-type"], json.loads(r.read())

            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a):
                    return None
            opener = urllib.request.build_opener(NoRedirect)

            def go(to):
                try:
                    with opener.open(f"http://127.0.0.1:{port}/go?to="
                                     f"{urllib.parse.quote(to, safe='')}", timeout=2) as r:
                        return r.status, None
                except urllib.error.HTTPError as e:
                    return e.code, e.headers.get("location")
            try:
                opener.open(f"http://127.0.0.1:{port}/go/github?from=banner", timeout=2)
                github = None
            except urllib.error.HTTPError as e:
                github = e.code, e.headers.get("location")
            goes = [go(f"web+symbion://127.0.0.1:{port}/notes?id=x"),
                    go("web+symbion://example.com/notes?id=x"),
                    go(f"http://127.0.0.1:{port}/notes?id=x")]
            pngs = []
            for i in manifest[1]["icons"]:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{i['src']}",
                                            timeout=2) as r:
                    pngs.append((i["sizes"], r.headers["content-type"], r.read()))
    finally:
        if os.name == "nt":
            p.send_signal(STOP)
        else:
            os.killpg(p.pid, STOP)           # the reloader and its worker
        try:
            out = p.communicate(timeout=10)[0].decode()
        except subprocess.TimeoutExpired:
            _kill(p)
            out = p.communicate()[0].decode()
    assert status == 200, out
    assert out.count("symbion →") == 1, out   # one server announced, not two
    assert [(r["url"], r["store"]) for r in running] == \
        [(f"http://127.0.0.1:{port}", str(tmp_path.resolve()))], running
    # On Windows the console script is a launcher, and the serve runs under it.
    assert os.name == "nt" or running[0]["pid"] == p.pid, running
    assert not list(records.glob("*.json")), "a serve that stopped leaves its record"
    # A page answers HEAD as it answers GET, with no body: a link checker
    # sends HEAD, and read the 405 the pages gave it as a broken link. A body
    # after a HEAD's headers desyncs a proxy's reused connection.
    assert head.startswith(b"HTTP/1.1 200 ") and head.endswith(b"\r\n\r\n"), head[:2000]
    # ui.run's favicon, which only a served page carries: NiceGUI's own icon
    # is under /_nicegui/. Not an inline data: URL, which Obsidian's web viewer
    # cannot fetch.
    assert 'href="/favicon.ico"' in page, page[:2000]
    # A browser with scripts blocked is told so, and what symbion is.
    assert "<noscript><style>#esm-fallback{display:none!important}" in page
    assert "GUI needs JavaScript" in page
    # An agent's fetch runs no script, and its converter drops <noscript>
    # (Claude Code's WebFetch did, 2026-10-28) but not text hidden by CSS: it
    # reads what symbion is from an element a browser running scripts never draws.
    seen = re.sub(r"(?s)<(script|noscript|style)\b.*?</\1>", "", page)
    assert "ticket registry" in seen and "https://github.com/phreakocious/symbion" in seen
    assert '<div id="sb-about" style="display:none">' in page
    assert icon == ("image/svg+xml", FAVICON.read_bytes()), icon
    # The manifest makes the GUI an installable app, its pages tabs in one
    # window; its icons are PNGs, which an SVG alone did not give, and opaque:
    # 8-bit RGB, no alpha (IHDR bit depth and colour type 2).
    assert '<link rel="manifest" href="/manifest.webmanifest">' in page, page[:2000]
    assert manifest[0] == "application/manifest+json", manifest
    assert manifest[1]["display_override"] == ["tabbed"], manifest
    # A captured link opens a new tab: a reused one would leave its page.
    assert manifest[1]["launch_handler"] == {"client_mode": "navigate-new"}, manifest
    # A link another program opens reaches the app through its shim only as a
    # scheme the manifest registers: a router rewrites http: to web+symbion:,
    # and /go sends it on to the page. Only this serve's address and the other
    # running serves' are followed.
    assert manifest[1]["protocol_handlers"] == \
        [{"protocol": "web+symbion", "url": "/go?to=%s"}], manifest
    assert goes == [(302, f"http://127.0.0.1:{port}/notes?id=x"), (404, None), (404, None)], goes
    # The demo's links to the source come through here, so its access log
    # counts each click out (the user, 2026-11-03).
    assert github == (302, "https://github.com/phreakocious/symbion#readme"), github
    # The ⌘K palette's rows, which the page's script asks for as one types.
    assert rows[0] == "application/json" and rows[1][0]["head"] == "go to", rows
    # Frame and active tab differ, or the current tab cannot be told apart;
    # the top bar is the active tab's colour, so the tab runs into it.
    from symbion.gui.theme import DARK_CSS, quasar_colors
    bar = re.search(r"\.sb-header \{[^}]*background: var\(--q-([a-z-]+)\)", DARK_CSS)[1]
    assert manifest[1]["background_color"] == quasar_colors()[bar.replace("-", "_")], (bar, manifest)
    assert (manifest[1]["theme_color"], manifest[1]["background_color"]) == \
        ("#181825", "#11111b"), manifest
    assert [(s, t, b[:8], struct.unpack(">II", b[16:24]), b[24:26]) for s, t, b in pngs] == \
        [(f"{n}x{n}", "image/png", b"\x89PNG\r\n\x1a\n", (n, n), b"\x08\x02")
         for n in (192, 512)], [p[:2] for p in pngs]
    # What tells Dark Reader the page is already dark: ui.run(dark=True) writes
    # the color-scheme meta its detector reads first; shell() adds its lock.
    assert re.search(r'name="color-scheme"\s+content="dark"', page), page[:2000]
    assert '<meta name="darkreader-lock">' in page, page[:2000]
    # A screen reader read the page in a guessed language (the GUI review, 2026-11-07).
    assert '<html lang="en-US">' in page, page[:200]
    # ...and takes off the fallback style Dark Reader adds before it reads the
    # lock, and turns off each style it adds after
    assert 'querySelectorAll(".darkreader--fallback").forEach(e => e.remove())' in page, page[:2000]
    assert 'n.matches?.("style.darkreader") && (n.media = "not all")' in page, page[:2000]


@pytest.mark.parametrize("stop", [CTRL_C, STOP], ids=["ctrl-c", "term"])
def test_ctrl_c_stops_a_serve_quietly(tmp_path, stop):
    """Ctrl-C is how a person stops a serve. uvicorn shuts down cleanly, then
    re-raises the SIGINT it caught, and the KeyboardInterrupt came out of
    ui.run() as a 48-line traceback and exit 1. --reload's supervisor already
    exits 0 on it. A SIGTERM (`kill`, launchd, a shutdown) died under the
    default handler and left the serve's record behind (2026-10-09)."""
    store.ensure_store(tmp_path)
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    p = subprocess.Popen(
        [SYMBION, "--dir", str(tmp_path), "serve", "--no-browser",
         "--port", str(port), "--author", "t"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **GROUP)
    try:
        status, _ = _get_page(p, port)
        p.send_signal(stop)
        out = p.communicate(timeout=15)[0].decode()
    finally:
        if p.poll() is None:
            _kill(p)
            p.communicate()
    assert status == 200, out
    assert "Traceback" not in out and p.returncode == 0, (p.returncode, out)
    assert not list((tmp_path / "cache" / "symbion" / "serve").glob("*.json"))


def test_a_palette_asks_each_other_serve_for_its_own_store(tmp_path):
    """Every serve whose palette opened parsed every running store and kept
    it, so one palette grew its serve by every store's size (the GUI review,
    2026-11-07). Each serve answers for its own store at /palette/here, and
    a palette asks the others. Two real serves on one cache dir, so each
    finds the other."""
    from symbion import api
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    serves = []
    try:
        for name, body in (("a", "release here"), ("b", "release there, by id")):
            d = tmp_path / f"{name}-notes"
            store.ensure_store(d)
            nid = api.add(api.resolve(str(d)), {"kind": "note", "body": body,
                                               "target": {"type": "project", "name": None}},
                          author="ada").id
            port = _free_port()
            p = subprocess.Popen(
                [SYMBION, "--dir", str(d), "serve", "--no-browser", "--port", str(port),
                 "--author", "t"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                **GROUP)
            serves.append((p, port, nid))
            assert _get_page(p, port)[0] == 200, name

        def palette(q):
            url = f"http://127.0.0.1:{serves[0][1]}/palette?" + urllib.parse.urlencode({"q": q})
            with urllib.request.urlopen(url, timeout=10) as r:
                return {g["head"]: g for g in json.load(r)}
        g = palette("release")
        assert [(r["text"], r["meta"]) for r in g["other stores"]["rows"]] == [("b", "1 entry")]
        assert g["other stores"]["aside"] == "1 of 1 say it"
        b_id = serves[1][2]
        (row,) = palette(b_id[-10:])["entries by id"]["rows"]
        assert (row["store"], row["href"]) == \
            ("b", f"http://127.0.0.1:{serves[1][1]}/notes?id={b_id}")
        # Stopped, b answers nothing, and a palette that read b's store itself
        # still found its entry: these results alone matched that design too
        # (test eval, 2026-12-18). Windows has no SIGSTOP.
        if hasattr(signal, "SIGSTOP"):
            serves[1][0].send_signal(signal.SIGSTOP)
            try:
                g = palette("release")
            finally:
                serves[1][0].send_signal(signal.SIGCONT)
            assert (g["other stores"]["aside"], g["other stores"]["rows"]) == ("1 no answer", []), g
    finally:
        for p, _, _ in serves:
            _kill(p)
            p.communicate()


def _command(pid) -> list[str]:
    return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                          capture_output=True, text=True).stdout.split()


@pytest.mark.skipif(os.name == "nt", reason="no SIGUSR1 on Windows")
def test_restart_re_execs_every_serve_in_its_own_terminal(tmp_path):
    """A serve runs the symbion it started with, so a code change or an
    upgrade reached none of the serves a person had running until each was
    restarted by hand (the user, 2026-10-07). `serve --restart` re-execs
    each in place: the same process, so the same terminal, and with
    --no-browser, so no tab opens. It needs no store: run from anywhere."""
    store.ensure_store(tmp_path / "s")
    (tmp_path / "elsewhere").mkdir()
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    env["BROWSER"] = "true"                  # the first start opens "a browser"
    records = tmp_path / "cache" / "symbion" / "serve"
    p = subprocess.Popen(
        [SYMBION, "--dir", str(tmp_path / "s"), "serve", "--port", str(port), "--author", "t"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, **GROUP)
    try:
        assert _get_page(p, port)[0] == 200
        (before,) = [json.loads(f.read_text()) for f in records.glob("*.json")]
        cli = lambda *a: subprocess.run([SYMBION, "serve", *a], cwd=tmp_path / "elsewhere",  # noqa: E731
                                        env=env, capture_output=True, text=True, timeout=60)
        restart = cli("--restart")
        status, _ = _get_page(p, port)
        (after,) = [json.loads(f.read_text()) for f in records.glob("*.json")]
        command = _command(p.pid)
        zombies = [ln for ln in subprocess.run(["ps", "-A", "-o", "ppid=,stat=,command="],
                                               capture_output=True, text=True).stdout.splitlines()
                   if ln.split()[0] == str(p.pid) and "Z" in ln.split()[1]]
        stop = cli("--stop")
        out = p.communicate(timeout=15)[0].decode()
    finally:
        if p.poll() is None:
            _kill(p)
            p.communicate()
    assert restart.returncode == 0, restart
    # the build it now runs: the re-exec keeps the pid, so only this says
    # whether the restart took
    assert after["build"] == (gitref.own_commit() or version("symbion")), after
    assert (f"restarted {(tmp_path / 's').resolve()}: http://127.0.0.1:{port} "
            f"at {after['build']}\n") in restart.stdout, restart.stdout
    assert status == 200 and after["pid"] == before["pid"] == p.pid, (before, after)
    assert after["started"] > before["started"]
    assert command[-1] == "--no-browser", command
    # multiprocessing's resource tracker exits when the exec closes its pipe,
    # and the new image never reaps it: a zombie per restart, for days
    assert not zombies, zombies
    assert stop.returncode == 0 and f"stopped {(tmp_path / 's').resolve()}" in stop.stdout, stop
    assert out.count("symbion →") == 2 and "Traceback" not in out, out
    assert p.returncode == 0, (p.returncode, out)
    assert not list(records.glob("*.json"))


@pytest.mark.skipif(os.name == "nt", reason="no ps on Windows; --restart refuses there")
def test_a_serve_is_known_by_its_whole_command_line(monkeypatch):
    """procps' and OpenBSD's `ps` cut `command` at $COLUMNS, into a pipe too:
    with it exported, `serve` fell off the line, every serve read as stale,
    and --restart deleted their records and said none was running (Linux,
    2026-10-08). macOS's ps does not cut, so only a Linux or BSD run sees
    this fail."""
    from symbion.gui import servers
    monkeypatch.setenv("COLUMNS", "20")
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "symbion", "serve"])
    try:
        assert servers._a_serve(p.pid)
    finally:
        p.kill()
        p.wait()


@pytest.mark.skipif(os.name == "nt", reason="no SIGUSR1 on Windows")
def test_restart_signals_no_process_that_is_not_a_serve(tmp_path, monkeypatch, capsys):
    """A serve killed outright leaves its record, and after a reboot its pid
    is soon another process's: SIGUSR1 ends most processes. A record whose
    pid runs no `symbion serve` is stale, and goes. One that does, and dies
    on the signal, is a serve started before --restart existed, or one whose
    restart failed: its terminal says which."""
    from symbion import cli
    from symbion.gui import servers
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)
    nap = "import time; time.sleep(60)"
    other = subprocess.Popen([sys.executable, "-c", nap])
    # A shell parent reaps it when it dies, as a serve's terminal does; a
    # child of this process would sit as a zombie, which reads as alive.
    shell = subprocess.Popen(["sh", "-c", f'"{sys.executable}" -c "{nap}" symbion serve & '
                              'echo $!; wait'], stdout=subprocess.PIPE, text=True)
    old = int(shell.stdout.readline())
    try:
        for name, pid in (("other", other.pid), ("old", old)):
            servers._dir().mkdir(parents=True, exist_ok=True)
            (servers._dir() / f"{pid}.json").write_text(json.dumps(
                {"pid": pid, "url": "http://127.0.0.1:1", "store": f"/x/{name}",
                 "started": 1.0}))
        rc = cli.main(["serve", "--restart"])
        out = capsys.readouterr().out
    finally:
        other.kill()
        other.wait()
        if shell.poll() is None:
            os.kill(old, signal.SIGKILL)
        shell.wait(timeout=10)
    assert rc == 1, out
    assert other.returncode == -signal.SIGKILL, "a process that is no serve got the signal"
    assert "/x/other" not in out and not (servers._dir() / f"{other.pid}.json").exists()
    assert f"/x/old: pid {old} exited instead of restarting" in out, out


def test_a_serve_writes_in_no_agent_session(tmp_path, monkeypatch):
    """A serve started from an agent's shell inherits its session key, so the
    person's rows would read as that session's, and its `commit` would take
    them. The serve drops the key, --reload's child too."""
    from symbion import api
    from symbion.gui import serve
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(serve, "build_page", lambda ctx, author: None)
    monkeypatch.setattr(serve.ui, "run", lambda **kw: None)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s1")
    monkeypatch.setenv("CODEX_THREAD_ID", "t1")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "a1")
    monkeypatch.setenv("AI_AGENT", "pi")
    monkeypatch.setenv("PI_SESSION_ID", "p1")
    # Hermes's terminal sets HERMES_AGENT, and the plugin SYMBION_HERMES_SESSION: setup
    # starts a serve from there (the 0.16.0 docs review, 2026-11-13).
    monkeypatch.setenv("HERMES_AGENT", "true")
    monkeypatch.setenv("SYMBION_HERMES_SESSION", "h1")
    monkeypatch.setenv("HERMES_SESSION_ID", "h2")
    store.ensure_store(tmp_path / "s")
    serve.main(api.resolve(str(tmp_path / "s")), author="t", port=1111, show=False)
    assert store.session_key() is None


def test_a_second_serve_on_a_store_takes_its_links_when_the_first_stops(tmp_path, monkeypatch,
                                                                         capsys):
    """Two serves on one store left two records, and the other stores'
    sidebars linked either. The first stays the one they link (the user,
    2026-10-01). The second says so and records too: when the first stops,
    even killed outright, the links go to the second (the user, 2026-10-01:
    the second recorded nothing, so it was never linked)."""
    from symbion import api
    from symbion.gui import serve, servers
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(serve, "build_page", lambda ctx, author: None)
    store.ensure_store(tmp_path / "s")
    ctx = api.resolve(str(tmp_path / "s"))
    urls = lambda: [r["url"] for r in servers.running()]          # noqa: E731
    seen = []
    monkeypatch.setattr(serve.ui, "run", lambda **kw: seen.append(urls()))

    serve.main(ctx, author="t", port=1111, show=False)            # the first
    assert seen.pop() == ["http://127.0.0.1:1111"]

    first = tmp_path / "cache" / "symbion" / "serve" / "first.json"
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()

    def _first(pid, started=1.0):
        first.write_text(json.dumps({"pid": pid, "url": "http://127.0.0.1:1111",
                                     "store": str((tmp_path / "s").resolve()),
                                     "started": started}))
    _first(os.getpid())                                           # alive, and earlier

    def run(**kw):
        seen.append(urls())
        _first(os.getpid(), started=9e9)  # the start decides, not directory order
        seen.append(urls())
        _first(dead.pid)                                          # the first is killed
        seen.append(urls())
    monkeypatch.setattr(serve.ui, "run", run)
    serve.main(ctx, author="t", port=2222, show=False)            # a second, the first alive
    assert seen == [["http://127.0.0.1:1111"], ["http://127.0.0.1:2222"],
                    ["http://127.0.0.1:2222"]]
    assert "another symbion serve runs on this store: http://127.0.0.1:1111" in \
        capsys.readouterr().err
    assert not list(first.parent.glob("*.json")), "the second leaves its record"


def test_a_scratch_store_records_only_into_a_scratch_cache(tmp_path, monkeypatch):
    """A scratch serve started without XDG_CACHE_HOME was listed in the
    user's sidebar (2026-10-05). A store under a temp root records only
    when the cache is under one too, as a test's is; the user's cache is
    not, even when XDG_CACHE_HOME names it."""
    from symbion.gui import servers
    scratch = tmp_path / "tmp"
    monkeypatch.setattr(servers, "_temp_roots", lambda: [scratch])
    for cache, records in ((tmp_path / "home-cache", False), (scratch / "cache", True)):
        monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
        assert bool(servers.record("http://127.0.0.1:1", scratch / "s")) is records, cache
        assert bool(servers.record("http://127.0.0.1:1", tmp_path / "s")), cache


def test_a_stores_port_is_its_names_and_the_same_on_every_machine(tmp_path):
    """The user, 2026-10-02: a row link must not go stale when its serve
    restarts. Each store takes a port derived from its name, so a restart,
    another session, or a clone on another machine gets the same one. The
    values are pinned: a change to the formula moves every link."""
    from symbion.gui import servers
    assert servers.name(tmp_path / "widget-notes") == "widget"
    assert servers.name(tmp_path / "widget") == "widget"
    assert servers.port(tmp_path / "widget-notes") == 26080
    assert servers.port(tmp_path / "a" / "widget-notes") == 26080   # where it sits does not count
    assert servers.port(tmp_path / "gadget-notes") == 21642
    assert all(20000 <= servers.port(tmp_path / f"s{i}") < 30000 for i in range(200))


def _listener(port: int = 0) -> socket.socket:
    """A socket bound as uvicorn binds one: 127.0.0.1, SO_REUSEADDR."""
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen()
    return s


def test_a_restarted_serve_gets_its_port_back_through_time_wait():
    """The test bind ran without SO_REUSEADDR, and the connections a serve
    had closed, still in TIME_WAIT, refused it: a serve restarted after it
    answered a request moved to a random port (measured 2026-10-02, on
    macOS and Linux)."""
    from symbion.gui.serve import pick_free_port
    lst = _listener(_free_port())
    port = lst.getsockname()[1]
    cli = socket.create_connection(("127.0.0.1", port))
    conn, _ = lst.accept()
    conn.close()                    # the server closes first: TIME_WAIT is on its side
    assert cli.recv(1) == b""
    cli.close()
    lst.close()
    assert pick_free_port(port) == port


def test_a_port_a_serve_holds_reads_as_taken():
    """With SO_REUSEADDR, an any-address bind succeeds on macOS beside a
    listener on 127.0.0.1, so it would read a running serve's port as free.
    The test bind uses the address uvicorn binds."""
    from symbion.gui.serve import pick_free_port
    with _listener() as held:
        port = held.getsockname()[1]
        assert pick_free_port(port) != port


def _main_port(tmp_path, monkeypatch, capsys, store_port, **kw):
    """serve.main up to ui.run, on a store whose own port is `store_port`:
    the port it would serve on, and what it printed on stderr."""
    from symbion import api
    from symbion.gui import serve, servers
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(serve, "build_page", lambda ctx, author: None)
    monkeypatch.setattr(servers, "port", lambda store: store_port)
    seen = {}
    monkeypatch.setattr(serve.ui, "run", lambda **k: seen.update(k))
    store.ensure_store(tmp_path / "s-notes")
    serve.main(api.resolve(str(tmp_path / "s-notes")), author="t", show=False, **kw)
    return seen["port"], capsys.readouterr().err


def test_a_serve_takes_its_stores_port(tmp_path, monkeypatch, capsys):
    want = _free_port()
    port, err = _main_port(tmp_path, monkeypatch, capsys, want)
    assert port == want
    assert "this store's port" not in err


def test_an_explicit_port_wins_without_a_warning(tmp_path, monkeypatch, capsys):
    with _listener() as held:
        port, err = _main_port(tmp_path, monkeypatch, capsys, held.getsockname()[1],
                               port=1234)
    assert port == 1234
    assert "this store's port" not in err


def test_a_taken_port_names_its_holder(tmp_path, monkeypatch, capsys):
    """The user, 2026-10-02: collisions can be detected. Two names can give
    one port; the later serve takes a free port and says whose serve holds
    its own, or that no symbion serve does. Another serve on this store
    already has its own warning, and gets no second one."""
    with _listener() as held:
        want = held.getsockname()[1]
        port, err = _main_port(tmp_path, monkeypatch, capsys, want)
        assert port != want
        assert (f"warning: this store's port, {want}, is held by a process that is "
                f"not a symbion serve. This serve takes {port}, which changes at each "
                "restart; --port picks a fixed one.") in err

        records = tmp_path / "cache" / "symbion" / "serve"
        records.mkdir(parents=True, exist_ok=True)
        other = (tmp_path / "other-notes").resolve()
        (records / "other.json").write_text(json.dumps(
            {"pid": os.getpid(), "url": f"http://127.0.0.1:{want}",
             "store": str(other), "started": 1.0}))
        port, err = _main_port(tmp_path, monkeypatch, capsys, want)
        assert (f"is held by the serve on {other}, a store whose name gives the "
                "same port") in err

        mine = (tmp_path / "s-notes").resolve()
        (records / "other.json").write_text(json.dumps(
            {"pid": os.getpid(), "url": f"http://127.0.0.1:{want}",
             "store": str(mine), "started": 1.0}))
        port, err = _main_port(tmp_path, monkeypatch, capsys, want)
        assert "another symbion serve runs on this store" in err
        assert "this store's port" not in err


def test_a_port_held_on_every_address_reads_as_taken():
    """On macOS, a 127.0.0.1 bind with SO_REUSEADDR succeeds beside a
    listener on every address (0.0.0.0), and uvicorn's bind would then take
    that service's loopback traffic, with no warning (found in review,
    2026-10-02). The test bind also tries every address."""
    from symbion.gui.serve import pick_free_port
    with socket.socket() as held:
        held.bind(("", 0))
        held.listen()
        port = held.getsockname()[1]
        assert pick_free_port(port) != port


# ---- --host and --allow: a serve another machine reaches ----

def test_a_wide_serve_lets_in_this_machine_and_allow_only():
    """The GUI writes with no login, so past loopback only --allow may
    connect. Both scopes: the page writes over its websocket, and an
    http-only check would guard nothing. Lifespan passes, or the app never
    starts."""
    import asyncio
    import ipaddress
    from symbion.gui.serve import AllowOnly
    reached, sent = [], []

    async def app(scope, receive, send):
        reached.append((scope["type"], (scope.get("client") or ("",))[0]))

    async def send(m):
        sent.append(m)

    mw = AllowOnly(app, nets=[ipaddress.ip_network("10.1.0.0/16")])
    asyncio.run(mw({"type": "lifespan"}, None, send))
    ips = ["127.0.0.1", "::1", "10.1.2.3", "::ffff:10.1.2.3", "10.2.0.1", "::ffff:127.0.0.2"]
    for typ in ("http", "websocket"):
        for ip in ips:
            asyncio.run(mw({"type": typ, "client": (ip, 5000)}, None, send))
        asyncio.run(mw({"type": typ, "client": None}, None, send))
    assert reached == [("lifespan", "")] + [(t, ip) for t in ("http", "websocket")
                                            for ip in ips if ip != "10.2.0.1"]
    assert [m.get("status", m.get("code")) for m in sent if "body" not in m] \
        == [403, 403, 1008, 1008]


def test_a_loopback_serve_answers_only_to_an_address_or_localhost():
    """DNS rebinding: a web page re-points its own name at 127.0.0.1, and
    every peer check passes. The Host header still carries that name, and no
    page can be named by an IP literal or `localhost`. Both scopes, as above."""
    import asyncio
    from symbion.gui.serve import HostIsAddress
    reached, sent = [], []

    async def app(scope, receive, send):
        reached.append((scope["type"], dict(scope.get("headers", [])).get(b"host")))

    async def send(m):
        sent.append(m)

    mw = HostIsAddress(app)
    asyncio.run(mw({"type": "lifespan"}, None, send))
    good = [b"127.0.0.1:5", b"localhost:5", b"LocalHost", b"[::1]:5", b"192.0.2.7"]
    bad = [b"rebind.example:5", b"127.0.0.1.rebind.example", b"[::1", b"", None]
    for typ in ("http", "websocket"):
        for h in good + bad:
            asyncio.run(mw({"type": typ, "headers": [] if h is None else [(b"host", h)]},
                           None, send))
    assert reached == [("lifespan", None)] + [(t, h) for t in ("http", "websocket")
                                              for h in good]
    assert [m.get("status", m.get("code")) for m in sent if "body" not in m] \
        == [403] * len(bad) + [1008] * len(bad)


def test_a_serve_names_the_address_this_machine_reaches():
    """The recorded and printed URL: the summary's link and the other
    stores' sidebars use it. A serve on every address answers on loopback;
    one on a single address answers only there."""
    from symbion.gui.serve import local_url
    assert local_url("127.0.0.1", 5) == "http://127.0.0.1:5"
    assert local_url("0.0.0.0", 5) == "http://127.0.0.1:5"
    assert local_url("::", 5) == "http://[::1]:5"
    assert local_url("192.0.2.7", 5) == "http://192.0.2.7:5"
    assert local_url("fe80::7", 5) == "http://[fe80::7]:5"


def _main_host(tmp_path, monkeypatch, **kw):
    """serve.main up to ui.run with these flags: its return, what it gave
    ui.run, and the middleware it added (the app is nicegui's global one,
    so a real add would reach every later GUI test)."""
    from symbion import api
    from symbion.gui import serve
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(serve, "build_page", lambda ctx, author: None)
    seen, added = {}, []
    monkeypatch.setattr(serve.ui, "run", lambda **k: seen.update(k))
    monkeypatch.setattr(serve.app, "add_middleware",
                        lambda cls, **k: added.append({"cls": cls.__name__, **k}))
    store.ensure_store(tmp_path / "s-notes")
    kw.setdefault("port", _free_port())
    rc = serve.main(api.resolve(str(tmp_path / "s-notes")), author="t", show=False, **kw)
    return rc, seen, added


def test_a_serve_past_loopback_needs_allow(tmp_path, monkeypatch, capsys):
    import ipaddress
    rc, seen, added = _main_host(tmp_path, monkeypatch, host="0.0.0.0")
    assert rc == 1 and not seen and not added
    assert "--allow" in capsys.readouterr().err

    net = ipaddress.ip_network("10.1.0.0/16")
    rc, seen, added = _main_host(tmp_path, monkeypatch, host="0.0.0.0", allow=[net])
    assert rc == 0 and seen["host"] == "0.0.0.0"
    assert [a["cls"] for a in added] == ["AllowOnly", "HeadAsGet"]
    assert net in added[0]["nets"]
    assert "10.1.0.0/16" in capsys.readouterr().out

    rc, seen, added = _main_host(tmp_path, monkeypatch)
    assert rc == 0 and seen["host"] == "127.0.0.1"
    assert [a["cls"] for a in added] == ["HostIsAddress", "HeadAsGet"]

    # On one address, this machine connects from that address, not loopback.
    rc, seen, added = _main_host(tmp_path, monkeypatch, host="192.0.2.7", allow=[net])
    assert ipaddress.ip_network("192.0.2.7/32") in added[0]["nets"]
    capsys.readouterr()
    # 192.0.2.7 is a documentation address, on no machine: the port probe
    # binds it, and says so.
    rc, seen, added = _main_host(tmp_path, monkeypatch, host="192.0.2.7", allow=[net],
                                 port=None)
    assert rc == 1 and not seen
    assert "error: cannot listen on 192.0.2.7" in capsys.readouterr().err


def test_a_bad_allow_is_a_usage_error(tmp_path, capsys):
    from symbion import cli
    store.ensure_store(tmp_path)
    assert cli.main(["--dir", str(tmp_path), "serve", "--allow", "lan"]) == 2
    assert "--allow: 'lan' does not appear to be" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="--restart refuses on Windows")
def test_restart_ends_with_a_count_so_a_cut_pipe_shows(monkeypatch, capsys):
    """`serve --restart | tail -5` hid a serve, which went unprobed
    (2026-10-11); a session here cut it with `| tail -1` (2026-10-12). The
    last line counts them, and the ones that did not restart."""
    from symbion import cli
    from symbion.gui import servers
    r = {"store": "/s", "url": "http://127.0.0.1:1", "pid": 7}
    monkeypatch.setattr(servers, "signal_all",
                        lambda restart, port=None: [("restarted", r), ("restarted", r), ("timeout", r)])
    assert cli._serve_all(restart=True) == 1
    assert capsys.readouterr().out.splitlines()[-1] == "restarted 2 of 3 serves"
    monkeypatch.setattr(servers, "signal_all", lambda restart, port=None: [("stopped", r)])
    assert cli._serve_all(restart=False) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "stopped 1 of 1 serve"


@pytest.mark.skipif(os.name == "nt", reason="--stop refuses on Windows")
def test_stop_with_a_port_signals_only_the_serve_on_it(monkeypatch, capsys):
    """To stop one scratch serve beside the user's others, a session reached
    for `lsof` and `kill -INT`: `serve --stop` stopped every serve (dogfood,
    2026-11-10). With --port N, only the one on that port."""
    from symbion import cli
    from symbion.gui import servers
    recs = [{"store": f"/s{i}", "url": f"http://127.0.0.1:{8000 + i}", "pid": 100 + i,
             "started": f"t{i}"} for i in range(3)]
    sent = []
    monkeypatch.setattr(servers, "live", lambda: recs)
    monkeypatch.setattr(servers, "_a_serve", lambda pid: True)
    monkeypatch.setattr(servers, "_read", lambda path: None)
    monkeypatch.setattr(servers.os, "kill", lambda pid, sig: sent.append(pid))
    assert cli.main(["serve", "--stop", "--port", "8001"]) == 0
    assert sent == [101]
    assert capsys.readouterr().out.splitlines() == ["stopped /s1: http://127.0.0.1:8001",
                                                    "stopped 1 of 1 serve"]
    monkeypatch.setattr(servers, "listens", lambda port: False)
    assert cli.main(["serve", "--stop", "--port", "9999"]) == 0
    assert capsys.readouterr().out == "no symbion serve is running on port 9999\n"


@pytest.mark.skipif(os.name == "nt", reason="--stop refuses on Windows")
@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_stop_with_a_port_names_a_listener_that_keeps_no_record(monkeypatch, capsys, host):
    """A serve on a scratch store, started with the user's cache, keeps no
    record, and `serve --stop --port N` said no serve ran on N while it
    listened (dogfood, 2026-11-24). With a listener there, it says so, how
    to stop it, and exits 1. A `--host ::1` serve too (audit, 2026-12-16)."""
    import socket
    from symbion import cli
    from symbion.gui import servers
    monkeypatch.setattr(servers, "live", lambda: [])
    with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as s:
        try:
            s.bind((host, 0))
        except OSError:
            pytest.skip(f"no {host} on this machine")
        s.listen()
        port = s.getsockname()[1]
        assert cli.main(["serve", "--stop", "--port", str(port)]) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"no symbion serve is recorded on port {port}, yet something listens "
                          "there."), out
    assert f"`lsof -nP -iTCP:{port} -sTCP:LISTEN` names what listens" in out, out


def test_read_only_is_set_before_the_page_is_built(tmp_path, monkeypatch):
    """`serve --read-only` sets SYMBION_READ_ONLY before anything renders, so
    the --reload worker, which re-execs serve's argv, inherits it too (the
    spec, 2026-10-22)."""
    from symbion import api
    from symbion.gui import serve
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("SYMBION_READ_ONLY", "")          # restored at teardown
    seen = []
    monkeypatch.setattr(serve, "build_page",
                        lambda ctx, author: seen.append(os.environ.get("SYMBION_READ_ONLY")))
    monkeypatch.setattr(serve.ui, "run",
                        lambda **kw: seen.append(os.environ.get("SYMBION_READ_ONLY")))
    store.ensure_store(tmp_path / "s")
    serve.main(api.resolve(str(tmp_path / "s")), author="t", port=1111, show=False,
               read_only=True)
    assert seen == ["1", "1"]


def test_a_wide_read_only_serve_says_nothing_writes(tmp_path, monkeypatch, capsys):
    """Under --read-only, the --host line said "each of them writes as" (the
    public demo's review, 2026-10-22)."""
    import ipaddress
    from symbion import api
    from symbion.gui import serve
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("SYMBION_READ_ONLY", "")          # restored at teardown
    monkeypatch.setattr(serve, "build_page", lambda ctx, author: None)
    monkeypatch.setattr(serve.ui, "run", lambda **kw: None)
    monkeypatch.setattr(serve.app, "add_middleware", lambda *a, **kw: None)
    store.ensure_store(tmp_path / "s")
    serve.main(api.resolve(str(tmp_path / "s")), author="t", port=1111, show=False,
               host="0.0.0.0", allow=[ipaddress.ip_network("10.0.0.0/8")], read_only=True)
    out = capsys.readouterr().out
    assert "There is no login: each of them reads, and nothing writes." in out, out
    assert "writes as" not in out
