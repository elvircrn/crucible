#!/usr/bin/env bash
set -euo pipefail

# Submit one nyann-bench Job containing one synthetic stage per concurrency.
# Usage: ./submit.sh <concurrency|comma-separated-sweep> [isl] [osl] [duration_seconds] [warmup_seconds]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../live-lib.sh"

CONCURRENCY="${1:-}"
ISL="${2:-${NYANN_ISL:-1024}}"
OSL="${3:-${NYANN_OSL:-512}}"
DURATION="${4:-${NYANN_DURATION:-900}}"
WARMUP="${5:-${NYANN_WARMUP:-60}}"
IFS=',' read -r -a SWEEP_CONCURRENCIES <<< "$CONCURRENCY"

if (( ${#SWEEP_CONCURRENCIES[@]} == 0 )); then
  echo "usage: $0 <concurrency|comma-separated-sweep> [isl] [osl] [duration_seconds] [warmup_seconds]" >&2
  exit 2
fi
for sweep_concurrency in "${SWEEP_CONCURRENCIES[@]}"; do
  if [[ ! "$sweep_concurrency" =~ ^[1-9][0-9]*$ ]] || (( sweep_concurrency > 16384 )); then
    echo "invalid concurrency: ${sweep_concurrency} (expected 1-16384)" >&2
    exit 2
  fi
done
for sequence_length in "$ISL" "$OSL"; do
  if [[ ! "$sequence_length" =~ ^[1-9][0-9]*$ ]] || (( sequence_length > 1000000 )); then
    echo "invalid sequence length: ${sequence_length} (expected 1-1000000)" >&2
    exit 2
  fi
done
if [[ ! "$DURATION" =~ ^[1-9][0-9]*$ ]] || (( DURATION < 1 || DURATION > 43200 )); then
  echo "invalid duration: ${DURATION} (expected 1-43200 seconds)" >&2
  exit 2
fi
if [[ ! "$WARMUP" =~ ^[0-9][0-9]*$ ]] || (( WARMUP > 3600 )); then
  echo "invalid warmup: ${WARMUP} (expected 0-3600 seconds)" >&2
  exit 2
fi

NAMESPACE="$(discover_live_namespace LIVE_NYANN_NAMESPACE)" || exit 1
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
# Digest-pinned so every run of a campaign reports the same nyann bits.
NYANN_IMAGE="${NYANN_IMAGE:-ghcr.io/neuralmagic/nyann-bench@sha256:e52eb2fbad8dcb960ca9951014f97683005fd344707f9e243215089dab3c2188}"
RESULTS_PVC="${RESULTS_PVC:-kimi-k3-build-cache}"
OUTPUT_ROOT="${OUTPUT_ROOT:-nyann-agentx}"
READY_TIMEOUT="${READY_TIMEOUT:-1800s}"

resolve_live_benchmark_source "$NAMESPACE"

discover_live_serving_model "$NAMESPACE"

BASE_SELECTOR="${MODEL_LABEL_KEY:-llm-d.ai/model}=${MODEL_LABEL},${LIVE_SERVING_SELECTOR:-llm-d.ai/inference-serving=true}"
echo "Waiting up to ${READY_TIMEOUT} for serving pods matching ${BASE_SELECTOR}..."
kubectl wait -n "$NAMESPACE" \
  --for=condition=Ready pod \
  -l "$BASE_SELECTOR" \
  --timeout="$READY_TIMEOUT"

RUN_TIMESTAMP="$(date -u +%Y%m%d%H%M%S)"
SUBMIT_SUFFIX="${BENCHMARK_SUBMIT_SUFFIX:-$(printf '%06d' $((RANDOM % 1000000)))}"
CONCURRENCY_LABEL="$(concurrency_label "${SWEEP_CONCURRENCIES[@]}")"
RUN_ID="${LIVE_NYANN_RUN_ID:-nyann-sweep-c${CONCURRENCY_LABEL}-isl${ISL}-osl${OSL}-vllm-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}}"
JOB_NAME="nyann-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}"
ARTIFACT_CONFIGMAP="nyann-artifacts-${SOURCE_SHORT}-${RUN_TIMESTAMP}-${SUBMIT_SUFFIX}"
METRICS_SERVICE_NAME="${JOB_NAME}-metrics"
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
# campaign's job_run_as_user states which constraint binds.
SECURITY_CONTEXT_BLOCK="          securityContext:
            runAsUser: ${LIVE_BENCHMARK_RUN_AS_USER:-0}"
OUTPUT_PATH="/workload/${OUTPUT_ROOT}/${RUN_ID}"

echo "Preparing the benchmark Job..."

POD_SNAPSHOT="$(mktemp "${TMPDIR:-/tmp}/nyann-serving-pods.XXXXXX")"
JOB_MANIFEST="$(mktemp "${TMPDIR:-/tmp}/nyann-job.XXXXXX")"
NYANN_CONFIG="$(mktemp "${TMPDIR:-/tmp}/nyann-config.XXXXXX")"
trap 'rm -f "$POD_SNAPSHOT" "$JOB_MANIFEST" "$NYANN_CONFIG"' EXIT
kubectl get pods -n "$NAMESPACE" -l "$BASE_SELECTOR" -o yaml > "$POD_SNAPSHOT"

MAX_CONCURRENCY="${SWEEP_CONCURRENCIES[0]}"
for sweep_concurrency in "${SWEEP_CONCURRENCIES[@]}"; do
  (( sweep_concurrency > MAX_CONCURRENCY )) && MAX_CONCURRENCY="$sweep_concurrency"
done

{
  printf 'scenario(\n  stages=['
  if (( WARMUP > 0 )); then
    printf 'stage("%ss", concurrency=%s, warmup=True), ' "$WARMUP" "$MAX_CONCURRENCY"
  fi
  for ((run_index = 0; run_index < ${#SWEEP_CONCURRENCIES[@]}; run_index++)); do
    (( run_index == 0 )) || printf ', '
    printf 'stage("%ss", concurrency=%s)' "$DURATION" "${SWEEP_CONCURRENCIES[$run_index]}"
  done
  printf '],\n  workload=workload("synthetic", isl=%s, osl=%s, turns=1),\n)\n' "$ISL" "$OSL"
} > "$NYANN_CONFIG"

TOTAL_DURATION=$((WARMUP + DURATION * ${#SWEEP_CONCURRENCIES[@]} + 7200))
cat > "$JOB_MANIFEST" <<EOF
apiVersion: v1
kind: Service
metadata:
  name: ${METRICS_SERVICE_NAME}
  namespace: ${NAMESPACE}
  labels:
    benchmark.llm-d.ai/workload: nyann-agentx-mvp
    benchmark.llm-d.ai/job: "${JOB_NAME}"
  annotations:
    prometheus.io/scrape: "true"
    prometheus.io/port: "9090"
    prometheus.io/path: /metrics
spec:
  selector:
    benchmark.llm-d.ai/job: "${JOB_NAME}"
  ports:
    - name: metrics
      port: 9090
      targetPort: metrics
      protocol: TCP
---
apiVersion: batch/v1
kind: Job
metadata:
  name: ${JOB_NAME}
  namespace: ${NAMESPACE}
  labels:
${QUEUE_LABEL}
    benchmark.llm-d.ai/workload: nyann-agentx-mvp
    benchmark.llm-d.ai/model: "${MODEL_LABEL}"
    benchmark.llm-d.ai/concurrency: "${CONCURRENCY_LABEL}"
    benchmark.llm-d.ai/isl: "${ISL}"
    benchmark.llm-d.ai/osl: "${OSL}"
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
        benchmark.llm-d.ai/workload: nyann-agentx-mvp
        benchmark.llm-d.ai/model: "${MODEL_LABEL}"
        benchmark.llm-d.ai/job: "${JOB_NAME}"
        benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
${CAMPAIGN_POD_LABEL}
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "9090"
        prometheus.io/path: /metrics
        benchmark.llm-d.ai/source-ref: "${SOURCE_REF}"
        benchmark.llm-d.ai/source-kind: "${SOURCE_KIND}"
        benchmark.llm-d.ai/source-commit: "${SOURCE_COMMIT}"
    spec:
      restartPolicy: Never
${NODE_SELECTOR_BLOCK}
${AFFINITY_BLOCK}
      containers:
        - name: nyann-bench
          image: ${NYANN_IMAGE}
          imagePullPolicy: IfNotPresent
          ports:
            - name: metrics
              containerPort: 9090
              protocol: TCP
          command: ["/nyann-bench"]
          args:
            - generate
            - --target
            - ${BASE_URL}
            - --config
            - /benchmark-input/nyann-config.star
            - --output-dir
            - ${OUTPUT_PATH}
            - --metrics
            - :9090
          resources:
            requests:
              cpu: "4"
              memory: 8Gi
            limits:
              cpu: "16"
              memory: 32Gi
              ephemeral-storage: 20Gi
          # The lustre PVC's output tree is root-owned; nyann-bench defaults to
          # the image's unprivileged user and cannot mkdir its results directory.
${SECURITY_CONTEXT_BLOCK}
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
  --from-file=nyann-config.star="$NYANN_CONFIG" \
  --from-file=nyann-job.yaml="$JOB_MANIFEST" \
  --from-file=serving-pods.yaml="$POD_SNAPSHOT" \
  --dry-run=client -o yaml | kubectl create -f -
kubectl apply -f "$JOB_MANIFEST"

if [[ -n "$BENCHMARK_QUEUE" ]]; then
  echo "Job queued: ${JOB_NAME} (Kueue LocalQueue ${NAMESPACE}/${BENCHMARK_QUEUE})"
else
  echo "Job queued: ${JOB_NAME} (direct admission)"
fi
echo "nyann-bench image: ${NYANN_IMAGE}"
echo "Target: ${BASE_URL} (model ${MODEL_LABEL})"
echo "Synthetic workload: ISL=${ISL}, OSL=${OSL}"
echo "Concurrency stages: ${CONCURRENCY_LABEL//-/,}"
echo "Warmup: ${WARMUP}s at concurrency ${MAX_CONCURRENCY}"
echo "Metrics: http://${METRICS_SERVICE_NAME}.${NAMESPACE}.svc.cluster.local:9090/metrics"
echo "Logs: kubectl logs -n ${NAMESPACE} -f job/${JOB_NAME}"
echo "Artifacts: ${RESULTS_PVC}:${OUTPUT_PATH}"
