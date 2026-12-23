# -*- coding: utf-8 -*-
"""Private repo-র Release থেকে Render Package নামায়, checksum মেলায়, খোলে ও যাচাই করে।

  python -m render_server.fetch_package --release-tag render-job-... --out WORKDIR

WORKDIR/package/   → খোলা প্যাকেজ
WORKDIR/job.json   → job তথ্য (mode, expected, ...)
GITHUB_OUTPUT      → mode, job_id, already_done
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sys
import zipfile
from pathlib import Path

from . import ghapi
from .validate_package import validate


def safe_extract(zip_path: Path, dest: Path) -> None:
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.infolist():
            target = (dest / member.filename).resolve()
            if dest not in target.parents and target != dest:
                raise RuntimeError(f"Unsafe path inside package: {member.filename}")
        zf.extractall(dest)


def apply_reviewed_scenes(package: Path, manifest: dict, assets: dict, token: str) -> int:
    """যাচাই ধাপে নতুন করে লেখা সিন-কোড (repaired_scene_NNN.py) প্যাকেজে বসায়। নিরাপত্তা-যাচাই পাস না করলে পুরোনোটাই থাকে।"""
    spec = importlib.util.spec_from_file_location("pkg_scene_validate", package / "runtime" / "scene_validate.py")
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    applied = 0
    for sid in manifest.get("scenes", []):
        name = f"repaired_scene_{int(sid):03d}.py"
        if name not in assets:
            continue
        tmp = package / (name + ".download")
        try:
            ghapi.download_asset(assets[name], tmp, token)
            if tmp.stat().st_size > 200_000:
                raise ValueError("file too large")
            code = checker.validate_python(tmp.read_text(encoding="utf-8"))
            (package / "scenes" / f"scene_{int(sid):03d}.py").write_text(code.rstrip() + "\n", encoding="utf-8")
            applied += 1
        except Exception as exc:
            print(f"scene {sid}: reviewed code not used ({str(exc)[:200]})")
        finally:
            tmp.unlink(missing_ok=True)
    return applied


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--jobs-only", action="store_true", help="শুধু job.json নামাও (প্যাকেজ নয়)")
    args = ap.parse_args()

    tag = ghapi.valid_tag(args.release_tag)
    repo, token = ghapi.repo_and_token()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    release = ghapi.get_release(repo, tag, token)
    assets = ghapi.assets_by_name(release)
    if "job.json" not in assets or "render_package.zip" not in assets:
        raise SystemExit(f"Release {tag} does not contain job.json and render_package.zip (found: {sorted(assets)})")

    ghapi.download_asset(assets["job.json"], out / "job.json", token)
    job = json.loads((out / "job.json").read_text(encoding="utf-8"))
    ghapi.set_output("mode", job.get("mode", "main"))
    ghapi.set_output("job_id", job.get("job_id", ""))
    # একই Job দ্বিতীয়বার চালালে ডুপ্লিকেট রেন্ডার নয়: ভিডিও আগেই তৈরি থাকলে সোজা বন্ধ।
    done = "rendered_video.mp4" in assets and "render_verification.json" in assets
    ghapi.set_output("already_done", "true" if done else "false")
    if done:
        print("This job already has a finished video in the release: nothing to render (duplicate run prevented).")
        return 0
    if args.jobs_only:
        return 0

    zip_path = out / "render_package.zip"
    ghapi.download_asset(assets["render_package.zip"], zip_path, token)
    want, got = job.get("package_sha256"), ghapi.sha256_file(zip_path)
    if not want or want != got:
        raise SystemExit("Corrupted package: checksum of the downloaded zip does not match job.json. Render stopped.")
    if job.get("package_bytes") and int(job["package_bytes"]) != zip_path.stat().st_size:
        raise SystemExit("Corrupted package: size mismatch. Render stopped.")
    package = out / "package"
    shutil.rmtree(package, ignore_errors=True)
    package.mkdir(parents=True)
    safe_extract(zip_path, package)
    zip_path.unlink(missing_ok=True)
    manifest = validate(package)
    if manifest.get("job_id") != job.get("job_id"):
        raise SystemExit("Package job_id does not match job.json. Render stopped.")
    applied = apply_reviewed_scenes(package, manifest, assets, token)
    if applied:
        print(f"Using reviewed code for {applied} scene(s)")
    print(f"Package OK: job {job.get('job_id')} | mode={job.get('mode')} | scenes={len(manifest.get('scenes', []))} | "
          f"{len(manifest.get('files', {}))} files verified against manifest checksums")
    return 0


if __name__ == "__main__":
    sys.exit(main())
