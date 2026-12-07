"""BL-186 — the YOM design system adoption, guarded.

Three layers, cheapest first:

* **the pin** — ``static/yom-ds/`` is a *copy* of the kit
  (``yetonemore/yom-remote``, ``yom-themes/kit``). The hash manifest test always runs; where the kit
  source is checked out on this machine the copy is compared against it too,
  and skips with a reason where it is not.
* **the palette** — ``schemes.css`` is parsed and every scheme's body-text
  contrast is computed, so a scheme that cannot hold 4.5:1 fails here without
  needing a browser.
* **the markup** — the sheet's controls and labels, the load order in
  ``base.html`` (boot.js must run before first paint, i.e. before style.css's
  consumers), and the "no hard-coded colour, no px" discipline in style.css.

The browser layer — no horizontal overflow at 320 px, the sheet actually
repainting the page, boot.js restoring a saved look across a reload — lives in
``tests/headless/sweep_appearance.py`` and runs here only when ``CC_PLAYWRIGHT_PY``
points at an interpreter that already has Playwright.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WEB = REPO / "src" / "conference_engine" / "web"
KIT = WEB / "static" / "yom-ds"
STYLE = WEB / "static" / "style.css"
BASE = WEB / "templates" / "base.html"

# Optional live kit. Set YOM_DS_SYNC to a yom-themes/kit directory when you
# want this copy compared with an upstream checkout. Otherwise the hash
# manifest is the pin.
KIT_DIR_CANDIDATES = [
    Path(os.environ["YOM_DS_SYNC"]) if os.environ.get("YOM_DS_SYNC") else Path("yom-themes-kit-not-configured"),
]

# The files kit v2 ships. The tool loads schemes.css, yom-ds.css and boot.js
# (plus appearance.js through the sheet); the rest are pinned for the catalogue
# / theme-engine adoption and stay inert until then. grain.png is referenced by
# yom-ds.css's decorative overlay, so it must sit next to it.
KIT_FILES = {
    "schemes.css", "yom-ds.css", "appearance.js", "boot.js",
    "app.css", "catalogue.css", "appearance.global.js", "icons.svg", "grain.png",
}

# Playwright is not a dependency of this project. Point CC_PLAYWRIGHT_PY at
# an interpreter that already has it when you want the browser sweep.
PLAYWRIGHT_PY = (
    Path(os.environ["CC_PLAYWRIGHT_PY"])
    if os.environ.get("CC_PLAYWRIGHT_PY")
    else Path("playwright-interpreter-not-configured")
)


def _kit_source() -> Path | None:
    for p in KIT_DIR_CANDIDATES:
        if (p / "schemes.css").is_file():
            return p
    return None


def _css_declarations(css: str) -> str:
    """The CSS with comments stripped, so tests judge code, not prose."""
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _schemes() -> dict[str, dict[str, str]]:
    """Parse schemes.css into {scheme: {token: value}} with :root as the base.

    Kit v2 wraps the palettes in @layer yom-scheme, so match each scheme's own
    selector instead of pairing arbitrary braces — a generic selector/body
    split would swallow the first scheme into the layer's opening brace.
    """
    css = _css_declarations((KIT / "schemes.css").read_text(encoding="utf-8"))
    out: dict[str, dict[str, str]] = {}
    for name, body in re.findall(r'data-scheme="([a-z-]+)"[^{}]*\{([^}]*)\}', css):
        decls = dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", body))
        out.setdefault(name, {}).update(decls)
    return out


def _resolve(palette: dict[str, str], token: str) -> str | None:
    seen: set[str] = set()
    value = palette.get("--" + token)
    while value is not None:
        m = re.match(r"\s*var\((--[a-z0-9-]+)\)\s*$", value)
        if not m or m.group(1) in seen:
            break
        seen.add(m.group(1))
        value = palette.get(m.group(1))
    return value.strip() if value else None


def _lum(rgb: tuple[float, float, float]) -> float:
    def lin(c: float) -> float:
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = rgb
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _hex(value: str) -> tuple[float, float, float] | None:
    m = re.fullmatch(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})", value.strip())
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:  # the schemes use #fff / #000 shorthand
        h = "".join(c * 2 for c in h)
    return (float(int(h[0:2], 16)), float(int(h[2:4], 16)), float(int(h[4:6], 16)))


def contrast(fg: str, bg: str) -> float | None:
    a, b = _hex(fg), _hex(bg)
    if a is None or b is None:
        return None
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


@pytest.fixture(scope="module")
def palettes() -> dict[str, dict[str, str]]:
    base = _schemes()["dark"]
    return {name: {**base, **own} for name, own in _schemes().items()}


@pytest.fixture(scope="module")
def base_text() -> str:
    return BASE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css_decls() -> str:
    return _css_declarations(STYLE.read_text(encoding="utf-8"))


# --- the pin ---------------------------------------------------------------


class TestKitPin:
    def test_copy_matches_manifest_hashes(self):
        """Always runs: the pinned copy is exactly what yom-ds.json names."""
        manifest = json.loads((KIT / "yom-ds.json").read_text(encoding="utf-8"))
        assert set(manifest["files"]) == KIT_FILES
        for name, want in manifest["files"].items():
            got = hashlib.sha256((KIT / name).read_bytes()).hexdigest()
            assert got == want, f"{name} drifted from kit v{manifest['kit_version']}"

    def test_copy_matches_the_live_kit_where_checked_out(self):
        source = _kit_source()
        if source is None:
            pytest.skip(
                "the YOM design system source is not checked out on this machine "
                "(set YOM_DS_SYNC to a yom-themes/kit directory); "
                "the hash test above still guards the copy"
            )
        for name in sorted(KIT_FILES):
            got = hashlib.sha256((KIT / name).read_bytes()).hexdigest()
            want = hashlib.sha256((source / name).read_bytes()).hexdigest()
            assert got == want, f"{name} is behind the live kit in {source}"


# --- the palette -----------------------------------------------------------


class TestSchemeContrast:
    """Body text must clear 4.5:1 on every surface a page puts it on, in all
    14 schemes. Computed here so a bad palette fails without a browser; the
    headless sweep re-measures the same thing from live computed styles."""

    def test_all_fourteen_schemes_present(self, palettes):
        assert len(palettes) == 14

    @pytest.mark.parametrize("surface", ["bg", "surface", "surface2"])
    def test_body_text_contrast(self, palettes, surface):
        worst = (99.0, None)
        for name, pal in palettes.items():
            fg, bg = _resolve(pal, "text"), _resolve(pal, surface)
            ratio = contrast(fg, bg) if fg and bg else None
            assert ratio is not None, f"{name}: unresolvable --text/--{surface}"
            if ratio < worst[0]:
                worst = (ratio, name)
        assert worst[0] >= 4.5, f"--text on --{surface} is {worst[0]:.2f}:1 in {worst[1]}"

    def test_accent_text_on_accent(self, palettes):
        """Text on a filled primary button (--accent-text on --accent)."""
        for name, pal in palettes.items():
            fg, bg = _resolve(pal, "on-accent"), _resolve(pal, "accent")
            ratio = contrast(fg, bg) if fg and bg else None
            assert ratio is not None and ratio >= 4.5, f"{name}: {ratio}"


# --- the markup ------------------------------------------------------------


class TestBaseWiring:
    def test_kit_loads_ahead_of_the_tool_css(self):
        text = BASE.read_text(encoding="utf-8")
        order = [
            text.index("/static/yom-ds/schemes.css"),
            text.index("/static/yom-ds/yom-ds.css"),
            text.index("/static/yom-ds/boot.js"),
            text.index("/static/style.css"),
        ]
        assert order == sorted(order), "the kit must load before style.css"

    def test_boot_js_is_a_classic_script(self):
        """A deferred or module boot.js applies the saved look after first
        paint, which is exactly the flash it exists to prevent."""
        tag = re.search(r"<script[^>]*yom-ds/boot\.js[^>]*>", BASE.read_text(encoding="utf-8"))
        assert tag and "defer" not in tag.group(0) and "module" not in tag.group(0)

    def test_no_external_hosts(self):
        text = BASE.read_text(encoding="utf-8")
        assert "https://" not in text and "unpkg" not in text

    def test_token_gate_page_loads_the_kit_too(self):
        from conference_engine.web.app import _TOKEN_FORM
        for ref in ("yom-ds/schemes.css", "yom-ds/yom-ds.css", "yom-ds/boot.js"):
            assert ref in _TOKEN_FORM, f"the token page would render unthemed without {ref}"


class TestAppearanceSheetMarkup:
    def test_gear_button_opens_the_dialog(self, base_text):
        base = base_text
        assert 'id="btn-appearance"' in base
        assert 'aria-label="Appearance"' in base
        assert 'id="dlg-appearance"' in base

    def test_scheme_options_match_the_kit(self, base_text):
        base = base_text
        """Server-rendered so the picker works with JS off — and pinned to the
        kit's own list, so a renamed scheme cannot silently drop an option."""
        kit = (KIT / "appearance.js").read_text(encoding="utf-8")
        block = re.search(r"SCHEMES = \[(.*?)\];", kit, re.S).group(1)
        kit_schemes = re.findall(r"\['([a-z-]+)', '([^']+)'\]", block)
        set_block = re.search(r"\{%\s*set schemes = \[(.*?)\]\s*%\}", base, re.S)
        assert set_block, "base.html no longer declares the scheme list"
        rendered = re.findall(r"\('([a-z-]+)', '([^']+)'\)", set_block.group(1))
        assert rendered == kit_schemes
        # and the list is actually what the picker renders
        assert 'class="scheme-opt" data-scheme="{{ id }}"' in base

    def test_four_controls_present(self, base_text):
        base = base_text
        assert 'name="theme"' in base and ">Classic</option>" in base
        font = re.search(r'<input type="range" name="font"[^>]*>', base).group(0)
        assert 'min="14"' in font and 'max="22"' in font
        for density in ("compact", "default", "comfortable"):
            assert f'name="density" value="{density}"' in base

    def test_every_control_has_a_label(self, base_text):
        sheet = base_text[base_text.index('id="dlg-appearance"'):]
        for m in re.finditer(r"<(input|select)[^>]*>", sheet):
            tag = m.group(0)
            ident = re.search(r'id="([^"]+)"', tag)
            labelled = (
                re.search(r'aria-label="[^"]+"', tag)
                or (ident and f'for="{ident.group(1)}"' in sheet)
                # a radio/checkbox inside its own <label> is labelled by it
                or sheet.rfind("<label", 0, m.start()) > sheet.rfind("</label>", 0, m.start())
            )
            assert labelled, f"unlabelled control in the sheet: {tag}"


class TestStyleDiscipline:
    def test_no_hard_coded_colour(self, css_decls):
        css = css_decls
        """Not just hex: no rgb()/hsl() either. Every colour is a kit token."""
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", css)
        assert not re.search(r"\b(rgb|hsl)a?\(", css)

    def test_sizes_are_rem(self, css_decls):
        css = css_decls
        """The font-size control only scales what is expressed in rem."""
        assert not re.search(r"\d+(\.\d+)?px\b", css)

    def test_spacing_and_radii_come_from_the_kit(self, css_decls):
        css = css_decls
        for token in ("--gap", "--pad", "--row", "--tap",
                      "--radius-sm", "--radius", "--radius-lg"):
            assert f"var({token})" in css, f"{token} unused"

    def test_tool_keeps_its_dense_face_on_top_of_the_kit(self):
        css = STYLE.read_text(encoding="utf-8")
        assert "Roboto Condensed" in css and "fonts/RobotoCondensed" in css
        assert re.search(r"--font-dense\s*:.*var\(--font-ui\)", css)

    def test_no_private_palette(self, css_decls):
        css = css_decls
        """The tool may not define a colour; the scheme picker must be able to
        repaint every pixel of it."""
        assert not re.search(r"--[a-z0-9-]+\s*:\s*(#[0-9a-fA-F]{3,8}|\b(rgb|hsl)a?\()", css)


# --- the browser -----------------------------------------------------------

_SERVER_BOOT = """
import socket, sys
import uvicorn
from conference_engine.config import EngineConfig
from conference_engine.models import Expert
from conference_engine.web.app import create_app
tmp = sys.argv[1]
panel = [Expert(seat=i + 1, alias="expert-%d" % (i + 1), model="mock/test") for i in range(3)]
cfg = EngineConfig(panel=panel, provider_mode="mock", max_rounds=5, max_experts=5,
                   typical_experts=3, sessions_dir=tmp + "/sessions",
                   artifacts_dir=tmp + "/minutes", resource_log_dir=tmp + "/resources")
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
port = sock.getsockname()[1]
sock.close()
print(port, flush=True)
uvicorn.run(create_app(cfg, skip_auth=True), host="127.0.0.1", port=port, log_level="warning")
"""


def _playwright_ready() -> bool:
    if not PLAYWRIGHT_PY.is_file():
        return False
    probe = subprocess.run(
        [str(PLAYWRIGHT_PY), "-c", "import playwright.sync_api"],
        capture_output=True,
    )
    return probe.returncode == 0


@pytest.mark.skipif(
    not _playwright_ready(),
    reason=f"no Playwright interpreter at {PLAYWRIGHT_PY} (set CC_PLAYWRIGHT_PY); "
           "contrast is covered by the computed palette tests",
)
def test_headless_sweep(tmp_path):
    """The checks only a browser can make, bounded to keep the suite quick:
    all 14 schemes at the worst case (320 px, 22 px root font, comfortable
    density) on every page, plus the sheet wiring end-to-end."""
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    server = subprocess.Popen(
        [sys.executable, "-c", _SERVER_BOOT, str(tmp_path)],
        cwd=REPO, env=env, stdout=subprocess.PIPE, text=True,
    )
    try:
        port = server.stdout.readline().strip()
        assert port.isdigit(), "the sweep server never announced a port"
        r = subprocess.run(
            [str(PLAYWRIGHT_PY), str(REPO / "tests" / "headless" / "sweep_appearance.py"),
             f"http://127.0.0.1:{port}", "--widths", "320", "--fonts", "22",
             "--densities", "comfortable"],
            capture_output=True, text=True, timeout=600, cwd=REPO,
        )
        assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)
