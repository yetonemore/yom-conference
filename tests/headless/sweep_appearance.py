#!/usr/bin/env python3
"""Headless sweep for the YOM design system adoption (BL-186).

Run it with an interpreter that has Playwright installed. This project's
runtime does not depend on Playwright:

    python tests/headless/sweep_appearance.py http://127.0.0.1:PORT

The server is started by the caller (tests/test_yom_ds.py does it, or run
`conference serve` yourself). Nothing here writes to the repo except the report
and the screenshots you ask for.

What it checks, for every scheme x font x density x viewport width:

* **no horizontal overflow** — `scrollWidth <= clientWidth` on the document;
* **body text contrast >= 4.5:1** — measured from the *live* computed styles,
  so a broken token chain (style.css referencing a name schemes.css does not
  define) fails here even when parsing the CSS would look fine;
* **the Appearance sheet actually drives the kit** — the gear opens the dialog,
  picking a swatch lands `data-scheme` on `<html>` and in `yom-appearance`
  storage, the font slider moves the root font size, and a reload keeps the
  choice (boot.js).

Exit code 1 if any check failed; the JSON report says which.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

SCHEMES = [
    "dark", "light", "dracula", "nord", "solarized", "phosphor", "amber",
    "xt", "gruvbox", "catppuccin", "tokyo-night", "monokai", "one-dark",
    "rose-pine",
]

MEASURE_JS = """
() => {
  const de = document.documentElement;
  // Inline text (.meta, a badge in a card) has no background of its own; walk
  // up to the nearest opaque one, or the ratio is meaningless.
  const bgOf = (el) => {
    let n = el;
    while (n && n.parentElement) {
      const c = getComputedStyle(n).backgroundColor;
      if (c && c !== 'transparent' && !c.endsWith(', 0)')) return c;
      n = n.parentElement;
    }
    return getComputedStyle(document.body).backgroundColor;
  };
  const pick = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const cs = getComputedStyle(el);
    return { color: cs.color, background: bgOf(el), fontSize: cs.fontSize };
  };
  return {
    scrollWidth: de.scrollWidth,
    clientWidth: de.clientWidth,
    bodyScrollWidth: document.body.scrollWidth,
    scheme: de.dataset.scheme || '',
    density: de.dataset.density || '',
    rootFont: getComputedStyle(de).fontSize,
    samples: {
      body: pick('body'),
      card: pick('.card'),
      take: pick('.take-content'),
      meta: pick('.card .meta, .meta'),
      badge: pick('.badge'),
    },
  };
}
"""


def _channels(rgb: str):
    """'rgb(15, 17, 23)' / 'rgba(15, 17, 23, 0.5)' -> (r, g, b, a)."""
    m = re.findall(r"[-\d.]+", rgb)
    if len(m) < 3:
        return None
    r, g, b = (float(x) for x in m[:3])
    a = float(m[3]) if len(m) > 3 else 1.0
    return r, g, b, a


def _lum(rgb: str) -> float | None:
    ch = _channels(rgb)
    if ch is None:
        return None
    r, g, b, a = ch
    if a < 1.0:
        return None  # translucent: the real ratio depends on what is behind it
    def lin(c: float) -> float:
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(fg: str, bg: str) -> float | None:
    a, b = _lum(fg), _lum(bg)
    if a is None or b is None:
        return None
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _apply(page, scheme: str, font: int, density: str) -> None:
    """Set the look the way the kit's apply() does — no reload, so the sweep
    stays fast. The reload path is covered separately by the sheet check."""
    page.evaluate(
        """([s, f, d]) => {
             const r = document.documentElement;
             r.dataset.uiTheme = 'classic';
             r.dataset.scheme = s;
             r.dataset.density = d;
             r.style.fontSize = f + 'px';
           }""",
        [scheme, font, density],
    )


def _seed_session(request, base: str) -> str | None:
    """Create a session with one round of mock takes, so the sweep sees the
    curation screen — the densest page in the tool."""
    resp = request.post(
        base + "/sessions",
        form={"prompt": "YOM design sweep probe", "anonymity": "on", "chair_seat": ""},
    )
    if not resp.ok:
        return None
    url = resp.url
    request.post(url + "/round")
    return url


def check_sheet(page, base: str, report: dict) -> None:
    """The wiring only a browser can prove: gear -> dialog -> live repaint ->
    storage -> survives a reload."""
    problems = report["sheet"]
    page.goto(base + "/", wait_until="load")
    page.evaluate("localStorage.clear()")
    page.reload(wait_until="load")

    page.click("#btn-appearance")
    if not page.is_visible("#dlg-appearance"):
        problems.append("the gear did not open the Appearance dialog")
        return

    options = page.locator(".scheme-opt")
    if options.count() != len(SCHEMES):
        problems.append(f"{options.count()} scheme swatches, expected {len(SCHEMES)}")
    unlabelled = page.evaluate(
        """() => [...document.querySelectorAll('#appearance-form input, #appearance-form select')]
                 .filter(el => !el.closest('label') && !el.getAttribute('aria-label')
                          && !document.querySelector(`label[for='${el.id}']`))
                 .map(el => el.name || el.id)"""
    )
    if unlabelled:
        problems.append(f"controls with no label: {unlabelled}")

    page.click('.scheme-opt[data-scheme="nord"]')
    if page.evaluate("document.documentElement.dataset.scheme") != "nord":
        problems.append("picking Nord did not set data-scheme on <html>")
    stored = page.evaluate("localStorage.getItem('yom-appearance')") or ""
    if '"scheme":"nord"' not in stored.replace(" ", ""):
        problems.append(f"the choice did not reach yom-appearance storage: {stored}")
    if page.evaluate("localStorage.getItem('yom-last-machine')") not in (None, ""):
        problems.append("wrote a per-machine override; Conference follows the global default")

    page.eval_on_selector(
        "#appearance-font",
        "el => { el.value = '22'; el.dispatchEvent(new Event('input', {bubbles: true})); }",
    )
    if page.evaluate("document.documentElement.style.fontSize") != "22px":
        problems.append("the font slider did not move the root font size")
    if page.locator("#font-out").inner_text().strip() != "22 px":
        problems.append("the font size output did not follow the slider")

    page.click('input[name="density"][value="compact"]')
    if page.evaluate("document.documentElement.dataset.density") != "compact":
        problems.append("density did not reach <html>")

    page.click('#dlg-appearance button[type="submit"]')
    page.wait_for_selector("#dlg-appearance", state="hidden")
    page.reload(wait_until="load")
    if page.evaluate("document.documentElement.dataset.scheme") != "nord":
        problems.append("boot.js did not restore the saved scheme after a reload")
    if page.evaluate("getComputedStyle(document.documentElement).fontSize") != "22px":
        problems.append("boot.js did not restore the saved font size after a reload")


def run(base: str, widths, fonts, densities, shots: Path | None, shot_schemes,
        shot_pages=()) -> dict:
    report: dict = {
        "base": base,
        "sheet": [],
        "overflow": [],
        "contrast": [],
        "warnings": [],
        "min": {},
        "shots": [],
        "pages": {},
    }
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": widths[0], "height": 900})
        page = ctx.new_page()

        check_sheet(page, base, report)

        session_url = _seed_session(page.request, base)
        pages = {"home": base + "/", "new": base + "/sessions/new"}
        if session_url:
            pages["session"] = session_url
        else:
            report["warnings"].append("could not create a session; swept / and /sessions/new only")
        report["pages"] = list(pages)

        for width in widths:
            page.set_viewport_size({"width": width, "height": 900})
            for name, url in pages.items():
                page.goto(url, wait_until="load")
                for scheme in SCHEMES:
                    for font in fonts:
                        for density in densities:
                            _apply(page, scheme, font, density)
                            m = page.evaluate(MEASURE_JS)
                            where = f"{name}@{width}px/{scheme}/{font}px/{density}"
                            if m["scrollWidth"] > m["clientWidth"] or m["bodyScrollWidth"] > m["clientWidth"]:
                                report["overflow"].append(
                                    f"{where}: scrollWidth {max(m['scrollWidth'], m['bodyScrollWidth'])}"
                                    f" > clientWidth {m['clientWidth']}"
                                )
                            for key in ("body", "card", "take", "badge", "meta"):
                                s = m["samples"].get(key)
                                if not s:
                                    continue
                                r = contrast(s["color"], s["background"])
                                if r is None:
                                    report["warnings"].append(f"{where}/{key}: unmeasurable background {s['background']}")
                                    continue
                                report["min"][key] = min(report["min"].get(key, 99.0), round(r, 2))
                                if r < 4.5:
                                    report["contrast"].append(f"{where}/{key}: {r:.2f}:1")
                    if shots and scheme in shot_schemes and (not shot_pages or name in shot_pages):
                        _apply(page, scheme, 16, "default")
                        path = shots / f"{scheme}-{name}-{width}.png"
                        page.screenshot(path=str(path), full_page=True)
                        report["shots"].append(str(path))

        browser.close()
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("base_url")
    ap.add_argument("--out", default="", help="write the JSON report here")
    ap.add_argument("--shots", default="", help="directory for screenshots")
    ap.add_argument("--shot-schemes", default="dark,light,phosphor")
    ap.add_argument("--shot-pages", default="",
                    help='comma-separated page keys to capture (home, new, session); empty = all')
    ap.add_argument("--widths", default="320,1280")
    ap.add_argument("--fonts", default="14,22")
    ap.add_argument("--densities", default="compact,comfortable")
    a = ap.parse_args()

    widths = [int(x) for x in a.widths.split(",") if x]
    fonts = [int(x) for x in a.fonts.split(",") if x]
    densities = [x for x in a.densities.split(",") if x]
    shots = Path(a.shots) if a.shots else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)

    report = run(
        a.base_url.rstrip("/"), widths, fonts, densities, shots,
        [s.strip() for s in a.shot_schemes.split(",") if s.strip()],
        [s.strip() for s in a.shot_pages.split(",") if s.strip()],
    )
    text = json.dumps(report, indent=1)
    if a.out:
        Path(a.out).write_text(text + "\n", encoding="utf-8")
    print(text)

    failed = bool(report["sheet"] or report["overflow"] or report["contrast"])
    print(
        f"\nsweep: {'FAIL' if failed else 'ok'}"
        f" | sheet {len(report['sheet'])}"
        f" | overflow {len(report['overflow'])}"
        f" | contrast {len(report['contrast'])}"
        f" | warnings {len(report['warnings'])}"
        f" | min {report['min']}",
        file=sys.stderr,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
