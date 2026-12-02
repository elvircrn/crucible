"""Resumable, checksummed downloads from a campaign artifacts Pod."""
from __future__ import annotations

from collections.abc import Callable, Iterable
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import threading
import time

BLOCK = 1024 * 1024
MIN_BLOCKS = 1
MAX_BLOCKS = 32
GROW_AFTER = 4
MAX_FAILURES = 8
CHUNK_HEADER = re.compile(rb"^([0-9a-f]{64})\n$")
MANIFEST_LINE = re.compile(r"([0-9a-f]{64})  (.+)")
SYNC_DIR = "DIR "
# Paths per tar-streaming exec; keeps argv far below kubectl/API limits
# while turning thousands of per-file execs into a handful.
TAR_BATCH = 200


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(BLOCK), b""):
            digest.update(block)
    return digest.hexdigest()


def _kubectl(namespace: str, pod: str, *command: str, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["kubectl", "-n", namespace, "exec", pod, "--", *command],
                          capture_output=True, check=False, timeout=timeout)


def _remote_metadata(namespace: str, pod: str, remote: str) -> tuple[int, str]:
    result = _kubectl(namespace, pod, "sh", "-c",
                      'test -f "$1" && stat -c %s "$1" && sha256sum "$1"', "sh", remote,
                      timeout=900)
    if result.returncode:
        raise RuntimeError(f"Cannot inspect {remote}: {result.stderr.decode(errors='replace').strip()}")
    lines = result.stdout.decode().splitlines()
    if len(lines) != 2 or not lines[0].isdigit() or not re.fullmatch(r"[0-9a-f]{64}  .+", lines[1]):
        raise RuntimeError(f"Invalid remote metadata for {remote}")
    return int(lines[0]), lines[1][:64]


def _chunk(namespace: str, pod: str, remote: str, offset_blocks: int,
           count_blocks: int, expected_size: int) -> bytes:
    # Read twice on the Pod: once for a digest and once for the payload. The
    # final full-file digest also detects a source that changed between reads.
    # The payload is gzipped in transit; every digest and checkpoint stays
    # computed on the decompressed bytes, so resume offsets keep their
    # MiB-aligned raw-file meaning.
    script = ('set -e; dd if="$1" bs=1048576 skip="$2" count="$3" 2>/dev/null | sha256sum | cut -d " " -f 1; '
              'dd if="$1" bs=1048576 skip="$2" count="$3" 2>/dev/null | gzip')
    result = _kubectl(namespace, pod, "sh", "-c", script, "sh", remote,
                      str(offset_blocks), str(count_blocks))
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or "kubectl exec failed")
    header, separator, payload = result.stdout.partition(b"\n")
    if not separator or not CHUNK_HEADER.fullmatch(header + separator):
        raise RuntimeError("Missing remote chunk checksum")
    try:
        payload = gzip.decompress(payload)
    except (OSError, EOFError) as exc:
        raise RuntimeError(f"Chunk payload is not valid gzip: {exc}") from exc
    if len(payload) != expected_size or hashlib.sha256(payload).hexdigest().encode() != header:
        raise RuntimeError("Chunk size or checksum mismatch")
    return payload


def _save_checkpoint(path: Path, state: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, separators=(",", ":")))
    os.replace(temporary, path)


def download_file(namespace: str, pod: str, remote: str, destination: Path) -> Path:
    """Download a PVC file, resuming verified MiB-aligned chunks after failure."""
    size, digest = _remote_metadata(namespace, pod, remote)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file() and destination.stat().st_size == size:
        if _file_sha256(destination) == digest:
            return destination
    partial = destination.with_name(destination.name + ".part")
    checkpoint = destination.with_name(destination.name + ".part.json")
    state = {"remote": remote, "size": size, "sha256": digest, "chunks": []}
    if partial.exists() and checkpoint.exists():
        try:
            saved = json.loads(checkpoint.read_text())
            if (saved.get("remote"), saved.get("size"), saved.get("sha256")) == (remote, size, digest):
                with partial.open("rb") as source:
                    verified = 0
                    for entry in saved["chunks"]:
                        if (type(entry.get("size")) is not int or
                                not 0 < entry["size"] <= MAX_BLOCKS * BLOCK or
                                verified + entry["size"] > size):
                            break
                        chunk = source.read(entry["size"])
                        if (len(chunk) != entry["size"] or
                                hashlib.sha256(chunk).hexdigest() != entry["sha256"]):
                            break
                        state["chunks"].append(entry)
                        verified += entry["size"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    offset = sum(entry["size"] for entry in state["chunks"])
    if offset % BLOCK and offset != size:
        offset = 0
        state["chunks"] = []
    with partial.open("a+b") as output:
        output.truncate(offset)
        output.seek(offset)
        chunk_blocks = MIN_BLOCKS
        successes = failures = 0
        while offset < size:
            blocks = min(chunk_blocks, (size - offset + BLOCK - 1) // BLOCK)
            expected = min(size - offset, blocks * BLOCK)
            try:
                payload = _chunk(namespace, pod, remote, offset // BLOCK, blocks, expected)
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                failures += 1
                successes = 0
                chunk_blocks = max(MIN_BLOCKS, chunk_blocks // 2)
                if failures >= MAX_FAILURES:
                    raise RuntimeError(f"Download stalled at {offset}/{size} bytes for {remote}: {exc}") from exc
                time.sleep(min(failures, 3))
                continue
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
            state["chunks"].append({"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()})
            _save_checkpoint(checkpoint, state)
            offset += len(payload)
            failures = 0
            successes += 1
            if successes >= GROW_AFTER:
                chunk_blocks = min(MAX_BLOCKS, chunk_blocks * 2)
                successes = 0
    if _file_sha256(partial) != digest or _remote_metadata(namespace, pod, remote) != (size, digest):
        partial.unlink(missing_ok=True)
        checkpoint.unlink(missing_ok=True)
        raise RuntimeError(f"Remote file changed during download or checksum mismatch: {remote}")
    os.replace(partial, destination)
    checkpoint.unlink(missing_ok=True)
    return destination


def remote_manifest(namespace: str, pod: str, remote_root: str) -> dict[str, str]:
    """Fingerprint a whole remote tree in one exec: {relative path: sha256}."""
    script = 'cd "$1" && find . -type f -print0 | xargs -0 -r sha256sum'
    result = _kubectl(namespace, pod, "sh", "-c", script, "sh", remote_root, timeout=1800)
    if result.returncode:
        raise RuntimeError(
            f"Cannot fingerprint {remote_root}: {result.stderr.decode(errors='replace').strip()}")
    manifest: dict[str, str] = {}
    for line in result.stdout.decode(errors="replace").splitlines():
        match = MANIFEST_LINE.fullmatch(line)
        if not match or not match.group(2).startswith("./"):
            raise RuntimeError(f"Invalid manifest line for {remote_root}: {line!r}")
        relative = match.group(2)[2:]
        if not relative or relative.startswith("/") or ".." in Path(relative).parts:
            raise RuntimeError(f"Invalid artifact path in manifest: {line!r}")
        manifest[relative] = match.group(1)
    return manifest


def _stream_kubectl(namespace: str, pod: str, *command: str) -> subprocess.Popen:
    """kubectl exec with a pipeable stdout, for streaming tar transfers.

    tar writes nothing to stderr on success and kubectl failure text is small,
    so the stderr pipe cannot deadlock against the stdout stream.
    """
    return subprocess.Popen(["kubectl", "-n", namespace, "exec", pod, "--", *command],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _transfer_manifest_path(destination: Path) -> Path:
    return destination / f".{destination.name}.transfer-manifest.json"


def _load_transfer_manifest(destination: Path) -> dict:
    try:
        saved = json.loads(_transfer_manifest_path(destination).read_text())
        if isinstance(saved, dict):
            return saved
    except (OSError, ValueError):
        pass
    return {}


def _safe_member_name(name: str) -> str:
    """Normalize a tar member name to a relative path, rejecting escapes."""
    relative = name[2:] if name.startswith("./") else name
    if not relative or relative.startswith("/") or ".." in Path(relative).parts:
        raise RuntimeError(f"Unsafe tar member: {name!r}")
    return relative


def _feed(stream: io.BufferedWriter, payload: bytes, errors: list[BaseException]) -> None:
    try:
        stream.write(payload)
        stream.flush()
    except (OSError, ValueError) as exc:
        errors.append(exc)
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _extract_sync(stream: io.BufferedReader, digests: dict[str, str],
                  place: Callable[[str], Path]) -> set[str]:
    """Write the streamed members to their local targets, never on mismatch."""
    delivered: set[str] = set()
    try:
        with tarfile.open(fileobj=stream, mode="r|gz") as archive:
            for member in archive:
                if member.isdir():
                    continue
                if member.issym() or member.islnk() or not member.isfile():
                    raise RuntimeError(f"Refusing non-regular tar member: {member.name!r}")
                remote = "/" + _safe_member_name(member.name)
                digest = digests.get(remote)
                if digest is None:
                    raise RuntimeError(f"Unexpected tar member: {member.name!r}")
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"Cannot read tar member: {member.name!r}")
                target = place(remote)
                target.parent.mkdir(parents=True, exist_ok=True)
                staged = target.with_name(target.name + ".stream")
                hasher = hashlib.sha256()
                try:
                    with staged.open("wb") as output:
                        for block in iter(lambda: source.read(BLOCK), b""):
                            hasher.update(block)
                            output.write(block)
                except BaseException:
                    staged.unlink(missing_ok=True)
                    raise
                if hasher.hexdigest() != digest:
                    staged.unlink(missing_ok=True)
                    raise RuntimeError(f"Checksum mismatch streaming {remote}")
                os.replace(staged, target)
                delivered.add(remote)
    except (tarfile.TarError, EOFError) as exc:
        raise RuntimeError(f"sync tar stream ended early: {exc}") from exc
    return delivered


def _kill(process: subprocess.Popen) -> None:
    try:
        process.kill()
    except OSError:
        pass


def sync_stream(namespace: str, pod: str, script: str, args: list[str],
                known: Iterable[str], place: Callable[[str], Path],
                timeout: float = 1800.0) -> tuple[dict[str, str], set[str]]:
    """Fingerprint a remote tree and stream back only what the client lacks.

    ``known`` carries ``<sha256>  <absolute path>`` lines for files already on
    disk; the Pod echoes its own fingerprint of the same shape, a bare ``END``,
    then one gzipped tar of the remaining files. Returns the fingerprint and
    the ``DIR`` paths it reported; a caller verifying nothing was omitted must
    compare the fingerprint against ``known`` itself.
    """
    process = subprocess.Popen(
        ["kubectl", "-n", namespace, "exec", "-i", pod, "--", "sh", "-c", script, "sh", *args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    watchdog = threading.Timer(timeout, _kill, args=(process,))
    watchdog.daemon = True
    watchdog.start()
    feed_errors: list[BaseException] = []
    lines = [line if line.endswith("\n") else line + "\n" for line in known]
    feeder = threading.Thread(target=_feed, args=(process.stdin, "".join(lines).encode(),
                                                  feed_errors))
    feeder.daemon = True
    feeder.start()
    digests: dict[str, str] = {}
    directories: set[str] = set()
    code: int | None = None
    errors = ""
    try:
        if process.stdout is None:
            raise RuntimeError("sync stream has no stdout")
        stream = io.BufferedReader(process.stdout, buffer_size=BLOCK)
        while True:
            raw = stream.readline()
            if not raw:
                raise RuntimeError("sync stream ended before its END marker")
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            if line == "END":
                break
            if line.startswith(SYNC_DIR):
                directories.add(line[len(SYNC_DIR):])
                continue
            match = MANIFEST_LINE.fullmatch(line)
            if match is None:
                raise RuntimeError(f"Invalid sync header line: {line!r}")
            digests[match.group(2)] = match.group(1)
        known_lines = set(lines)
        pending = [remote for remote, digest in digests.items()
                   if f"{digest}  {remote}\n" not in known_lines]
        if pending:
            delivered = _extract_sync(stream, digests, place)
            missing = [remote for remote in pending if remote not in delivered]
            if missing:
                raise RuntimeError(f"sync stream omitted {len(missing)} file(s), "
                                   f"starting with {missing[0]}")
        code = process.wait(timeout=60)
    finally:
        watchdog.cancel()
        if process.poll() is None:
            process.kill()
            process.wait()
        errors = process.stderr.read().decode(errors="replace").strip() if process.stderr else ""
        feeder.join(timeout=5)
    if feed_errors:
        raise RuntimeError(f"could not send the local manifest: {feed_errors[0]}")
    if code:
        raise RuntimeError(f"sync stream failed: {errors or 'kubectl exec error'}")
    return digests, directories


def _stream_tar_batch(namespace: str, pod: str, remote_root: str, destination: Path,
                      manifest: dict[str, str], batch: list[str],
                      verified: set[str], recorded: dict) -> None:
    """Stream one tar exec, verifying every member against the manifest."""
    process = _stream_kubectl(namespace, pod, "tar", "-czf", "-", "-C", remote_root, *batch)
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|gz") as archive:
            for member in archive:
                if member.isdir():
                    continue
                relative = _safe_member_name(member.name)
                if member.issym() or member.islnk() or not member.isfile():
                    raise RuntimeError(f"Refusing non-regular tar member: {member.name!r}")
                digest = manifest.get(relative)
                if digest is None:
                    raise RuntimeError(f"Unexpected tar member: {member.name!r}")
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"Cannot read tar member: {member.name!r}")
                hasher = hashlib.sha256()
                with target.open("wb") as output:
                    for block in iter(lambda: source.read(BLOCK), b""):
                        hasher.update(block)
                        output.write(block)
                if hasher.hexdigest() != digest:
                    target.unlink(missing_ok=True)
                    raise RuntimeError(f"Checksum mismatch streaming {remote_root}/{relative}")
                os.utime(target, (member.mtime, member.mtime))
                verified.add(relative)
                recorded[relative] = {"size": member.size, "mtime": int(member.mtime),
                                      "sha256": digest}
    finally:
        if process.stdout is not None:
            process.stdout.close()
        errors = process.stderr.read().decode(errors="replace").strip() if process.stderr else ""
        code = process.wait()
    if code:
        raise RuntimeError(f"tar stream failed: {errors or 'kubectl exec error'}")
    missing = [relative for relative in batch if relative not in verified]
    if missing:
        raise RuntimeError(f"tar stream omitted {len(missing)} file(s), starting with {missing[0]}")


def _download_tree_fast(namespace: str, pod: str, remote_root: str, destination: Path,
                        manifest: dict[str, str], verified: set[str]) -> None:
    """Stream missing files as verified tar batches, skipping intact locals.

    The sidecar manifest records size/mtime/sha of verified files so repeats
    skip both the transfer and the local re-hash. ``verified`` grows as files
    land, so a failure partway falls back to chunked transfers for the
    remainder only.
    """
    recorded = _load_transfer_manifest(destination)
    needed = []
    for relative, digest in sorted(manifest.items()):
        target = destination / relative
        entry = recorded.get(relative)
        if isinstance(entry, dict) and target.is_file():
            stat = target.stat()
            if (stat.st_size == entry.get("size") and int(stat.st_mtime) == entry.get("mtime")
                    and entry.get("sha256") == digest):
                verified.add(relative)
                continue
        if target.is_file() and _file_sha256(target) == digest:
            stat = target.stat()
            recorded[relative] = {"size": stat.st_size, "mtime": int(stat.st_mtime),
                                  "sha256": digest}
            verified.add(relative)
            continue
        needed.append(relative)
    try:
        for start in range(0, len(needed), TAR_BATCH):
            _stream_tar_batch(namespace, pod, remote_root, destination, manifest,
                              needed[start:start + TAR_BATCH], verified, recorded)
    finally:
        _save_checkpoint(_transfer_manifest_path(destination), recorded)


def download_tree(namespace: str, pod: str, remote_root: str, destination: Path) -> Path:
    """Download a directory tree so a failed file does not restart the tree.

    The fast path fingerprints the tree once and streams the missing files as
    checksum-verified tar batches (one exec per few hundred files); anything
    the stream cannot deliver falls back to the resumable per-file chunked
    path.
    """
    destination.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, str] | None = None
    verified: set[str] = set()
    try:
        manifest = remote_manifest(namespace, pod, remote_root)
        _download_tree_fast(namespace, pod, remote_root, destination, manifest, verified)
        return destination
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"Falling back to chunked transfers for {remote_root}: {exc}",
              file=sys.stderr, flush=True)
    if manifest is None:
        result = _kubectl(namespace, pod, "find", remote_root, "-type", "f", "-print0")
        if result.returncode:
            raise RuntimeError(
                f"Cannot list {remote_root}: {result.stderr.decode(errors='replace').strip()}")
        root = Path(remote_root)
        relatives = []
        for raw in result.stdout.split(b"\0"):
            if not raw:
                continue
            remote = os.fsdecode(raw)
            relative = Path(remote).relative_to(root)
            if not relative.parts or ".." in relative.parts:
                raise RuntimeError(f"Invalid artifact path: {remote}")
            relatives.append(str(relative))
    else:
        relatives = sorted(manifest)
    recorded = _load_transfer_manifest(destination) if manifest is not None else None
    for relative in relatives:
        if relative in verified:
            continue
        download_file(namespace, pod, f"{remote_root.rstrip('/')}/{relative}",
                      destination / relative)
        if recorded is not None:
            stat = (destination / relative).stat()
            recorded[relative] = {"size": stat.st_size, "mtime": int(stat.st_mtime),
                                  "sha256": manifest[relative]}
    if recorded is not None:
        _save_checkpoint(_transfer_manifest_path(destination), recorded)
    return destination
