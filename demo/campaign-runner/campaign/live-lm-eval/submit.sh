#!/usr/bin/env bash
set -euo pipefail

# Submit one lm-eval Job that evaluates the configured task list once per
# concurrency. Usage: ./submit.sh <concurrency|comma-separated-sweep> <tasks> [num_fewshot] [max_gen_toks] [timeout_seconds] [extra_args...]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../live-lib.sh"

CONCURRENCY="${1:-}"
TASKS="${2:-}"
NUM_FEWSHOT="${3:-${LM_EVAL_NUM_FEWSHOT:-5}}"
MAX_GEN_TOKS="${4:-${LM_EVAL_MAX_GEN_TOKS:-1024}}"
TIMEOUT_SECONDS="${5:-${LM_EVAL_TIMEOUT_SECONDS:-7200}}"
# Extra lm-eval arguments pass through verbatim. Each is shell-quoted into
# the rendered Job script so no value can alter the script around it.
LM_EVAL_ARGS_QUOTED=""
LM_EVAL_ARGS_DISPLAY=""
if (( $# >= 6 )); then
  for lm_eval_arg in "${@:6}"; do
    LM_EVAL_ARGS_QUOTED+=" $(printf '%q' "$lm_eval_arg")"
  done
  LM_EVAL_ARGS_DISPLAY="${*:6}"
fi
IFS=',' read -r -a SWEEP_CONCURRENCIES <<< "$CONCURRENCY"
IFS=',' read -r -a TASK_LIST <<< "$TASKS"

if (( ${#SWEEP_CONCURRENCIES[@]} == 0 )) || [[ -z "$TASKS" ]]; then
  echo "usage: $0 <concurrency|comma-separated-sweep> <tasks> [num_fewshot] [max_gen_toks] [timeout_seconds] [extra_args...]" >&2
  exit 2
fi
for sweep_concurrency in "${SWEEP_CONCURRENCIES[@]}"; do
  if [[ ! "$sweep_concurrency" =~ ^[1-9][0-9]*$ ]] || (( sweep_concurrency > 2048 )); then
    echo "invalid concurrency: ${sweep_concurrency} (expected 1-2048)" >&2
    exit 2
  fi
done
if (( ${#TASK_LIST[@]} > 8 )); then
  echo "too many tasks: ${#TASK_LIST[@]} (expected 1-8)" >&2
  exit 2
fi
for task in "${TASK_LIST[@]}"; do
  if [[ ! "$task" =~ ^[a-z0-9_]{1,64}$ ]]; then
    echo "invalid task name: ${task} (expected [a-z0-9_]{1,64})" >&2
    exit 2
  fi
done
for ((task_index = 0; task_index < ${#TASK_LIST[@]}; task_index++)); do
  for ((earlier_task = 0; earlier_task < task_index; earlier_task++)); do
    if [[ "${TASK_LIST[$earlier_task]}" == "${TASK_LIST[$task_index]}" ]]; then
      echo "duplicate task: ${TASK_LIST[$task_index]}" >&2
      exit 2
    fi
  done
done
if [[ ! "$NUM_FEWSHOT" =~ ^[0-9]+$ ]] || (( NUM_FEWSHOT > 32 )); then
  echo "invalid num_fewshot: ${NUM_FEWSHOT} (expected 0-32)" >&2
  exit 2
fi
if [[ ! "$MAX_GEN_TOKS" =~ ^[1-9][0-9]*$ ]] || (( MAX_GEN_TOKS < 16 || MAX_GEN_TOKS > 4096 )); then
  echo "invalid max_gen_toks: ${MAX_GEN_TOKS} (expected 16-4096)" >&2
  exit 2
fi
if [[ ! "$TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || (( TIMEOUT_SECONDS < 300 || TIMEOUT_SECONDS > 21600 )); then
  echo "invalid timeout: ${TIMEOUT_SECONDS} (expected 300-21600 seconds)" >&2
  exit 2
fi

NAMESPACE="$(discover_live_namespace LIVE_LM_EVAL_NAMESPACE)" || exit 1
echo "Using namespace: ${NAMESPACE}"
BENCHMARK_QUEUE="$(require_live_benchmark_queue "$NAMESPACE")" || exit 1
QUEUE_LABEL=""
JOB_SUSPEND=true
if [[ -n "$BENCHMARK_QUEUE" ]]; then
  QUEUE_LABEL="    kueue.x-k8s.io/queue-name: \"${BENCHMARK_QUEUE}\""
else
  JOB_SUSPEND=false
fi

BASE_URL="${BASE_URL:-http://llm-d-inference-gateway-istio.${NAMESPACE}.svc.cluster.local/v1}"
# Digest-pinned base; the exact lm-eval version below is installed into a
# fresh venv at Job start, so every run of a campaign reports the same bits.
LM_EVAL_IMAGE="${LM_EVAL_IMAGE:-ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58}"
LM_EVAL_VERSION="${LM_EVAL_VERSION:-0.4.13}"
HF_SECRET="${HF_SECRET:-llm-d-hf-token}"
RESULTS_PVC="${RESULTS_PVC:-kimi-k3-build-cache}"
OUTPUT_ROOT="${OUTPUT_ROOT:-lm-eval-agentx}"
READY_TIMEOUT="${READY_TIMEOUT:-1800s}"

resolve_live_benchmark_source "$NAMESPACE"

discover_live_serving_model "$NAMESPACE"

BASE_SELECTOR="${MODEL_LABEL_KEY:-llm-d.ai/model}=${MODEL_LABEL},${LIVE_SERVING_SELECTOR:-llm-d.ai/inference-serving=true}"
echo "Waiting up to ${READY_TIMEOUT} for serving pods matching ${BASE_SELECTOR}..."
kubectl wait -n "$NAMESPACE" \
  --for=condition=Ready pod \
  -l "$BASE_SELECTOR" \
  --timeout="$READY_TIMEOUT"

# Record the serving capacity the eval ran against; accuracy comparisons read
# it from benchmark-metadata.json later. Count GPU limits rather than assuming
# a machine shape.
gpu_count() {
  kubectl get pods -n "$NAMESPACE" -l "$1" \
    -o go-template='{{range .items}}{{range .spec.containers}}{{if .resources.limits}}{{with index .resources.limits "nvidia.com/gpu"}}{{.}}{{"\n"}}{{end}}{{end}}{{end}}{{end}}' \
    | awk 'NF { total += $1 } END { print total + 0 }'
}
TOTAL_GPU_COUNT="$(gpu_count "$BASE_SELECTOR")"

RUN_TIMESTAMP="$(date -u +%Y%m%d%H%M%S)"
SUBMIT_SUFFIX="${BENCHMARK_SUBMIT_SUFFIX:-$(printf '%06d' $((RANDOM % 1000000)))}"
CONCURRENCY_LABEL="$(concurrency_label "${SWEEP_CONCURRENCIES[@]}")"
TASKS_CSV="$(IFS=,; echo "${TASK_LIST[*]}")"
TASKS_JSON="["
for ((task_index = 0; task_index < ${#TASK_LIST[@]}; task_index++)); do
  (( task_index == 0 )) || TASKS_JSON+=", "
  TASKS_JSON+="\"${TASK_LIST[$task_index]}\""
done
TASKS_JSON+="]"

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
# The profiling driver lists serving pods through the Kubernetes API; the
# eval Job otherwise runs on the default ServiceAccount, which cannot.
PROFILE_RBAC=""
PROFILE_SA_LINE=""
PROFILE_ENV_BLOCK=""
PROFILE_START_HOOK=""
PROFILE_STOP_HOOK=""
if [[ -n "$VLLM_PROFILE_ROLE" ]]; then
  PROFILE_RBAC="apiVersion: v1
kind: ServiceAccount
metadata:
  name: lm-eval-profile-driver
  namespace: ${NAMESPACE}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: lm-eval-profile-driver
  namespace: ${NAMESPACE}
rules:
  - apiGroups: [\"\"]
    resources: [\"pods\"]
    verbs: [\"get\", \"list\", \"watch\"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: lm-eval-profile-driver
  namespace: ${NAMESPACE}
subjects:
  - kind: ServiceAccount
    name: lm-eval-profile-driver
    namespace: ${NAMESPACE}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: lm-eval-profile-driver
---
"
  PROFILE_SA_LINE="      serviceAccountName: lm-eval-profile-driver"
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
  # Each bracketed sample gets its own session prefix, so traces from
  # different concurrency levels stay distinguishable in one directory. Eval
  # samples are not duration-bounded, so the session opens at the sample's
  # start rather than partway through.
  PROFILE_START_HOOK="                if [[ -z \"${VLLM_PROFILE_SAMPLE}\" || \"\$output_name\" == \"${VLLM_PROFILE_SAMPLE}\" ]]; then
                  VLLM_PROFILE_PREFIX=\"\$VLLM_PROFILE_PREFIX-\$output_name-${VLLM_PROFILE_ROLE}\" \\
                    /tmp/eval-venv/bin/python /benchmark-input/vllm_profile.py start
                fi"
  # The stop is idempotent: with max_iterations set the engines may already
  # have stopped themselves at the bound.
  PROFILE_STOP_HOOK="                if [[ -z \"${VLLM_PROFILE_SAMPLE}\" || \"\$output_name\" == \"${VLLM_PROFILE_SAMPLE}\" ]]; then
                  /tmp/eval-venv/bin/python /benchmark-input/vllm_profile.py stop
                fi"
fi
RUN_ID="${LIVE_LM_EVAL_RUN_ID:-lm-eval-sweep-c${CONCURRENCY_LABEL}-vllm-${SOURCE_SHORT}-${RUN_TIMESTAMP}}"
JOB_NAME="lm-eval-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}"
ARTIFACT_CONFIGMAP="lm-eval-artifacts-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}"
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
OUTPUT_PATH="/workload/${OUTPUT_ROOT}/${RUN_ID}"

echo "Preparing the benchmark Job..."

POD_SNAPSHOT="$(mktemp "${TMPDIR:-/tmp}/lm-eval-serving-pods.XXXXXX")"
JOB_MANIFEST="$(mktemp "${TMPDIR:-/tmp}/lm-eval-job.XXXXXX")"
trap 'rm -f "$POD_SNAPSHOT" "$JOB_MANIFEST"' EXIT
kubectl get pods -n "$NAMESPACE" -l "$BASE_SELECTOR" -o yaml > "$POD_SNAPSHOT"

TOTAL_DURATION=$(( ${#SWEEP_CONCURRENCIES[@]} * TIMEOUT_SECONDS + 1800 ))
cat > "$JOB_MANIFEST" <<EOF
${PROFILE_RBAC}apiVersion: batch/v1
kind: Job
metadata:
  name: ${JOB_NAME}
  namespace: ${NAMESPACE}
  labels:
${QUEUE_LABEL}
    benchmark.llm-d.ai/workload: lm-eval-agentx
    benchmark.llm-d.ai/model: "${MODEL_LABEL}"
    benchmark.llm-d.ai/concurrency: "${CONCURRENCY_LABEL}"
    benchmark.llm-d.ai/job: "${JOB_NAME}"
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
  activeDeadlineSeconds: ${TOTAL_DURATION}
  template:
    metadata:
      labels:
        benchmark.llm-d.ai/workload: lm-eval-agentx
        benchmark.llm-d.ai/model: "${MODEL_LABEL}"
        benchmark.llm-d.ai/job: "${JOB_NAME}"
        benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
${CAMPAIGN_POD_LABEL}
      annotations:
        benchmark.llm-d.ai/source-ref: "${SOURCE_REF}"
        benchmark.llm-d.ai/source-kind: "${SOURCE_KIND}"
        benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
    spec:
      restartPolicy: Never
${PROFILE_SA_LINE}
${NODE_SELECTOR_BLOCK}
${AFFINITY_BLOCK}
      # The shared results PVC is root-owned; the eval must write artifacts.
${SECURITY_CONTEXT_BLOCK}
      containers:
        - name: lm-eval
          image: ${LM_EVAL_IMAGE}
          imagePullPolicy: IfNotPresent
          command: ["/bin/bash", "-lc"]
          args:
            - |
              set -euo pipefail
              output_root=${OUTPUT_PATH}
              export UV_CACHE_DIR=/tmp/uv-cache
              uv venv /tmp/eval-venv
              uv pip install --python /tmp/eval-venv/bin/python "lm-eval[api]==${LM_EVAL_VERSION}"
              model_deadline=\$(( \$(date +%s) + 300 ))
              while :; do
                if model=\$(/tmp/eval-venv/bin/python -c 'import json,sys,urllib.request; payload=json.load(urllib.request.urlopen(sys.argv[1], timeout=30)); models=payload.get("data", []); assert len(models) == 1, f"expected exactly one served model, got {models!r}"; print(models[0]["id"])' "${BASE_URL}/models" 2>&1); then
                  break
                fi
                if (( \$(date +%s) >= model_deadline )); then
                  echo "Model discovery failed after 300 seconds: \$model" >&2
                  exit 1
                fi
                sleep 5
              done
              overall_status=0
              for run_spec in ${RUN_SPECS_ARGS}; do
                IFS=: read -r concurrency repeat_index repeat_count output_name <<< "\$run_spec"
                output="\$output_root/\$output_name"
                mkdir -p "\$output"
                start_time=\$(date +%s)
                echo "Running lm-eval ${TASKS_CSV} at concurrency \$concurrency (sample \$output_name)"
${PROFILE_START_HOOK}
                if /tmp/eval-venv/bin/lm-eval --model local-chat-completions \\
                  --model_args "model=\$model,base_url=${BASE_URL}/chat/completions,num_concurrent=\$concurrency,max_retries=3,max_gen_toks=${MAX_GEN_TOKS},timeout=300" \\
                  ${LM_EVAL_ARGS_QUOTED} --tasks ${TASKS_CSV} \\
                  --num_fewshot ${NUM_FEWSHOT} \\
                  --output_path "\$output" \\
                  --log_samples; then
                  status=0
                else
                  status=\$?
                fi
                end_time=\$(date +%s)
${PROFILE_STOP_HOOK}
                # TASKS_JSON carries embedded quotes; only single quotes here
                # survive the Job shell's re-parse of the rendered heredoc.
                printf '{\n  "run_id": "%s-%s",\n  "model_label": "%s",\n  "model": "%s",\n  "source_kind": "%s",\n  "source_ref": "%s",\n  "source_commit": "%s",\n  "total_gpu_count": %s,\n  "concurrency": %s,\n  "repeat_index": %s,\n  "repeat_count": %s,\n  "tasks": %s,\n  "num_fewshot": %s,\n  "max_gen_toks": %s,\n  "timeout_seconds": %s,\n  "start_time": %s,\n  "end_time": %s\n}\n' \\
                  "${RUN_ID}" "\$output_name" "${MODEL_LABEL}" "\$model" "${SOURCE_KIND}" "${SOURCE_REF}" "${SOURCE_COMMIT}" "${TOTAL_GPU_COUNT}" "\$concurrency" "\$repeat_index" "\$repeat_count" '${TASKS_JSON}' "${NUM_FEWSHOT}" "${MAX_GEN_TOKS}" "${TIMEOUT_SECONDS}" "\$start_time" "\$end_time" \\
                  > "\$output/benchmark-metadata.json"
                cp /benchmark-input/serving-pods.yaml "\$output/serving-pods.yaml"
                cp /benchmark-input/lm-eval-job.yaml "\$output/lm-eval-job.yaml"
                (( status == 0 )) || overall_status=\$status
              done
              exit "\$overall_status"
          env:
            - name: HF_HOME
              value: /workload/.cache/huggingface
            - name: HF_TOKEN
              valueFrom:
                secretKeyRef:
                  name: ${HF_SECRET}
                  key: HF_TOKEN
${PROFILE_ENV_BLOCK}
          resources:
            requests:
              cpu: "4"
              memory: 8Gi
            limits:
              cpu: "16"
              memory: 32Gi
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

kubectl create configmap "$ARTIFACT_CONFIGMAP" -n "$NAMESPACE" \
  --from-file=serving-pods.yaml="$POD_SNAPSHOT" \
  --from-file=lm-eval-job.yaml="$JOB_MANIFEST" \
  --from-file=serving_discovery.py="${SCRIPT_DIR}/../serving_discovery.py" \
  --from-file=vllm_profile.py="${SCRIPT_DIR}/../vllm_profile.py" \
  --dry-run=client -o yaml | kubectl create -f -
kubectl apply -f "$JOB_MANIFEST"

if [[ -n "$BENCHMARK_QUEUE" ]]; then
  echo "Job queued: ${JOB_NAME} (Kueue LocalQueue ${NAMESPACE}/${BENCHMARK_QUEUE})"
else
  echo "Job queued: ${JOB_NAME} (direct admission)"
fi
echo "Benchmark source: ${SOURCE_KIND} ${SOURCE_REF} (${SOURCE_COMMIT})"
echo "lm-eval image: ${LM_EVAL_IMAGE}"
echo "lm-eval version: lm-eval[api]==${LM_EVAL_VERSION}"
echo "Target: ${BASE_URL} (model ${MODEL_LABEL})"
echo "Tasks: ${TASKS_CSV} (${NUM_FEWSHOT}-shot, max ${MAX_GEN_TOKS} generated tokens)"
if [[ -n "$LM_EVAL_ARGS_DISPLAY" ]]; then
  echo "lm-eval extra args: ${LM_EVAL_ARGS_DISPLAY}"
fi
echo "Concurrency samples: ${CONCURRENCY_LABEL//-/,}"
echo "Logs: kubectl logs -n ${NAMESPACE} -f job/${JOB_NAME}"
echo "Artifacts: ${RESULTS_PVC}:${OUTPUT_PATH}"
