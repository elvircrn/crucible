#!/bin/sh
# Every log a running campaign produces, into this task's stdout: the runner Job's own output,
# plus a stern per pod source the campaign deploys — benchmark Jobs, each overlay's serving Pods,
# and the router. The runner records itself in campaign-output/<id>.json at submit; a stream that
# ends before the campaign does (a pod recreated mid-sweep, a selector with no Pods yet) is
# restarted against the current Pods without replaying what was already shown.
set -u
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
. "$dir/params.sh"
KUBECONFIG=$(crucible_kubeconfig)
export KUBECONFIG

deadline=$(( $(date +%s) + 900 ))
config=""
while [ -z "$config" ]; do
    config=$(ls -t campaign-output/*.json 2>/dev/null | head -n 1)
    [ -n "$config" ] && break
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "no submitted campaign found under campaign-output" >&2
        echo '{"status":"fail"}'
        exit 1
    fi
    sleep 2
done
ns=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["namespace"])' "$config") || exit 1
id=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["id"])' "$config") || exit 1
job="campaign-$id"
echo "following campaign $id in $ns"

done_state() {
    kubectl -n "$ns" get job "$job" -o jsonpath='{range .status.conditions[*]}{.type}{"\n"}{end}' 2>/dev/null |
        grep -qE '^(Complete|Failed)$'
}

while ! done_state; do
    up=$(kubectl -n "$ns" get pods -l "job-name=$job" --field-selector=status.phase=Running \
        --no-headers 2>/dev/null | wc -l | tr -d ' ')
    if [ "${up:-0}" -gt 0 ]; then
        break
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "campaign $id has no running Pod after 15 minutes; check its admission queue" >&2
        echo '{"status":"fail"}'
        exit 1
    fi
    echo "waiting for a running Pod; job: $(kubectl -n "$ns" get job "$job" --no-headers 2>&1 | head -n 1)"
    sleep 15
done
echo "runner Pod up; following it and the Pods the campaign deploys"

start=$(date +%s)
since_now() { echo $(( $(date +%s) - start + 2 )); }

# One stern per source the campaign's own config names. stern exits as soon as a selector matches
# no Pods, which is the normal state before the first benchmark is submitted, so each source is
# restarted until the campaign ends.
sources=$(python3 - "$config" <<'PY'
import hashlib, json, sys
c = json.load(open(sys.argv[1]))
cid = c["id"]
out = [("benchmarks", f"benchmark.llm-d.ai/campaign={cid}")]
for o in c.get("overlays", []):
    if o.get("pod_selector"):
        out.append((o.get("name", "overlay"), o["pod_selector"]))
if "router" in c:
    rel = cid if len(cid) <= 40 else cid[:31].rstrip("-") + "-" + hashlib.sha256(cid.encode()).hexdigest()[:8]
    out.append(("router", f"llm-d-router-gateway={rel}-epp"))
for tag, sel in out:
    print(f"{tag}\t{sel}")
PY
) || exit 1

# One stern per source the campaign's own config names. Where stern is absent, each source's
# Pods are followed with kubectl instead: the Pods are rediscovered as the campaign submits them.
follow_pods() {
    sel="$1"
    seen=" "
    while ! done_state; do
        for pod in $(kubectl -n "$ns" get pods -l "$sel" --field-selector=status.phase=Running \
            -o custom-columns=NAME:.metadata.name --no-headers 2>/dev/null); do
            case "$seen" in *" $pod "*) continue ;; esac
            seen="$seen$pod "
            ( kubectl -n "$ns" logs -f "$pod" --all-containers --prefix 2>/dev/null ) &
        done
        sleep 10
    done
}

tab=$(printf '\t')
oldifs=$IFS
IFS='
'
for entry in $sources; do
    sel=${entry#*$tab}
    tag=${entry%%$tab*}
    if command -v stern >/dev/null 2>&1; then
        (
            first=1
            while ! done_state; do
                if [ "$first" -eq 1 ]; then
                    stern -n "$ns" --timestamps --field-selector status.phase=Running \
                        --selector "$sel" 2>/dev/null
                else
                    stern -n "$ns" --timestamps --field-selector status.phase=Running \
                        --selector "$sel" --since "$(since_now)s" 2>/dev/null
                fi
                first=0
                sleep 5
            done
        ) &
    else
        follow_pods "$sel" &
    fi
    echo "streaming $tag ($sel)"
done
IFS=$oldifs

rc=0
first=1
while :; do
    if [ "$first" -eq 1 ]; then
        kubectl -n "$ns" logs -f "job/$job" --all-containers --prefix || rc=$?
        first=0
    else
        kubectl -n "$ns" logs -f "job/$job" --all-containers --prefix --since="$(since_now)s" || rc=$?
    fi
    if done_state || [ "$rc" -eq 0 ]; then
        break
    fi
    echo "runner follow ended ($rc); reattaching to the current Pod"
    rc=0
    sleep 5
done

pkill -f "stern -n $ns " 2>/dev/null
pkill -f "kubectl -n $ns logs -f" 2>/dev/null
# The command contract reads the last stdout line, so every follower must be
# gone before the verdict is printed, or a straggling log line lands after it.
for pid in $(jobs -p); do kill "$pid" 2>/dev/null; done
wait 2>/dev/null
sleep 2
if done_state || [ "$rc" -eq 0 ]; then
    echo '{}'
else
    echo '{"status":"fail"}'
    exit "$rc"
fi
