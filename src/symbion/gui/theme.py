"""Palette and dark theme. Every 6-digit hex in gui/ lives here, audited by
tests/test_gui_theme.py -- a hue tweak is then one edit, not a grep.

Catppuccin Mocha, as the terminal prints: the text, status and kind colours
are term.py's, so `list` and `serve` agree (2026-10-01; Solarized before).
Only the surfaces are the GUI's own. Class prefix is `sb-`, and `--mono` sits
in the :root block so the font is set by the same first-paint style that
kills the light-border flash.

The layout (2026-10-01): a sidebar of places and open counts, one centred
column, and each row a card. A card's kind shows as one mark on its top-left
corner -- a short bend down the left side, a solid run along the top that
breaks into dashes, shorter and fainter as they go -- in place of a
full-height left border in the kind's colour, which read as every other
dashboard's.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import atan2, cos, degrees, hypot, radians, sin
from pathlib import Path

from pygments.formatters import HtmlFormatter
from pygments.style import Style
from pygments.token import (Comment, Error, Generic, Keyword, Name, Number, Operator,
                            Punctuation, String, Token)

from .. import kinds as K
from .. import term as T

_M = K.COLORS                  # Mocha's hues by name


@dataclass(frozen=True)
class Palette:
    """Every colour in the app. Field names are role-semantic so a hue tweak
    is a one-line edit, here or in term.py."""
    # backgrounds: Mocha's crust (the page), mantle (cards, sidebar) and base
    # (a field or toolbar raised inside a card)
    bg_page: str = "#11111b"
    bg_surface: str = "#181825"
    bg_panel: str = "#181825"
    bg_raise: str = "#1e1e2e"
    border: str = "#313244"       # surface0
    border_hi: str = "#45475a"    # surface1: a hovered card, a ref's dashes
    # text: the four steps a terminal row prints in. Small text on a card
    # takes `muted` (4.7:1 on mantle); `dim` (3.6:1) is for marks, not words:
    # the empty resolve ring is one (border_hi read 1.9:1, 2026-10-02).
    text_emph: str = T.TEXT
    text_body: str = T.BODY
    text_muted: str = T.META
    text_dim: str = T.FADED
    # status -- semantic, not hue-named
    good: str = T.GOOD
    notable: str = T.WARN     # "look here"
    bad: str = T.BAD
    info: str = "#74c7ec"     # sapphire
    accent: str = T.HUE["blue"]       # links, selection, primary
    rare: str = T.HUE["magenta"]      # mauve


PALETTE = Palette()

# Geist for prose, Geist Mono for what is code-shaped or lines up in columns:
# ids, dates, chips, code. Both ship in the package (OFL, data/fonts/) and
# are served from loopback with the page: from Google Fonts, every page load
# reached a third party (2026-10-01).
FONTS_DIR = Path(__file__).resolve().parents[1] / "data" / "fonts"
FONTS_URL = "/fonts"
MONO_STACK = '"Geist Mono", "DejaVu Sans Mono", Menlo, Consolas, monospace'
SANS_STACK = 'Geist, system-ui, -apple-system, "Segoe UI", "Helvetica Neue", sans-serif'
FONTS_HTML = "<style>" + "".join(
    f'@font-face{{font-family:"{family}";src:url({FONTS_URL}/{file}) format("woff2");'
    'font-weight:100 900;font-display:swap}'
    for family, file in (("Geist", "Geist-Variable.woff2"),
                         ("Geist Mono", "GeistMono-Variable.woff2"))) + "</style>"

# px: at this layout width and below, the sidebar is a slide-over behind the
# menu button (Quasar's drawer `breakpoint`), and the top bar carries what
# the hidden sidebar would show
NARROW = 900

# Two linked rings, one per partner, in place of NiceGUI's own icon, in
# PALETTE's accent and rare: accent passes over at the top crossing, rare at
# the bottom. A file, not a string: NiceGUI links a string as a
# data: URL, and Obsidian's web viewer fetches a tab icon over http(s) only
# (Electron's net.request), so it drew a globe.
FAVICON = Path(__file__).resolve().parents[1] / "data" / "favicon.svg"
LOGO_SVG = FAVICON.read_text(encoding="utf-8").replace(
    "<svg ", '<svg width="24" height="24" aria-hidden="true" ', 1)


def quasar_colors() -> dict[str, str]:
    """Kwargs for ui.colors(...): Quasar slots + brand tokens (--q-<name> vars)."""
    p = PALETTE
    return {
        "primary": p.accent, "secondary": p.info, "accent": p.rare,
        "dark": p.bg_surface, "dark_page": p.bg_page,
        "positive": p.good, "negative": p.bad, "info": p.info, "warning": p.notable,
        "good": p.good, "notable": p.notable, "bad": p.bad,
        "emph": p.text_emph, "body": p.text_body, "muted": p.text_muted, "dim": p.text_dim,
        "panel": p.bg_panel, "raise": p.bg_raise,
        "border": p.border, "border_hi": p.border_hi,
    }


def root_vars_css() -> str:
    """Emit the --q-* brand vars in :root so borders/surfaces resolve to dark on
    the FIRST paint -- kills the light-border flash before ui.colors() runs
    post-connect. Underscores are normalized to hyphens to match the CSS vars
    that ui.colors() generates (e.g. dark_page -> --q-dark-page).
    `color-scheme` darkens what the browser draws itself: a datalist's
    dropdown, scrollbars, autofill."""
    decls = ";".join(f"--q-{k.replace('_', '-')}:{v}" for k, v in quasar_colors().items())
    return (f"<style>:root{{color-scheme:dark;{decls};--mono:{MONO_STACK};--sans:{SANS_STACK}}}"
            f"html,body{{background:var(--q-dark-page);font-family:var(--sans)}}</style>")


# The corner mark's trail: each dash shorter, each gap wider, each step
# fainter. One gradient, so the mark is two pseudo-elements and no markup.
_DASHES = (14, 11, 9, 7, 5, 4, 3, 2, 2)
_GAPS = (5, 5, 6, 6, 7, 8, 9, 10, 12)
_RUN = 76          # the solid run along the top, after the corner's bend


def _trail() -> tuple[str, int]:
    stops, x = [], 0
    for k, (d, g) in enumerate(zip(_DASHES, _GAPS)):
        c = f"color-mix(in srgb, var(--kind) {round(100 - 85 * k / len(_DASHES))}%, transparent)"
        stops += [f"{c} {x}px", f"{c} {x + d}px", f"transparent {x + d}px",
                  f"transparent {x + d + g}px"]
        x += d + g
    return "linear-gradient(90deg, " + ", ".join(stops) + ")", x


_TRAIL, _TRAIL_W = _trail()

DARK_CSS = """
/* brand-token utility classes (Quasar only auto-generates them for its own slots) */
.text-emph    { color: var(--q-emph) !important; }
.text-body    { color: var(--q-body) !important; }
.text-muted   { color: var(--q-muted) !important; }
.text-dim     { color: var(--q-dim) !important; }
.text-good    { color: var(--q-good) !important; }
.text-notable { color: var(--q-notable) !important; }
.text-bad     { color: var(--q-bad) !important; }
.bg-panel     { background: var(--q-panel) !important; }
/* Quasar's dark body is #fff: text that sets no colour (a note's markdown
   body) rendered white beside the rest (measured 2026-10-01) */
body.body--dark { color: var(--q-emph) !important; font-size: 14px; }
/* a page that does not scroll keeps the scrollbar's room: the column and the
   top bar moved half a scrollbar between pages, wherever one takes room */
html { scrollbar-gutter: stable; }
.q-page { padding: 0 !important; }
/* a title's h1 or h2 looks as its own class says (notes.heading) */
.sb-h { margin: 0; font-size: inherit; font-weight: inherit; line-height: inherit;
        letter-spacing: inherit; }
.sb-h > a.sb-board-title { display: inline-block; }   /* ::first-letter needs a block */
/* an active filter on /notes: its × takes off that one */
.sb-filter-chip { gap: 4px; padding-right: 4px; }
.sb-filter-chip .sb-filter-x { font-size: 14px; }
/* the first stop on every page, shown on focus; it lands on .sb-start */
.sb-skip { position: absolute; left: 8px; top: 8px; z-index: 10; padding: 2px 10px;
           background: var(--q-panel); border: 1px solid var(--q-border); border-radius: 7px;
           color: var(--q-emph); font: 11px/1.5 var(--mono); transform: translateY(-300%); }
.sb-skip:focus { transform: none; }
.sb-start { position: absolute; width: 1px; height: 1px; outline: none; }
/* read by a screen reader, drawn nowhere */
.sb-sr, .sb-age::after { position: absolute; width: 1px; height: 1px; overflow: hidden;
         clip-path: inset(50%); white-space: nowrap; }
/* A card's age says its stamp to a screen reader. Generated, not a span: the
   page's filter reads textContent, where a date typed matched every card of
   that day, and find-in-page lit text no one could see. */
.sb-age::after { content: ", " attr(data-tip); }
/* Links set no underline of their own; a row of them read as a ransom note. */
a { text-decoration: none; }

/* the sidebar: places, open counts, recently closed, who is writing */
.q-drawer { background: var(--q-panel) !important; border-right: 1px solid var(--q-border); }
/* NiceGUI pads its drawer 16px too: under .sb-side-inner's own, a place's
   icon sat 40px in (measured 2026-10-01, the user's "a lot of border space").
   The 11px top centres the 35px brand on the 56px top bar's line. */
.sb-side { padding: 0; }
/* The drawer aligns its content flex-start, so the inner box took its
   content's width: a closed row's one line made it 800px (2026-10-01). */
.sb-side-inner { display: flex; flex-direction: column; gap: 24px; padding: 11px 14px 18px;
                 height: 100%; width: 100%; box-sizing: border-box; }
/* the groups between the brand and the badge: they scroll, the badge stays */
.sb-scroll { display: flex; flex-direction: column; gap: 24px; flex: 1; min-height: 0;
             overflow-y: auto; margin: 0 -14px; padding: 0 14px;
             scrollbar-width: thin; scrollbar-color: var(--q-border-hi) transparent; }
.sb-brand  { display: flex; align-items: center; gap: 10px; padding: 0 8px; color: var(--q-emph); }
.sb-brand-name { font-weight: 600; font-size: 15px; line-height: 1.2; color: var(--q-emph);
                 overflow-wrap: anywhere; }
.sb-brand-sub  { font-family: var(--mono); font-size: 11px; color: var(--q-muted); }
.sb-nav    { display: flex; flex-direction: column; gap: 2px; }
.sb-nav-head { padding: 0 10px 6px; font-size: 11px; font-weight: 600; letter-spacing: .07em;
               text-transform: uppercase; color: var(--q-muted); }
.sb-nav-item { display: flex; align-items: center; gap: 10px; height: 34px; padding: 0 10px;
               border-radius: 7px; color: var(--q-body); }
.sb-nav-item:hover { background: var(--q-raise); color: var(--q-emph); }
.sb-nav-item.sb-on { background: var(--q-border); color: var(--q-emph); font-weight: 500; }
.sb-nav-item .q-icon { font-size: 18px; color: var(--q-muted); }
.sb-nav-item.sb-on .q-icon { color: var(--q-emph); }
.sb-nav-n  { margin-left: auto; font-family: var(--mono); font-size: 12px; color: var(--q-muted); }
.sb-nav-item.sb-zero { color: var(--q-muted); }
/* a closed row: its text cut to one line, quieter than the open counts */
.sb-nav-item.sb-closed { height: 28px; font-size: 13px; color: var(--q-muted); }
.sb-nav-item.sb-closed:hover, a.sb-nav-head:hover { color: var(--q-emph); }
.sb-closed-text { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis;
                  white-space: nowrap; }
.sb-dot    { width: 8px; height: 8px; border-radius: 50%; background: var(--kind); flex: none; }
.sb-who    { display: flex; align-items: center; gap: 10px; padding: 12px 10px 0;
             margin-top: auto; border-top: 1px solid var(--q-border); }
.sb-avatar { width: 28px; height: 28px; border-radius: 50%; background: var(--q-border);
             color: var(--q-accent); display: grid; place-items: center; flex: none;
             font-family: var(--mono); font-size: 12px; }
.sb-badge  { font-size: 12px; color: var(--q-body); overflow-wrap: anywhere; }
.sb-who-icons { margin-left: auto; display: flex; flex-direction: column; }
.sb-source { margin-top: -14px; padding: 0 10px; font-family: var(--mono); font-size: 11px;
              color: var(--q-muted); }
.sb-source:hover { color: var(--q-emph); }
.sb-tabhint { display: none; padding: 4px 10px 0; font-family: var(--mono); font-size: 11px;
              color: var(--q-notable); overflow-wrap: anywhere; }
html.sb-untabbed .sb-tabhint { display: block; }
.sb-tabhint code { user-select: all; font-family: inherit; }
/* who is writing, in the top bar while the sidebar is hidden: the badge
   shows before a write, and a narrow window still writes */
.sb-who-top { display: flex; align-items: center; gap: 8px; flex: none; max-width: 160px; }
.sb-who-top .sb-avatar { width: 24px; height: 24px; font-size: 11px; }
.sb-who-top .sb-badge { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

/* the top bar: where you are, ending in the page's title, and the search */
/* NiceGUI pads its header 16px a side: with the 56px bar in it, an 89px band
   (measured 2026-10-01, the user's "large gap"). On the page's colour, as
   the installed app's active tab is: on the panel, under a page-coloured
   strip, Chrome still drew the tab in the page's colour and no tab read as
   current (2026-10-16). */
.sb-header { background: var(--q-dark-page) !important; border-bottom: 1px solid var(--q-panel);
             box-shadow: none !important; min-height: 56px; padding: 0; }
/* the bar's row lines up with the cards: the main column's width, plus the
   16px NiceGUI pads the page content with */
.sb-topbar { max-width: calc(var(--sb-main-w) + 32px); margin: 0 auto; padding: 0 48px; box-sizing: border-box; }
.sb-crumbs { color: var(--q-muted); font-size: 13px; min-width: 0; }
.sb-crumbs > * { flex: none; white-space: nowrap; }
.sb-crumbs a { color: var(--q-body); }
.sb-crumbs a:hover { color: var(--q-primary); }
.sb-sep    { color: var(--q-dim); }
/* a long object name or search is cut short, never wraps the bar */
.sb-crumbs > .sb-here { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis;
                        font-size: 17px; font-weight: 600; letter-spacing: -0.01em;
                        color: var(--q-emph); }
/* main column, cards: 920px, which a board page widens (.sb-phases, below) */
body { --sb-main-w: 920px; }
.sb-main   { width: 100%; max-width: var(--sb-main-w); margin: 0 auto; padding: 8px 32px 72px;
             box-sizing: border-box; }
.sb-subtitle { font-size: 13px; color: var(--q-muted); overflow-wrap: anywhere; }
.sb-card   { background: var(--q-panel) !important; border: 1px solid var(--q-border);
             border-radius: 12px; padding: 14px 16px; }
.sb-stat-label { color: var(--q-muted); font-size: 11px; font-weight: 600;
                 text-transform: uppercase; letter-spacing: .07em; }
.sb-mono   { font-family: var(--mono); }
/* the composer's dialog, and the list `?` opens */
.sb-new-card { width: min(680px, 94vw); max-width: none !important; }
.sb-new-card .sb-composer { border: 0; padding: 0; }
/* A dialog its expand button grew to the window (notes.grow_button): the
   body takes most of the height, an edit's append field some of it.
   Quasar's maximized width is in its unimportant layer, under any width
   here; `textarea` outranks the composer's own min-height. */
.sb-new-card.sb-big { width: 100%; }
.sb-big .sb-grow textarea.q-field__native { min-height: 55vh; }
.sb-big .sb-grow-some textarea.q-field__native { min-height: 15vh; }
/* the composer has fewer rows below its body than an edit */
.sb-new-card.sb-big .sb-grow textarea.q-field__native { min-height: 70vh; }
/* A file dragged over a page: what a drop does (chrome._DROP_JS). */
body[data-sb-drop]::after { content: attr(data-sb-drop); position: fixed; inset: 12px;
  z-index: 9000; pointer-events: none; display: flex; align-items: center;
  justify-content: center; border: 2px dashed var(--q-primary); border-radius: 12px;
  font: 600 18px var(--sans); color: var(--q-emph);
  background: color-mix(in srgb, var(--q-dark-page) 75%, transparent); }
/* the address of the link under the pointer, in the installed app
   (chrome._APP_JS); above a dialog's 6000 */
.sb-linktip { position: fixed; left: 0; bottom: 0; z-index: 7000; pointer-events: none;
  max-width: 60vw; padding: 3px 8px; overflow: hidden; white-space: nowrap;
  text-overflow: ellipsis; font: 12px var(--sans); color: var(--q-body);
  background: var(--q-panel); border: solid var(--q-border); border-width: 1px 1px 0 0;
  border-top-right-radius: 6px; }
/* a markdown file read in a dialog: a document, so its headings stand, at
   sizes that fit a dialog (NiceGUI's h1 is 3rem) */
.sb-md-card { width: min(860px, 94vw); max-width: none !important; }
/* it takes the focus so the page keys scroll it (notes.viewer): no ring round
   the whole dialog, as Quasar's own node, focused before, had none */
.sb-md-card:focus { outline: none; }
/* the card scrolls, so its title row and close button stay at its top (notes.viewer).
   Sticky stops at the card's padding: the row takes that padding over, or text
   shows above it. */
.sb-md-head { position: sticky; top: -1rem; z-index: 1; background: var(--q-panel);
  padding: 1rem 0 0.5rem; margin: -1rem 0 -0.5rem; }
/* a diff (notes.diff_dialog): room for two sides of about 80 columns. Side by
   side, the unified drawing comes too, and a window too narrow for two sides
   shows it instead, with no toggle. */
.sb-diff-card { width: min(1400px, 96vw); }
.sb-pdf { width: 100%; height: 80vh; border: 0; }
.sb-diff-mode { flex: none; }
.sb-diff-mode .q-btn { white-space: nowrap; }
.sb-diff-narrow { display: none; }
@media (max-width: 1099px) {
  .sb-diff-wide, .sb-diff-mode { display: none !important; }
  .sb-diff-narrow { display: block; }
}
.sb-diff { display: flex; flex-direction: column; gap: 14px; width: 100%; }
.sb-diff-files { display: grid; grid-template-columns: minmax(0, max-content) auto;
                 column-gap: 14px; row-gap: 2px; font-family: var(--mono); font-size: 12.5px; }
.sb-diff-files a { color: var(--q-emph); text-decoration: none; overflow-wrap: anywhere; }
.sb-diff-files a:hover { color: var(--q-primary); }
.sb-diff-n { font-family: var(--mono); font-size: 12px; color: var(--q-muted); white-space: nowrap; }
.sb-plus { color: var(--q-good); }
.sb-minus { color: var(--q-bad); }
.sb-diff-file { display: flex; flex-direction: column; gap: 4px; scroll-margin-top: 8px; }
.sb-diff-fh { display: flex; gap: 14px; align-items: baseline; font-family: var(--mono);
              font-size: 12.5px; color: var(--q-emph); overflow-wrap: anywhere; }
.sb-diff-note { font-family: var(--mono); font-size: 12px; color: var(--q-muted); }
.sb-diff-grid { display: grid; font-family: var(--mono); font-size: 12.5px; line-height: 1.55;
                background: var(--q-raise); border-radius: 6px; overflow: hidden; }
.sb-diff-unified { grid-template-columns: auto auto minmax(0, 1fr); }
.sb-diff-split { grid-template-columns: auto minmax(0, 1fr) auto minmax(0, 1fr); }
/* a long line wraps: a diff that scrolled sideways hid what changed */
.sb-diff-grid > span { padding: 0 10px; white-space: pre-wrap; overflow-wrap: anywhere;
                       min-height: 1.55em; color: var(--q-emph); }
/* `muted` read 4.44:1 on the grid's raise, so its words there are `body`;
   a hunk head keeps `muted` on its own panel band */
.sb-diff-grid > .ln { color: var(--q-body); text-align: right; padding: 0 8px; user-select: none; }
.sb-diff-grid > .hk, .sb-diff-grid > .nl { grid-column: 1 / -1; color: var(--q-body); }
.sb-diff-grid > .hk { background: var(--q-panel); padding: 2px 10px; color: var(--q-muted); }
.sb-diff-grid > .del { background: color-mix(in srgb, var(--q-bad) 7%, transparent); }
.sb-diff-grid > .ins { background: color-mix(in srgb, var(--q-good) 7%, transparent); }
.sb-diff-grid > .none { background: color-mix(in srgb, var(--q-panel) 55%, transparent); }
.sb-diff-unified > .del::before { content: "− "; color: var(--q-bad); }
.sb-diff-unified > .ins::before { content: "+ "; color: var(--q-good); }
.sb-diff-unified > .ctx::before { content: "  "; }
.sb-dx { border-radius: 2px; }
.del > .sb-dx { background: color-mix(in srgb, var(--q-bad) 30%, transparent); }
/* green is the lighter hue: at 30% its words read 4.48:1 */
.ins > .sb-dx { background: color-mix(in srgb, var(--q-good) 28%, transparent); }
/* commits to click (notes.commit_list): sha, age, subject, read button */
.sb-commits { display: grid; grid-template-columns: auto auto minmax(0, 1fr) 32px;
              align-items: center; column-gap: 12px; row-gap: 2px; font-size: 13px; }
a.sb-commits-sha { font-family: var(--mono); font-size: 12px; color: var(--q-body);
                   text-decoration: none; }
a.sb-commits-sha:hover { color: var(--q-primary); }
.sb-commits-age { font-family: var(--mono); font-size: 12px; color: var(--q-muted); }
.sb-commits-sub { color: var(--q-emph); white-space: nowrap; overflow: hidden;
                  text-overflow: ellipsis; }
/* a commit's page leads with it (pages._commit_card) */
.sb-commit-card { display: flex; flex-direction: column; gap: 8px; }
.sb-commit-subject { font-size: 16px; font-weight: 600; color: var(--q-emph); }
.sb-docs.sb-commit-files { grid-template-columns: 20px minmax(0, 1fr) auto auto 32px; }
/* the card's width, not its widest code line's: a long line scrolls in its block */
.sb-md-card .nicegui-markdown { color: var(--q-emph); font-size: 14.5px; line-height: 1.6;
                                width: 100%; min-width: 0; overflow-wrap: anywhere; }
/* links in prose: accent is 1.4:1 from the text around it, so an underline
   marks them (WCAG 2, 1.4.1; 2026-10-02). Links elsewhere take none. */
.sb-md-card .nicegui-markdown a { color: var(--q-primary); text-decoration: underline;
                                  text-underline-offset: 2px; }
.sb-md-card .nicegui-markdown h1 { font-size: 22px; line-height: 1.3; margin: 18px 0 8px; }
.sb-md-card .nicegui-markdown h2 { font-size: 18px; line-height: 1.3; margin: 16px 0 6px; }
.sb-md-card .nicegui-markdown :is(h3, h4, h5, h6) { font-size: 15px; line-height: 1.3;
                                                    margin: 12px 0 4px; }
.sb-md-card .nicegui-markdown > *:first-child { margin-top: 0; }
.sb-md-card code { font-family: var(--mono); font-size: 12.5px; padding: 1px 5px;
                   border-radius: 4px; background: var(--q-raise); }
/* a long code line scrolls in its block; a traceback in a note ran past its card */
.sb-md-card pre, .sb-note pre { background: var(--q-raise); padding: 8px 12px;
                                border-radius: 6px; overflow-x: auto; }
.sb-md-card pre code { padding: 0; background: none; }
.sb-md-card :is(th, td) { border: 1px solid var(--q-border); padding: 4px 8px; }
.sb-md-card table { border-collapse: collapse; }
.sb-keys-list { display: grid; grid-template-columns: auto 1fr; gap: 8px 14px;
                align-items: center; color: var(--q-body); font-size: 13px; }
.sb-keys-list .sb-chip { justify-self: start; color: var(--q-emph); }

/* a board: a heading and its cards, no box around them */
.sb-board  { display: flex; flex-direction: column; gap: 10px; width: 100%; }
.sb-board + .sb-board { margin-top: 18px; }
/* the Summary's rule between the boards to act on and the records of runs */
.sb-boards-rule { align-self: stretch; margin: 18px 0 0; border: 0;
                  border-top: 1px solid var(--q-border); }
.sb-board-head { display: flex; align-items: baseline; gap: 10px; }
.sb-board-title { font-size: 18px; font-weight: 600; color: var(--q-emph); }
.sb-board-title::first-letter { text-transform: uppercase; }
.sb-count  { font-family: var(--mono); font-size: 13px; color: var(--q-muted); }
.sb-board-aside { font-size: 12px; color: var(--q-muted); }
a.sb-board-aside:hover { color: var(--q-primary); }
.sb-board-empty .sb-board-title { color: var(--q-muted); font-weight: 500; font-size: 15px; }
/* A board page's main column widens to give each column about 300px where
   the window has room, and never narrows past a list page's: in 920px, four
   columns left a card 201px and cut its foot, and five scrolled sideways
   beside about 750px of empty page at 1920 wide (2026-11-08). The top bar
   follows it. 306px is a column and its gap; 46px is .sb-main's 64px of
   padding, less the row's 12px reach and one gap. The count is the board's
   columns, its phases and done. */
/* ponytail: counted to 8 columns; a wider board shrinks its columns into
   8 columns' width. CSS sibling-count(), once every browser has it. */
body:has(.sb-phases > .sb-phase:nth-child(3)) { --sb-cols: 3; }
body:has(.sb-phases > .sb-phase:nth-child(4)) { --sb-cols: 4; }
body:has(.sb-phases > .sb-phase:nth-child(5)) { --sb-cols: 5; }
body:has(.sb-phases > .sb-phase:nth-child(6)) { --sb-cols: 6; }
body:has(.sb-phases > .sb-phase:nth-child(7)) { --sb-cols: 7; }
body:has(.sb-phases > .sb-phase:nth-child(8)) { --sb-cols: 8; }
body:has(.sb-phases) { --sb-main-w: max(920px, calc(var(--sb-cols, 2) * 306px + 46px)); }
/* an arc's board (arcs.board): its phase columns side by side across
   .sb-main, the row scrolling sideways once a column would pass its 180px
   least; the column a card is dragged over is washed. Each column is a board: a head, then cards 10px
   apart, and columns 18px apart card to card, as two boards are; the 6px
   that washes past a column's cards is taken back at the row's ends, so
   the cards line up with the page. A phase name is a board title in the
   arc name's size (a name as the person wrote it: case-sensitive, no
   capital forced). */
.sb-board.sb-phases { flex-direction: row; align-items: flex-start; gap: 6px; overflow-x: auto;
                      width: calc(100% + 12px); margin: 0 -6px; }
/* A column is a lane: a panel between the page's tone and a card's, its
   edge, and a 3px strip over its top that bends down its sides and fades.
   The strip runs a green ramp by the column's place, from the first step a
   card shows at 3:1 (--sb-ramp-t0) to the full `good` on done (--sb-step;
   --i below, --sb-cols above): one hue at green's chroma, only its lightness
   rising from the border's, as the map's ramps step (_toward, --sb-ramp-lo).
   From 20%, the first step read 2.41:1 on the page. Mixed in sRGB toward the
   border, its first steps were teal-grey, and the grey below sat 0.058 from
   one in OKLab under simulated deuteranopia, against 0.097 (2026-11-08). A
   phase whose name holds the whole word blocked, waiting, stuck or hold is
   out of the flow, and the ramp read it as nearly done: its strip is grey.
   Phase names are the person's own: a miss costs a strip's colour, where a
   mark on the arc would cost a stored field (the user, relaying a user's
   request, 2026-11-08). */
.sb-phase { flex: 1 1 200px; min-width: 180px; display: flex; flex-direction: column; gap: 10px;
            padding: 6px; border-radius: 12px; position: relative;
            background: color-mix(in srgb, var(--q-panel) 65%, var(--q-dark-page));
            box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--q-border) 60%, transparent); }
/* an empty column keeps its least width: at 640 a finished arc's `open 0` took
   half the board and pressed its done cards into a column 180px wide (a browser
   agent's review, 2026-11-11) */
.sb-phase:not(:has(.sb-note)) { flex-grow: 0; }
/* a column's strip and its segment in the arc's bar (.sb-phase-bar) take one colour */
.sb-phase, .sb-phase-seg { --i: 8;
            --sb-step: color-mix(in oklch, var(--q-good) calc(var(--sb-ramp-t0) + (100% - var(--sb-ramp-t0))
                         * (var(--i) - 1) / (var(--sb-cols, 2) - 1)), var(--sb-ramp-lo)); }
.sb-phase::before { content: ""; position: absolute; inset: 0 0 auto 0; height: 30px;
                    box-sizing: border-box; pointer-events: none; border: solid var(--sb-step);
                    border-width: 3px 2px 0; border-radius: 12px 12px 0 0;
                    -webkit-mask-image: linear-gradient(to bottom, black 25%, transparent);
                    mask-image: linear-gradient(to bottom, black 25%, transparent); }
/* ponytail: placed to 8, as --sb-cols is counted; a 9th column on takes the 8th's step */
.sb-phases > .sb-phase:nth-child(1) { --i: 1; }
.sb-phases > .sb-phase:nth-child(2) { --i: 2; }
.sb-phases > .sb-phase:nth-child(3) { --i: 3; }
.sb-phases > .sb-phase:nth-child(4) { --i: 4; }
.sb-phases > .sb-phase:nth-child(5) { --i: 5; }
.sb-phases > .sb-phase:nth-child(6) { --i: 6; }
.sb-phases > .sb-phase:nth-child(7) { --i: 7; }
.sb-phase:last-child, .sb-phase-seg[data-phase="done"] { --sb-step: var(--q-good); }
.sb-phase:last-child .sb-count { color: var(--q-good); }
:is(.sb-phase, .sb-phase-seg):is([data-phase~="blocked" i], [data-phase~="waiting" i],
    [data-phase~="stuck" i], [data-phase~="hold" i]) {
    --sb-step: color-mix(in srgb, var(--q-muted) 75%, var(--q-dark-page)); }
/* an arc's progress (arcs.phase_bar): its boxes by phase, done first, then
   the board's columns right to left, each as wide as its count; the ground
   shows 2px between them, and the done/total beside it is exact. The bar
   carries its own column count: the arcs page shows arcs of every size.
   Done fills the bar's height, the rest are a line through its middle: all
   at full height, an arc with nothing done read as a full bar, and one whose
   boxes all sat in the last phase as nearly finished (2026-11-08). */
.sb-phase-bar { display: flex; align-items: center; gap: 2px; width: 100%; height: 6px; }
.sb-phase-bar:empty { background: linear-gradient(var(--q-border-hi), var(--q-border-hi))
                                  center / 100% 2px no-repeat; }
.sb-phase-seg { height: 2px; border-radius: 1px; background: var(--sb-step); min-width: 2px; }
.sb-phase-seg[data-phase="done"] { height: 100%; border-radius: 3px; }
/* an arc's age and last change (arcs.when_line), one line under its bar */
.sb-arc-when { gap: 0 8px; margin-top: -4px; }
.sb-phase-cards { display: flex; flex-direction: column; gap: 10px; min-height: 48px; }
.sb-phase-name { font-size: 16px; font-weight: 600; color: var(--q-emph); }
/* over the lane's panel, so the column lightens as it washes */
.sb-phase.sb-dropping { background: color-mix(in srgb, var(--q-primary) 7%, var(--q-panel)); }
.sb-phases .sb-note[draggable="true"] { cursor: grab; }
/* A board card can be narrow (168px in a column's 180px least), and the list's
   100px corner left its words 70px, broken mid-word (2026-11-05). At rest
   its corner holds the resolve box alone: star and edit show on hover or
   focus, over the text, starred or not (a starred box keeps its #priority
   tag). 28px clears the box, 14px in from the edge and 22px wide, past the
   card's 16px padding. Its words break whole, a token too long for a line
   alone excepted, and its foot's meta never breaks inside. */
.sb-phases .sb-resolvable .sb-note-main > :first-child::before { width: 28px; }
.sb-phases .sb-resolvable .sb-note-main > .sb-note-foot:first-child { padding-right: 28px; }
.sb-phases .sb-note .sb-actions { opacity: 0; }
.sb-phases .sb-note:hover .sb-actions, .sb-phases .sb-note:focus-within .sb-actions { opacity: 1; }
.sb-phases .sb-note-text { overflow-wrap: break-word; }
.sb-phases a.sb-note-open { min-width: 0; }
.sb-phases .sb-note-foot .sb-note-meta { white-space: nowrap; }
/* an arc's list (arcs.checklist): its rows a board's 10px apart, not the
   page column's 16px */
.nicegui-column.sb-list { gap: 10px; }
/* the list's drag grip (arcs._box): in the card's 16px left padding, out of
   its flow, shown on hover as the toolbar is. A finger never drags (chrome's
   _BOARD_JS), so a screen with no hover has none. Where a dragged row will
   land: a 2px line, as the focus ring, on the edge of the row it drops
   beside. */
.sb-grip { position: absolute; left: 0; top: 0; bottom: 0; width: 16px; display: flex;
           align-items: center; justify-content: center; cursor: grab; color: var(--q-muted);
           opacity: 0; transition: opacity .15s; }
.sb-grip .q-icon { font-size: 16px; }
.sb-note:hover .sb-grip { opacity: 1; }
@media (hover: none) { .sb-grip { display: none; } }
.sb-list .sb-note.sb-drop-above { box-shadow: 0 -2px 0 var(--q-primary); }
.sb-list .sb-note.sb-drop-below { box-shadow: 0 2px 0 var(--q-primary); }
/* the demo's intro card (pages.summary): its source link is in prose, so
   underlined, as a link in an entry is; so is an error page's way out, which
   in body colour read as a sentence (the unslop review, 2026-11-30) */
.sb-demo-intro a, a.sb-way-out { color: var(--q-primary); text-decoration: underline;
                                 text-underline-offset: 2px; }
/* the Docs page: a markdown file a row, its entries, its read button. Rows
   26px apart: at 22, a name and its read button sat within 24px of the next
   row's, under WCAG 2.2's target size (2.5.8; the design critique, 2026-11-07) */
.sb-docs { display: grid; grid-template-columns: 20px minmax(0, 1fr) auto 32px;
           align-items: center; column-gap: 12px; row-gap: 6px; font-size: 13px; }
.sb-docs-row { display: contents; }
.sb-docs-row > .q-icon { font-size: 18px; color: var(--q-dim); }
a.sb-docs-name { font-family: var(--mono); color: var(--q-emph); text-decoration: none;
                 overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
a.sb-docs-name:hover { color: var(--q-primary); }
.sb-docs-n { display: flex; gap: 4px; justify-self: end; font-family: var(--mono);
             font-size: 12px; color: var(--q-muted); }
a.sb-docs-more { grid-column: 2 / -1; font-family: var(--mono); font-size: 12px;
                 color: var(--q-body); text-decoration: none; }
/* the Map page: the chart, then a tile's entries, a row each */
.sb-map    { height: 70vh; min-height: 420px; }
.sb-map-rows { display: grid; grid-template-columns: auto auto minmax(0, 16rem) minmax(0, 1fr);
               column-gap: 12px; row-gap: 2px; font-size: 13px; margin-top: 8px; }
/* a row is a box of its own on the grid's columns: Chrome focuses no
   `display: contents` link, so Tab skipped every entry (2026-11-07) */
a.sb-map-row { display: grid; grid-column: 1 / -1; grid-template-columns: subgrid;
               color: var(--q-body); text-decoration: none; }
a.sb-map-row > * { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
a.sb-map-row:hover > *, a.sb-map-row:focus-visible > * { color: var(--q-primary); }
.sb-map-kind { font-family: var(--mono); color: var(--kind); }
.sb-map-meta { font-family: var(--mono); font-size: 12px; color: var(--q-muted); }
/* the map's tiles as buttons, for a keyboard and a screen reader: out of
   sight, as .sb-sr, until focus enters, as the skip link does */
.sb-map-tiles { display: flex; flex-wrap: wrap; gap: 6px; max-height: 30vh;
                overflow-y: auto; padding: 4px; }
.sb-map-tiles:not(:focus-within) { position: absolute; width: 1px; height: 1px; padding: 0;
                                   overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
.sb-map-tiles button { min-height: 24px; padding: 2px 8px; font: inherit; font-size: 13px;
                       color: var(--q-emph); background: var(--q-panel); cursor: pointer;
                       border: 1px solid var(--q-border-hi); border-radius: 4px; }
.sb-map-tiles button:focus-visible { outline: 2px solid var(--q-primary); outline-offset: 2px; }
/* an arc on the index: its name as the person wrote it (no capital forced) */
.sb-arc    { display: flex; flex-direction: column; gap: 10px; }
a.sb-arc-name { font-size: 16px; font-weight: 600; color: var(--q-emph); }
a.sb-arc-name:hover { color: var(--q-primary); }
/* an arc whose boxes are all done steps back, as a done box does, and says
   so: it read as an active one (the design critique, 2026-11-07) */
.sb-arc.sb-done a.sb-arc-name { color: var(--q-muted); }
.sb-arc.sb-done .sb-count { color: var(--q-good); }
/* a toggle (list | board, a diff's modes): one group outlined as the house's
   outlined buttons are, the pick filled; unfilled, the word not picked read
   as a bare label (the design critique, 2026-11-07) */
.sb-seg { outline: 1px solid var(--q-dim); outline-offset: -1px; }
.sb-seg > .q-btn:not(.bg-primary) { color: var(--q-body); }
/* an entry's whole body: about 70 characters a line, not 99 (the design
   critique, 2026-11-07). Its prose only: code and tables keep the width. */
.sb-note .nicegui-markdown :is(p, li, blockquote, h1, h2, h3, h4) { max-width: 62ch; }

/* the composer: a card holding a borderless body and one toolbar. Its frame
   is the body's boundary, so it reads 3:1 like a field's outline, and
   focused it takes a focused field's accent (2026-10-02). */
.sb-composer { background: var(--q-panel); border: 1px solid var(--q-dim);
               border-radius: 12px; padding: 4px 12px 10px; width: 100%; }
.sb-composer:focus-within { border-color: var(--q-primary); }
.sb-composer .sb-compose-body .q-field__native { font-size: 15px; line-height: 1.5;
                                                 min-height: 48px; }
.sb-composer .sb-compose-tags input { font-family: var(--mono); font-size: 12px; }
/* A picker's menu: a long description is cut with an ellipsis, in a menu no
   wider than its items. The cap is on the items: Quasar fits the menu to the
   window with an inline max-width, and a cap on the menu itself, made
   !important, overrode that and ran 22px past a phone's edge. */
.sb-pick-menu .q-item { max-width: 36rem; }

/* badges */
.sb-chip { display: inline-flex; align-items: center; font-family: var(--mono);
           font-size: 11.5px; line-height: 20px; padding: 0 8px; border-radius: 999px;
           border: 1px solid var(--q-border); color: var(--q-body); }
/* Links only: a label chip lit up on hover and a click did nothing. */
a.sb-chip:hover   { border-color: var(--q-primary); color: var(--q-primary); }
/* a chip that opens the viewer (card.js): a button, before the state colours */
.sb-chip-opens    { background-color: transparent; cursor: pointer; }
.sb-chip-opens:hover { border-color: var(--q-primary); color: var(--q-primary); }
.sb-chip-open     { color: var(--q-notable); }
.sb-chip-resolved { color: var(--q-good); }
.sb-chip-good     { color: var(--q-good); }
.sb-chip-notable  { color: var(--q-notable); border-color: transparent;
                    background: color-mix(in srgb, var(--q-notable) 12%, transparent); }
.sb-chip-bad      { color: var(--q-bad); border-color: transparent;
                    background: color-mix(in srgb, var(--q-bad) 12%, transparent); }
/* where a row points: a quiet pill; a ref is the same, dashed. A long
   path or a full sha is cut short, not run past a narrow card's edge. */
.sb-target { background: var(--q-raise); color: var(--q-body); }
.sb-target, .sb-ref { display: inline-block; max-width: 100%; overflow: hidden;
                      text-overflow: ellipsis; white-space: nowrap; }
.sb-ref    { border-style: dashed; border-color: var(--q-border-hi); }
/* a kind reads as a dot and its name, in its colour: no box */
.sb-kindchip { border: 0; padding: 0 4px 0 0; gap: 6px; }
.sb-kindchip::before { content: ""; width: 7px; height: 7px; border-radius: 50%;
                       background: var(--kind); }
.sb-tag    { font-family: var(--mono); font-size: 12px; color: var(--q-muted); }
a.sb-tag:hover { color: var(--q-primary); }

/* notes layer -- each row a card. Colours via brand vars; hex-audit safe. */
.sb-note { position: relative; display: flex; align-items: flex-start; gap: 14px;
           background: var(--q-panel); border: 1px solid var(--q-border);
           border-radius: 12px; padding: 14px 16px 12px; box-sizing: border-box;
           transition: border-color .15s, background-color .15s; }
.sb-note:hover, .sb-note:focus-within { border-color: var(--q-border-hi); }
/* the entry the peek shows, picked by a click on its text or by j/k, lit
   while the peek is open (chrome.shell's sb-peeking). A selected row, as the
   sidebar's: an accent wash, and its small words a step up, since muted read
   4.2:1 on the wash. A 1px accent border read as a focused field (the user,
   2026-10-16: "could be more aesthetically pleasing"). */
.sb-peeking .sb-note.sb-picked, .sb-peeking .sb-note.sb-picked:hover {
    border-color: color-mix(in srgb, var(--q-primary) 45%, var(--q-border));
    background: color-mix(in srgb, var(--q-primary) 7%, var(--q-panel));
    --q-muted: var(--q-body); }
/* the peek, an entry beside the page: the sidebar's ground, its rule on
   the side that faces the page */
.sb-peek { padding: 0; border-right: 0 !important; border-left: 1px solid var(--q-border); }
/* never wider than the window: Quasar sets the drawer's 440px inline, and at
   375 it put every line's first 65px off-screen (the design critique, 2026-11-07).
   NiceGUI puts .sb-peek on the drawer's content; the width is on the aside */
.q-drawer:has(> .sb-peek) { max-width: 100%; }
.sb-peek-inner { display: flex; flex-direction: column; gap: 12px; padding: 8px 20px 32px;
                 width: 100%; box-sizing: border-box; }
.sb-note-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 8px; }
/* the body's first line clears the toolbar over the card's top-right
   corner, and the lines under it run the card's width: a padding cleared
   it on every line, and on a phone the body lost a fifth of its width */
.sb-has-actions .sb-note-main > :first-child::before { content: ""; float: right;
                                                       width: 64px; height: 22px; }
.sb-resolvable .sb-note-main > :first-child::before { width: 100px; }
/* a footer as the first line (a bare row) is flex, where that float is an
   item at its start: it pushed the chips in by its width (2026-10-03) */
.sb-has-actions .sb-note-main > .sb-note-foot:first-child::before { content: none; }
.sb-has-actions .sb-note-main > .sb-note-foot:first-child { padding-right: 64px; }
.sb-resolvable .sb-note-main > .sb-note-foot:first-child { padding-right: 100px; }
/* a bare row's text is its target: the name as a body, its type dim before it */
.sb-headline-type { color: var(--q-muted); font-family: var(--mono); font-size: 12px;
                    margin-right: 8px; }
.sb-headline-type:empty { display: none; }
/* a checklist box with no text is one line */
.sb-note.sb-box { padding-top: 8px; padding-bottom: 8px; align-items: center; }
.sb-note-text { color: var(--q-emph); font-size: 14.5px; line-height: 1.55;
                text-wrap: pretty; }
/* a path or a URL with no space in it breaks rather than widening the page */
.sb-note-text, .sb-verdict, .sb-note .nicegui-markdown { overflow-wrap: anywhere; }
/* an id breaks at its hyphen, in a clip or a body's link */
.sb-nobr, .nicegui-markdown a[href^="/notes?id="] { white-space: nowrap; }
.sb-note-foot { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px;
                font-size: 12px; }
/* who, when and which row: one group at the right that wraps as a unit;
   split, its author stayed on the first line and its age and id began
   the second */
.sb-note-by { display: flex; align-items: center; gap: 10px; margin-left: auto;
              white-space: nowrap; }
/* a board box's arrows and its mover begin the foot's last row, its id at the right */
.sb-move-break { flex-basis: 100%; height: 0; }
.sb-move { display: flex; align-items: center; gap: 2px; margin-left: -4px; flex: none; }
/* the mover keeps its whole text: where the line cannot hold it and the id,
   the id wraps to a line of its own, at the right. Basis 0 kept the id
   beside it and cut "from in review · now" to 60 of its 144px on a 288px
   card (2026-11-08). Only a card too narrow for the text alone cuts it. */
.sb-moved { flex: 0 1 auto; min-width: 0; max-width: 100%; overflow: hidden;
            text-overflow: ellipsis; }
/* Quasar's !important held a disabled button at .7 over a rule here (measured
   in Chrome, 2026-11-07): dim its glyph instead */
.sb-move .q-btn.disabled .q-icon { opacity: .35; }
/* a chip and the button that reads its file: one unit at a wrap. Apart, the
   button began the next line, beside the chip after it (2026-10-16) */
.sb-pair { display: flex; align-items: center; gap: 4px; min-width: 0; max-width: 100%; }
.sb-pair:empty { display: none; }
.sb-note-meta { color: var(--q-muted); font-family: var(--mono); font-size: 12px; }
/* a check's `checked → result` is its content: as bright as a body, mono at
   the size of a body's inline code (dim metadata before, 2026-10-01) */
.sb-verdict { color: var(--q-emph); font-family: var(--mono); font-size: 12px; }
/* a question's one-click answers, under its body and parted from it */
.sb-answer { display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
             margin-top: 2px; padding-top: 10px; border-top: 1px solid var(--q-border); }
.sb-answer-field { flex: 1 1 220px; min-width: 0; }
/* its buttons as quiet as the field beside them: Quasar draws an outline in
   the text's colour, and emph and notable drew both at full strength (the
   user, 2026-10-16: "quite a bit brighter than the rest of the page") */
.sb-answer .q-btn, .sb-composer .q-btn--outline { color: var(--q-body); }
.sb-answer .q-btn--outline::before, .sb-composer .q-btn--outline::before { border-color: var(--q-dim); }
.sb-answer .q-btn:hover, .sb-composer .q-btn--outline:hover { color: var(--q-primary); }
.sb-answer .q-btn--outline:hover::before,
.sb-composer .q-btn--outline:hover::before { border-color: currentColor; }
/* where an amendment joined the body: a thin rule in the kind's colour,
   who added it and when at its end, quieter than the text around it. Its
   words are `muted`: `dim` read 3.6:1, under text's 4.5:1 (2026-10-16) */
.sb-seam { display: flex; align-items: center; gap: 10px; color: var(--q-muted);
           font-family: var(--mono); font-size: 11px; }
.sb-seam::before { content: ""; flex: 1;
                   border-top: 1px solid color-mix(in srgb, var(--kind) 55%, transparent); }
/* an earlier version against the next: a block gone, a block that came.
   A gone block's words are `body`: `muted` on the red wash read 4.3:1 */
.sb-diff-del, .sb-diff-ins { padding-left: 10px; border-left: 2px solid; }
.sb-diff-del { border-color: var(--q-bad); color: var(--q-body);
               background: color-mix(in srgb, var(--q-bad) 7%, transparent); }
.sb-diff-ins { border-color: var(--q-good);
               background: color-mix(in srgb, var(--q-good) 7%, transparent); }
/* the same inside a checked or result, word by word; struck and underlined
   as well as tinted, so the colour is not the only sign */
.sb-verdict del { color: var(--q-body);
                  background: color-mix(in srgb, var(--q-bad) 14%, transparent); }
.sb-verdict ins { background: color-mix(in srgb, var(--q-good) 14%, transparent); }
a.sb-id { color: var(--q-muted); }
a.sb-id:hover { color: var(--q-primary); }
/* copy the id: shown with the card's other buttons */
.q-btn.sb-copy { color: var(--q-muted); margin-left: -6px; opacity: 0; transition: opacity .15s; }
.sb-note:hover .sb-copy, .sb-note:focus-within .sb-copy { opacity: 1; }
.q-btn.sb-copy:hover { color: var(--q-emph); }
/* a clipped body: the link to the whole note. Its words keep their colour on
   hover, which the card's border marks: paragraphs flashed accent as a
   pointer crossed a list (the design critique, 2026-11-07) */
a.sb-note-open { display: block; }
/* a card the search box's text filters out, and a board left with none */
.sb-filtered { display: none !important; }
/* a row past a board's first few, drawn for the filter, shown only by it */
body:not(.sb-sifting) .sb-past, body.sb-sifting .sb-docs-more { display: none; }

/* resolve: an empty box, a tick on hover; the 7px radius every .q-btn takes
   below. A card's is at its right and the toolbar sits beside it, an arc's
   box too (on the left until the user, 2026-10-27). */
.q-btn.sb-resolve { width: 22px; height: 22px; min-width: 22px; min-height: 22px; padding: 0;
                    margin-top: 1px; border: 1.5px solid var(--q-dim); flex: none; }
.q-btn.sb-resolve .q-icon { font-size: 14px; }
/* drawn at 22, it takes taps at 24 (WCAG 2.2, 2.5.8): the card's open link
   runs under it, so the space around cannot make up the size */
.q-btn.sb-resolve::after { content: ""; position: absolute; inset: -2.5px; }
.q-btn.sb-resolve:hover, .q-btn.sb-resolve:focus-visible { border-color: var(--q-good); }
/* a done box on an arc's checklist: ticked, and its row steps back */
.q-btn.sb-resolve.sb-resolved { border-color: var(--q-good);
                                background: color-mix(in srgb, var(--q-good) 14%, transparent); }
.sb-done .sb-note-text { color: var(--q-muted); }
/* star and edit: a toolbar over the top-right corner, shown on hover or
   focus; always shown where there is no hover (a phone) */
.sb-actions { position: absolute; top: 8px; right: 8px; display: flex; gap: 2px;
              padding: 2px; background: var(--q-raise); border: 1px solid var(--q-border);
              border-radius: 8px; opacity: 0; transition: opacity .15s; }
.sb-note:hover .sb-actions, .sb-note:focus-within .sb-actions { opacity: 1; }
.sb-actions .q-btn { color: var(--q-body); }
.sb-actions .q-btn:hover { color: var(--q-emph); }
/* pinned, not a column: a column narrowed an open card's text, and its
   foot ended short of a closed card's */
.sb-resolvable .q-btn.sb-resolve { position: absolute; top: 13px; right: 14px; margin: 0; }
.sb-resolvable .sb-actions { right: 44px; }
/* a one-line box: pinned at the top, the box sat on the card's bottom edge */
.sb-box .q-btn.sb-resolve, .sb-box .sb-actions { top: 50%; transform: translateY(-50%); }
.sb-starred .sb-actions { opacity: 1; }
@media (hover: none) { .sb-actions, .q-btn.sb-copy { opacity: 1; } }
/* motion off where the system asks, Quasar's 0.3s too (the design critique,
   2026-11-07). A near-zero time, not 0, so a transition still ends and fires
   its end event for whatever waits on it */
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { transition-duration: .01ms !important;
                           animation-duration: .01ms !important;
                           animation-iteration-count: 1 !important;
                           scroll-behavior: auto !important; }
}

/* the corner mark: the bend (::before) and the run with its trail (::after) */
.sb-note[class*="sb-kind-"]::before, .sb-note[class*="sb-kind-"]::after {
    content: ""; position: absolute; pointer-events: none; opacity: .7;
    transition: opacity .15s; }
.sb-note[class*="sb-kind-"]::before {
    top: -1px; left: -1px; width: 28px; height: 28px; box-sizing: border-box;
    border-top: 2px solid var(--kind); border-left: 2px solid var(--kind);
    border-top-left-radius: 12px;
    -webkit-mask-image: linear-gradient(to bottom, black 35%, transparent);
    mask-image: linear-gradient(to bottom, black 35%, transparent); }
.sb-note[class*="sb-kind-"]::after {
    top: -1px; left: 27px; height: 2px; width: calc(@RUN@px + 6px + @TRAILW@px);
    max-width: calc(100% - 40px);
    background: linear-gradient(var(--kind), var(--kind)) 0 0 / @RUN@px 2px no-repeat,
                @TRAIL@ calc(@RUN@px + 6px) 0 / @TRAILW@px 2px no-repeat; }
.sb-note:hover::before, .sb-note:hover::after,
.sb-note:focus-within::before, .sb-note:focus-within::after { opacity: 1; }

/* Quasar portals menus (ui.select options) and tooltips to <body>, outside the
   styled tree: nothing under .sb-* reaches them, and the options rendered
   low-contrast grey (measured 2026-09-08, the edit dialog's arc select). One
   rule per portal root, brand vars only so the hex audit stays clean. */
.q-menu { background: var(--q-panel) !important; color: var(--q-body) !important;
          border: 1px solid var(--q-border); font-family: var(--sans); }
.q-menu .q-item { color: var(--q-body); }
.q-menu .q-item--active, .q-menu .q-item.q-manual-focusable--focused,
.q-menu .q-item:hover { color: var(--q-primary); }
/* Borders, not shadows: Quasar gives a dark menu and a dialog's card a white
   glow, the only shadows on the page (2026-10-02). A dialog's card takes a
   card's border and corners. */
.q-menu--dark { box-shadow: none; }
.q-card--dark { box-shadow: none; border: 1px solid var(--q-border); border-radius: 12px; }
/* Quasar's own #fff (measured 2026-10-01). On a filled button and a notice,
   Mocha's pastels take the page colour as text; a notice with no type is
   Quasar's grey, so it takes the panel; a field's own text is the page's.
   `.text-white` is !important in NiceGUI's last layer, which beats every
   unlayered !important: only an earlier layer's !important wins. */
@layer overrides {
  /* the resolve ring's tick shows only on hover; a button's text-<colour>
     class is !important in NiceGUI's last layer too */
  .q-btn.sb-resolve { color: transparent !important; }
  .q-btn.sb-resolve:hover, .q-btn.sb-resolve:focus-visible { color: var(--q-good) !important; }
  .q-btn.sb-resolve.sb-resolved { color: var(--q-good) !important; }
  /* an unlayered muted rule read text-primary's blue (2026-10-01) */
  .q-btn.sb-keys, .q-btn.sb-help { color: var(--q-muted) !important; }
  .q-btn.sb-keys:hover, .q-btn.sb-help:hover { color: var(--q-emph) !important; }
  /* Quasar's `no-outline` is `outline: 0 !important` on every button, so
     keyboard focus showed only Quasar's faint tint (2026-10-02). accent is
     5.9:1 or more on every ground, a selected sidebar row's included. */
  :is(a, .q-btn):focus-visible { outline: 2px solid var(--q-primary) !important;
                                 outline-offset: 2px; }
  .q-btn.text-white, .q-notification[class*=bg-] { color: var(--q-dark-page) !important; }
  .q-notification:not([class*=bg-]) { background: var(--q-panel) !important;
                                      color: var(--q-emph) !important;
                                      border: 1px solid var(--q-border); }
  /* A notice's lines stay lines: a shared store's commit says its commit,
     pull and push on one each, and ran them into one (2026-10-27). */
  .q-notification__message { white-space: pre-line; }
}
.q-field--dark .q-field__native, .q-field--dark .q-field__input { color: var(--q-emph) !important; }
/* Quasar's rgba(255, 255, 255, .7), the one colour off the palette and out of
   the hex audit's sight (2026-10-02). A highlighted label keeps the field's
   colour, as in Quasar. */
.q-field--dark:not(.q-field--highlighted) .q-field__label,
.q-field--dark .q-field__marginal, .q-field--dark .q-field__bottom { color: var(--q-body); }
.q-field--outlined .q-field__control { border-radius: 8px; }
/* an outline is a control's boundary: 3:1 on the card and the page (border
   read 1.4:1, 2026-10-02) */
.q-field--dark.q-field--outlined .q-field__control:before { border-color: var(--q-dim); }
/* a filled button is sentence case and medium, not Quasar's shouted caps */
.q-btn { text-transform: none; font-weight: 500; letter-spacing: 0; border-radius: 7px; }
/* not !important: Quasar's is a plain layered rule, and `.q-menu .q-item` must still win */
.q-item--dark { color: var(--q-emph); }
/* an arc's progress track: Quasar's white at .6 under opacity .4 read about
   #4f4f59 on a card; border_hi is the palette's nearest (2026-10-16) */
.q-linear-progress__track--dark { background: var(--q-border-hi); opacity: 1; }
/* Quasar sets max-width inline to the space left, so a closed row's 200 chars
   ran 1216px across a 1280px page (2026-10-06). 80ch holds a sha and a
   72-char commit subject on one line; a long path or URL breaks inside it. */
.q-tooltip { background: var(--q-panel) !important; color: var(--q-emph) !important;
             border: 1px solid var(--q-border); font-family: var(--mono); font-size: 12px;
             white-space: pre-line; overflow-wrap: anywhere;
             max-width: min(80ch, calc(100vw - 32px)) !important; }
/* a card's tooltip (chrome._TIPS_JS): one element, styled as the others.
   12px, a card's meta size: at 11 a tip of an entry's words read very small
   (the user, 2026-11-07) */
.sb-tip { position: fixed; z-index: 9000; pointer-events: none; padding: 6px 10px;
          border-radius: 4px; background: var(--q-panel); color: var(--q-emph);
          border: 1px solid var(--q-border); font-family: var(--mono); font-size: 12px;
          white-space: pre-line; overflow-wrap: anywhere;
          max-width: min(80ch, calc(100vw - 32px)); }
/* a sidebar kind's: its name and properties over what it is for (chrome._kind_item) */
.q-tooltip.sb-kindtip { max-width: 320px !important; padding: 10px 12px; border-radius: 6px;
                        border-color: var(--q-border-hi); color: var(--q-body) !important;
                        font-size: 12px; line-height: 1.5; white-space: normal; }
.sb-kindtip-head { color: var(--q-emph); margin-bottom: 4px; }

/* the header's search box, and the words a search found in a result */
/* the title takes the bar first and the search what is left: shrinking
   alike, "Arcs" got 30px at 901 with the sidebar open (2026-10-01) */
.sb-search { flex: 10 1 0; min-width: 120px; max-width: 340px; }
/* the demo's line stays one line: squeezed, it wrapped to two beside a long
   title (the design critique, 2026-11-07) */
.sb-demo { white-space: nowrap; }
.sb-search .q-field__control { background: var(--q-panel); }
.sb-snippet mark, .sb-palette mark { background: transparent; color: var(--q-notable);
                                     box-shadow: inset 0 -1px var(--q-notable); }

/* the palette (chrome._PALETTE_JS): a native <dialog>, so the browser holds
   the focus in it, Esc closes it, and the page under it takes no clicks */
.sb-palette { width: min(640px, calc(100vw - 32px)); max-width: none;
              max-height: calc(100vh - 128px); margin: 64px auto auto; padding: 0;
              overflow: hidden; color: var(--q-emph); background: var(--q-panel);
              border: 1px solid var(--q-border-hi); border-radius: 12px; }
.sb-palette[open] { display: flex; flex-direction: column; }
.sb-palette::backdrop { background: var(--q-dark-page); opacity: .72; }
.sb-pal-box { display: flex; align-items: center; gap: 10px; padding: 12px 16px;
              border-bottom: 1px solid var(--q-border); }
.sb-pal-box .q-icon { font-size: 20px; color: var(--q-body); }
.sb-pal-box input { flex: 1 1 auto; min-width: 0; background: transparent; border: 0;
                    outline: 0; color: var(--q-emph); font: 16px var(--sans); }
.sb-pal-box input::placeholder { color: var(--q-emph); opacity: .7; }
.sb-pal-list { overflow-y: auto; padding: 4px 8px 8px; }
.sb-pal-head { display: flex; align-items: baseline; gap: 8px; padding: 14px 10px 4px; }
.sb-pal-group:first-child > .sb-pal-head { padding-top: 10px; }
.sb-pal-head .sb-nav-head { padding: 0; }
.sb-pal-aside, .sb-pal-none { font-family: var(--mono); font-size: 11px; color: var(--q-muted); }
.sb-pal-none { padding: 12px 10px; font-size: 12px; }
.sb-pal-row { display: flex; align-items: center; gap: 12px; width: 100%; height: 36px;
              padding: 0 10px; border: 0; border-radius: 7px; background: none;
              color: var(--q-emph); font: inherit; text-align: left; cursor: pointer; }
.sb-pal-row > .q-icon { font-size: 18px; color: var(--q-muted); }
.sb-pal-row .sb-dot { margin: 0 5px; }
.sb-pal-text { flex: 1 1 auto; min-width: 0; white-space: nowrap; overflow: hidden;
               text-overflow: ellipsis; }
.sb-pal-text.sb-mono { font-size: 13px; }
.sb-pal-entry .sb-pal-text { color: var(--q-body); }
.sb-pal-done .sb-pal-text { color: var(--q-muted); }
.sb-pal-meta, .sb-pal-kind, .sb-pal-id, .sb-pal-store {
  flex: none; white-space: nowrap; font-family: var(--mono); font-size: 12px; color: var(--q-muted); }
.sb-pal-store { display: inline-flex; align-items: center; gap: 4px; }
.sb-pal-store .q-icon { font-size: 15px; }
.sb-pal-kind { color: var(--kind); }
.sb-pal-notable { color: var(--q-notable); }
.sb-pal-good { color: var(--q-good); }
.sb-pal-on { background: var(--q-border); }
.sb-pal-on > .q-icon { color: var(--q-primary); }
/* muted reads 3.4:1 on the pick's fill, body 5.65: its small words step up */
.sb-pal-on .sb-pal-meta:not(.sb-pal-notable), .sb-pal-on .sb-pal-id, .sb-pal-on .sb-pal-store,
.sb-pal-on.sb-pal-done .sb-pal-text { color: var(--q-body); }
.sb-pal-foot { display: flex; flex-wrap: wrap; gap: 16px; padding: 10px 18px;
               border-top: 1px solid var(--q-border); font-family: var(--mono); font-size: 12px;
               color: var(--q-muted); white-space: nowrap; }

/* NiceGUI's "connection lost" popup (shown while `serve` restarts): black,
   sans-serif and an emoji; the panel, the mono stack and a notable line here */
.nicegui-error-popup { background: var(--q-panel) !important; color: var(--q-body);
                       border-color: var(--q-border) !important; font-family: var(--mono);
                       font-size: 12px; padding: 1em 1.5em !important; }
.nicegui-error-popup > span:first-child { color: var(--q-notable); }
.nicegui-error-popup > span:first-child::before { content: none !important; }

/* markdown bodies sit inside a note row; keep them from inheriting page margins */
.sb-note .nicegui-markdown { color: var(--q-emph); font-size: 14.5px; line-height: 1.55; }
.sb-note .nicegui-markdown > *:first-child { margin-top: 0; }
.sb-note .nicegui-markdown > *:last-child  { margin-bottom: 0; }
.sb-note code { font-family: var(--mono); font-size: 12.5px; padding: 1px 5px;
                border-radius: 4px; background: var(--q-raise); }
.sb-note pre code { padding: 0; background: none; }
/* body links (a cited note id is one) took the browser's default blue */
.sb-note .nicegui-markdown a { color: var(--q-primary); text-decoration: underline;
                               text-underline-offset: 2px; }
/* A note is a paragraph, not a document. A real <h1> in a list of eighty rows
   dominates the board, and markdown eats a line-leading `#tag` into one -- the
   harvest strips those now, but a deliberate heading still has to sit down. */
.sb-note .nicegui-markdown h1,
.sb-note .nicegui-markdown h2,
.sb-note .nicegui-markdown h3,
.sb-note .nicegui-markdown h4,
.sb-note .nicegui-markdown h5,
.sb-note .nicegui-markdown h6 { font-size: 14px; font-weight: 600; margin: 4px 0 2px;
                                color: var(--q-emph); line-height: 1.3; }

@media (min-width: @WIDE@px) { .sb-narrow { display: none; } }
/* with the sidebar hidden the bar also names the writer, and the menu button
   is the way back: the buttons give up their words and the crumbs their
   parents, which left the title 49px at 601 (2026-10-01) */
@media (max-width: @NARROW@px) {
  .sb-btn-word, .sb-crumbs > :not(.sb-here) { display: none; }
  .sb-topbar { column-gap: 8px; }
}
.sb-commit .q-btn__content, .sb-push .q-btn__content, .sb-new .q-btn__content,
.sb-stale .q-btn__content { flex-wrap: nowrap; white-space: nowrap; gap: 6px; }
/* A Material glyph draws inside its 24px box: `add` 5px in from the left,
   `save`, `archive` and `article` 3px, `code` and `playlist_add` 2px.
   Beside a label, a button read 2 to 4px heavier on the left (measured
   2026-10-13). `on-left` is the icon of a button given a label. New's word
   goes on a narrow screen, and its icon alone is centred already. */
.sb-commit .q-icon, .q-btn .q-icon.on-left { margin-left: -2px; }
.sb-stale .q-icon { margin-left: -3px; }   /* `refresh`, beside a count: 9px a side */
.sb-undo-gone { opacity: .45; }
@media (min-width: @WIDE@px) { .sb-new .q-icon { margin-left: -4px; } }
@media (max-width: 600px) {
  /* a phone's top bar: the title alone says where you are, and there is
     no key to press `/` with */
  .sb-search .sb-chip, .sb-who-top .sb-avatar { display: none; }
  .sb-main { padding: 4px 16px 56px; }
  /* NiceGUI's own 16px under .sb-main's put a card 32px in, past the top
     bar's 16, and gave its words 277 of 375px (the GUI review, 2026-11-07) */
  .nicegui-content { padding: 0; }
  /* two lines: where you are and who writes, then the buttons and the
     search. On one, the title got 30px at 390 and the search 0 (2026-10-01).
     The ::after is a full-width item: it ends the first line. */
  .sb-topbar { flex-wrap: wrap !important; row-gap: 0; padding: 8px 16px; }
  .sb-topbar > .q-space { display: none; }
  .sb-topbar > .sb-crumbs { order: 1; flex: 1 1 0; }
  .sb-topbar > .sb-who-top { order: 2; }
  .sb-topbar::after { content: ""; order: 3; flex-basis: 100%; margin-top: 8px; }
  .sb-topbar > .sb-new { order: 4; }
  .sb-topbar > .sb-stale, .sb-topbar > .sb-undo, .sb-topbar > .sb-commit,
  .sb-topbar > .sb-discard, .sb-topbar > .sb-push { order: 5; }
  .sb-topbar > .sb-search { order: 6; flex: 1; min-width: 0; max-width: none; }
  /* the public demo's banner, a line of its own: first, it left the title
     37px at 390 (a reviewer, 2026-10-22) */
  .sb-topbar > .sb-demo { order: 7; flex-basis: 100%; margin-top: 6px; }
  .sb-palette { margin-top: 8px; max-height: calc(100vh - 16px); }
}
""".replace("@WIDE@", str(NARROW + 1)).replace("@NARROW@", str(NARROW)).replace("@TRAILW@", str(_TRAIL_W)) \
   .replace("@TRAIL@", _TRAIL).replace("@RUN@", str(_RUN))
# A kind's `list` colour, for its chip and its row's corner; a kind the store
# declares shares one. A variable, so a row's class does not tint its text.
DARK_CSS += "".join(f".sb-kind-{k} {{ --kind: {c}; }}\n"
                    for k, c in {**T.KIND, "own": T.OWN_KIND}.items())
DARK_CSS += '.sb-chip[class*="sb-kind-"] { color: var(--kind); }\n'


class _Code(Style):
    """Fenced code, in an entry or a file read in the viewer, in Mocha's
    hues, where NiceGUI served pygments' github-dark (the user, 2026-10-16:
    "palette code"). Comments and punctuation take `body`: `muted` reads
    4.44:1 on a block's ground and `dim` 3.36:1."""
    styles = {
        # The root: every token gets a rule, or github-dark's stood for those
        # unnamed here (a name, a literal, a prompt).
        Token: T.TEXT,
        Comment: f"italic {T.BODY}", Punctuation: T.BODY, Generic.Output: T.BODY,
        Keyword: _M["mauve"], Keyword.Constant: _M["peach"], Keyword.Type: _M["yellow"],
        Operator: _M["sky"], Operator.Word: _M["mauve"],
        Name.Builtin: _M["red"], Name.Function: _M["blue"], Name.Class: _M["yellow"],
        Name.Decorator: _M["sky"], Name.Exception: _M["maroon"], Name.Namespace: _M["yellow"],
        Name.Constant: _M["peach"], Name.Attribute: _M["blue"], Name.Tag: _M["mauve"],
        Name.Variable: _M["flamingo"], Name.Label: _M["sapphire"],
        String: _M["green"], String.Escape: _M["pink"], String.Regex: _M["pink"],
        String.Interpol: _M["pink"], Number: _M["peach"],
        Generic.Heading: f"bold {_M['blue']}", Generic.Subheading: _M["blue"],
        Generic.Deleted: _M["red"], Generic.Inserted: _M["green"], Generic.Error: _M["red"],
        Generic.Emph: "italic", Generic.Strong: "bold", Error: _M["red"],
    }


# `body.`: NiceGUI's own `.body--dark .codehilite` sheet loads after this
# one, so an equal selector lost to it.
DARK_CSS += "\n".join(HtmlFormatter(style=_Code)
                      .get_token_style_defs("body.body--dark .codehilite")) + "\n"
# A diff's lines take the washes an earlier version's blocks do, in place of
# github-dark's dark red and green.
DARK_CSS += """
body.body--dark .codehilite .gd { background: color-mix(in srgb, var(--q-bad) 7%, transparent); }
body.body--dark .codehilite .gi { background: color-mix(in srgb, var(--q-good) 7%, transparent); }
"""


def kind_css(kinds) -> str:
    """The colours a store's [kinds] picks, one rule per kind on its own
    class: a page adds this after DARK_CSS, so it wins over the shared
    `sb-kind-own` and over a default kind's colour alike."""
    return "".join(f".sb-kind-{k} {{ --kind: {T.kind_hex(k, s)}; }}\n"
                   for k, s in kinds.items() if s.color)


def _contrast(a: str, b: str) -> float:
    """WCAG 2 contrast ratio of two #rrggbb colours."""
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def oklch(h: str) -> tuple[float, float, float]:
    """#rrggbb as OKLCH: lightness, chroma, hue in degrees (Björn Ottosson's OKLab)."""
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b))
    l = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    m = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    s = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    a = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s
    b_ = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s
    return (0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s, hypot(a, b_),
            degrees(atan2(b_, a)) % 360)


def _hex(L: float, C: float, H: float) -> str:
    a, b = C * cos(radians(H)), C * sin(radians(H))
    l, m, s = ((L + x * a + y * b) ** 3 for x, y in ((0.3963377774, 0.2158037573),
                                                     (-0.1055613458, -0.0638541728),
                                                     (-0.0894841775, -1.2914855480)))
    rgb = (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
           -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
           -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)
    enc = (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in rgb)
    return "#" + "".join(f"{round(min(1.0, max(0.0, c)) * 255):02x}" for c in enc)


def _toward(lo: str, hi: str, t: float) -> str:
    """hi's hue and chroma at a lightness a part t of the way from lo's to hi's.
    A mix in sRGB turned a grey-to-yellow ramp khaki and olive (the design
    critique, 2026-11-07); one in OKLCH that also mixed chroma kept the hue but
    left the low steps olive; and a hue path from blue-grey to yellow crosses red."""
    if t >= 1:
        return hi
    l0, (l1, c, h) = oklch(lo)[0], oklch(hi)
    return _hex(l0 + (l1 - l0) * t, c, h)


def _ramp(lo: str, hi: str, text: str, steps: int = 5) -> tuple[str, ...]:
    """Steps from lo to hi, from the first mix `text` reads on at 4.5:1."""
    t0 = next(i / 100 for i in range(101) if _contrast(_toward(lo, hi, i / 100), text) >= 4.5)
    return tuple(_toward(lo, hi, t0 + (1 - t0) * k / (steps - 1)) for k in range(steps))


# The map's tiles (the spec, 2026-10-29). A tile with nothing to show takes
# the surface colour and light text; the rest, steps toward a hue and dark
# text. A straight ramp from the surface colour passes a band where neither
# text colour reads at 4.5:1, so each ramp starts past it.
MAP_EMPTY = PALETTE.border
MAP_TEXT = PALETTE.bg_page
MAP_OPEN = _ramp(PALETTE.border_hi, PALETTE.notable, MAP_TEXT)
MAP_NEW = _ramp(PALETTE.border, PALETTE.good, MAP_TEXT)
# A board column's strip and an arc's bar mix toward green at the border's
# lightness, from the first step a card shows at 3:1 (WCAG 2, 1.4.11): a card
# is the lightest ground either sits on.
RAMP_T0 = next(i for i in range(101)
               if _contrast(_toward(PALETTE.border, PALETTE.good, i / 100), PALETTE.bg_panel) >= 3)
DARK_CSS += (f"body {{ --sb-ramp-lo: {_toward(PALETTE.border, PALETTE.good, 0)}; "
             f"--sb-ramp-t0: {RAMP_T0}%; }}\n")
