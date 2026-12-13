"""Build a vLLM ref through the run's buildit, reusing the iterating build's caches."""

import json
import os
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def buildit_socket():
    explicit = os.environ.get("CRUCIBLE_BUILDIT_SOCKET")
    if explicit and Path(explicit).is_file():
        return explicit
    here = Path(__file__).resolve()
    roots = [here.parent, here.parent.parent, here.parent.parent.parent]
    inputs = os.environ.get("CRUCIBLE_INPUTS_FILE")
    if inputs:
        path = Path(inputs).resolve()
        roots.extend([path.parent, path.parent.parent])
    roots.extend([Path.cwd().resolve().parent, Path.cwd().resolve().parent.parent])
    for root in dict.fromkeys(roots):
        for candidate in (root / "buildit.sock", root / "state/buildit.sock", root / "pack/state/buildit.sock"):
            if candidate.is_file():
                return str(candidate)
    return ""


def buildit_command(args):
    command = ["buildit", args[0]]
    socket = buildit_socket()
    if socket:
        command += ["--server", socket]
    command += list(args[1:])
    return command


def call(*args, timeout=180):
    try:
        p = subprocess.run(buildit_command(args), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        sys.exit(f"buildit {args[0]} did not answer within {timeout}s")
    lines = p.stdout.strip().splitlines()
    reply = {}
    if lines and lines[-1].lstrip().startswith("{"):
        try:
            reply = json.loads(lines[-1])
        except json.JSONDecodeError:
            pass
    if p.returncode != 0:
        sys.exit(
            f"buildit {args[0]} exited {p.returncode}: "
            f"{json.dumps(reply)[-2500:]} {p.stderr[-2500:]}"
        )
    return reply


def k8s(method, path, body=None, content_type="application/json"):
    host = os.environ.get("KUBERNETES_SERVICE_HOST")
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    base = f"https://{host}:{port}" if host else "https://kubernetes.default.svc"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method)
    request.add_header("Authorization", "Bearer " + (SA / "token").read_text().strip())
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", content_type)
    context = ssl.create_default_context(cafile=str(SA / "ca.crt"))
    try:
        with urllib.request.urlopen(request, context=context, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def read_artifact():
    namespace = (SA / "namespace").read_text().strip()
    path = f"/api/v1/namespaces/{namespace}/configmaps/vllm-pr-artifact"
    code, body = k8s("GET", path)
    if code != 200:
        return {}
    return json.loads(body).get("data") or {}


def write_artifact(url, ref, head, digest, patch_files):
    namespace = (SA / "namespace").read_text().strip()
    name = "vllm-pr-artifact"
    path = f"/api/v1/namespaces/{namespace}/configmaps/{name}"
    body = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "namespace": namespace},
        "data": {
            "url": url,
            "ref": ref,
            "head": head,
            "digest": digest or "",
            "patch_files": json.dumps(patch_files),
        },
    }
    code, existing = k8s("GET", path)
    if code == 200:
        body["metadata"]["resourceVersion"] = json.loads(existing)["metadata"]["resourceVersion"]
        code, _ = k8s("PUT", path, body)
    elif code == 404:
        code, _ = k8s("POST", f"/api/v1/namespaces/{namespace}/configmaps", body)
    else:
        sys.exit(f"reading the artifact ConfigMap failed: HTTP {code}")
    if code not in (200, 201):
        sys.exit(f"writing the artifact ConfigMap failed: HTTP {code}")


def image_ref(build_id):
    repo = os.environ["MCP_IMAGE_REPO"]
    host, _, name = repo.partition("/")
    for _ in range(6):
        with urllib.request.urlopen(f"http://{host}/v2/{name}/tags/list", timeout=30) as r:
            tags = json.load(r)["tags"]
        match = [t for t in tags if t.endswith(f"-buildit-{build_id}")]
        if match:
            return f"{repo}:{match[0]}"
        time.sleep(5)
    return f"{repo}:{build_id}"


def main():
    params = json.loads(Path(os.environ["CRUCIBLE_INPUTS_FILE"]).read_text())["params"]
    raw_experiment = params.get("experiment") or "{}"
    try:
        experiment = json.loads(raw_experiment)
    except ValueError:
        sys.exit("experiment must be a JSON object")
    if not isinstance(experiment, dict):
        sys.exit("experiment must be a JSON object")

    def setting(name, default):
        return experiment.get(name, params.get(name, default))

    ref = str(experiment.get("ref") or params.get("vllm_ref", "")).strip()
    if not ref:
        print(json.dumps({
            "image": "", "artifact": "", "artifact_digest": "", "vllm_sha": "",
            "seconds": 0, "patch_files": [], "bench": None,
        }))
        return
    repo = str(setting("vllm_repo", "https://github.com/vllm-project/vllm.git"))
    base_image = str(setting("base_image", ""))
    base_sha = str(setting("base_sha", ""))
    mode = str(setting("mode", "build"))
    arch_list = str(setting("arch_list", "10.0"))
    max_jobs = int(setting("max_jobs", 24))
    build_timeout = int(setting("build_timeout", 3600))
    if not base_image or not base_sha:
        sys.exit("base_image and base_sha are required for a build")

    src = Path("iter/vllm")
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(
        ["git", "-C", str(src), "fetch", "-q", "--depth", "1",
         repo, ref],
        check=True,
    )
    subprocess.run(["git", "-C", str(src), "checkout", "-q", "--detach", "FETCH_HEAD"], check=True)
    head = subprocess.run(
        ["git", "-C", str(src), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    cached = read_artifact()
    if cached.get("head") == head and (ref == head or cached.get("ref") == ref) and cached.get("url"):
        print(
            json.dumps(
                {
                    "image": "",
                    "artifact": cached["url"],
                    "artifact_digest": cached.get("digest", ""),
                    "vllm_sha": head,
                    "seconds": 0,
                    "patch_files": json.loads(cached.get("patch_files") or "[]"),
                    "bench": None,
                }
            )
        )
        return
    subprocess.run(
        ["git", "-C", str(src), "fetch", "-q", "--depth", "1",
         repo, base_sha],
        check=True,
    )
    diff = subprocess.run(
        ["git", "-C", str(src), "diff", base_sha, head,
         "--", ".",
         ":(exclude)vllm/benchmarks", ":(exclude)tests", ":(exclude)docs",
         ":(exclude)examples", ":(exclude).github"],
        capture_output=True, text=True, check=True,
    ).stdout
    files = [
        line.removeprefix("diff --git a/").split(" b/", 1)[0]
        for line in diff.splitlines()
        if line.startswith("diff --git ")
    ]
    print(f"{ref} at {head}: {len(files)} files changed vs {base_sha[:12]}", flush=True)
    if not diff:
        sys.exit("the ref matches the base image's commit; nothing to iterate")

    bench = params.get("bench_cmd", "").strip()
    ctx = Path("context")
    ctx.mkdir(exist_ok=True)
    (ctx / "kernel.patch").write_text(diff)

    if mode == "image":
        context = "iter/vllm"
        script = "cd /src/vllm && python3 setup.py build_ext --inplace"
        if bench:
            script += f" && ( {bench} )"
        build_args = [
            "--base", base_image,
            "--script", script,
            "--path", "/src/vllm",
            "--ccache",
            "--cache", "vllm-ccache=/root/.cache/ccache",
            "--cache", "vllm-deps=/src/vllm/.deps:cluster",
            "--cache-key", "vllm-deps=vllm/CMakeLists.txt",
            "--cache-key", "vllm-deps=vllm/cmake/external_projects",
        ]
    elif mode == "layer":
        context = "context"
        script = "cd /src/vllm && git apply /iter/kernel.patch && python3 setup.py build_ext --inplace"
        if bench:
            script += f" && ( {bench} )"
        build_args = ["--base", base_image, "--script", script, "--path", "/iter"]
    else:
        context = "context"
        for rel in ("CMakeLists.txt", "cmake/external_projects"):
            key_src = src / rel
            key_dst = ctx / "vllm" / rel
            key_dst.parent.mkdir(parents=True, exist_ok=True)
            if key_src.is_dir():
                shutil.copytree(key_src, key_dst, dirs_exist_ok=True)
            else:
                shutil.copy2(key_src, key_dst)
        run = "cd /src/vllm && git apply /tmp/kernel.patch"
        run += ' && TORCH_CUDA_ARCH_LIST="$CUDA_ARCH_LIST" MAX_JOBS="$MAX_JOBS" python3 setup.py build_ext --inplace'
        if bench:
            run += f" && ( {bench} )"
        (ctx / "Dockerfile").write_text(
            "ARG BASE\n"
            "FROM ${BASE}\n"
            "COPY kernel.patch /tmp/kernel.patch\n"
            "ARG CUDA_ARCH_LIST=10.0\n"
            "ARG MAX_JOBS=64\n"
            f"RUN {run}\n"
            "ARG ARTIFACT=\"\"\n"
            "ARG REGISTRY=\"\"\n"
            "RUN if [ -n \"$ARTIFACT\" ]; then \\\n"
            "        cd /src/vllm && \\\n"
            "        tar -cf /tmp/artifact.tar --exclude=.deps --exclude=build --exclude=rust/target . && \\\n"
            "        d=sha256:$(sha256sum /tmp/artifact.tar | cut -d\" \" -f1) && \\\n"
            "        loc=$(curl -sf -X POST \"$REGISTRY/v2/artifacts/blobs/uploads/\" -o /dev/null -w \"%header{location}\") && \\\n"
            "        case \"$loc\" in http*) : ;; /*) loc=\"$REGISTRY$loc\" ;; *) loc=\"$REGISTRY/$loc\" ;; esac && \\\n"
            "        sep=? && case \"$loc\" in *\\?*) sep=\"&\" ;; esac && \\\n"
            "        curl -sf -X PUT -H \"Content-Type: application/octet-stream\" -T /tmp/artifact.tar \"$loc${sep}digest=$d\" && \\\n"
            "        printf '{\"artifact_digest\": \"%s\", \"artifact_bytes\": %s}\\n' \"$d\" \"$(wc -c < /tmp/artifact.tar)\" > /buildit/facts.json && \\\n"
            "        echo \"artifact $d at $REGISTRY/v2/artifacts\" && \\\n"
            "        rm -f /tmp/artifact.tar; \\\n"
            "    fi\n"
        )
        build_args = [
            "-f", "Dockerfile",
            "--build-arg", f"BASE={base_image}",
            "--build-arg", f"CUDA_ARCH_LIST={arch_list}",
            "--build-arg", f"MAX_JOBS={max_jobs}",
            "--build-arg", f"ARTIFACT={head}.tar",
            "--build-arg", f"REGISTRY={os.environ['MCP_IMAGE_REPO'].partition('/')[0]}",
            "--builder", "buildah",
            "--ccache",
            "--cache", "vllm-ccache=/root/.cache/ccache",
            "--cache", "vllm-deps=/src/vllm/.deps:cluster",
            "--cache-key", "vllm-deps=vllm/CMakeLists.txt",
            "--cache-key", "vllm-deps=vllm/cmake/external_projects",
        ]

    started = time.monotonic()
    reply = call(
        "build", "--no-wait",
        "-c", context,
        *build_args,
        "--timeout", str(build_timeout),
    )
    build_id = reply["build_id"]
    print(f"submitted {build_id}", flush=True)

    while True:
        status = call("status", build_id, timeout=60)
        state = status.get("status")
        if state != "running":
            break
        time.sleep(5)
    print(f"state: {state}", flush=True)
    if state != "succeeded":
        tail = call("logs", build_id, "--tail", "150")
        print(json.dumps({"status": status, "logs": tail})[-6000:])
        sys.exit(f"build {state}")

    facts = status.get("facts") or {}
    registry = os.environ["MCP_IMAGE_REPO"].partition("/")[0]
    digest = facts.get("artifact_digest")
    artifact = f"http://{registry}/v2/artifacts/blobs/{digest}" if digest else ""
    if artifact:
        write_artifact(artifact, ref, head, digest, files)
    print(json.dumps({
        "image": image_ref(build_id),
        "artifact": artifact,
        "artifact_digest": digest or "",
        "vllm_sha": head,
        "seconds": round(time.monotonic() - started),
        "patch_files": files,
        "bench": facts or None,
    }))


if __name__ == "__main__":
    main()
