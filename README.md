# MC-kurvedata

Static data for a motorcycle route app: curvy roads in Denmark, curated tours
and a small config file. Everything here is public and served with GitHub
Pages. There is no server and no personal data.

Pages URL: https://dulvf1.github.io/mc-kurvedata/

## Layout

```
config.json              app config: minAppVersion, features, report URLs, packs
packs/dk/manifest.json   { version, curvyUrl, toursUrl, sha256, bytes, attribution }
packs/dk/curvy.geojson   curvy paved roads, simplified (< 5 MB)   - made by the workflow
packs/dk/top50.gpx       the 50 most curvy sections, one track each - made by the workflow
packs/dk/top50/*.gpx     the same 50 sections, one file each       - made by the workflow
packs/dk/tours.json      curated tours (empty for now)
packs/dk/tours/*.gpx     curated tour files
i18n/                    translation review rounds (CSV)
scripts/                 pipeline scripts
tests/                   tests, with a small synthetic OSM map
```

`config.json` doubles as a remote switch: `features.navigation=false` hides
turn-by-turn navigation in the app without a new build.

## Curvy-road data

The workflow **Curvature DK** (`.github/workflows/curvature.yml`) is started by
hand (Actions -> Curvature DK -> Run workflow). It:

1. downloads `denmark-latest.osm.pbf` from Geofabrik and checks its MD5,
2. runs [curvature](https://github.com/adamfranco/curvature) at the commit
   pinned in `scripts/curvature-version.txt` (`scripts/run_curvature.sh`),
   with gravel and other unpaved surfaces filtered out (`surface`, `tracktype`),
   no residential, service, living_street, track or path roads, and a minimum
   score (input, default 300). The last step, `curvy_tools.py from-msgpack`,
   writes the GeoJSON and splits a section wherever two pieces do not meet,
3. simplifies the result to GeoJSON under 5 MB (`scripts/curvy_tools.py simplify`;
   sections of at least `map_min_km`, default 1 km; properties `score`,
   `length` in metres, `highway`, `name`; Douglas-Peucker 10 m, larger if
   needed; the run fails if it is still over 5 MB),
4. writes `top50.gpx` and `top50/NN-<name>.gpx` (`scripts/curvy_tools.py top-gpx`;
   sections of at least `top_min_km`, default 3 km; points at most 100 m apart)
   and `manifest.json`,
5. uploads the files as the artifacts `curvature-dk` and `top50` (one GPX per
   section, downloads as `top50.zip`) and commits them to `packs/dk/`.

Score: curvature's sum of length in curves, weighted towards tight curves.
300 is roughly "a bit fun", 1000 "very curvy".

To update curvature, change the commit in `scripts/curvature-version.txt`;
the **Tests** workflow then runs the pinned version on the synthetic map.

## Tests

```
python3 -m unittest discover -s tests -v
```

Standard library only, no network. With `CURVATURE_DIR=<curvature checkout>`
(dependencies installed) the end-to-end test runs curvature on
`tests/fixtures/synthetic.osm` as well. CI does this on every push.

## GitHub Pages

Served from the `main` branch, folder `/` (root). `.nojekyll` turns off Jekyll,
so files are served as they are.

## Licence

Road data is derived from OpenStreetMap: © OpenStreetMap contributors, available
under the [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/).
