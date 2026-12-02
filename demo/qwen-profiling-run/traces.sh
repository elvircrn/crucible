#!/bin/sh
# Pull a finished campaign's profiler traces into the report's live-traces tree and render the
# report with them, so the run page's report opens its Trace Viewer tab. Nothing here is specific
# to one campaign: the id comes from the config of record submit wrote, and the report finds each
# trace by its run directory, which is named for the campaign.
set -u
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$dir/params.sh"
KUBECONFIG=$(crucible_kubeconfig)
export KUBECONFIG

config=""
for candidate in campaign-output/*.json; do
    [ -f "$candidate" ] || continue
    config=$candidate
done
if [ -z "$config" ]; then
    echo "no submitted campaign under campaign-output" >&2
    echo '{"status":"fail"}'
    exit 1
fi
id=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["id"])' "$config") || exit 1
live="campaign-output/$id/live-traces"
mkdir -p "$live"

if ! sh "$dir/campaign.sh" pull-traces --output "$live" > traces-pull.log 2>&1; then
    tail -n 5 traces-pull.log >&2
    echo '{"status":"fail"}'
    exit 1
fi

count=$(find "$live" -type f \( -name '*.trace.json' -o -name '*.trace.json.gz' -o -name '*.ktz' \) 2>/dev/null | wc -l | tr -d ' ')
echo "traces behind the report: $count"

# A whole-bracket nyann capture outweighs the 48MB default even after ktz and
# would drop one role; keep both roles' representatives in the report.
TRACE_VIEWER_EMBED_TRACE_BUDGET_MB=${TRACE_VIEWER_EMBED_TRACE_BUDGET_MB:-64}
export TRACE_VIEWER_EMBED_TRACE_BUDGET_MB

# The viewer page is too big for a draft file, so it is built here and named for the report.
python3 "$dir/tv-embed.py" .trace-viewer/tv-embed.html || exit 1
TRACE_VIEWER_EMBED="$PWD/.trace-viewer/tv-embed.html"
export TRACE_VIEWER_EMBED

if ! sh "$dir/campaign.sh" download-cluster --dest report.html > traces-report.log 2>&1 || [ ! -s report.html ]; then
    tail -n 5 traces-report.log >&2
    echo '{"status":"fail"}'
    exit 1
fi
mkdir -p traces
manifest=$(find "$live" -name manifest.json -type f 2>/dev/null | head -n 1)
[ -n "$manifest" ] && cp "$manifest" traces/manifest.json
echo '{}'
