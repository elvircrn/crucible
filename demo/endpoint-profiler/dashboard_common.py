"""Shared plumbing for the dashboard HTML pages (export, overlay, report index).

Every page is assembled by build_page() from the same shell: the token-themed
CSS, the vendored fonts, and page-specific styles, body, and scripts.  The
page scripts and styles live as real files under report_assets/ (chart-theme,
panel-chrome, the renderers), read at render time, so they are checkable as
JavaScript and CSS instead of Python string constants; both are minified on
the way into the page.  Plotly itself is never embedded: every page loads the
pinned CDN copy, so a report costs its own bytes and not a megabyte of
vendored bundle.

THEMES is the one place colors exist.  The chrome tokens and type stacks
mirror crucible-controller/ui's paper-and-ink theme (global.css);
fonts_tag() inlines the vendored Public Sans / Ioskeley Mono bundle (ASCII
subset) so pages viewed offline keep that face.  The series slots step Crucible's accent hues
into the categorical bands and clear the dataviz six-checks validator
against these exact surfaces in both modes (worst adjacent CVD Delta E 9.5
light / 8.4 dark, normal-vision 19.0 / 17.5, every slot at least 3:1 on its
surface).

Each consumer loads this module with importlib from its own directory, which
works both from the repository root and when the files are staged into a
ConfigMap.  In the ConfigMap the asset files are staged flat (keys cannot
carry directory separators), so report_asset() resolves both layouts.
"""

import gzip
import html
import json
import re
from pathlib import Path
from typing import Any

PLOTLY_CDN_TAG = '<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>'

FONTS_BUNDLE_NAME = "crucible-fonts.css.gz"

_PLOTLY_SCRIPT = re.compile(r"<script\b.*?</script\s*>", re.DOTALL | re.IGNORECASE)

# Light and dark carry the same eight hues; dark steps them for the dark
# surface.  Panels with more series than slots cycle the palette and lean on
# the legend and hover for identity.
THEMES = {
    "light": {
        "bg": "#edebe2",
        "surface": "#ffffff",
        "control": "#dddacd",
        "ink": "#100f0e",
        "ink2": "#464439",
        "muted": "#615f56",
        "grid": "#e5e1d4",
        "axis": "#c4c0b0",
        "hair": "#c4c0b0",
        "accent": "#1a4785",
        "hi": "#ffeda8",
        "font_body": "'Public Sans', system-ui, -apple-system, 'Helvetica Neue', Arial, sans-serif",
        "font_mono": "'Ioskeley Mono', ui-monospace, SFMono-Regular, Menlo, monospace",
        "series": ["#2153a0", "#c05a20", "#1087a6", "#9a6d00",
                   "#bb3f74", "#00663a", "#5c46c9", "#a51f26"],
    },
    "dark": {
        "bg": "#0a0a09",
        "surface": "#1c1c19",
        "control": "#040403",
        "ink": "#f5f3ea",
        "ink2": "#adaa9d",
        "muted": "#878477",
        "grid": "#2e2c27",
        "axis": "#3a3830",
        "hair": "#3a3830",
        "accent": "#83afe8",
        "hi": "#463d18",
        "font_body": "'Public Sans', system-ui, -apple-system, 'Helvetica Neue', Arial, sans-serif",
        "font_mono": "'Ioskeley Mono', ui-monospace, SFMono-Regular, Menlo, monospace",
        "series": ["#6194d8", "#d9742c", "#2aa5b0", "#b5862e",
                   "#d56a97", "#2b9460", "#8b7de3", "#dc6060"],
    },
}


def _theme_block(theme):
    roles = [
        ("bg", "--bg"), ("surface", "--surface"), ("control", "--control"),
        ("ink", "--ink"), ("ink2", "--ink-2"), ("muted", "--muted"),
        ("grid", "--grid"), ("axis", "--axis"), ("hair", "--hair"),
        ("accent", "--accent"), ("hi", "--hi"),
        ("font_body", "--font-body"), ("font_mono", "--font-mono"),
    ]
    lines = [f"  {css}: {theme[key]};" for key, css in roles]
    lines += [f"  --s{i + 1}: {hex_};" for i, hex_ in enumerate(theme["series"])]
    return "\n".join(lines)


def token_css():
    """CSS custom properties for the page shells, light root plus dark media."""
    return f""":root {{
  color-scheme: light;
{_theme_block(THEMES["light"])}
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    color-scheme: dark;
{_theme_block(THEMES["dark"])}
  }}
}}
"""
ASSET_DIR = "report_assets"


def report_asset(name):
    """Contents of one report_assets file, staged flat or in the source tree."""
    here = Path(__file__).resolve().parent
    for candidate in (here / ASSET_DIR / name, here / name):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise SystemExit(
        f"Missing report asset: {name} (looked in {here / ASSET_DIR} and {here})"
    )


def inline_script(*names):
    """One <script> tag concatenating the named report_assets files, minified.

    None of the assets may contain a literal `</script`, which would
    terminate the tag; the trace-viewer script keeps its closing tags split
    for exactly this reason.
    """
    return (
        "<script>\n"
        + "\n".join(minify_js(report_asset(name)) for name in names)
        + "\n</script>"
    )


def chart_script():
    """Theme island plus the shared chart JS, in dependency order.

    Plotly layouts cannot read CSS variables, so the THEMES values ship as
    the CHART_THEMES const the scripts read.
    """
    return data_island(CHART_THEMES=THEMES) + "\n" + inline_script("chart-theme.js")


def data_island(**payload: Any):
    """A <script> declaring page constants the asset scripts read.

    A "</" inside a value would close this script early, so each value's JSON
    escapes it; the island's own tags are left alone.
    """
    lines = []
    for name, value in payload.items():
        encoded = json.dumps(value).replace("</", "<\\/")
        lines.append(f"const {name} = {encoded};")
    return "<script>\n" + "\n".join(lines) + "\n</script>"


def build_page(title, *, head="", css="", body="", script=""):
    """Assemble the one page shell every report page draws from.

    `head` carries extra head elements (the Plotly tag), `css` page-specific
    rules appended to the shared tokens, `body` the page content, and
    `script` a trailing script block; pages whose scripts interleave with
    body content place them inside `body` and leave `script` empty.
    """
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
{head}{fonts_tag()}<style>
{minify_css(token_css() + css)}</style></head><body>
{body}
{script}</body></html>"""


def plotly_tag() -> str:
    """The Plotly <script> tag: the pinned CDN copy, never an embedded bundle."""
    return PLOTLY_CDN_TAG


def default_fonts_bundle():
    """Locate the vendored font bundle for this module's staging layout.

    Both layouts resolve: the benchmark ConfigMap stages the bundle side by
    side with this file, and the repository checkout keeps it under
    live-aiperf/ next to the Plotly bundle.
    """
    here = Path(__file__).resolve().parent
    for candidate in (here / FONTS_BUNDLE_NAME, here / "live-aiperf" / FONTS_BUNDLE_NAME):
        if candidate.is_file():
            return candidate
    return None


def fonts_tag(bundle_path=None) -> str:
    """<style> tag with the vendored Crucible @font-face rules.

    An unreadable or absent bundle leaves the theme's fallback font stacks in
    place, so pages only lose the Crucible face, never their layout.
    """
    bundle = Path(bundle_path) if bundle_path else default_fonts_bundle()
    if bundle is None:
        return ""
    try:
        css = gzip.decompress(bundle.read_bytes()).decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError):
        return ""
    return "<style>" + css + "</style>"


def strip_plotly(page: str) -> str:
    """Prepare a dashboard page for embedding in the report index.

    The page's Plotly <script> tag is removed so the page can borrow the
    index's single loaded copy, and the minimal parent-Plotly shim baked
    into pages from before stylesheet mirroring is swapped for the current
    one (see PARENT_PLOTLY_SHIM).

    Only the first script block is considered, and it is only removed when it
    is the Plotly tag (the CDN reference), so pages that never embedded
    Plotly pass through unchanged.
    """
    match = _PLOTLY_SCRIPT.search(page)
    if match and "cdn.plot.ly" in match.group(0):
        page = page[:match.start()] + page[match.end():]
    return _MINIMAL_PARENT_SHIM.sub(lambda _match: minify_js(PARENT_PLOTLY_SHIM), page)


# A page stripped by strip_plotly() borrows Plotly from the window that
# embedded it (the report index carries the single bundled copy).  Plotly
# registers its stylesheets on the document that evaluated the bundle — the
# embedding page — so a borrowed namespace would otherwise draw the modebar
# unstyled inside an iframe: an unpositioned toolbar whose icons fall back
# to a black fill and vanish on the dark panels.  The shim therefore mirrors
# every plotly.js-style-* rule block into this document after each draw.
PARENT_PLOTLY_SHIM = """if (!window.Plotly && window.parent && window.parent.Plotly) {
  const parentPlotly = window.parent.Plotly;
  const mirrorPlotlyStyles = () => {
    try {
      window.parent.document.querySelectorAll('style[id^="plotly.js-style-"]').forEach(block => {
        if (!block.sheet) return;
        const css = Array.from(block.sheet.cssRules, rule => rule.cssText).join('\\n');
        let mirror = document.getElementById(block.id);
        if (!mirror) {
          mirror = document.createElement('style');
          mirror.id = block.id;
          document.head.appendChild(mirror);
        }
        if (mirror.textContent !== css) mirror.textContent = css;
      });
    } catch (err) {
      // An unreachable parent document only costs the modebar styling.
    }
  };
  const mirrorAfterDraw = (draw) => (...args) => {
    const pending = draw.apply(parentPlotly, args);
    if (pending && typeof pending.then === 'function') {
      pending.then(mirrorPlotlyStyles, mirrorPlotlyStyles);
    }
    mirrorPlotlyStyles();
    return pending;
  };
  const wrapped = {};
  for (const name of ['newPlot', 'react']) {
    if (typeof parentPlotly[name] === 'function') wrapped[name] = mirrorAfterDraw(parentPlotly[name]);
  }
  // Copy the namespace instead of mutating the parent's: its own draws stay
  // untouched while this document's draws refresh the mirrored styles.
  window.Plotly = Object.assign({}, parentPlotly, wrapped);
  // Plotly's drag machinery listens for mousemove/mouseup on the bundle's
  // document — the parent's here.  Pointer events over this iframe land on
  // this document, so forward them until the button lifts.
  let forwardingDrag = false;
  const forwardPointer = (event) => {
    try {
      window.parent.document.dispatchEvent(new MouseEvent(event.type, {
        cancelable: true,
        clientX: event.clientX, clientY: event.clientY,
        button: event.button, buttons: event.buttons,
      }));
    } catch (err) {
      forwardingDrag = false;
    }
  };
  document.addEventListener('mousedown', (event) => {
    if (event.target.closest && event.target.closest('.js-plotly-plot')) forwardingDrag = true;
  }, true);
  document.addEventListener('mousemove', (event) => { if (forwardingDrag) forwardPointer(event); }, true);
  document.addEventListener('mouseup', (event) => {
    if (forwardingDrag) { forwardingDrag = false; forwardPointer(event); }
  }, true);
  mirrorPlotlyStyles();
}
"""

# The first shim only borrowed the parent's namespace verbatim; pages baked
# with it get the stylesheet-mirroring version swapped in when embedded.
_MINIMAL_PARENT_SHIM = re.compile(
    r"if \(!window\.Plotly && window\.parent && window\.parent\.Plotly\) \{\s*"
    r"window\.Plotly = window\.parent\.Plotly;\s*\}"
)


def parent_shim_tag():
    """The parent-Plotly shim as a standalone script tag."""
    return "<script>\n" + minify_js(PARENT_PLOTLY_SHIM) + "</script>"


def minify_css(css: str) -> str:
    """Drop comments and stray whitespace from CSS.

    Whitespace stays around every operator it matters to (`+` in calc(),
    the `~` and `+` combinators); only runs collapse and the space next to
    structural punctuation goes.
    """
    css = re.sub(r"/\*.*?\*/", " ", css, flags=re.DOTALL)
    css = re.sub(r"\s+", " ", css)
    return css.replace(" {", "{").replace("{ ", "{").replace(" }", "}") \
              .replace("; ", ";").replace(" ;", ";").replace(" ,", ",") \
              .replace(", ", ",").replace(" :", ":").strip()


# A `/` starts a regex literal after these characters or the keywords below,
# and is division anywhere else.
_REGEX_AFTER = set("(,=:[!&|?{};+-*%~^<>")
_REGEX_KEYWORDS = {
    "return", "typeof", "instanceof", "in", "of", "new", "delete", "void",
    "throw", "case", "do", "else", "yield", "await",
}


def _scan_string(source: str, i: int, quote: str) -> int:
    """Index after the string literal starting at `source[i] == quote`."""
    j = i + 1
    while j < len(source):
        if source[j] == "\\":
            j += 2
        elif source[j] == quote:
            return j + 1
        elif source[j] == "\n":
            break
        else:
            j += 1
    return min(j + 1, len(source))


def _scan_regex(source: str, i: int) -> int:
    """Index after the regex literal starting at `source[i] == '/'`."""
    j = i + 1
    in_class = False
    while j < len(source):
        if source[j] == "\\":
            j += 2
            continue
        if source[j] == "[":
            in_class = True
        elif source[j] == "]":
            in_class = False
        elif source[j] == "/" and not in_class:
            j += 1
            break
        elif source[j] == "\n":
            break
        j += 1
    while j < len(source) and (source[j].isalnum() or source[j] == "_$"):
        j += 1
    return j


def _scan_interp(source: str, i: int) -> int:
    """Index after the `}` closing the `${` whose body starts at `i`."""
    depth = 1
    j = i
    while j < len(source) and depth:
        ch = source[j]
        nxt = source[j + 1] if j + 1 < len(source) else ""
        if ch == "'" or ch == '"':
            j = _scan_string(source, j, ch)
            continue
        if ch == "`":
            j = _scan_template(source, j)
            continue
        if ch == "/" and nxt == "/":
            j = source.find("\n", j)
            j = len(source) if j < 0 else j
            continue
        if ch == "/" and nxt == "*":
            end = source.find("*/", j + 2)
            j = len(source) if end < 0 else end + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return j


def _scan_template(source: str, i: int) -> int:
    """Index after the template literal starting at `source[i] == '`'`."""
    j = i + 1
    while j < len(source):
        if source[j] == "\\":
            j += 2
            continue
        if source[j] == "`":
            return j + 1
        if source[j] == "$" and j + 1 < len(source) and source[j + 1] == "{":
            j = _scan_interp(source, j + 2)
            continue
        j += 1
    return j


def minify_js(source: str) -> str:
    """Drop comments, indentation and blank lines from inline JavaScript.

    Strings, template literals (including `${}` interpolation) and regex
    literals are scanned and copied verbatim so a comment marker inside one
    survives; lines are never joined, so automatic semicolon insertion cannot
    change meaning.
    """
    out = []
    i, n = 0, len(source)
    prev = ""       # last significant character emitted
    prev_word = ""  # the identifier or keyword ending at prev, for regex detection
    at_line_start = True
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            # An empty regex literal is invalid, so `//` is always a comment.
            i = source.find("\n", i)
            i = n if i < 0 else i
            continue
        if ch == "/" and nxt == "*":
            end = source.find("*/", i + 2)
            end = n if end < 0 else end + 2
            if "\n" in source[i:end]:
                out.append("\n")
                at_line_start = True
            i = end
            continue
        if ch == "\n":
            out.append(ch)
            at_line_start = True
            i += 1
            continue
        if at_line_start and ch in " \t":
            i += 1
            continue
        at_line_start = False
        if ch in "'\"":
            j = _scan_string(source, i, ch)
            out.append(source[i:j])
            prev, prev_word, i = ch, "", j
            continue
        if ch == "`":
            j = _scan_template(source, i)
            out.append(source[i:j])
            prev, prev_word, i = ch, "", j
            continue
        if ch == "/" and _starts_regex(prev, prev_word):
            j = _scan_regex(source, i)
            out.append(source[i:j])
            prev, prev_word, i = "/", "", j
            continue
        if ch.isalnum() or ch in "_$":
            prev_word = prev_word + ch if prev_word and (prev.isalnum() or prev in "_$") else ch
        elif not ch.isspace():
            prev_word = ""
        if not ch.isspace():
            prev = ch
        out.append(ch)
        i += 1
    return re.sub(r"\n{2,}", "\n", "".join(out)).strip()


def _starts_regex(prev: str, prev_word: str) -> bool:
    """Whether a `/` here starts a regex literal rather than a division."""
    if prev == "" or prev in _REGEX_AFTER:
        return True
    return prev_word in _REGEX_KEYWORDS
