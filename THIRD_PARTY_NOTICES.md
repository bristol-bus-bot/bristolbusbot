# Third-party notices

Code, fonts and data this project incorporates or adapts. Data-source
attribution required by the Open Government Licence is in
`ATTRIBUTION.md`; this file covers the code and asset licences.

## Adapted code

### bustimes.org TransXChange parser

`pipeline/txc_parser.py` is adapted from the TransXChange parser in
bustimes.org:
https://github.com/bustimes/bustimes.org

Upstream is licensed under the Mozilla Public License 2.0 (MPL-2.0):
https://www.mozilla.org/en-US/MPL/2.0/

Local modifications replace the Django/GEOS dependencies with local
equivalents. That file remains MPL-2.0-covered and carries the standard MPL
notice and SPDX identifier. The rest of the project's original
code is covered by the root AGPL-3.0-only licence.

## Vendored libraries

### Leaflet 1.9.4

`site/static/vendor/leaflet-1.9.4/`: © Volodymyr Agafonkin and
contributors, BSD 2-Clause licence. The licence text is retained
alongside the vendored files.

### MapLibre GL JS 6.6.0

`site/static/vendor/maplibre-gl-6.6.0/` contains the production ES module,
shared module, module worker and CSS from the official npm package.
BSD 3-Clause licence; the complete upstream licence and bundled dependency
notices are retained in `LICENSE.txt`.

### MapLibre GL Leaflet bridge 0.1.4

`site/static/vendor/maplibre-gl-leaflet-0.1.4/` contains the upstream browser
bridge from `@maplibre/maplibre-gl-leaflet`. ISC licence, retained in `LICENSE`.

## Fonts

### Google Sans Flex, Google Sans Code and Bitcount Grid Double

Self-hosted variable WOFF2 subsets in `site/static/fonts/`, plus matching
decompressed TTF copies in `social/fonts/`. All three fonts are licensed under
the SIL Open Font License 1.1; copyright notices and the full licence text are
in `site/static/fonts/LICENSES.txt`.

### Overpass and JetBrains Mono

Self-hosted Latin WOFF2 subsets in `audit-site/fonts/` (published to
`weca-bus-audit/docs/fonts/`). Both fonts are licensed under the SIL Open Font
License 1.1 (Overpass copyright Red Hat, JetBrains Mono copyright JetBrains).

## Data used by the code

Full attributions in `ATTRIBUTION.md`; in summary:

- **BODS** (Department for Transport): timetables, real-time vehicle
  locations and disruptions. Open Government Licence v3.0.
- **Traveline National Dataset (TNDS)**: supplementary timetables. OGL.
- **NaPTAN**: bus stop locations and codes. OGL v3.0.
- **OpenStreetMap contributors**: depot boundary polygons in
  `site/app/data/depot_boundaries.geojson` (with maintainer adjustments).
  Licensed under ODbL 1.0.
- **Bristol City Council, Bristol Bus Stops**: local stop-name, street,
  locality and authority enrichment. Open Government Licence.
- **ONS Open Geography Portal**: unitary-authority boundaries (fetched by
  `pipeline/download_weca_boundary.py`) and electoral ward boundaries (fetched
  by `pipeline/geocode_stops.py` and `deploy/locality_candidate_stage.py`).
  OGL v3.0; contains OS data © Crown copyright and database right.
- **bustimes.org**: community-maintained fleet data (vehicle models,
  liveries, registrations), refreshed on a weekly schedule by
  `pipeline/update_fleet_data.py`, cached locally outside Git, and displayed
  with attribution and links back. The raw vehicle dataset is not
  redistributed in this repository.

## Services

- **CARTO** supplies vector map tiles, styles, sprites and label glyphs
  (with image tiles as a compatibility fallback) to visitors' browsers (the one
  intentional third-party browser dependency; see `site/README.md`).
- **Bluesky** ATProto API for `bot/` posting and account lookups, and public
  AppView API for post verification in `social/curation.py`. The live website
  reads recent bot posts from the bot's local loopback API rather than calling
  Bluesky directly.
- **OpenWeather** for weather context in bot commentary.
- **TomTom** for optional Traffic Flow Segment Data road-condition context in
  bot commentary.
- **Google Gemini API / Agent Platform** for bot commentary generation and
  automated nightly bus-description generation.
