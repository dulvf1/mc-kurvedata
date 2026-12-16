#!/usr/bin/env python3
"""Tools for the MC-kurvedata pipeline. Standard library only.

Input is the raw GeoJSON written by `from-msgpack` (one LineString feature
per curvy road section, with `curvature`, `length` in metres, `name`,
`highway`, `surface` and `ways` in its properties).

Subcommands:
  from-msgpack  Read curvature-pp's msgpack stream on stdin and write raw
                GeoJSON. Used instead of curvature-output-geojson, which keeps
                no highway tag and draws a collection with a gap in it as one
                line. Needs the msgpack package (installed with curvature).
  simplify      Thin the geometry and properties so the result fits a byte limit.
  top-gpx       Write the N most curvy sections as GPX: one file with a track
                each, and optionally one file per section plus a zip.
  manifest      Write packs/<land>/manifest.json for a simplified GeoJSON file.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import zipfile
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

# Road types that are no motorcycle road even when curvy (housing estates,
# driveways, tracks). The same list is given to curvature's
# `filter_out_ways_with_tag --tag highway` in scripts/run_curvature.sh.
EXCLUDED_HIGHWAYS = frozenset(['residential', 'service', 'living_street', 'track', 'path'])

# Way tags kept in the raw GeoJSON.
KEPT_WAY_TAGS = ('name', 'ref', 'highway', 'surface')

# Two ways (or segments) whose ends are further apart than this are not
# connected, and the line is split there.
JOIN_TOLERANCE_M = 1.0

# Largest distance between neighbouring points in a GPX track. Longer straight
# edges are filled in with points on the edge, so a real gap would stand out.
GPX_MAX_STEP_M = 100.0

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


def distance_m(a, b):
    """Distance in metres between two [lon, lat] points."""
    return line_length_m([a, b])


def densify(coords, max_step_m):
    """Add points on each edge so no two neighbours are more than max_step_m apart."""
    if len(coords) < 2:
        return [list(c) for c in coords]
    out = [list(coords[0])]
    for a, b in zip(coords, coords[1:]):
        n = int(math.ceil(distance_m(a, b) / max_step_m))
        for i in range(1, n):
            t = i / n
            out.append([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t])
        out.append(list(b))
    return out


# --- curvature collections -> features -------------------------------------

def _lonlat(latlon):
    return [latlon[1], latlon[0]]


def _weighted_values(pieces, tag):
    """Values of a way tag, most metres first (ties: first seen)."""
    totals = {}
    for way, segments in pieces:
        value = (way.get('tags') or {}).get(tag)
        if value:
            totals[value] = totals.get(value, 0.0) + sum(s.get('length', 0) for s in segments)
    return sorted(totals, key=lambda v: -totals[v])


def _collection_name(pieces, collection):
    """Like curvature's OutputTools.get_collection_name, without the way-id fallback."""
    names = _weighted_values(pieces, 'name')
    shared = None
    for way, _ in pieces:
        ref = (way.get('tags') or {}).get('ref')
        refs = set(ref.split(';')) if ref else set()
        shared = refs if shared is None else shared & refs
    ref = ' / '.join(sorted(shared)) if shared else None
    if not ref and collection.get('join_type') == 'ref' and collection.get('join_data'):
        ref = str(collection['join_data'])
    if names and ref:
        return '%s (%s)' % (names[0], ref)
    return ref or (names[0] if names else '')


def _surface_style(pieces):
    surfaces = [((way.get('tags') or {}).get('surface') or '').strip().lower()
                for way, _ in pieces]
    if any(s in UNPAVED_SURFACES for s in surfaces):
        return 'unpaved'
    return 'paved' if all(surfaces) else 'unknown'


def _piece_feature(pieces, collection):
    coords = [_lonlat(pieces[0][1][0]['start'])]
    for _, segments in pieces:
        coords.extend(_lonlat(s['end']) for s in segments)
    way_ids = []
    ways = []
    for way, segments in pieces:
        way_ids.append('%s-%s' % (way.get('id'), _ref_map(way).get(tuple(segments[0]['start'][:2]))))
        tags = way.get('tags') or {}
        ways.append({'id': way.get('id'),
                     'tags': {k: tags[k] for k in KEPT_WAY_TAGS if k in tags}})
    highways = _weighted_values(pieces, 'highway')
    props = {
        'name': _collection_name(pieces, collection),
        'curvature': int(sum(s.get('curvature', 0) for _, segs in pieces for s in segs)),
        'length': round(sum(s.get('length', 0) for _, segs in pieces for s in segs), 1),
        'surface': _surface_style(pieces),
        'ways': ways,
    }
    if highways:
        props['highway'] = highways[0]
    return {
        'type': 'Feature',
        'id': hashlib.sha1(':'.join(way_ids).encode('utf-8')).hexdigest(),
        'geometry': {'type': 'LineString', 'coordinates': coords},
        'properties': props,
    }


def _ref_map(way):
    """{(lat, lon): node id} for a way; empty if it has no refs."""
    return {tuple(c[:2]): r for c, r in zip(way.get('coords') or [], way.get('refs') or [])}


def collection_to_features(collection):
    """One feature per connected run of segments in a curvature collection.

    curvature-output-geojson joins every way of a collection into one line,
    even where two ways do not meet. Here the line is split wherever the next
    segment does not start where the previous one ended (by node id, or within
    JOIN_TOLERANCE_M), so a feature never jumps between two pieces of road.
    """
    runs = []          # list of runs; a run is a list of (way, [segments])
    prev_end = None    # (ref, (lat, lon)) of the last segment end
    for way in collection.get('ways') or []:
        refs = _ref_map(way)
        for seg in way.get('segments') or []:
            start = tuple(seg['start'][:2])
            start_ref = refs.get(start)
            connected = prev_end is not None and (
                (start_ref is not None and start_ref == prev_end[0])
                or distance_m(_lonlat(start), _lonlat(prev_end[1])) <= JOIN_TOLERANCE_M)
            if not connected:
                runs.append([])
            if not runs[-1] or runs[-1][-1][0] is not way:
                runs[-1].append((way, []))
            runs[-1][-1][1].append(seg)
            end = tuple(seg['end'][:2])
            prev_end = (refs.get(end), end)
    return [_piece_feature(run, collection) for run in runs if run]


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


def has_excluded_highway(feature):
    props = feature.get('properties', {})
    if props.get('highway') in EXCLUDED_HIGHWAYS:
        return True
    return any((way.get('tags') or {}).get('highway') in EXCLUDED_HIGHWAYS
               for way in props.get('ways') or [])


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


def select_features(features, min_score, min_length_m=0):
    """Paved, non-residential features with score >= min_score and length >=
    min_length_m, most curvy first."""
    kept = [f for f in features
            if feature_score(f) >= min_score and not is_unpaved(f)
            and not has_excluded_highway(f) and feature_length_m(f) >= min_length_m]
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
            'length': int(round(feature_length_m(f))),
        }
        highway = f.get('properties', {}).get('highway')
        if highway:
            props['highway'] = highway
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


def _gpx_header(title):
    return [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="mc-kurvedata" xmlns="http://www.topografix.com/GPX/1/1">',
        '  <metadata>',
        '    <name>%s</name>' % escape(title),
        '    <copyright author="OpenStreetMap contributors"><license>'
        'https://opendatacommons.org/licenses/odbl/</license></copyright>',
        '  </metadata>',
    ]


def _gpx_track(rank, f):
    km = feature_length_m(f) / 1000.0
    refs = feature_refs(f)
    desc = 'score %d, %.1f km' % (feature_score(f), km)
    if refs:
        desc += ', ref ' + ' / '.join(refs)
    lines = [
        '  <trk>',
        '    <name>%s</name>' % escape(track_title(rank, f)),
        '    <desc>%s</desc>' % escape(desc),
        '    <number>%d</number>' % rank,
        '    <trkseg>',
    ]
    for lon, lat in densify(f['geometry']['coordinates'], GPX_MAX_STEP_M):
        lines.append('      <trkpt lat="%.6f" lon="%.6f"/>' % (lat, lon))
    lines += ['    </trkseg>', '  </trk>']
    return lines


def to_gpx(features, count):
    lines = _gpx_header('Top %d' % count)
    for rank, f in enumerate(features[:count], start=1):
        lines += _gpx_track(rank, f)
    lines.append('</gpx>')
    return '\n'.join(lines) + '\n'


def single_gpx(rank, feature):
    lines = _gpx_header(track_title(rank, feature)) + _gpx_track(rank, feature)
    lines.append('</gpx>')
    return '\n'.join(lines) + '\n'


_DANISH = {'æ': 'ae', 'ø': 'oe', 'å': 'aa', 'ä': 'ae', 'ö': 'oe', 'ü': 'ue', 'é': 'e'}


def slug(name):
    text = ''.join(_DANISH.get(c, c) for c in (name or '').lower())
    text = re.sub(r'[^a-z0-9]+', '-', text).strip('-')
    return text or 'unnamed-road'


def gpx_file_name(rank, feature):
    return '%02d-%s.gpx' % (rank, slug(feature_name(feature)))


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


def cmd_from_msgpack(args):
    import msgpack  # installed with curvature; only this subcommand needs it
    unpacker = msgpack.Unpacker(sys.stdin.buffer, use_list=True, raw=False,
                                strict_map_key=False)
    n_collections = n_features = n_split = 0
    with open(args.output, 'w', encoding='utf-8', newline='\n') as out:
        out.write('{"type":"FeatureCollection","features":[\n')
        for collection in unpacker:
            feats = collection_to_features(collection)
            n_collections += 1
            n_split += len(feats) > 1
            for f in feats:
                out.write((',\n' if n_features else '') + json.dumps(
                    f, ensure_ascii=False, separators=(',', ':')))
                n_features += 1
        out.write('\n]}\n')
    print('from-msgpack: %d collections -> %d features (%d split at a gap) -> %s'
          % (n_collections, n_features, n_split, args.output), file=sys.stderr)
    return 0


def cmd_simplify(args):
    features = select_features(load_features(args.input), args.min_score,
                               args.min_km * 1000.0)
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
    features = select_features(load_features(args.input), args.min_score,
                               args.min_km * 1000.0)
    if not features:
        print('ERROR: no features to write', file=sys.stderr)
        return 1
    top = features[:args.count]
    _write(args.output, to_gpx(top, args.count))
    print('top-gpx: %d tracks of at least %.1f km -> %s' % (len(top), args.min_km, args.output))
    if args.dir:
        os.makedirs(args.dir, exist_ok=True)
        for old in os.listdir(args.dir):
            if old.endswith('.gpx'):
                os.remove(os.path.join(args.dir, old))
        names = []
        for rank, f in enumerate(top, start=1):
            names.append(gpx_file_name(rank, f))
            _write(os.path.join(args.dir, names[-1]), single_gpx(rank, f))
        print('top-gpx: %d files -> %s' % (len(names), args.dir))
        if args.zip:
            folder = os.path.basename(os.path.normpath(args.dir))
            with zipfile.ZipFile(args.zip, 'w', zipfile.ZIP_DEFLATED) as z:
                for name in names:
                    z.write(os.path.join(args.dir, name), '%s/%s' % (folder, name))
            print('top-gpx: zip -> %s' % args.zip)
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

    p = sub.add_parser('from-msgpack')
    p.add_argument('output')
    p.set_defaults(func=cmd_from_msgpack)

    p = sub.add_parser('simplify')
    p.add_argument('input')
    p.add_argument('output')
    p.add_argument('--min-score', type=int, default=300)
    p.add_argument('--min-km', type=float, default=1.0)
    p.add_argument('--max-bytes', type=int, default=5_000_000)
    p.add_argument('--tolerances', default=','.join(str(t) for t in DEFAULT_TOLERANCES_M),
                   help='comma-separated tolerances in metres, tried in order')
    p.set_defaults(func=cmd_simplify)

    p = sub.add_parser('top-gpx')
    p.add_argument('input')
    p.add_argument('output')
    p.add_argument('--count', type=int, default=50)
    p.add_argument('--min-score', type=int, default=300)
    p.add_argument('--min-km', type=float, default=3.0)
    p.add_argument('--dir', help='also write one GPX file per section to this folder')
    p.add_argument('--zip', help='with --dir: also zip the folder to this file')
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
