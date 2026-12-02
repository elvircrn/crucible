#!/bin/sh
# The campaign runner with its one dependency (pyyaml), its recipe and the cluster it talks to.
# The recipe is a launch parameter read from the inputs file the engine hands a command task;
# the cluster is the executor's own KUBECONFIG, with the pirate one as the fallback.
set -eu
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

. "$dir/params.sh"
config=$(crucible_param config)
[ -n "$config" ] || config=campaign/examples/campaign.qwen3-4b-a100-pirate.json
KUBECONFIG=$(crucible_kubeconfig)
export KUBECONFIG
echo "kubectl uses kubeconfig $KUBECONFIG" >&2

# The pull compresses only traces still stored raw, and the runner image stores them as .ktz, so
# a build is optional: this reports one when the host has it and exits non-zero when it does not.
ktz_path() {
    case "$(uname -m)" in
        arm64 | aarch64) want=arm64 ;;
        *) want=amd64 ;;
    esac
    for candidate in "${CAMPAIGN_KTZ:-}" "$dir/campaign/ktz-linux-$want"; do
        [ -n "$candidate" ] && [ -x "$candidate" ] || continue
        printf '%s' "$candidate"
        return 0
    done
    return 1
}

if [ "${1:-}" = "--ktz-path" ]; then
    ktz_path || true
    echo
    exit 0
fi

# The font bundle is a gzip a draft cannot carry either; it is stored base64 beside itself.
fonts="$dir/campaign/live-aiperf/crucible-fonts.css.gz"
if [ ! -s "$fonts" ] && [ -s "$fonts.b64" ]; then
    base64 -d < "$fonts.b64" > "$fonts"
fi

cmd=${1:?usage: campaign.sh <subcommand> [flags]}
shift
# PyYAML rides in the pack so the runner needs neither a package manager nor a network.
if [ -d "$dir/vendor" ]; then
    PYTHONPATH="$dir/vendor${PYTHONPATH:+:$PYTHONPATH}"
    export PYTHONPATH
fi
if ! command -v python3 >/dev/null 2>&1; then
    echo "campaign.sh needs python3 on the executor" >&2
    exit 1
fi
if python3 -c 'import yaml' 2>/dev/null; then
    exec python3 "$dir/campaign/run.py" "$cmd" "$config" "$@"
fi
exec uv run --quiet --no-project --with pyyaml -- python3 "$dir/campaign/run.py" "$cmd" "$config" "$@"
