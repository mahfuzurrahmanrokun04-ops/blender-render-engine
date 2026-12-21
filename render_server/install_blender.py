# -*- coding: utf-8 -*-
"""blender.org থেকে অফিসিয়াল Blender (Linux x64) নামিয়ে বসায়। কোনো নিজস্ব Engine নয়।

  python -m render_server.install_blender --dest ~/blender-cache

* সংস্করণ নির্দিষ্ট (BLENDER_VERSION, ডিফল্ট 5.3.0)। প্রতিবার অজানা "latest" নামানো হয় না।
* প্রধান সার্ভার download.blender.org। ব্যর্থ হলে blender.org-র তালিকাভুক্ত অফিসিয়াল mirror (একই সংস্করণ, একই ফাইল)।
* অফিসিয়াল .sha256 ফাইল পাওয়া গেলে ফাইল মেলানো হয়; না মিললে ফাইল বাতিল।
* Actions cache থাকলে (ডিরেক্টরিতে আগে থেকে Blender থাকলে) নামানো বাদ। cache ব্যর্থ হলেও সিস্টেম চলে।
* শেষে: blender --version এবং headless Python (`import bpy`) পরীক্ষা। Path লেখা হয় $GITHUB_ENV-এ (BLENDER_EXE)।
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import List, Optional

import requests

DEFAULT_VERSION = "5.3.0"
BASES = ("https://download.blender.org/release/",
         "https://mirrors.ocf.berkeley.edu/blender/release/",
         "https://ftp.nluug.nl/pub/graphics/blender/release/")


def urls_for(version: str, bases=BASES) -> List[dict]:
    mm = ".".join(version.split(".")[:2])
    name = f"blender-{version}-linux-x64.tar.xz"
    return [{"archive": f"{b}Blender{mm}/{name}", "sha": f"{bases[0]}Blender{mm}/blender-{version}.sha256", "name": name} for b in bases]


def find_blender(root: Path) -> Optional[Path]:
    for c in sorted(Path(root).glob("blender-*-linux-x64/blender")):
        if c.is_file():
            return c
    return None


def blender_version_line(exe: Path) -> str:
    p = subprocess.run([str(exe), "--version"], text=True, capture_output=True, timeout=180)
    if p.returncode:
        raise RuntimeError("blender --version failed: " + (p.stderr or p.stdout)[-300:])
    return next((l.strip() for l in p.stdout.splitlines() if l.strip()), "")


def expected_hash(sha_url: str, filename: str) -> Optional[str]:
    """blender.org-র অফিসিয়াল checksum ফাইল থেকে এই ফাইলের hash। ফাইল না পেলে None (সতর্কবার্তা সহ)।"""
    try:
        r = requests.get(sha_url, timeout=60)
        if r.status_code != 200:
            print(f"WARNING: official checksum file not available (HTTP {r.status_code}); continuing without checksum.", flush=True)
            return None
        for line in r.text.splitlines():
            m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", line.strip())
            if m and m.group(2).strip() == filename:
                return m.group(1).lower()
        print("WARNING: file name not listed in official checksum file; continuing without checksum.", flush=True)
    except requests.RequestException as exc:
        print(f"WARNING: could not fetch official checksum ({type(exc).__name__}); continuing without checksum.", flush=True)
    return None


def download(url: str, dest: Path, want_hash: Optional[str], min_bytes: int) -> None:
    h = hashlib.sha256()
    with requests.get(url, stream=True, timeout=(30, 300)) as r:
        r.raise_for_status()
        with dest.open("wb") as f:
            for chunk in r.iter_content(8 * 1024 * 1024):
                if chunk:
                    f.write(chunk)
                    h.update(chunk)
    if dest.stat().st_size < min_bytes:
        raise RuntimeError(f"downloaded file too small ({dest.stat().st_size} bytes)")
    if want_hash and h.hexdigest() != want_hash:
        raise RuntimeError("SHA-256 does not match the official blender.org checksum")


def install(dest: Path, version: str, bases=BASES, min_mb: float = 100.0) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    existing = find_blender(dest)
    if existing:
        try:
            line = blender_version_line(existing)
            if f"Blender {version}" in line:
                print(f"Blender already present (cache hit): {line}", flush=True)
                return existing
        except Exception as exc:
            print("Cached Blender unusable, reinstalling:", exc, flush=True)
        for d in dest.glob("blender-*-linux-x64"):
            shutil.rmtree(d, ignore_errors=True)

    errors = []
    sha_done = {}
    for item in urls_for(version, bases):
        host = item["archive"].split("/")[2]
        if item["sha"] not in sha_done:
            sha_done[item["sha"]] = expected_hash(item["sha"], item["name"])
        want = sha_done[item["sha"]]
        for attempt in range(1, 4):
            archive = dest / "blender.tar.xz"
            try:
                print(f"Blender {version} download from {host} (try {attempt}/3)", flush=True)
                t = time.time()
                download(item["archive"], archive, want, int(min_mb * 1024 * 1024))
                with tarfile.open(archive, "r:xz") as tf:
                    try:
                        tf.extractall(dest, filter="data")
                    except TypeError:                       # পুরোনো Python
                        tf.extractall(dest)
                archive.unlink(missing_ok=True)
                exe = find_blender(dest)
                if not exe:
                    raise RuntimeError("Blender binary not found after extraction")
                line = blender_version_line(exe)
                if f"Blender {version}" not in line:
                    raise RuntimeError(f"wrong version installed: {line}")
                print(f"Blender ready in {time.time() - t:.0f}s: {line}", flush=True)
                return exe
            except Exception as exc:
                errors.append(f"{host} try{attempt}: {type(exc).__name__}: {str(exc)[:120]}")
                print("Blender download problem:", errors[-1], flush=True)
                archive.unlink(missing_ok=True)
                for d in dest.glob("blender-*-linux-x64"):
                    shutil.rmtree(d, ignore_errors=True)
                code = getattr(getattr(exc, "response", None), "status_code", None)
                if code == 404 or "SHA-256" in str(exc):
                    break
                time.sleep(5 * attempt)
    raise RuntimeError("Blender could not be installed. " + " | ".join(errors[-5:]))


def headless_python_check(exe: Path) -> str:
    """Blender-এর নিজস্ব Python headless চলে কি না (Scene Script চালানোর পূর্বশর্ত)।"""
    p = subprocess.run([str(exe), "-b", "--factory-startup", "--python-expr",
                        "import bpy; print('HEADLESS_OK', bpy.app.version_string)"], text=True, capture_output=True, timeout=300)
    out = (p.stdout or "") + (p.stderr or "")
    if "HEADLESS_OK" not in out:
        raise RuntimeError("Blender headless Python check failed: " + out[-500:])
    return next(l for l in out.splitlines() if "HEADLESS_OK" in l).strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", required=True)
    ap.add_argument("--version", default=os.getenv("BLENDER_VERSION", DEFAULT_VERSION))
    args = ap.parse_args()
    exe = install(Path(args.dest).expanduser(), args.version)
    print(headless_python_check(exe), flush=True)
    for path_var in ("GITHUB_ENV",):
        p = os.getenv(path_var)
        if p:
            with open(p, "a", encoding="utf-8") as f:
                f.write(f"BLENDER_EXE={exe}\n")
    print(f"BLENDER_EXE={exe}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
