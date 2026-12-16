#!/usr/bin/env bash
# Run curvature (github.com/adamfranco/curvature) on one OSM file and write
# raw GeoJSON with every curvy, paved road section.
#
# Usage: scripts/run_curvature.sh <curvature-checkout> <input.osm.pbf|.osm> <output.geojson> [min-score]
#
# A .pbf input is first shrunk with curvature-prepare (needs osmium-tool), so
# curvature-collect needs less memory. Set PREPARE=0 to skip that step.
#
# The chain follows curvature's processing_chains/adams_default.sh, without the
# US-only steps, with a stricter gravel filter and without residential roads.
# The last step is scripts/curvy_tools.py from-msgpack instead of
# curvature-output-geojson: it keeps the highway tag and length in metres, and
# splits a collection where two ways do not meet. Set PYTHON to the Python that
# has curvature's dependencies (default: python3).

set -euo pipefail

if [ $# -lt 3 ]; then
  echo "usage: $0 <curvature-checkout> <input> <output.geojson> [min-score]" >&2
  exit 2
fi

bin="$(cd "$1" && pwd -P)/bin"
input=$2
output=$3
min_score=${4:-300}
prepare=${PREPARE:-1}
python=${PYTHON:-python3}
tools="$(cd "$(dirname "$0")" && pwd -P)/curvy_tools.py"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# Keep in sync with UNPAVED_SURFACES in scripts/curvy_tools.py.
unpaved='unpaved,compacted,dirt,earth,gravel,fine_gravel,sand,grass,grass_paver,ground,pebblestone,mud,clay,dirt/sand,soil,rock,woodchips,shells,salt,snow,ice'
# Keep in sync with EXCLUDED_HIGHWAYS in scripts/curvy_tools.py.
excluded_highways='residential,service,living_street,track,path'
highways='motorway,trunk,primary,secondary,tertiary,unclassified,trunk_link,primary_link,secondary_link,tertiary_link'

if [[ "$input" == *.pbf && "$prepare" == "1" ]]; then
  echo "curvature-prepare: $input"
  "$bin/curvature-prepare" -t "$work" "$input" "$work/prepared.osm.pbf"
  input="$work/prepared.osm.pbf"
fi

echo "curvature: min score $min_score"
"$bin/curvature-collect" --highway_types "$highways" "$input" \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag highway --values "$excluded_highways" \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag surface --values "$unpaved" \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag tracktype --values 'grade2,grade3,grade4,grade5' \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag area --values 'yes' \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag access --values 'no,private' \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag vehicle --values 'no,private' \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag motor_vehicle --values 'no,private' \
  | "$bin/curvature-pp" filter_out_ways_with_tag --tag motorcycle --values 'no,private' \
  | "$bin/curvature-pp" add_segments \
  | "$bin/curvature-pp" add_segment_length_and_radius \
  | "$bin/curvature-pp" add_segment_curvature \
  | "$bin/curvature-pp" filter_segment_deflections \
  | "$bin/curvature-pp" squash_curvature_for_tagged_ways --tag junction --values 'roundabout,circular' \
  | "$bin/curvature-pp" squash_curvature_for_tagged_ways --tag traffic_calming \
  | "$bin/curvature-pp" squash_curvature_near_way_tag_change --tag junction --only-values 'roundabout,circular' --distance 30 \
  | "$bin/curvature-pp" squash_curvature_near_way_tag_change --tag oneway --ignored-values 'no' --distance 30 \
  | "$bin/curvature-pp" squash_curvature_near_tagged_nodes --tag highway --values 'stop,give_way,traffic_signals,crossing,mini_roundabout,traffic_calming' --distance 30 \
  | "$bin/curvature-pp" squash_curvature_near_tagged_nodes --tag traffic_calming --distance 30 \
  | "$bin/curvature-pp" squash_curvature_near_tagged_nodes --tag barrier --distance 30 \
  | "$bin/curvature-pp" split_collections_on_straight_segments --length 2414 \
  | "$bin/curvature-pp" roll_up_length \
  | "$bin/curvature-pp" roll_up_curvature \
  | "$bin/curvature-pp" filter_collections_by_curvature --min "$min_score" \
  | "$bin/curvature-pp" sort_collections_by_sum --key curvature --direction DESC \
  | "$python" "$tools" from-msgpack "$output.partial"
mv "$output.partial" "$output"
echo "curvature: wrote $output ($(wc -c < "$output") bytes)"
