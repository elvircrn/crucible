#!/usr/bin/env python3
"""Assemble the campaign report's self-contained Trace Viewer page.

The assembled page is about 2.7MB, over the per-file limit a draft enforces, so it is built from
the tv project's published wasm build at a pinned commit and cached in the workspace. The page
inlines the wasm-bindgen glue and the wasm binary, so it needs no network once written — which is
what lets the campaign report embed it and render from inside the crucible evidence iframe.
"""
import base64
import sys
import urllib.request
from pathlib import Path

REF = "8715702f43c9196ad6c9a0b7847963a8bec67f49"
GLUE = "tv-423d6ef3ddff4afe.js"
WASM = "tv-423d6ef3ddff4afe_bg.wasm"
BASE = f"https://raw.githubusercontent.com/elvircrn/tv/{REF}/"

HEAD = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Trace Viewer</title>
<style>
  html, body { margin: 0; padding: 0; overflow: hidden; background: #161616; }
  canvas { display: block; outline: none; touch-action: none; }
</style>
</head>
<body>
<script type="module">
"""

TAIL = """
const B64 = `
__WASM_B64__
`;
const bytes = Uint8Array.from(atob(B64), c => c.charCodeAt(0));
await __wbg_init({ module_or_path: bytes });
</script>
</body>
</html>
"""


def fetch(name: str) -> bytes:
    with urllib.request.urlopen(BASE + name, timeout=60) as response:
        body = response.read()
    if not body:
        raise SystemExit(f"the trace viewer's {name} came back empty")
    return body


def main(out: Path) -> None:
    if out.is_file() and out.stat().st_size > 0:
        return
    glue = fetch(GLUE).decode("utf-8").replace("export { initSync, __wbg_init as default };", "")
    wasm = base64.b64encode(fetch(WASM)).decode("ascii")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(HEAD + glue + TAIL.replace("__WASM_B64__", wasm), encoding="utf-8")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
