# -*- coding: utf-8 -*-
"""রেন্ডারের আগে পুরো ভিডিওর সিন একবার যাচাই ও ঠিক করা (মোট ছবি-যাচাই কল: ১টি)।

  python -m render_server.review_scenes --blender EXE --package DIR --engine cycles-cpu --work DIR --release-tag TAG

যাচাইয়ের আসল লজিক প্যাকেজের runtime/orchestrate.py-তে (--review-only)। এখানে শুধু চালানো হয় এবং
বদলে যাওয়া সিন-কোড Release-এ repaired_scene_NNN.py নামে রাখা হয়, যাতে সব Shard সেটাই ব্যবহার করে।
এই ধাপ ব্যর্থ হলেও ভিডিও থামে না: আগের কোড দিয়েই রেন্ডার চলে।
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import ghapi
from .common import blender_command

MARKER = "review_done.json"


def supports_review(package: Path) -> bool:
    f = Path(package) / "runtime" / "orchestrate.py"
    return f.is_file() and "--review-only" in f.read_text(encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--blender", required=True)
    ap.add_argument("--package", required=True)
    ap.add_argument("--engine", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--hours", type=float, default=2.0)
    args = ap.parse_args()

    package, work = Path(args.package).resolve(), Path(args.work).resolve()
    if not supports_review(package):
        print("This package has no review mode (old private repository files): skipped.")
        return 0
    repo, token = ghapi.repo_and_token()
    tag = ghapi.valid_tag(args.release_tag)
    release = ghapi.get_release(repo, tag, token)
    assets = ghapi.assets_by_name(release)
    if MARKER in assets or any(n.startswith("done_scene_") for n in assets):
        print("Scenes were already reviewed/rendered for this job: skipped (no new API calls).")
        return 0

    out = work / "review_out"
    out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(package / "runtime" / "orchestrate.py"), "--blender", blender_command(args.blender),
           "--package", str(package), "--work", str(work / "review_work"), "--scenes-out", str(out),
           "--engine", args.engine, "--deadline-hours", str(args.hours), "--review-only"]
    rc = subprocess.run(cmd).returncode
    marker = out / MARKER
    if rc != 0 or not marker.is_file():
        print(f"review did not finish (exit {rc}); rendering continues with the original scene code")
        return 0
    result = json.loads(marker.read_text(encoding="utf-8"))
    for sid in result.get("changed", []):
        ghapi.upload_asset(repo, release, token, package / "scenes" / f"scene_{int(sid):03d}.py",
                           f"repaired_scene_{int(sid):03d}.py", "text/plain")
    ghapi.upload_asset(repo, release, token, marker, MARKER, "application/json")
    ghapi.summary(f"### Scene review\n- rewritten: {result.get('changed')}\n- still not rendering: {result.get('still_broken')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
