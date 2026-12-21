# -*- coding: utf-8 -*-
"""একটি Shard-এর সিনগুলো একটি একটি করে Blender-এ রেন্ডার করে; প্রতিটি শেষ সিন সঙ্গে সঙ্গে Private Release-এ তোলে।

এতে Job মাঝপথে থামলে/ব্যর্থ হলে শেষ হওয়া সিন নষ্ট হয় না — আবার চালালে শুধু বাকি সিন রেন্ডার হয় (Scene-ভিত্তিক Resume)।
সিনের কোড/ভিজ্যুয়াল লজিক এখানে নেই; সবটাই Private repo-র প্যাকেজ থেকে আসা (runtime/orchestrate.py + blender_runner.py)।
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import List

from . import ghapi
from .common import blender_command


def ffprobe_ok(path: Path) -> bool:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=120)
    try:
        return p.returncode == 0 and float(p.stdout.strip()) > 0.05
    except ValueError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--blender", required=True)
    ap.add_argument("--package", required=True)
    ap.add_argument("--scenes", default="", help="comma separated scene numbers for this shard")
    ap.add_argument("--engine", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--budget-hours", type=float, default=float(os.getenv("SHARD_BUDGET_HOURS", "5.2")))
    args = ap.parse_args()

    scene_ids: List[int] = [int(x) for x in args.scenes.split(",") if x.strip()]
    if not scene_ids:
        print("No scenes for this shard (everything already rendered).")
        return 0
    repo, token = ghapi.repo_and_token()
    tag = ghapi.valid_tag(args.release_tag)
    release = ghapi.get_release(repo, tag, token)
    package, work = Path(args.package).resolve(), Path(args.work).resolve()
    out = work / "scenes_out"
    out.mkdir(parents=True, exist_ok=True)
    blender = blender_command(args.blender)
    started, failures = time.time(), []

    for sid in scene_ids:
        name = f"done_scene_{sid:03d}.mp4"
        if name in ghapi.refresh_assets(repo, release["id"], token):
            print(f"scene {sid}: already in release (resume), skipping")
            continue
        remaining = args.budget_hours - (time.time() - started) / 3600
        if remaining < 0.05:
            failures.append({"scene": sid, "error": "shard time budget used up; run again to continue (finished scenes are kept)"})
            continue
        cmd = [sys.executable, str(package / "runtime" / "orchestrate.py"), "--blender", blender, "--package", str(package),
               "--work", str(work / "render_work"), "--scenes-out", str(out), "--engine", args.engine,
               "--only", str(sid), "--deadline-hours", f"{remaining:.3f}"]
        print(f"=== scene {sid}: rendering with {args.engine} (time left in this shard: {remaining:.2f} h)", flush=True)
        rc = subprocess.run(cmd, env=os.environ.copy()).returncode
        mp4 = out / f"scene_{sid:03d}.mp4"
        if rc == 0 and mp4.is_file() and mp4.stat().st_size > 1024 and ffprobe_ok(mp4):
            ghapi.upload_asset(repo, release, token, mp4, name, "video/mp4")
            print(f"scene {sid}: uploaded {name} ({mp4.stat().st_size // 1024} KB)", flush=True)
            mp4.unlink(missing_ok=True)
        else:
            fail = out / "render_failure.json"
            detail = fail.read_text(encoding="utf-8")[:1500] if fail.is_file() else f"orchestrate exit code {rc}"
            fail.unlink(missing_ok=True)
            failures.append({"scene": sid, "error": detail})
            print(f"scene {sid}: FAILED — {detail[:600]}", flush=True)
        shutil.rmtree(work / "render_work", ignore_errors=True)   # ডিস্ক খালি রাখতে (frame PNG)

    if failures:
        ghapi.summary("### Shard failed scenes\n" + "\n".join(f"- scene {f['scene']}: {f['error'][:200]}" for f in failures))
        print("FAILED SCENES:", json.dumps(failures, ensure_ascii=False)[:2000])
        return 1
    print("Shard complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
