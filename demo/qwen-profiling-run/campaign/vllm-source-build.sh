#!/usr/bin/env bash
# Generic campaign build for overlays without their own wheel build script.
# The prebuild Job publishes one pinned wheel; serving Pods only install it.
set -Eeuo pipefail
ulimit -n 65536 2>/dev/null || echo "note: could not raise the open-file limit" >&2
# An unprivileged serving image cannot write its own site-packages; give the
# build its own venv there and let the wheel install land in it.
if ! python3 -c 'import site,os,sys; sys.exit(0 if os.access(site.getsitepackages()[0], os.W_OK) else 1)' 2>/dev/null; then
  [ -n "${HOME:-}" ] && [ -w "$HOME" ] || export HOME=/tmp
  command -v uv >/dev/null 2>&1 || python3 -m pip install -q --user uv
  export PATH="$HOME/.local/bin:$PATH"
  if [ -z "${VIRTUAL_ENV:-}" ]; then
    uv venv -q --clear --system-site-packages /tmp/vllm-build-venv
    export VIRTUAL_ENV=/tmp/vllm-build-venv
    export PATH="$VIRTUAL_ENV/bin:$PATH"
  fi
fi

source "$(dirname "${BASH_SOURCE[0]}")/build-lib.sh"

BASE_RUNTIME_IMAGE_ID=${VLLM_BUILD_BASE_IMAGE_ID:?missing base image}
detect_base_runtime_abi
elect_build_leader

if [ "${VLLM_BUILD_MODE:-}" = source ]; then
  : "${VLLM_BUILD_REPO:?missing vLLM repository}"
  : "${VLLM_BUILD_COMMIT:?missing vLLM commit}"
  read -r -a RECIPE_BRANCHES <<< "${VLLM_BUILD_REFS:?missing vLLM refs}"
  read -r -a RECIPE_ACTIONS <<< "${VLLM_BUILD_ACTIONS:?missing vLLM actions}"
  read -r -a RECIPE_SHAS <<< "${VLLM_BUILD_SHAS:?missing vLLM SHAs}"
  validate_recipe_inputs
  if [ "${RECIPE_SHAS[0]}" != "$VLLM_BUILD_COMMIT" ]; then
    echo 'Invalid vLLM build inputs' >&2
    exit 1
  fi

  # Cache identity includes the mounted build scripts themselves: editing the
  # recipe machinery re-keys the cache so stale wheels are never reused.
  KEY=$(printf '%s\n' "$(sha256sum /opt/build-scripts/vllm-wheel-build.sh)" \
    "$(sha256sum /opt/build-scripts/build-lib.sh)" "$VLLM_BUILD_REPO" \
    "$VLLM_BUILD_REFS" "$VLLM_BUILD_ACTIONS" "$VLLM_BUILD_SHAS" \
    "$BASE_RUNTIME_IMAGE_ID" "$BASE_RUNTIME_TORCH_VERSION" "$BASE_RUNTIME_CUDA_VERSION" \
    "$BASE_RUNTIME_PYTHON_ABI" | sha256sum | cut -c1-24)
  CACHE="/shared/vllm-build/source/${KEY}"
  READY="$CACHE/READY"
  wheel_path() {
    local filename recorded_sha
    [ -f "$READY" ] || return 1
    filename=$(sed -n '1p' "$READY")
    recorded_sha=$(sed -n '2p' "$READY")
    case "$filename" in vllm-*.whl) ;; *) return 1 ;; esac
    [ "$filename" = "$(basename "$filename")" ] || return 1
    [ -f "$CACHE/$filename" ] || return 1
    [ "$(sha256sum "$CACHE/$filename" | cut -d' ' -f1)" = "$recorded_sha" ] || return 1
    printf '%s\n' "$CACHE/$filename"
  }

  if [ "${VLLM_BUILD_PREBUILD:-0}" = 1 ] && ! wheel_path >/dev/null; then
    command -v uv >/dev/null || python3 -m pip install -q uv || {
      echo "FATAL: uv is unavailable and pip could not install it." >&2
      exit 1
    }
    SRC=$(mktemp -d /tmp/vllm-source.XXXXXX)
    OUT=$(mktemp -d /tmp/vllm-wheel.XXXXXX)
    LAST_SHA="${RECIPE_SHAS[${#RECIPE_SHAS[@]}-1]}"
    STAGED="/shared/vllm-build/src/vllm-$(printf '%s' "$LAST_SHA" | cut -c1-12)"
    if [ -d "$STAGED" ]; then
      echo "Using pre-staged source tree $STAGED"
      cp -a "$STAGED"/. "$SRC"/
    else
      if ! command -v git >/dev/null; then
        apt-get update -qq && apt-get install -y -qq git || {
          echo "FATAL: git is unavailable and apt-get could not install it; stage the source tree at $STAGED or build in an image that carries git." >&2
          exit 1
        }
      fi
      git -C "$SRC" init -q
      recipe_fetch_branch_refs
      fetch_build_inputs "$SRC" "$VLLM_BUILD_REPO" 256
      apply_build_recipe "$SRC" campaign campaign@localhost
      git -C "$SRC" submodule update --init --recursive
    fi
    # Match the base image's CUDA/PyTorch stack. Native libraries come from
    # the exact first upstream commit; custom native changes need an overlay recipe.
    # --system would target the image's system interpreter; a venv-based
    # serving image keeps its vLLM in $VIRTUAL_ENV instead.
    if [ -n "${VIRTUAL_ENV:-}" ]; then
      uv pip install -q setuptools setuptools_scm setuptools_rust ninja cmake pybind11 build || {
        echo "FATAL: build-dependency install failed in the build venv." >&2
        exit 1
      }
    else
      uv pip install --system -q setuptools setuptools_scm setuptools_rust ninja cmake pybind11 build || {
        echo "FATAL: build-dependency install failed in the system interpreter." >&2
        exit 1
      }
    fi
    # A staged tree carries no tags for setuptools-scm to describe, so the
    # version comes from the pinned commit the recipe names.
    export SETUPTOOLS_SCM_PRETEND_VERSION="0.1.dev0+g$(printf '%s' "$LAST_SHA" | cut -c1-12)"
    (cd "$SRC" && VLLM_USE_PRECOMPILED=1 \
      VLLM_PRECOMPILED_WHEEL_COMMIT="${RECIPE_SHAS[0]}" \
      uv build --wheel --no-build-isolation -o "$OUT" .)
    WHEEL=$(find "$OUT" -maxdepth 1 -type f -name 'vllm-*.whl' -print -quit)
    [ -n "$WHEEL" ] || { echo 'vLLM wheel build produced no wheel' >&2; exit 1; }
    # The published wheel's extensions are linked against a newer libstdc++
    # than this image ships; the image's own are the only ones its runtime
    # can load, so they replace the wheel's copies before publishing.
    if [ "${VLLM_BUILD_SWAP_EXTENSIONS:-0}" = "1" ] && [ -n "${VIRTUAL_ENV:-}" ]; then
      WHEEL=$(python3 - "$WHEEL" <<'PYEOF'
import os, pathlib, sys, tempfile, zipfile
wheel = pathlib.Path(sys.argv[1])
import vllm
base = pathlib.Path(vllm.__file__).parent
handle, out = tempfile.mkstemp(suffix=".whl", dir=wheel.parent)
os.close(handle)
swapped = []
with zipfile.ZipFile(wheel) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
    for item in src.infolist():
        data = src.read(item.filename)
        name = pathlib.Path(item.filename)
        if name.suffix == ".so" and name.parts[:1] == ("vllm",):
            candidate = base.joinpath(*name.parts[1:])
            if candidate.is_file():
                data = candidate.read_bytes()
                swapped.append(item.filename)
        dst.writestr(item, data)
if not swapped:
    raise SystemExit("no wheel extension matched the image's vLLM")
os.replace(out, wheel)
print(wheel)
PYEOF
)
    fi
    mkdir -p "$CACHE"
    cp "$WHEEL" "$CACHE/.$(basename "$WHEEL").$$.tmp"
    mv "$CACHE/.$(basename "$WHEEL").$$.tmp" "$CACHE/$(basename "$WHEEL")"
    printf '%s\n%s\n' "$(basename "$WHEEL")" \
      "$(sha256sum "$CACHE/$(basename "$WHEEL")" | cut -d' ' -f1)" > "$READY.$$.tmp"
    mv "$READY.$$.tmp" "$READY"
    rm -rf "$SRC" "$OUT"
  fi
  WHEEL=$(wheel_path) || { echo "Missing cached vLLM wheel for $KEY" >&2; exit 1; }
  python3 -m pip install --no-deps --no-compile --force-reinstall "$WHEEL"
  # The base image's deps can lag the built commit; add wheel requirements the image lacks.
  read -r -a MISSING_DEPS < <(python3 -c '
import importlib.metadata as md
from packaging.requirements import Requirement
missing = []
for req in md.requires("vllm") or []:
    parsed = Requirement(req)
    if parsed.marker and not parsed.marker.evaluate({"extra": ""}):
        continue
    try:
        md.version(parsed.name)
    except md.PackageNotFoundError:
        missing.append(parsed.name)
print(*missing)
')
  if [ "${#MISSING_DEPS[@]}" -gt 0 ]; then
    # The image pins its own index, which does not carry every upstream wheel.
    python3 -m pip install -q --index-url https://pypi.org/simple "${MISSING_DEPS[@]}"
  fi
  python3 -c 'import vllm'
fi

if [ "${DEEPEP_BUILD_ENABLED:-0}" = 1 ]; then
  command -v uv >/dev/null || python3 -m pip install -q uv
  source "$(dirname "${BASH_SOURCE[0]}")/deepep-wheel-build.sh"
fi
