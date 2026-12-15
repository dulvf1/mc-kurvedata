#!/usr/bin/env python3
"""Tools for the MC-kurvedata pipeline. Standard library only.

Input is the GeoJSON written by curvature's `curvature-output-geojson`
(one LineString feature per curvy road section, with `curvature`, `length`,
`name`, `surface` and `ways` in its properties).

Subcommands:
  simplify   Thin the geometry and properties so the result fits a byte limit.
  top-gpx    Write the N most curvy sections as separate GPX tracks.
  manifest   Write packs/<land>/manifest.json for a simplified GeoJSON file.
"""

import argparse
import hashlib
import json
import math
import os
import sys
from xml.sax.saxutils import escape

EARTH_RADIUS_M = 6371008.8

# Surfaces that are never a motorcycle road in this data set. The same list is
# given to curvature's `filter_out_ways_with_tag` in scripts/run_curvature.sh;
# here it is checked a second time on the output, so a mistake there shows up.
UNPAVED_SURFACES = frozenset([
    'unpaved', 'compacted', 'dirt', 'earth', 'gravel', 'fine_gravel', 'sand',
    'grass', 'grass_paver', 'ground', 'pebblestone', 'mud', 'clay', 'dirt/sand',
    'soil', 'rock', 'woodchips', 'shells', 'salt', 'snow', 'ice',
])

ATTRIBUTION = '© OpenStreetMap contributors (ODbL)'

DEFAULT_TOLERANCES_M = (10.0, 20.0, 35.0, 50.0)


# --- geometry -------------------------------------------------------------

def _to_xy(coords, lat0):
    """Project [lon, lat] pairs to metres around latitude lat0 (equirectangular)."""
    k = math.cos(math.radians(lat0))
    return [(math.radians(lon) * EARTH_RADIUS_M * k, math.radians(lat) * EARTH_RADIUS_M)
            for lon, lat in coords]


def _point_segment_distance(p, a, b):
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def simplify_line(coords, tolerance_m):
    """Douglas-Peucker on [lon, lat] pairs with a tolerance in metres.

    Keeps the first and last point. Iterative, so long roads do not hit the
    recursion limit.
    """
    n = len(coords)
    if n <= 2 or tolerance_m <= 0:
        return [list(c) for c in coords]
    lat0 = sum(c[1] for c in coords) / n
    xy = _to_xy(coords, lat0)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        best_d, best_i = -1.0, -1
        for i in range(start + 1, end):
            d = _point_segment_distance(xy[i], xy[start], xy[end])
            if d > best_d:
                best_d, best_i = d, i
        if best_i != -1 and best_d > tolerance_m:
            keep[best_i] = True
            stack.append((start, best_i))
            stack.append((best_i, end))
    return [list(coords[i]) for i in range(n) if keep[i]]


def line_length_m(coords):
    """Length of a [lon, lat] line in metres (haversine)."""
    total = 0.0
    for (lon1, lat1), (lon2, lat2) in zip(coords, coords[1:]):
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp = p2 - p1
        dl = math.radians(lon2 - lon1)
        h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        total += 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))
    return total


# --- feature helpers ------------------------------------------------------

def feature_score(feature):
    try:
        return int(round(float(feature.get('properties', {}).get('curvature') or 0)))
    except (TypeError, ValueError):
        return 0


def feature_length_m(feature):
    props = feature.get('properties', {})
    length = props.get('length')
    if isinstance(length, (int, float)) and length > 0:
        return float(length)
    return line_length_m(feature['geometry']['coordinates'])


def feature_name(feature):
    name = feature.get('properties', {}).get('name')
    return name.strip() if isinstance(name, str) else ''


def feature_refs(feature):
    refs = []
    for way in feature.get('properties', {}).get('ways') or []:
        ref = (way.get('tags') or {}).get('ref')
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def is_unpaved(feature):
    props = feature.get('properties', {})
    if props.get('surface') == 'unpaved':
        return True
    for way in props.get('ways') or []:
        surface = (way.get('tags') or {}).get('surface')
        if surface and surface.strip().lower() in UNPAVED_SURFACES:
            return True
    return False


def load_features(path):
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    features = data.get('features') or []
    return [f for f in features
            if (f.get('geometry') or {}).get('type') == 'LineString'
            and len(f['geometry'].get('coordinates') or []) >= 2]


def select_features(features, min_score):
    """Paved features with score >= min_score, most curvy first."""
    kept = [f for f in features if feature_score(f) >= min_score and not is_unpaved(f)]
    kept.sort(key=lambda f: (-feature_score(f), str(f.get('id', ''))))
    return kept


# --- simplify -------------------------------------------------------------

def simplify_collection(features, tolerance_m, precision=5):
    out = []
    for f in features:
        coords = simplify_line(f['geometry']['coordinates'], tolerance_m)
        coords = [[round(lon, precision), round(lat, precision)] for lon, lat in coords]
        props = {
            'score': feature_score(f),
            'km': round(feature_length_m(f) / 1000.0, 1),
        }
        name = feature_name(f)
        if name:
            props['name'] = name
        out.append({
            'type': 'Feature',
            'id': str(f.get('id', len(out))),
            'properties': props,
            'geometry': {'type': 'LineString', 'coordinates': coords},
        })
    return {
        'type': 'FeatureCollection',
        'attribution': ATTRIBUTION,
        'features': out,
    }


def dump_compact(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\n'


def simplify_to_limit(features, max_bytes, tolerances=DEFAULT_TOLERANCES_M):
    """Try each tolerance in turn; return (text, tolerance) for the first that fits.

    Raises ValueError if none fits.
    """
    last_size = None
    for tol in tolerances:
        text = dump_compact(simplify_collection(features, tol))
        last_size = len(text.encode('utf-8'))
        if last_size <= max_bytes:
            return text, tol
    raise ValueError('GeoJSON is %d bytes at %s m tolerance, limit is %d bytes'
                     % (last_size, tolerances[-1], max_bytes))


# --- GPX ------------------------------------------------------------------

def track_title(rank, feature):
    name = feature_name(feature) or 'unnamed road'
    return '#%d %s - score %d' % (rank, name, feature_score(feature))


def to_gpx(features, count):
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="mc-kurvedata" xmlns="http://www.topografix.com/GPX/1/1">',
        '  <metadata>',
        '    <name>Top %d</name>' % count,
        '    <copyright author="OpenStreetMap contributors"><license>'
        'https://opendatacommons.org/licenses/odbl/</license></copyright>',
        '  </metadata>',
    ]
    for rank, f in enumerate(features[:count], start=1):
        km = feature_length_m(f) / 1000.0
        refs = feature_refs(f)
        desc = 'score %d, %.1f km' % (feature_score(f), km)
        if refs:
            desc += ', ref ' + ' / '.join(refs)
        lines.append('  <trk>')
        lines.append('    <name>%s</name>' % escape(track_title(rank, f)))
        lines.append('    <desc>%s</desc>' % escape(desc))
        lines.append('    <number>%d</number>' % rank)
        lines.append('    <trkseg>')
        for lon, lat in f['geometry']['coordinates']:
            lines.append('      <trkpt lat="%.6f" lon="%.6f"/>' % (lat, lon))
        lines.append('    </trkseg>')
        lines.append('  </trk>')
    lines.append('</gpx>')
    return '\n'.join(lines) + '\n'


# --- manifest -------------------------------------------------------------

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 16), b''):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(curvy_path, base_url, version, pack='dk'):
    base = base_url.rstrip('/')
    return {
        'version': version,
        'curvyUrl': '%s/packs/%s/curvy.geojson' % (base, pack),
        'toursUrl': '%s/packs/%s/tours.json' % (base, pack),
        'sha256': sha256_file(curvy_path),
        'bytes': os.path.getsize(curvy_path),
        'attribution': ATTRIBUTION,
    }


# --- CLI ------------------------------------------------------------------

def _write(path, text):
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def cmd_simplify(args):
    features = select_features(load_features(args.input), args.min_score)
    tolerances = [float(t) for t in args.tolerances.split(',')]
    try:
        text, tol = simplify_to_limit(features, args.max_bytes, tolerances)
    except ValueError as e:
        print('ERROR: %s' % e, file=sys.stderr)
        return 1
    _write(args.output, text)
    print('simplify: %d features, tolerance %s m, %d bytes -> %s'
          % (len(features), tol, len(text.encode('utf-8')), args.output))
    return 0


def cmd_top_gpx(args):
    features = select_features(load_features(args.input), args.min_score)
    if not features:
        print('ERROR: no features to write', file=sys.stderr)
        return 1
    _write(args.output, to_gpx(features, args.count))
    print('top-gpx: %d tracks -> %s' % (min(args.count, len(features)), args.output))
    return 0


def cmd_manifest(args):
    manifest = build_manifest(args.curvy, args.base_url, args.version, args.pack)
    _write(args.output, json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    print('manifest: %s' % args.output)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('simplify')
    p.add_argument('input')
    p.add_argument('output')
    p.add_argument('--min-score', type=int, default=300)
    p.add_argument('--max-bytes', type=int, default=5_000_000)
    p.add_argument('--tolerances', default=','.join(str(t) for t in DEFAULT_TOLERANCES_M),
                   help='comma-separated tolerances in metres, tried in order')
    p.set_defaults(func=cmd_simplify)

    p = sub.add_parser('top-gpx')
    p.add_argument('input')
    p.add_argument('output')
    p.add_argument('--count', type=int, default=50)
    p.add_argument('--min-score', type=int, default=300)
    p.set_defaults(func=cmd_top_gpx)

    p = sub.add_parser('manifest')
    p.add_argument('curvy')
    p.add_argument('output')
    p.add_argument('--base-url', required=True)
    p.add_argument('--version', required=True)
    p.add_argument('--pack', default='dk')
    p.set_defaults(func=cmd_manifest)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
