"""Tests for scripts/curvy_tools.py. No network.

Run: python3 -m unittest discover -s tests -v

The end-to-end test at the bottom runs the pinned curvature version on
tests/fixtures/synthetic.osm. It runs only when CURVATURE_DIR points to a
curvature checkout whose dependencies are installed (CI does this).
"""

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, 'scripts'))

import curvy_tools as ct  # noqa: E402

GPX_NS = {'g': 'http://www.topografix.com/GPX/1/1'}
LAT0, LON0 = 56.0, 10.0
M_LAT = 111320.0
M_LON = 111320.0 * math.cos(math.radians(LAT0))


def wiggly_line(length_m=3000, amp_m=60, wavelen_m=300, step_m=5, y0=0.0):
    coords = []
    for i in range(int(length_m / step_m) + 1):
        x = i * step_m
        y = y0 + amp_m * math.sin(2 * math.pi * x / wavelen_m)
        coords.append([LON0 + x / M_LON, LAT0 + y / M_LAT])
    return coords


def feature(fid, score, name='Testvej', surface='paved', way_surface=None, ref=None,
            coords=None, length=None, highway=None):
    tags = {}
    if highway:
        tags['highway'] = highway
    if name:
        tags['name'] = name
    if ref:
        tags['ref'] = ref
    if way_surface:
        tags['surface'] = way_surface
    coords = coords or wiggly_line()
    out = {
        'type': 'Feature',
        'id': fid,
        'geometry': {'type': 'LineString', 'coordinates': coords},
        'properties': {
            'name': name, 'curvature': score, 'surface': surface,
            'length': length if length is not None else ct.line_length_m(coords),
            'ways': [{'id': 1, 'tags': tags}],
        },
    }
    if highway:
        out['properties']['highway'] = highway
    return out


def collection(features):
    return {'type': 'FeatureCollection', 'features': features}


class GeometryTests(unittest.TestCase):
    def test_straight_line_collapses_to_end_points(self):
        line = [[LON0 + i * 0.0001, LAT0] for i in range(100)]
        self.assertEqual(ct.simplify_line(line, 1.0), [line[0], line[-1]])

    def test_simplify_keeps_curves_and_ends(self):
        line = wiggly_line()
        out = ct.simplify_line(line, 10.0)
        self.assertLess(len(out), len(line) / 3)
        self.assertGreater(len(out), 20)  # 10 waves must still be there
        self.assertEqual(out[0], line[0])
        self.assertEqual(out[-1], line[-1])

    def test_simplified_points_stay_within_tolerance(self):
        line = wiggly_line(step_m=10)
        tol = 15.0
        out = ct.simplify_line(line, tol)
        xy_out = ct._to_xy(out, LAT0)
        for p in ct._to_xy(line, LAT0):
            d = min(ct._point_segment_distance(p, a, b) for a, b in zip(xy_out, xy_out[1:]))
            self.assertLessEqual(d, tol + 0.01)

    def test_line_length(self):
        line = [[LON0, LAT0], [LON0 + 1000 / M_LON, LAT0]]
        self.assertAlmostEqual(ct.line_length_m(line), 1000.0, delta=5.0)

    def test_short_lines_are_unchanged(self):
        self.assertEqual(ct.simplify_line([[1, 2], [3, 4]], 50), [[1, 2], [3, 4]])


class SelectTests(unittest.TestCase):
    def test_gravel_and_low_scores_are_dropped_and_sorted(self):
        feats = [
            feature('a', 500),
            feature('b', 2000),
            feature('c', 3000, way_surface='gravel'),
            feature('d', 2500, surface='unpaved'),
            feature('e', 200),
            feature('f', 900, way_surface='Fine_Gravel '),
            feature('g', 800, way_surface='asphalt'),
        ]
        kept = ct.select_features(feats, 300)
        self.assertEqual([f['id'] for f in kept], ['b', 'g', 'a'])

    def test_all_unpaved_values_are_caught(self):
        for s in sorted(ct.UNPAVED_SURFACES):
            self.assertTrue(ct.is_unpaved(feature('x', 1000, way_surface=s)), s)
        self.assertFalse(ct.is_unpaved(feature('x', 1000, way_surface='asphalt')))
        self.assertFalse(ct.is_unpaved(feature('x', 1000, surface='unknown')))

    def test_filter_list_matches_shell_script(self):
        with open(os.path.join(ROOT, 'scripts', 'run_curvature.sh'), encoding='utf-8') as f:
            text = f.read()
        line = [ln for ln in text.splitlines() if ln.startswith("unpaved='")][0]
        values = set(line.split("'")[1].split(','))
        self.assertEqual(values, set(ct.UNPAVED_SURFACES))


class SimplifyTests(unittest.TestCase):
    def test_output_is_small_valid_geojson(self):
        feats = ct.select_features([feature('a', 1500, ref='123', length=3940.4,
                                            highway='secondary'),
                                    feature('b', 400, name=None)], 300)
        text, tol = ct.simplify_to_limit(feats, 5_000_000)
        self.assertEqual(tol, ct.DEFAULT_TOLERANCES_M[0])
        data = json.loads(text)
        self.assertEqual(data['type'], 'FeatureCollection')
        self.assertIn('OpenStreetMap', data['attribution'])
        self.assertEqual(len(data['features']), 2)
        first = data['features'][0]
        self.assertEqual(first['properties'],
                         {'score': 1500, 'length': 3940, 'highway': 'secondary',
                          'name': 'Testvej'})
        second = data['features'][1]['properties']
        self.assertNotIn('name', second)
        self.assertNotIn('highway', second)
        self.assertGreater(second['length'], 2900)
        for lon, lat in first['geometry']['coordinates']:
            self.assertEqual(lon, round(lon, 5))
            self.assertEqual(lat, round(lat, 5))

    def test_tolerance_grows_until_it_fits(self):
        feats = [feature(str(i), 1000, coords=wiggly_line(y0=i * 500)) for i in range(5)]
        sizes = {t: len(ct.dump_compact(ct.simplify_collection(feats, t)).encode())
                 for t in ct.DEFAULT_TOLERANCES_M}
        self.assertLess(sizes[50.0], sizes[10.0])
        _, tol = ct.simplify_to_limit(feats, sizes[10.0] - 1)
        self.assertGreater(tol, 10.0)
        self.assertLessEqual(sizes[tol], sizes[10.0] - 1)
        _, tol = ct.simplify_to_limit(feats, sizes[50.0])
        self.assertEqual(tol, min(t for t, n in sizes.items() if n <= sizes[50.0]))

    def test_too_big_raises(self):
        feats = [feature('a', 1000)]
        with self.assertRaises(ValueError):
            ct.simplify_to_limit(feats, 100)

    def test_cli_fails_when_over_limit(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'raw.geojson')
            with open(src, 'w') as f:
                json.dump(collection([feature('a', 1000)]), f)
            rc = ct.main(['simplify', src, os.path.join(d, 'out.geojson'), '--max-bytes', '100'])
            self.assertEqual(rc, 1)
            self.assertFalse(os.path.exists(os.path.join(d, 'out.geojson')))


class GpxTests(unittest.TestCase):
    def test_top_n_tracks_in_order_with_names(self):
        feats = [feature(str(i), 300 + i * 10, name='Vej %d' % i, ref='R%d' % i,
                         coords=wiggly_line(length_m=600, y0=i * 300)) for i in range(60)]
        feats.append(feature('grus', 99999, name='Grus & sten', way_surface='gravel'))
        selected = ct.select_features(feats, 300)
        gpx = ct.to_gpx(selected, 50)
        root = ET.fromstring(gpx)
        tracks = root.findall('g:trk', GPX_NS)
        self.assertEqual(len(tracks), 50)
        self.assertEqual(tracks[0].find('g:name', GPX_NS).text, '#1 Vej 59 - score 890')
        self.assertEqual(tracks[49].find('g:name', GPX_NS).text, '#50 Vej 10 - score 400')
        self.assertIn('ref R59', tracks[0].find('g:desc', GPX_NS).text)
        self.assertNotIn('Grus', gpx)
        pts = tracks[0].findall('g:trkseg/g:trkpt', GPX_NS)
        self.assertEqual(len(pts), 121)
        self.assertAlmostEqual(float(pts[0].get('lat')), LAT0 + 59 * 300 / M_LAT, places=5)

    def test_names_are_escaped(self):
        gpx = ct.to_gpx([feature('a', 500, name='A & B <vej>')], 50)
        root = ET.fromstring(gpx)
        self.assertEqual(root.find('g:trk/g:name', GPX_NS).text, '#1 A & B <vej> - score 500')

    def test_unnamed_road(self):
        gpx = ct.to_gpx([feature('a', 500, name=None)], 50)
        self.assertIn('#1 unnamed road - score 500', gpx)


def seg_way(wid, coords, tags=None, curv_per_seg=10.0, first_ref=None):
    """A way as curvature-pp has it after add_segments: coords are [lon, lat];
    curvature's own coords and segment ends are (lat, lon)."""
    latlon = [(lat, lon) for lon, lat in coords]
    first_ref = first_ref if first_ref is not None else wid * 1000
    segments = []
    for a, b in zip(latlon, latlon[1:]):
        segments.append({'start': a, 'end': b,
                         'length': ct.line_length_m([[a[1], a[0]], [b[1], b[0]]]),
                         'curvature': curv_per_seg, 'curvature_level': 1})
    return {'id': wid, 'tags': dict(tags or {}), 'coords': latlon,
            'refs': list(range(first_ref, first_ref + len(latlon))),
            'segments': segments}


def max_step_m(coords):
    return max(ct.line_length_m([a, b]) for a, b in zip(coords, coords[1:]))


class CollectionToFeaturesTests(unittest.TestCase):
    """Turning curvature's msgpack collections into GeoJSON features."""

    def test_connected_ways_make_one_feature(self):
        line = wiggly_line(length_m=2000)
        w1 = seg_way(1, line[:301], {'name': 'Skovvej', 'highway': 'tertiary'})
        w2 = seg_way(2, line[300:], {'name': 'Skovvej', 'highway': 'secondary'})
        w2['refs'][0] = w1['refs'][-1]  # shared node
        feats = ct.collection_to_features({'join_type': 'name', 'join_data': 'Skovvej',
                                           'ways': [w1, w2]})
        self.assertEqual(len(feats), 1)
        f = feats[0]
        self.assertEqual(f['geometry']['coordinates'][0], line[0])
        self.assertEqual(len(f['geometry']['coordinates']), len(line))
        self.assertAlmostEqual(f['properties']['length'], ct.line_length_m(line), delta=1)
        self.assertEqual(f['properties']['name'], 'Skovvej')
        self.assertEqual(f['properties']['curvature'], 10 * (len(line) - 1))
        self.assertEqual(f['properties']['highway'], 'tertiary')  # the longer way
        self.assertEqual(f['properties']['ways'][1]['tags']['highway'], 'secondary')

    def test_gap_between_ways_splits_the_feature(self):
        # Two pieces of the same road with 600 m between them must never be
        # drawn as one line with a jump.
        a = wiggly_line(length_m=1500)
        b = wiggly_line(length_m=1500, y0=600)
        feats = ct.collection_to_features({'ways': [
            seg_way(1, a, {'name': 'Hopvej', 'highway': 'tertiary'}),
            seg_way(2, b, {'name': 'Hopvej', 'highway': 'tertiary'}),
        ]})
        self.assertEqual(len(feats), 2)
        for f in feats:
            coords = f['geometry']['coordinates']
            self.assertLess(max_step_m(coords), 150)
            self.assertAlmostEqual(f['properties']['length'], ct.line_length_m(coords), delta=1)
        self.assertNotEqual(feats[0]['id'], feats[1]['id'])

    def test_gap_inside_a_way_splits_the_feature(self):
        a = wiggly_line(length_m=1000)
        b = wiggly_line(length_m=1000, y0=400)
        w = seg_way(1, a + b, {'name': 'Hopvej'})
        # Remove the segment that bridges the gap, as a filter would.
        del w['segments'][len(a) - 1]
        feats = ct.collection_to_features({'ways': [w]})
        self.assertEqual([len(f['geometry']['coordinates']) for f in feats], [len(a), len(b)])

    def test_name_with_shared_ref(self):
        line = wiggly_line(length_m=1000)
        w = seg_way(1, line, {'name': 'Ringvej', 'ref': '315', 'highway': 'secondary',
                              'surface': 'asphalt', 'maxspeed': '80'})
        f = ct.collection_to_features({'ways': [w]})[0]
        self.assertEqual(f['properties']['name'], 'Ringvej (315)')
        self.assertEqual(f['properties']['ways'][0]['tags'],
                         {'name': 'Ringvej', 'ref': '315', 'highway': 'secondary',
                          'surface': 'asphalt'})


class HighwayAndLengthTests(unittest.TestCase):
    def test_residential_and_similar_are_dropped(self):
        feats = [feature(h, 1000, highway=h) for h in
                 ('residential', 'service', 'living_street', 'track', 'path',
                  'primary', 'secondary', 'tertiary', 'unclassified')]
        feats.append(feature('none', 1000))
        kept = sorted(f['id'] for f in ct.select_features(feats, 300))
        self.assertEqual(kept, ['none', 'primary', 'secondary', 'tertiary', 'unclassified'])

    def test_way_highway_is_checked_too(self):
        f = feature('a', 1000)
        f['properties']['ways'].append({'id': 2, 'tags': {'highway': 'residential'}})
        self.assertEqual(ct.select_features([f], 300), [])

    def test_min_length(self):
        feats = [feature('short', 2000, coords=wiggly_line(length_m=800)),
                 feature('long', 1000, coords=wiggly_line(length_m=3200))]
        self.assertEqual([f['id'] for f in ct.select_features(feats, 300, min_length_m=3000)],
                         ['long'])
        self.assertEqual(len(ct.select_features(feats, 300, min_length_m=0)), 2)

    def test_excluded_list_matches_shell_script(self):
        with open(os.path.join(ROOT, 'scripts', 'run_curvature.sh'), encoding='utf-8') as f:
            text = f.read()
        line = [ln for ln in text.splitlines() if ln.startswith("excluded_highways='")][0]
        self.assertEqual(set(line.split("'")[1].split(',')), set(ct.EXCLUDED_HIGHWAYS))
        included = [ln for ln in text.splitlines() if ln.startswith("highways='")][0]
        for h in included.split("'")[1].split(','):
            self.assertNotIn(h, ct.EXCLUDED_HIGHWAYS)


class GpxSplitTests(unittest.TestCase):
    def test_no_step_over_150_m_in_a_track(self):
        # A straight road with nodes 800 m apart is on the road, but the GPX
        # must still have points close enough that a jump would stand out.
        coords = [[LON0 + i * 800 / M_LON, LAT0] for i in range(6)]
        gpx = ct.to_gpx([feature('a', 500, coords=coords)], 50)
        pts = ET.fromstring(gpx).findall('g:trk/g:trkseg/g:trkpt', GPX_NS)
        ll = [[float(p.get('lon')), float(p.get('lat'))] for p in pts]
        self.assertLessEqual(max_step_m(ll), 100.5)
        self.assertEqual(ll[0], [round(c, 6) for c in coords[0]])
        self.assertAlmostEqual(ct.line_length_m(ll), 4000, delta=5)

    def test_slug(self):
        self.assertEqual(ct.slug('Fynshovedvej (315)'), 'fynshovedvej-315')
        self.assertEqual(ct.slug('Åbjergskovvej'), 'aabjergskovvej')
        self.assertEqual(ct.slug('Sønder Vilstrupvej'), 'soender-vilstrupvej')
        self.assertEqual(ct.slug('Tørskindvej / Æblevej'), 'toerskindvej-aeblevej')
        self.assertEqual(ct.slug(''), 'unnamed-road')

    def test_cli_writes_one_file_per_route(self):
        feats = [feature('f%d' % i, 2000 - i, name='Vej %d' % i,
                         coords=wiggly_line(length_m=3200, y0=i * 500)) for i in range(3)]
        feats.append(feature('kort', 5000, name='Kortvej', coords=wiggly_line(length_m=900)))
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'raw.geojson')
            with open(src, 'w', encoding='utf-8') as f:
                json.dump(collection(feats), f)
            out_dir = os.path.join(d, 'top50')
            os.makedirs(out_dir)
            with open(os.path.join(out_dir, '99-old.gpx'), 'w') as f:
                f.write('old')
            zip_path = os.path.join(d, 'top50.zip')
            rc = ct.main(['top-gpx', src, os.path.join(d, 'top50.gpx'),
                          '--min-km', '3', '--dir', out_dir, '--zip', zip_path])
            self.assertEqual(rc, 0)
            self.assertEqual(sorted(os.listdir(out_dir)),
                             ['01-vej-0.gpx', '02-vej-1.gpx', '03-vej-2.gpx'])
            root = ET.parse(os.path.join(out_dir, '02-vej-1.gpx')).getroot()
            tracks = root.findall('g:trk', GPX_NS)
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0].find('g:name', GPX_NS).text, '#2 Vej 1 - score 1999')
            all_tracks = ET.parse(os.path.join(d, 'top50.gpx')).getroot().findall('g:trk', GPX_NS)
            self.assertNotIn('Kortvej', [t.find('g:name', GPX_NS).text for t in all_tracks])
            import zipfile
            with zipfile.ZipFile(zip_path) as z:
                self.assertEqual(sorted(z.namelist()),
                                 ['top50/01-vej-0.gpx', 'top50/02-vej-1.gpx',
                                  'top50/03-vej-2.gpx'])


class ManifestTests(unittest.TestCase):
    def test_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'curvy.geojson')
            with open(path, 'w') as f:
                f.write('{}\n')
            m = ct.build_manifest(path, 'https://example.org/data/', '2026-12-15')
            self.assertEqual(m['curvyUrl'], 'https://example.org/data/packs/dk/curvy.geojson')
            self.assertEqual(m['toursUrl'], 'https://example.org/data/packs/dk/tours.json')
            self.assertEqual(m['sha256'],
                             'ca3d163bab055381827226140568f3bef7eaac187cebd76878e0b63e9e442356')
            self.assertEqual(m['bytes'], 3)
            self.assertEqual(m['version'], '2026-12-15')


class RepoFilesTests(unittest.TestCase):
    def test_config_json(self):
        with open(os.path.join(ROOT, 'config.json'), encoding='utf-8') as f:
            cfg = json.load(f)
        for key in ('minAppVersion', 'features', 'reportsCsvUrl', 'reportFormUrl', 'packs'):
            self.assertIn(key, cfg)
        self.assertIs(cfg['features']['navigation'], True)
        self.assertEqual(cfg['packs'][0]['id'], 'dk')

    def test_pack_files_are_json(self):
        for name in ('manifest.json', 'tours.json'):
            with open(os.path.join(ROOT, 'packs', 'dk', name), encoding='utf-8') as f:
                json.load(f)


@unittest.skipUnless(os.environ.get('CURVATURE_DIR'), 'CURVATURE_DIR not set')
class EndToEndTests(unittest.TestCase):
    def test_pipeline_on_synthetic_osm(self):
        with tempfile.TemporaryDirectory() as d:
            raw = os.path.join(d, 'raw.geojson')
            env = dict(os.environ, PREPARE='0')
            subprocess.run([os.path.join(ROOT, 'scripts', 'run_curvature.sh'),
                            os.environ['CURVATURE_DIR'],
                            os.path.join(HERE, 'fixtures', 'synthetic.osm'), raw, '300'],
                           check=True, env=env)
            curvy = os.path.join(d, 'curvy.geojson')
            gpx = os.path.join(d, 'top50.gpx')
            top_dir = os.path.join(d, 'top50')
            with open(raw, encoding='utf-8') as f:
                raw_feats = json.load(f)['features']
            # Boligvej is as curvy as Svingvej, but residential.
            self.assertNotIn('Boligvej', [x['properties']['name'] for x in raw_feats])
            for x in raw_feats:
                self.assertGreater(x['properties']['length'], 0)
                self.assertIn(x['properties']['highway'], ('primary', 'secondary', 'tertiary'))
                self.assertLess(max_step_m(x['geometry']['coordinates']), 150)

            self.assertEqual(ct.main(['simplify', raw, curvy, '--min-score', '300']), 0)
            self.assertEqual(ct.main(['top-gpx', raw, gpx, '--min-score', '300',
                                      '--min-km', '2', '--dir', top_dir]), 0)

            with open(curvy, encoding='utf-8') as f:
                props = [x['properties'] for x in json.load(f)['features']]
            names = [p.get('name') for p in props]
            # Svingvej is the most curvy; Grusvej (gravel), Skovspor (track),
            # Lige vej (straight) and Boligvej (residential) must not be there.
            self.assertEqual(names[0], 'Svingvej (123)')
            self.assertEqual(props[0]['highway'], 'secondary')
            self.assertAlmostEqual(props[0]['length'], 3956, delta=2)
            self.assertIn('Bakkevej', names)
            for bad in ('Grusvej', 'Skovspor', 'Lige vej', 'Boligvej'):
                self.assertNotIn(bad, names)
            tracks = ET.parse(gpx).getroot().findall('g:trk', GPX_NS)
            self.assertEqual(len(tracks), len(names))
            self.assertTrue(tracks[0].find('g:name', GPX_NS).text.startswith('#1 Svingvej (123)'))
            self.assertEqual(sorted(os.listdir(top_dir)),
                             ['01-svingvej-123.gpx', '02-bakkevej.gpx'])

if __name__ == '__main__':
    unittest.main()
