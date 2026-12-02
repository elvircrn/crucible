# Launch parameters for the campaign scripts. A command task reads them as data from the inputs
# JSON the engine names in CRUCIBLE_INPUTS_FILE; run by hand, the pirate defaults apply.
crucible_param() {
    python3 - "$1" <<'PY'
import json, os, sys
try:
    with open(os.environ.get("CRUCIBLE_INPUTS_FILE", "")) as fh:
        params = json.load(fh).get("params", {})
except (OSError, ValueError):
    params = {}
value = params.get(sys.argv[1])
sys.stdout.write("" if value is None else str(value))
PY
}

# The kubeconfig the run's executor already holds: the environment's own, the pod-mounted one,
# a kubeconfig built from the pod's service account, or the laptop's pirate context.
crucible_kubeconfig() {
    if [ -n "${KUBECONFIG:-}" ] && [ -r "$KUBECONFIG" ]; then
        printf '%s' "$KUBECONFIG"
        return
    fi
    if [ -r /etc/kube/kubeconfig ]; then
        printf '%s' /etc/kube/kubeconfig
        return
    fi
    sa=/var/run/secrets/kubernetes.io/serviceaccount
    if [ -r "$sa/token" ] && [ -r "$sa/ca.crt" ]; then
        built="${TMPDIR:-/tmp}/crucible-kubeconfig"
        namespace=$(cat "$sa/namespace" 2>/dev/null || true)
        cat > "$built" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: in-cluster
  cluster:
    server: https://kubernetes.default.svc
    certificate-authority: $sa/ca.crt
users:
- name: service-account
  user:
    tokenFile: $sa/token
contexts:
- name: in-cluster
  context:
    cluster: in-cluster
    user: service-account
    namespace: ${namespace:-default}
current-context: in-cluster
EOF
        printf '%s' "$built"
        return
    fi
    if [ -r /var/run/kube/token ] && [ -r /var/run/kube/ca.crt ]; then
        built="${TMPDIR:-/tmp}/crucible-kubeconfig"
        cat > "$built" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: in-cluster
  cluster:
    server: https://kubernetes.default.svc
    certificate-authority: /var/run/kube/ca.crt
users:
- name: service-account
  user:
    tokenFile: /var/run/kube/token
contexts:
- name: in-cluster
  context:
    cluster: in-cluster
    user: service-account
current-context: in-cluster
EOF
        printf '%s' "$built"
        return
    fi
    printf '%s' "$HOME/.kube/config.pirate"
}
