# Third-party notices

Yet One More Conference Room is Apache-2.0. The pieces below are shipped in this
tree under their own terms. Python packages in `requirements.txt` are
installed from their projects and are not copied into this repository.

## Roboto Condensed

- Files: `src/conference_engine/web/static/fonts/`
- Copyright: Google
- Licence: Apache-2.0 (`fonts/LICENSE.txt`)
- Use: offline UI face. The page does not load a font CDN.

## htmx

- File: `src/conference_engine/web/static/htmx.min.js`
- Project: htmx (Big Sky Software)
- Licence: BSD-2-Clause
- Use: partial page updates. Every form still has a plain `method` and
  `action`, so the room works when JavaScript is off.

## Design system kit (`yom-ds`)

- Files: `src/conference_engine/web/static/yom-ds/`
- Licence: Apache-2.0
- Provenance: `yom-ds.json` records the kit version and the upstream
  commit the copy was taken from (`yetonemore/yom-remote`).
- Use: colour schemes, type scale, density, and the appearance sheet.
  `tests/test_yom_ds.py` checks the copy against the manifest hashes
  and checks body-text contrast.

## Documentation examples

Host names such as `gateway.example.com` and `conference.example.com`,
and addresses in `203.0.113.0/24` and `198.51.100.0/24`, are
documentation ranges (RFC 2606 and RFC 5737). They are not live servers.
