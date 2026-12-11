#!/usr/bin/env bash
set -euo pipefail

# Usage: ./run_aiperf.sh <concurrency|comma-separated-sweep> [duration_seconds]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPORTER_SCRIPT="${SCRIPT_DIR}/report.py"
GENERATOR_SCRIPT="${SCRIPT_DIR}/../gen_interactivity_chart.py"
OVERLAY_SCRIPT="${SCRIPT_DIR}/../overlay_dashboards.py"
DASHBOARD_COMMON="${SCRIPT_DIR}/../dashboard_common.py"
FONTS_BUNDLE="${SCRIPT_DIR}/crucible-fonts.css.gz"
RESET_SCRIPT="${SCRIPT_DIR}/reset-prefix-caches.py"
LLMD_CAPTURE_SCRIPT="${SCRIPT_DIR}/capture-llmd-resources.sh"
source "${SCRIPT_DIR}/../live-lib.sh"

CONCURRENCY="${1:-}"
DURATION="${2:-900}"
# The harness marks every sub-900s sample submission_valid=false; 300 is its
# reference floor, lowered only for explicit smoke runs.
MIN_DURATION="${AIPERF_MIN_DURATION:-300}"
if [[ ! "$MIN_DURATION" =~ ^[1-9][0-9]*$ ]]; then
  echo "AIPERF_MIN_DURATION must be a positive integer" >&2
  exit 2
fi
IFS=',' read -r -a SWEEP_CONCURRENCIES <<< "$CONCURRENCY"
if (( ${#SWEEP_CONCURRENCIES[@]} == 0 )); then
  echo "usage: $0 <concurrency|comma-separated-sweep> [duration_seconds ${MIN_DURATION}-7200]" >&2
  exit 2
fi
for sweep_concurrency in "${SWEEP_CONCURRENCIES[@]}"; do
  if [[ ! "$sweep_concurrency" =~ ^[1-9][0-9]*$ ]] || (( sweep_concurrency > 2048 )); then
    echo "invalid concurrency: ${sweep_concurrency}" >&2
    exit 2
  fi
done
UNSAFE_OVERRIDE_FLAG=""
AIPERF_EXPORT_CHECK='assert d["output_token_throughput"]["avg"] > 0, "no output tokens"; assert d.get("metadata", {}).get("submission_valid") is True, "submission_valid is not true"'
if (( DURATION < 900 )); then
  UNSAFE_OVERRIDE_FLAG="--unsafe-override"
  AIPERF_EXPORT_CHECK='assert d["output_token_throughput"]["avg"] > 0, "no output tokens"'
fi
if [[ -n "${LIVE_VLLM_PROFILE_ROLE:-}" ]]; then
  MIN_DURATION=60
fi
if [[ ! "$DURATION" =~ ^[1-9][0-9]*$ ]] || (( DURATION < MIN_DURATION || DURATION > 7200 )); then
  echo "usage: $0 <concurrency 1-2048> [duration_seconds ${MIN_DURATION}-7200]" >&2
  exit 2
fi

# Do not inherit the repository's legacy NAMESPACE setting. The live workflow
# targets the namespace currently carrying one valid deployed vLLM build.
NAMESPACE="$(discover_live_namespace LIVE_AIPERF_NAMESPACE)" || exit 1
BASE_URL="${BASE_URL:-http://llm-d-inference-gateway-istio.${NAMESPACE}.svc.cluster.local/v1}"
# The benchmark client is agentx-harness (an aiperf 0.12.0 fork) at a fixed
# commit, the same client the DeepSeek-V4.1-Flash reference measurements used.
# The uv base image carries no git, so the pinned commit installs from its
# GitHub tarball; dependencies resolve as of the reference freeze date because
# the fork has no lock file, so every run reports the same bits.
AIPERF_IMAGE="${AIPERF_IMAGE:-ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58}"
AIPERF_HARNESS_URL="${AIPERF_HARNESS_URL:-https://github.com/project-cb-lab/agentx-harness/archive/89b21867872a5bbc4b0676bf5005c404da5e9f94.tar.gz}"
AIPERF_HARNESS_EXCLUDE_NEWER="${AIPERF_HARNESS_EXCLUDE_NEWER:-2026-10-02T00:00:00Z}"
# AIPERF_TOKENIZER pins the HF tokenizer the client counts with; without it
# the tokenizer follows the served model name and floats at its HEAD revision.
AIPERF_TOKENIZER="${AIPERF_TOKENIZER:-}"
AIPERF_TOKENIZER_REVISION="${AIPERF_TOKENIZER_REVISION:-}"
if [[ -n "$AIPERF_TOKENIZER_REVISION" && -z "$AIPERF_TOKENIZER" ]]; then
  echo "AIPERF_TOKENIZER_REVISION requires AIPERF_TOKENIZER" >&2
  exit 2
fi
HF_SECRET="${HF_SECRET:-llm-d-hf-token}"
RESULTS_PVC="${RESULTS_PVC:-kimi-k3-build-cache}"
OUTPUT_ROOT="${OUTPUT_ROOT:-aiperf-agentx}"
MAX_CONTEXT_LENGTH="${MAX_CONTEXT_LENGTH:-}"
CONTEXT_ARGS=()
if [[ -n "$MAX_CONTEXT_LENGTH" ]]; then
  CONTEXT_ARGS+=(--max-context-length "$MAX_CONTEXT_LENGTH")
fi
TOPOLOGY="${TOPOLOGY:-auto}"
REQUESTED_TOPOLOGY="$TOPOLOGY"
KUBECTL_IMAGE="${KUBECTL_IMAGE:-docker.io/alpine/k8s:1.31.0}"
AIPERF_DATASET="${AIPERF_DATASET:-semianalysis_cc_traces_weka_062126}"
AIPERF_DATASET_SAMPLING="${AIPERF_DATASET_SAMPLING:-sequential}"
AIPERF_RANDOM_SEED="${AIPERF_RANDOM_SEED:-42}"
AIPERF_AGENTIC_CACHE_WARMUP_DURATION_WAS_SET="${AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS+x}"
AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS="${AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS:-5}"
AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE="${AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE:-}"
AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS="${AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS:-600}"
AIPERF_MEMORY_REQUEST="${AIPERF_MEMORY_REQUEST:-8Gi}"
AIPERF_MEMORY_LIMIT="${AIPERF_MEMORY_LIMIT:-32Gi}"
if [[ ! "$AIPERF_RANDOM_SEED" =~ ^[0-9]+$ ]]; then
  echo "AIPERF_RANDOM_SEED must be a non-negative integer" >&2
  exit 2
fi
if [[ -n "$AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE" ]]; then
  if [[ -n "$AIPERF_AGENTIC_CACHE_WARMUP_DURATION_WAS_SET" ]]; then
    echo "AIPERF cache warmup duration and requests per lane are mutually exclusive" >&2
    exit 2
  fi
  if [[ ! "$AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE" =~ ^[1-9][0-9]*$ ]] || (( AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE > 100 )); then
    echo "AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE must be 1-100" >&2
    exit 2
  fi
  AIPERF_AGENTIC_CACHE_WARMUP_FLAG="--warmup-requests-per-lane"
  AIPERF_AGENTIC_CACHE_WARMUP_VALUE="$AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE"
  AIPERF_AGENTIC_CACHE_WARMUP_DURATION_JSON=null
  AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_JSON="$AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_PER_LANE"
else
  if [[ ! "$AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS" =~ ^[1-9][0-9]*$ ]] || (( AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS > 300 )); then
    echo "AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS must be 1-300" >&2
    exit 2
  fi
  AIPERF_AGENTIC_CACHE_WARMUP_FLAG="--agentic-cache-warmup-duration"
  AIPERF_AGENTIC_CACHE_WARMUP_VALUE="$AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS"
  AIPERF_AGENTIC_CACHE_WARMUP_DURATION_JSON="$AIPERF_AGENTIC_CACHE_WARMUP_DURATION_SECONDS"
  AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_JSON=null
fi
if [[ ! "$AIPERF_MEMORY_REQUEST" =~ ^[1-9][0-9]*(Mi|Gi|Ti)$ ]] || [[ ! "$AIPERF_MEMORY_LIMIT" =~ ^[1-9][0-9]*(Mi|Gi|Ti)$ ]]; then
  echo "AIPERF_MEMORY_REQUEST and AIPERF_MEMORY_LIMIT must be memory quantities such as 64Gi" >&2
  exit 2
fi
if [[ ! "$AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS" =~ ^[1-9][0-9]*$ ]] || (( AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS > 3600 )); then
  echo "AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS must be 1-3600" >&2
  exit 2
fi
READY_TIMEOUT_SECONDS="${LIVE_AIPERF_READY_TIMEOUT_SECONDS:-1800}"
if [[ ! "$READY_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || (( READY_TIMEOUT_SECONDS < 60 || READY_TIMEOUT_SECONDS > 7200 )); then
  echo "LIVE_AIPERF_READY_TIMEOUT_SECONDS must be 60-7200" >&2
  exit 2
fi
BENCHMARK_QUEUE="$(require_live_benchmark_queue "$NAMESPACE")" || exit 1
QUEUE_LABEL=""
JOB_SUSPEND=true
if [[ -n "$BENCHMARK_QUEUE" ]]; then
  QUEUE_LABEL="    kueue.x-k8s.io/queue-name: \"${BENCHMARK_QUEUE}\""
else
  JOB_SUSPEND=false
fi

resolve_live_benchmark_source "$NAMESPACE"
echo "Benchmarking ${SOURCE_KIND} source ${SOURCE_REF} (${SOURCE_COMMIT})"

RUN_TIMESTAMP="$(date -u +%Y%m%d%H%M%S)"
SUBMIT_SUFFIX="${BENCHMARK_SUBMIT_SUFFIX:-$(printf '%06d' $((RANDOM % 1000000)))}"
CONCURRENCY_LABEL="$(concurrency_label "${SWEEP_CONCURRENCIES[@]}")"
CONCURRENCY_ARGS="${SWEEP_CONCURRENCIES[*]}"

# Preserve every occurrence in a sweep. A repeated concurrency gets a stable
# sample suffix (c<N>-r<M>) so a rerun cannot overwrite the earlier sample.
# Use indexed arrays only: the macOS system Bash is commonly version 3.2 and
# does not support associative arrays.
RUN_SPECS=()
for ((run_index = 0; run_index < ${#SWEEP_CONCURRENCIES[@]}; run_index++)); do
  sweep_concurrency="${SWEEP_CONCURRENCIES[$run_index]}"
  repeat_index=0
  repeat_count=0
  for ((scan_index = 0; scan_index < ${#SWEEP_CONCURRENCIES[@]}; scan_index++)); do
    [[ "${SWEEP_CONCURRENCIES[$scan_index]}" == "$sweep_concurrency" ]] || continue
    repeat_count=$((repeat_count + 1))
    if (( scan_index <= run_index )); then
      repeat_index=$((repeat_index + 1))
    fi
  done
  if (( repeat_count > 1 )); then
    output_name="c${sweep_concurrency}-r${repeat_index}"
  else
    output_name="c${sweep_concurrency}"
  fi
  RUN_SPECS+=("${sweep_concurrency}:${repeat_index}:${repeat_count}:${output_name}")
done
RUN_SPECS_ARGS="${RUN_SPECS[*]}"
# A vllm-profile bracket: the campaign names the role whose load the engines
# profile, and optionally the one sample to bracket — an empty sample
# brackets every sample of the sweep. A sample name outside the sweep is a
# configuration error, refused here rather than silently producing an
# unprofiled run.
VLLM_PROFILE_ROLE="${LIVE_VLLM_PROFILE_ROLE:-}"
VLLM_PROFILE_SAMPLE="${LIVE_VLLM_PROFILE_SAMPLE:-}"
VLLM_PROFILE_PREFIX="${LIVE_VLLM_PROFILE_PREFIX:-}"
VLLM_PROFILE_MAX_ITERATIONS="${LIVE_VLLM_PROFILE_MAX_ITERATIONS:-}"
VLLM_PROFILE_DELAY_ITERATIONS="${LIVE_VLLM_PROFILE_DELAY_ITERATIONS:-}"
VLLM_PROFILE_DELAY_SECONDS="${LIVE_VLLM_PROFILE_DELAY_SECONDS:-}"
if [[ -n "$VLLM_PROFILE_ROLE" ]]; then
  if [[ -z "$VLLM_PROFILE_PREFIX" ]]; then
    echo "LIVE_VLLM_PROFILE_ROLE requires LIVE_VLLM_PROFILE_PREFIX" >&2
    exit 2
  fi
  if [[ -n "$VLLM_PROFILE_SAMPLE" ]]; then
    sweep_sample_names=""
    sample_matched=0
    for run_spec in "${RUN_SPECS[@]}"; do
      IFS=: read -r _ _ _ output_name <<< "$run_spec"
      sweep_sample_names="${sweep_sample_names:+$sweep_sample_names }$output_name"
      [[ "$output_name" == "$VLLM_PROFILE_SAMPLE" ]] && sample_matched=1
    done
    if (( sample_matched == 0 )); then
      echo "LIVE_VLLM_PROFILE_SAMPLE ${VLLM_PROFILE_SAMPLE} is not one of this sweep's samples: ${sweep_sample_names}" >&2
      exit 2
    fi
  fi
fi
if [[ -n "${LIVE_AIPERF_RUN_ID:-}" ]]; then
  RUN_ID="$LIVE_AIPERF_RUN_ID"
elif (( ${#SWEEP_CONCURRENCIES[@]} == 1 )); then
  RUN_ID="agentx-c${CONCURRENCY_LABEL}-vllm-${SOURCE_SHORT}-${RUN_TIMESTAMP}"
else
  RUN_ID="agentx-sweep-c${CONCURRENCY_LABEL}-vllm-${SOURCE_SHORT}-${RUN_TIMESTAMP}"
fi
# Kubernetes names are limited to 63 characters; keep this stable for long
# comma-separated sweeps while retaining the complete run identity in output.
JOB_NAME="aiperf-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}"
OUTPUT_PATH="/workload/${OUTPUT_ROOT}/${RUN_ID}"
ARTIFACT_CONFIGMAP="aiperf-artifacts-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}"
# Campaign submissions stamp their ID on the Job so a cluster-side tail can
# select this campaign's benchmarks without matching unrelated live runs in
# the shared namespace; standalone live runs leave the label unset. The Job
# metadata and pod template label blocks sit at different indentation, so
# each gets its own fully indented line.
CAMPAIGN_JOB_LABEL=""
CAMPAIGN_POD_LABEL=""
if [[ -n "${LIVE_BENCHMARK_CAMPAIGN:-}" ]]; then
  CAMPAIGN_JOB_LABEL=$'    benchmark.llm-d.ai/campaign: "'"${LIVE_BENCHMARK_CAMPAIGN}"$'"\n    nm-hard.io/campaign-id: "'"${LIVE_BENCHMARK_CAMPAIGN}"$'"'
  CAMPAIGN_POD_LABEL=$'        benchmark.llm-d.ai/campaign: "'"${LIVE_BENCHMARK_CAMPAIGN}"$'"\n        nm-hard.io/campaign-id: "'"${LIVE_BENCHMARK_CAMPAIGN}"$'"'
fi
# The Job writes its artifacts to the results PVC, which can mount read-only
# on other node pools; the campaign passes the writable pool as k=v pairs.
NODE_SELECTOR_BLOCK=""
if [[ -n "${LIVE_BENCHMARK_NODE_SELECTOR:-}" ]]; then
  NODE_SELECTOR_BLOCK="      nodeSelector:"
  for pair in ${LIVE_BENCHMARK_NODE_SELECTOR//,/ }; do
    NODE_SELECTOR_BLOCK="${NODE_SELECTOR_BLOCK}
        ${pair/=/: }"
  done
fi
# A node the campaign config bans (dead resolver, unpullable images) is
# enforced with a required hostname NotIn affinity on the benchmark Job.
AFFINITY_BLOCK=""
if [[ -n "${LIVE_BENCHMARK_EXCLUDED_NODES:-}" ]]; then
  AFFINITY_BLOCK="      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: kubernetes.io/hostname
                    operator: NotIn
                    values:"
  for node in ${LIVE_BENCHMARK_EXCLUDED_NODES//,/ }; do
    AFFINITY_BLOCK="${AFFINITY_BLOCK}
                    - ${node}"
  done
fi
# Root-owned result trees need UID 0; SCC-restricted clusters refuse it. The
# campaign's job_run_as_user states which constraint binds, and drops the
# root group so the SCC-injected fsGroup owns the PVC writes.
SECURITY_CONTEXT_BLOCK="      securityContext:
        runAsUser: 0
        runAsGroup: 0"
if [[ -n "${LIVE_BENCHMARK_RUN_AS_USER:-}" ]]; then
  SECURITY_CONTEXT_BLOCK="      securityContext:
        runAsUser: ${LIVE_BENCHMARK_RUN_AS_USER}"
fi
ROUTER_RULES=""

# Discover the serving model from the cluster rather than baking a model name
# into this launcher. More than one model is an ambiguous benchmark target, so
# require an explicit MODEL_LABEL only in that exceptional case.
discover_live_serving_model "$NAMESPACE"

BASE_SELECTOR="${MODEL_LABEL_KEY:-llm-d.ai/model}=${MODEL_LABEL},${LIVE_SERVING_SELECTOR:-llm-d.ai/inference-serving=true}"
PREFILL_SELECTOR="${BASE_SELECTOR},llm-d.ai/role=prefill"
DECODE_SELECTOR="${BASE_SELECTOR},llm-d.ai/role=decode"
AGGREGATE_SELECTOR="${BASE_SELECTOR},!llm-d.ai/role"

# The profiling bracket driver reads these inside the Job; the blocks exist
# only for a profiled submission, so plain submissions render unchanged.
PROFILE_ENV_BLOCK=""
PROFILE_START_HOOK=""
PROFILE_WAIT_HOOK=""
PROFILE_STOP_HOOK=""
if [[ -n "$VLLM_PROFILE_ROLE" ]]; then
  PROFILE_ENV_BLOCK="            - name: VLLM_PROFILE_NAMESPACE
              value: \"${NAMESPACE}\"
            - name: VLLM_PROFILE_MODEL_LABEL
              value: \"${MODEL_LABEL}\"
            - name: VLLM_PROFILE_ROLE
              value: \"${VLLM_PROFILE_ROLE}\"
            - name: VLLM_PROFILE_PREFIX
              value: \"${VLLM_PROFILE_PREFIX}\"
            - name: VLLM_PROFILE_MAX_ITERATIONS
              value: \"${VLLM_PROFILE_MAX_ITERATIONS}\"
            - name: VLLM_PROFILE_DELAY_ITERATIONS
              value: \"${VLLM_PROFILE_DELAY_ITERATIONS}\""
  # The session opens partway into the sample, past the ramp-up. An explicit
  # delay_seconds lands at that absolute point of the load; without it the
  # heuristic opens prefill at the sample's midpoint, decode ten percent
  # later once prefill arrivals have filled its queues, aggregate sharing
  # prefill's midpoint.
  if [[ -n "$VLLM_PROFILE_DELAY_SECONDS" ]]; then
    if (( VLLM_PROFILE_DELAY_SECONDS >= DURATION )); then
      echo "LIVE_VLLM_PROFILE_DELAY_SECONDS ${VLLM_PROFILE_DELAY_SECONDS} must land inside the ${DURATION}s load; the remainder is the capture window" >&2
      exit 2
    fi
    PROFILE_START_DELAY="$VLLM_PROFILE_DELAY_SECONDS"
  else
    case "$VLLM_PROFILE_ROLE" in
      decode) PROFILE_START_DELAY=$(( DURATION * 6 / 10 )) ;;
      *) PROFILE_START_DELAY=$(( DURATION / 2 )) ;;
    esac
  fi
  # Each bracketed sample gets its own session prefix, so traces from
  # different concurrency levels stay distinguishable in one directory.
  PROFILE_START_HOOK="                if [[ -z \"${VLLM_PROFILE_SAMPLE}\" || \"\$output_name\" == \"${VLLM_PROFILE_SAMPLE}\" ]]; then
                  (
                    sleep ${PROFILE_START_DELAY}
                    VLLM_PROFILE_PREFIX=\"\$VLLM_PROFILE_PREFIX-\$output_name-${VLLM_PROFILE_ROLE}\" \\
                      \"\$aiperf_python\" /benchmark-input/vllm_profile.py start
                  ) &
                  PROFILE_STARTER=\$!
                fi"
  # The delayed start must land inside its own sample's window and report
  # its failure there, whatever the invocation's own status, before the
  # sweep moves on.
  PROFILE_WAIT_HOOK="                if [[ -n \"\${PROFILE_STARTER:-}\" ]]; then
                  if ! wait \"\$PROFILE_STARTER\"; then
                    echo \"profiler start failed for \$output_name\" >&2
                    status=1
                  fi
                  PROFILE_STARTER=
                fi"
  # The bracket closes here whatever the run's status. The stop is idempotent
  # on the engines, and the engines' self-stop at max_iterations never clears
  # the API server's session guard: a sample without this stop leaves every
  # later sample's start refused with 409 and unprofiled.
  PROFILE_STOP_HOOK="                if [[ -z \"${VLLM_PROFILE_SAMPLE}\" || \"\$output_name\" == \"${VLLM_PROFILE_SAMPLE}\" ]]; then
                  \"\$aiperf_python\" /benchmark-input/vllm_profile.py stop
                fi"
fi

prefill_pods="$(kubectl get pods -n "$NAMESPACE" -l "$PREFILL_SELECTOR" -o name)"
decode_pods="$(kubectl get pods -n "$NAMESPACE" -l "$DECODE_SELECTOR" -o name)"
aggregate_pods="$(kubectl get pods -n "$NAMESPACE" -l "$AGGREGATE_SELECTOR" -o name)"

if [[ "$TOPOLOGY" == auto ]]; then
  if [[ -n "$prefill_pods" || -n "$decode_pods" ]]; then
    TOPOLOGY=pd
  elif [[ -n "$aggregate_pods" ]]; then
    TOPOLOGY=aggregate
  else
    echo "No ${MODEL_LABEL} inference-serving pods found in ${NAMESPACE}" >&2
    exit 1
  fi
fi

case "$TOPOLOGY" in
pd)
  if [[ "$REQUESTED_TOPOLOGY" == auto && -n "$aggregate_pods" ]]; then
    echo "Both PD and aggregate ${MODEL_LABEL} pods exist in ${NAMESPACE}; refusing an ambiguous benchmark" >&2
    echo "Set TOPOLOGY=pd explicitly to benchmark PD during a rollout" >&2
    exit 1
  fi
  echo "Detected PD topology; the submitted Job will wait for prefill and decode pods"
  WAIT_SELECTORS="${PREFILL_SELECTOR} ${DECODE_SELECTOR}"
  ;;
aggregate)
  echo "Detected aggregate topology; the submitted Job will wait for aggregate pods"
  WAIT_SELECTORS="${AGGREGATE_SELECTOR}"
  ;;
*)
  echo "TOPOLOGY must be auto, pd, or aggregate (got: ${TOPOLOGY})" >&2
  exit 2
  ;;
esac

# Preserve the serving capacity used for this run so charts can normalize a
# result per prefill GPU, decode GPU, or total serving GPU later. Count GPU
# limits rather than assuming a particular machine shape.
gpu_count() {
  kubectl get pods -n "$NAMESPACE" -l "$1" \
    -o go-template='{{range .items}}{{range .spec.containers}}{{if .resources.limits}}{{with index .resources.limits "nvidia.com/gpu"}}{{.}}{{"\n"}}{{end}}{{end}}{{end}}{{end}}' \
    | awk 'NF { total += $1 } END { print total + 0 }'
}
PREFILL_GPU_COUNT="$(gpu_count "$PREFILL_SELECTOR")"
DECODE_GPU_COUNT="$(gpu_count "$DECODE_SELECTOR")"
TOTAL_GPU_COUNT="$(gpu_count "$BASE_SELECTOR")"
if (( TOTAL_GPU_COUNT == 0 )); then
  echo "Serving pods are not present yet; GPU counts will be recorded as zero in the submission snapshot"
fi

# Capture the exact serving and llm-d resources while submitting the run. The
# AIPerf pod also has narrowly scoped pod-list permission for cache resets.
POD_SNAPSHOT="$(mktemp "${TMPDIR:-/tmp}/aiperf-serving-pods.XXXXXX")"
JOB_MANIFEST="$(mktemp "${TMPDIR:-/tmp}/aiperf-job.XXXXXX")"
LLMD_SNAPSHOT="$(mktemp "${TMPDIR:-/tmp}/aiperf-llmd.XXXXXX")"
LLMD_SNAPSHOT_GZ="${LLMD_SNAPSHOT}.gz"
trap 'rm -f "$POD_SNAPSHOT" "$JOB_MANIFEST" "$LLMD_SNAPSHOT" "$LLMD_SNAPSHOT_GZ"' EXIT
kubectl get pods -n "$NAMESPACE" -l "$BASE_SELECTOR" -o yaml > "$POD_SNAPSHOT"
bash "$LLMD_CAPTURE_SCRIPT" "$NAMESPACE" "$MODEL_LABEL" > "$LLMD_SNAPSHOT"
gzip -c "$LLMD_SNAPSHOT" > "$LLMD_SNAPSHOT_GZ"

echo "Submitting ${JOB_NAME} in ${NAMESPACE}"
cat > "$JOB_MANIFEST" <<EOF
apiVersion: v1
kind: ServiceAccount
metadata:
  name: aiperf-cache-resetter
  namespace: ${NAMESPACE}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: aiperf-cache-resetter
  namespace: ${NAMESPACE}
rules:
  - apiGroups: [""]
    resources: ["pods"]
    verbs: ["get", "list", "watch"]
${ROUTER_RULES}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: aiperf-cache-resetter
  namespace: ${NAMESPACE}
subjects:
  - kind: ServiceAccount
    name: aiperf-cache-resetter
    namespace: ${NAMESPACE}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: aiperf-cache-resetter
---
apiVersion: batch/v1
kind: Job
metadata:
  name: ${JOB_NAME}
  namespace: ${NAMESPACE}
  labels:
${QUEUE_LABEL}
    benchmark.llm-d.ai/workload: inferencex-agentx-mvp
    benchmark.llm-d.ai/model: "${MODEL_LABEL}"
    benchmark.llm-d.ai/concurrency: "${CONCURRENCY_LABEL}"
    benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
${CAMPAIGN_JOB_LABEL}
  annotations:
    benchmark.llm-d.ai/source-ref: "${SOURCE_REF}"
    benchmark.llm-d.ai/source-kind: "${SOURCE_KIND}"
    benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
    benchmark.llm-d.ai/run-id: "${RUN_ID}"
spec:
  suspend: ${JOB_SUSPEND}
  backoffLimit: 0
  template:
    metadata:
      labels:
        benchmark.llm-d.ai/workload: inferencex-agentx-mvp
        benchmark.llm-d.ai/model: "${MODEL_LABEL}"
        benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
${CAMPAIGN_POD_LABEL}
      annotations:
        benchmark.llm-d.ai/source-ref: "${SOURCE_REF}"
        benchmark.llm-d.ai/source-kind: "${SOURCE_KIND}"
        benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
    spec:
      serviceAccountName: aiperf-cache-resetter
      restartPolicy: Never
${NODE_SELECTOR_BLOCK}
${AFFINITY_BLOCK}
      # The shared results PVC is root-owned from the legacy AIPerf image;
      # the NGC image otherwise runs as UID 1000 and cannot create artifacts.
${SECURITY_CONTEXT_BLOCK}
      initContainers:
        - name: wait-for-serving
          image: ${KUBECTL_IMAGE}
          imagePullPolicy: IfNotPresent
          command: ["/bin/sh", "-c"]
          args:
            - |
              set -eu
              deadline=\$(( \$(date +%s) + ${READY_TIMEOUT_SECONDS} ))
              for selector in ${WAIT_SELECTORS}; do
                while :; do
                  if [ "\$(date +%s)" -ge "\$deadline" ]; then
                    echo "Timed out waiting for serving pods matching \$selector" >&2
                    exit 1
                  fi
                  pods=\$(kubectl get pods -n "${NAMESPACE}" -l "\$selector" -o name)
                  if [ -n "\$pods" ] && kubectl wait -n "${NAMESPACE}" --for=condition=Ready pod -l "\$selector" --timeout=15s; then
                    break
                  fi
                  sleep 15
                done
              done
              mkdir -p "${OUTPUT_PATH}"
              : > "${OUTPUT_PATH}/serving-pods.txt"
              for selector in ${WAIT_SELECTORS}; do
                kubectl get pods -n "${NAMESPACE}" -l "\$selector" \\
                  -o jsonpath='{range .items[*]}{.metadata.name}{"\\n"}{end}' >> "${OUTPUT_PATH}/serving-pods.txt"
              done
              test -s "${OUTPUT_PATH}/serving-pods.txt"
          volumeMounts:
            - name: workload
              mountPath: /workload
      containers:
        - name: aiperf
          image: ${AIPERF_IMAGE}
          imagePullPolicy: IfNotPresent
          command: ["/bin/bash", "-lc"]
          args:
            - |
              set -euo pipefail
              output_root=${OUTPUT_PATH}
              export UV_CACHE_DIR=/tmp/uv-cache
              # crick, an aiperf dependency, publishes no aarch64 wheels; its
              # source build needs gcc and libc headers, neither of which the
              # uv slim image carries (libc6-dev is only a Recommends of gcc,
              # so --no-install-recommends alone skips it).
              if [ "\$(uname -m)" = "aarch64" ]; then
                apt-get update -qq && apt-get install -y -qq --no-install-recommends gcc libc6-dev
              fi
              uv venv -q --python 3.12 /tmp/aiperf-venv
              uv pip install -q --python /tmp/aiperf-venv/bin/python \\
                "aiperf @ ${AIPERF_HARNESS_URL}" \\
                --exclude-newer "${AIPERF_HARNESS_EXCLUDE_NEWER}"
              aiperf_python=/tmp/aiperf-venv/bin/python3
              aiperf_bin=/tmp/aiperf-venv/bin/aiperf
              tokenizer_args=()
              if [[ -n "${AIPERF_TOKENIZER}" ]]; then
                tokenizer_args+=(--tokenizer "${AIPERF_TOKENIZER}")
                if [[ -n "${AIPERF_TOKENIZER_REVISION}" ]]; then
                  tokenizer_args+=(--tokenizer-revision "${AIPERF_TOKENIZER_REVISION}")
                fi
              fi
              export HF_HUB_OFFLINE=0 TRANSFORMERS_OFFLINE=0
              model_deadline=\$(( \$(date +%s) + 300 ))
              while :; do
                if model=\$("\$aiperf_python" -c 'import json,sys,urllib.request; payload=json.load(urllib.request.urlopen(sys.argv[1], timeout=30)); models=payload.get("data", []); assert len(models) == 1, f"expected exactly one served model, got {models!r}"; print(models[0]["id"])' "${BASE_URL}/models" 2>&1); then
                  break
                fi
                if (( \$(date +%s) >= model_deadline )); then
                  echo "Model discovery failed after 300 seconds: \$model" >&2
                  exit 1
                fi
                sleep 5
              done
              # Warm the HF cache for the tokenizer aiperf will load, so the
              # run does not spend its configuration timeout on the download.
              if [[ -n "${AIPERF_TOKENIZER}" && -n "${AIPERF_TOKENIZER_REVISION}" ]]; then
                "\$aiperf_python" -c 'import sys; from transformers import AutoTokenizer; AutoTokenizer.from_pretrained(sys.argv[1], revision=sys.argv[2], trust_remote_code=True)' "${AIPERF_TOKENIZER}" "${AIPERF_TOKENIZER_REVISION}"
              elif [[ -n "${AIPERF_TOKENIZER}" ]]; then
                "\$aiperf_python" -c 'import sys; from transformers import AutoTokenizer; AutoTokenizer.from_pretrained(sys.argv[1], trust_remote_code=True)' "${AIPERF_TOKENIZER}"
              else
                "\$aiperf_python" -c 'import sys; from transformers import AutoTokenizer; AutoTokenizer.from_pretrained(sys.argv[1], trust_remote_code=True)' "\$model"
              fi
              overall_status=0
              for run_spec in ${RUN_SPECS_ARGS}; do
                IFS=: read -r concurrency repeat_index repeat_count output_name <<< "\$run_spec"
                # A profiled sweep brackets the engine as it serves; the
                # cold-cache reset between samples is reference-measurement
                # protocol and is skipped.
                if [[ -z "\${VLLM_PROFILE_PREFIX:-}" ]]; then
                  echo "Clearing every prefill and decode vLLM prefix cache before c\$concurrency"
                  "\$aiperf_python" /benchmark-input/reset-prefix-caches.py
                fi
${PROFILE_START_HOOK}
                output="\$output_root/\$output_name"
                if (( repeat_count > 1 )); then
                  run_suffix="c\$concurrency-r\$repeat_index"
                else
                  run_suffix="c\$concurrency"
                fi
                mkdir -p "\$output"
                # Keep the exact source details with the AIPerf output, not
                # only in ephemeral Kubernetes metadata.
                printf '{\n  "run_id": "%s-%s",\n  "model_label": "%s",\n  "model": "%s",\n  "source_kind": "%s",\n  "source_ref": "%s",\n  "source_commit": "%s",\n  "topology": "%s",\n  "prefill_gpu_count": %s,\n  "decode_gpu_count": %s,\n  "total_gpu_count": %s,\n  "concurrency": %s,\n  "repeat_index": %s,\n  "repeat_count": %s,\n  "duration_seconds": %s,\n  "dataset": "%s",\n  "dataset_sampling_strategy": "%s",\n  "random_seed": %s,\n  "agentic_cache_warmup_duration_seconds": %s,\n  "agentic_cache_warmup_requests_per_lane": %s,\n  "agentic_warmup_grace_period_seconds": %s,\n  "aiperf_harness": "%s",\n  "tokenizer": "%s",\n  "tokenizer_revision": "%s"\n}\n' \\
                  "${RUN_ID}" "\$run_suffix" "${MODEL_LABEL}" "\$model" "${SOURCE_KIND}" "${SOURCE_REF}" "${SOURCE_COMMIT}" "${TOPOLOGY}" "${PREFILL_GPU_COUNT}" "${DECODE_GPU_COUNT}" "${TOTAL_GPU_COUNT}" "\$concurrency" "\$repeat_index" "\$repeat_count" "${DURATION}" "${AIPERF_DATASET}" "${AIPERF_DATASET_SAMPLING}" "${AIPERF_RANDOM_SEED}" "${AIPERF_AGENTIC_CACHE_WARMUP_DURATION_JSON}" "${AIPERF_AGENTIC_CACHE_WARMUP_REQUESTS_JSON}" "${AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS}" "${AIPERF_HARNESS_URL}" "${AIPERF_TOKENIZER:-\$model}" "${AIPERF_TOKENIZER_REVISION:-unpinned}" \\
                  > "\$output/benchmark-metadata.json"
                # Synthesized agentic warmup does not honor the generic warmup grace flag.
                if "\$aiperf_python" -c 'import ctypes, os, sys; r = ctypes.CDLL(None, use_errno=True).prctl(41, 1, 0, 0, 0); print("THP disabled" if r == 0 else "WARNING: PR_SET_THP_DISABLE failed errno=%d" % ctypes.get_errno(), file=sys.stderr, flush=True); os.execv(sys.argv[1], sys.argv[1:])' \\
                  "\$aiperf_bin" profile \\
                  --scenario agentx \\
                  --url ${BASE_URL} \\
                  --model "\$model" \\
                  \${tokenizer_args+"\${tokenizer_args[@]}"} \\
                  ${CONTEXT_ARGS[@]+"${CONTEXT_ARGS[@]}"} \\
                  --endpoint-type chat \\
                  --public-dataset ${AIPERF_DATASET} \\
                  --concurrency "\$concurrency" \\
                  --benchmark-duration ${DURATION} ${UNSAFE_OVERRIDE_FLAG} \\
                  --failed-request-threshold 0.10 \\
                  ${AIPERF_AGENTIC_CACHE_WARMUP_FLAG} ${AIPERF_AGENTIC_CACHE_WARMUP_VALUE} \\
                  --agentic-warmup-grace-period ${AIPERF_AGENTIC_WARMUP_GRACE_PERIOD_SECONDS} \\
                  --dataset-sampling-strategy ${AIPERF_DATASET_SAMPLING} \\
                  --random-seed ${AIPERF_RANDOM_SEED} \\
                  --use-server-token-count \\
                  --no-server-metrics \\
                  --output-artifact-dir "\$output" \\
                  --ui none; then
                  status=0
                else
                  status=\$?
                fi
                if (( status == 0 )) && [[ ! -f "\$output/profile_export_aiperf.json" ]]; then
                  echo "no profile_export_aiperf.json under \$output" >&2
                  status=4
                fi
                if (( status == 0 )); then
                  "\$aiperf_python" -c 'import json,sys; d=json.load(open(sys.argv[1])); ${AIPERF_EXPORT_CHECK}' "\$output/profile_export_aiperf.json" || status=5
                fi
${PROFILE_WAIT_HOOK}
${PROFILE_STOP_HOOK}
                cp /benchmark-input/serving-pods.yaml "\$output/serving-pods.yaml"
                cp /benchmark-input/aiperf-job.yaml "\$output/aiperf-job.yaml"
                "\$aiperf_python" -c 'import gzip,pathlib,sys; pathlib.Path(sys.argv[2]).write_bytes(gzip.decompress(pathlib.Path(sys.argv[1]).read_bytes()))' \
                  /benchmark-input/llm-d-deployment.yaml.gz "\$output/llm-d-deployment.yaml"
                # A profiled load's e2e numbers are not benchmark evidence and
                # get no report rendering.
                if [[ -f "\$output/profile_export_aiperf.json" && -z "\${VLLM_PROFILE_ROLE:-}" ]]; then
                  "\$aiperf_python" /benchmark-input/aiperf_report.py run "\$output"
                fi
                (( status == 0 )) || overall_status=\$status
              done
              if [[ -z "\${VLLM_PROFILE_ROLE:-}" ]]; then
                "\$aiperf_python" /benchmark-input/aiperf_report.py index "\$output_root"
              fi
              exit "\$overall_status"
          env:
            - name: HF_HOME
              value: /workload/.cache/huggingface
            - name: HF_HUB_OFFLINE
              value: "0"
            - name: TRANSFORMERS_OFFLINE
              value: "0"
            - name: HF_TOKEN
              valueFrom:
                secretKeyRef:
                  name: ${HF_SECRET}
                  key: HF_TOKEN
            - name: AIPERF_DATASET_CONFIGURATION_TIMEOUT
              value: "1800"
            - name: AIPERF_SERVICE_PROFILE_CONFIGURE_TIMEOUT
              value: "1800"
            # Pin the correlation-header behavior off, matching the reference
            # measurements: no synthetic session affinity headers.
            - name: AIPERF_HTTP_X_SESSION_ID_FROM_CORRELATION_ID
              value: "false"
            - name: AIPERF_HTTP_X_DYNAMO_SESSION_ID_FROM_CORRELATION_ID
              value: "false"
            - name: AIPERF_NAMESPACE
              value: "${NAMESPACE}"
            - name: MODEL_LABEL
              value: "${MODEL_LABEL}"
            - name: MODEL_LABEL_KEY
              value: "${MODEL_LABEL_KEY:-llm-d.ai/model}"
            - name: LIVE_SERVING_SELECTOR
              value: "${LIVE_SERVING_SELECTOR:-llm-d.ai/inference-serving=true}"
            - name: MAX_CONTEXT_LENGTH
              value: "${MAX_CONTEXT_LENGTH}"
            # The engines run a CPU offload tier; leaving it warm between
            # concurrency levels would leak prefix hits across measurements.
            - name: RESET_EXTERNAL
              value: "1"
${PROFILE_ENV_BLOCK}
          resources:
            requests:
              cpu: "4"
              memory: ${AIPERF_MEMORY_REQUEST}
            limits:
              cpu: "16"
              memory: ${AIPERF_MEMORY_LIMIT}
              ephemeral-storage: 20Gi
          volumeMounts:
            - name: workload
              mountPath: /workload
            - name: benchmark-input
              mountPath: /benchmark-input
              readOnly: true
      volumes:
        - name: workload
          persistentVolumeClaim:
            claimName: ${RESULTS_PVC}
        - name: benchmark-input
          configMap:
            name: ${ARTIFACT_CONFIGMAP}
EOF

# The fonts bundle ships with the source bundle only while it fits the
# ConfigMap size cap; bash 3.2 treats an empty array as unset under set -u.
FONT_FLAGS=()
if [[ -f "$FONTS_BUNDLE" ]]; then
  FONT_FLAGS+=(--from-file=crucible-fonts.css.gz="$FONTS_BUNDLE")
fi
# The report's scripts and styles stage flat beside dashboard_common.py;
# report_asset() resolves that layout, so every asset lands by basename.
ASSET_FLAGS=()
for asset in "${SCRIPT_DIR}/../report_assets"/*; do
  if [[ -f "$asset" ]]; then
    ASSET_FLAGS+=("--from-file=$(basename "$asset")=$asset")
  fi
done

kubectl create configmap "$ARTIFACT_CONFIGMAP" -n "$NAMESPACE" \
  --from-file=serving-pods.yaml="$POD_SNAPSHOT" \
  --from-file=aiperf-job.yaml="$JOB_MANIFEST" \
  --from-file=aiperf_report.py="$REPORTER_SCRIPT" \
  --from-file=reset-prefix-caches.py="$RESET_SCRIPT" \
  --from-file=serving_discovery.py="${SCRIPT_DIR}/../serving_discovery.py" \
  --from-file=vllm_profile.py="${SCRIPT_DIR}/../vllm_profile.py" \
  --from-file=llm-d-deployment.yaml.gz="$LLMD_SNAPSHOT_GZ" \
  --from-file=gen_interactivity_chart.py="$GENERATOR_SCRIPT" \
  --from-file=overlay_dashboards.py="$OVERLAY_SCRIPT" \
  --from-file=dashboard_common.py="$DASHBOARD_COMMON" \
  ${FONT_FLAGS[@]+"${FONT_FLAGS[@]}"} \
  ${ASSET_FLAGS[@]+"${ASSET_FLAGS[@]}"} \
  --dry-run=client -o yaml | kubectl create -f -
kubectl apply -f "$JOB_MANIFEST"

if [[ -n "$BENCHMARK_QUEUE" ]]; then
  echo "Job queued: ${JOB_NAME} (Kueue LocalQueue ${NAMESPACE}/${BENCHMARK_QUEUE})"
else
  echo "Job queued: ${JOB_NAME} (direct admission)"
fi
echo "Benchmark source: ${SOURCE_KIND} ${SOURCE_REF} (${SOURCE_COMMIT})"
echo "aiperf client: agentx-harness ${AIPERF_HARNESS_URL} (deps as of ${AIPERF_HARNESS_EXCLUDE_NEWER})"
echo "Logs: kubectl logs -n ${NAMESPACE} -f job/${JOB_NAME}"
for run_spec in "${RUN_SPECS[@]}"; do
  IFS=: read -r reported_concurrency reported_repeat reported_count reported_output_name <<< "$run_spec"
  echo "Artifacts: ${RESULTS_PVC}:${OUTPUT_PATH}/${reported_output_name}"
  echo "Portable report: ${RESULTS_PVC}:${OUTPUT_PATH}/${reported_output_name}/report.html"
done
