"""Restore locally archived AAD evidence without running any simulator."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import NamedTemporaryFile
import zlib

import numpy as np


ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = ROOT / "code/outputs/storage_archive/2026-12-19"
MANIFEST = ARCHIVE / "manifest.json"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def checked(path, base=ROOT):
    """Use only relative paths within the given real directory."""
    p = Path(path)
    require(not p.is_absolute() and not p.anchor and ".." not in p.parts,
            f"Invalid relative path: {path}")
    candidate = base / p
    require(candidate.resolve() == candidate, f"Redirected path: {candidate}")
    return candidate


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def npz_bytes(native, sidecar, codec="native"):
    with np.load(native, allow_pickle=False) as z, np.load(sidecar, allow_pickle=False) as s:
        require(codec in ("native", "decision"), f"Unknown trajectory encoding: {codec}")
        keys = ("x", "v") if codec == "native" else ("x64", "v64")
        x, v = (z[k].astype(np.float32) for k in keys)
        drac = (z if codec == "native" else s)["drac"].astype(np.float32)
        lane = s["lane"]
    require(lane.dtype == np.int8 and x.shape == v.shape == lane.shape == drac.shape,
            f"Inconsistent trajectory arrays: {native}")
    out = io.BytesIO()
    np.savez_compressed(out, x=x, v=v, lane=lane, drac=drac)
    return out


def verify_entry(entry, rebuild=True):
    source = checked(entry["source"])
    require(sha(source) == entry["source_sha256"], f"Changed source: {source}")
    if entry["group"] == "exact":
        require(entry["source_sha256"] == entry["sha256"], entry["path"])
        return None
    sidecar = checked(entry["sidecar"])
    require(sha(sidecar) == entry["sidecar_sha256"], f"Changed lane file: {sidecar}")
    if not rebuild:
        return None
    out = npz_bytes(source, sidecar, entry.get("codec", "native"))
    with out.getbuffer() as buf:
        require(len(buf) == entry["size"] and hashlib.sha256(buf).hexdigest() == entry["sha256"],
                f"NPZ encoding/hash mismatch for {entry['path']}. Use the recorded NumPy/zlib versions.")
    return out


def read_manifest(manifest=MANIFEST):
    p = checked(manifest.relative_to(ROOT))
    data = json.loads(p.read_text(encoding="utf-8"))
    require(data["schema"] == 1 and isinstance(data["entries"], list), "Unknown manifest format")
    return data


def write_json(path, data):
    payload = (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    publish(path, lambda f: f.write(payload), overwrite=True)


def publish(dest, writer, overwrite=False, digest=None):
    require(dest.resolve() == dest, f"Redirected destination: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with NamedTemporaryFile(prefix=".aad-archive-", dir=dest.parent, delete=False) as f:
            tmp = Path(f.name)
            writer(f)
            f.flush()
            os.fsync(f.fileno())
        if digest is not None:
            require(sha(tmp) == digest, f"Written content mismatch: {dest}")
        if overwrite:
            tmp.replace(dest)
        else:
            # A hard link only publishes the new private temporary file. The
            # final restored file never shares an inode with the archive source.
            os.link(tmp, dest)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def restore(entry, destination=ROOT):
    p = checked(entry["path"], destination)
    if p.exists():
        require(sha(p) == entry["sha256"], f"Existing path has different content: {p}")
        return False
    out = verify_entry(entry)
    if out is None:
        source = checked(entry["source"])

        def copy(f):
            with source.open("rb") as src:
                shutil.copyfileobj(src, f, length=1024 * 1024)

        publish(p, copy, digest=entry["sha256"])
    else:
        with out.getbuffer() as buf:
            publish(p, lambda f: f.write(buf), digest=entry["sha256"])
    return True


def environment():
    return {"python": sys.version, "numpy": np.__version__, "zlib": zlib.ZLIB_RUNTIME_VERSION}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("list", "verify", "restore"))
    parser.add_argument("--archive", choices=("2026-12-19", "2026-12-20"), default="2026-12-19")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--group", choices=("all", "phase", "refinement", "exact",
                                               "fixed_endpoint", "strategy", "attribution"))
    selection.add_argument("--path", action="append", help="Exact path relative to the AAD root. Repeatable.")
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 9))
    args = parser.parse_args()
    require(args.operation == "list" or args.group or args.path, "Select --group or --path.")
    data = read_manifest(ARCHIVE.parent / args.archive / "manifest.json")
    names = {Path(p).as_posix() for p in args.path or ()}
    entries = [e for e in data["entries"] if e["path"] in names or
               (not names and (args.group in (None, "all") or e["group"] == args.group))]
    require(not names or len(entries) == len(names), f"Unknown archive path: {names - {e['path'] for e in entries}}")
    if args.operation == "list":
        for group in dict.fromkeys(e["group"] for e in entries):
            selected = [e for e in entries if e["group"] == group]
            print(group, "entries:", len(selected), "original bytes:", sum(e["size"] for e in selected))
        print("Encoding environment:", data["environment"])
        return

    def work(e):
        if args.operation == "restore":
            return int(restore(e))
        verify_entry(e)
        return 1

    done = 0
    with ThreadPoolExecutor(args.workers) as pool:
        for i, n in enumerate(pool.map(work, entries), 1):
            done += n
            if i % 25 == 0 or i == len(entries):
                print(f"{i}/{len(entries)} checked; {done} {args.operation} completed", flush=True)


if __name__ == "__main__":
    main()
