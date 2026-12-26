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
from .common import blender_command, import_orchestrate

# Cycles samples-এর ধাপ (বড় = ভালো মান, ধীর)। উপরের সীমা project.json-এর cycles_samples (না থাকলে 32)।
SAMPLE_LADDER = [32, 28, 24, 20, 16, 12, 10, 8]
SAFETY = 0.88            # বাজেটের ৮৮% ধরে হিসাব — বাকিটা অনুমানের ভুলের জন্য রাখা
FIXED_SHARE = 0.30       # প্রতি ফ্রেমের সময়ের যে অংশ samples-এর ওপর নির্ভর করে না (denoise, I/O, সিন সেটআপ)


def per_frame_seconds(tref: float, samples: int, base: int) -> float:
    """অনুমান: ফ্রেম-সময় = tref × (0.30 + 0.70 × samples/base); tref = base samples-এ প্রতি ফ্রেমের সময়।"""
    return tref * (FIXED_SHARE + (1 - FIXED_SHARE) * samples / float(base))


def choose_samples(frames_left: int, hours_left: float, tref: float, base: int, ceiling: int = 0) -> int:
    """বাকি ফ্রেমগুলো বাকি সময়ে (৮৮% বাজেটে) শেষ হবে এমন সবচেয়ে বেশি samples বাছে; কিছুতেই না হলে সর্বনিম্ন।"""
    allowed = max(0.0, hours_left * 3600 * SAFETY)
    top = min(base, ceiling) if ceiling else base
    ladder = [x for x in SAMPLE_LADDER if x <= top] or [min(SAMPLE_LADDER)]
    for sm in ladder:
        if frames_left * per_frame_seconds(tref, sm, base) <= allowed:
            return sm
    return ladder[-1]


def calibrate(orch, blender: str, package: Path, work: Path, sid: int, engine: str, base: int) -> float:
    """প্রথম সিনের ২ ও ৫ ফ্রেমের সময়ের ফারাক থেকে (সেটআপ-সময় বাদ দিয়ে) রেন্ডার করে base samples-এ প্রতি ফ্রেমের সময় মাপে।"""
    runner = package / "runtime" / "blender_runner.py"
    env_old = os.environ.get("CYCLES_SAMPLES_OVERRIDE")
    os.environ["CYCLES_SAMPLES_OVERRIDE"] = str(base)
    skip_old = os.environ.get("RENDER_SKIP_QC")
    os.environ["RENDER_SKIP_QC"] = "1"                # মাপার সময় সিন-QC নয় (২ ফ্রেমে "কিছু নড়ছে না" ভুল ধরা পড়ত)
    try:
        times = {}
        for n in (2, 5):
            t0 = time.time()
            orch.run_blender(blender, runner, ["--package", str(package), "--scene", str(sid), "--frames", str(n),
                                               "--engine", engine, "--work", str(work)], timeout=3000)
            times[n] = time.time() - t0
            shutil.rmtree(work / f"frames_{sid:03d}", ignore_errors=True)
        per = (times[5] - times[2]) / 3.0
        if per <= 0.2:                      # মাপ অস্বাভাবিক হলে মোটা হিসাব
            per = times[5] / 5.0
        if per < 2.0:                       # ১০৮০×১৯২০ Cycles-এ এত কম অসম্ভব: সিনটি আসলে রেন্ডারই হয়নি (ব্যর্থ) → নিরাপদ ডিফল্ট
            per = float(os.getenv("DEFAULT_TREF", "45"))
            print(f"calibration unreliable (scene did not render); using safe default {per:.0f} s/frame", flush=True)
        print(f"calibration: scene {sid}: 2 frames {times[2]:.0f}s, 5 frames {times[5]:.0f}s -> ~{per:.1f} s/frame at {base} samples", flush=True)
        return per
    finally:
        if skip_old is None:
            os.environ.pop("RENDER_SKIP_QC", None)
        else:
            os.environ["RENDER_SKIP_QC"] = skip_old
        if env_old is None:
            os.environ.pop("CYCLES_SAMPLES_OVERRIDE", None)
        else:
            os.environ["CYCLES_SAMPLES_OVERRIDE"] = env_old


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
    started, failures, perf = time.time(), [], []

    # --- সময়ের নিয়ন্ত্রণ: প্রতিটি সিনের আগে হিসাব করে samples ঠিক করা, যাতে ৬ ঘণ্টার Job-সীমার মধ্যে সব সিন শেষ হয় ---
    project = json.loads((package / "project.json").read_text(encoding="utf-8"))
    plan = json.loads((package / "visual_plan.json").read_text(encoding="utf-8"))
    if args.engine == "eevee" and int(os.getenv("RENDER_ATTEMPT", "1") or 1) >= 2:
        args.engine = "cycles-cpu"       # Eevee-তে প্রথম চেষ্টায় শেষ না হলে পরের চেষ্টা Cycles-এ (samples নিজে নিয়ন্ত্রণ করে)
        print("retry attempt: switching from Eevee to Cycles CPU", flush=True)
    gpu = bool(shutil.which("nvidia-smi"))
    if args.engine == "eevee" and not gpu:
        args.engine = "cycles-cpu"       # GPU ছাড়া Eevee ঘণ্টাখানেক পরে crash করে সময় নষ্ট করে
        print("no GPU: using Cycles CPU instead of Eevee", flush=True)
    orch = import_orchestrate(package)
    frames_for = orch.compute_frames(plan, int(project.get("fps", 30)))
    base = int(os.getenv("CYCLES_SAMPLES_MAX") or project.get("cycles_samples", 32))
    governor = args.engine.startswith("cycles") and os.getenv("SAMPLES_GOVERNOR", "0") != "0"      # এখন প্রতিটি সিন নিজেই সময় মেপে মান ঠিক করে
    tref = None
    ceiling = int(os.getenv("SAMPLES_GLOBAL") or 0)       # prepare Job সব Shard-এর জন্য একই মান বাছে → সব দৃশ্যের মান সমান

    for sid in scene_ids:
        name = f"done_scene_{sid:03d}.mp4"
        if name in ghapi.refresh_assets(repo, release["id"], token):
            print(f"scene {sid}: already in release (resume), skipping")
            continue
        remaining = args.budget_hours - (time.time() - started) / 3600
        if remaining < 0.05:
            failures.append({"scene": sid, "error": "shard time budget used up; run again to continue (finished scenes are kept)"})
            continue
        env = os.environ.copy()
        samples = None
        if governor:
            todo = [x for x in scene_ids if x >= sid]
            frames_left = sum(frames_for.get(x, 0) for x in todo)
            if tref is None:
                try:
                    tref = calibrate(orch, blender, package, work / "calib_work", sid, args.engine, base)
                except Exception as exc:       # মাপ না পেলে সর্বোচ্চ মান ধরে চালানো (সময় ফুরালেও শেষ সিনগুলো জমা থাকে)
                    print(f"calibration skipped ({exc}); using {base} samples", flush=True)
                    tref = 0.0
                shutil.rmtree(work / "calib_work", ignore_errors=True)
                remaining = args.budget_hours - (time.time() - started) / 3600
            samples = choose_samples(frames_left, remaining, tref, base, ceiling) if tref else min(base, ceiling or base)
            env["CYCLES_SAMPLES_OVERRIDE"] = str(samples)
            est_h = frames_left * per_frame_seconds(tref, samples, base) / 3600 if tref else 0
            print(f"=== scene {sid}: samples {samples}/{base}; frames left in shard {frames_left}; predicted {est_h:.2f} h of {remaining:.2f} h left", flush=True)
        # এই সিনের ভাগের সময়: বাকি সিনগুলোর ফ্রেম অনুপাতে, যাতে একটা সিন অন্যদের সময় খেয়ে না ফেলে
        left_frames = sum(frames_for.get(x, 0) for x in scene_ids if x >= sid) or 1
        share = remaining * 3600 * 0.8 * frames_for.get(sid, 1) / left_frames
        env["SCENE_BUDGET_SECONDS"] = str(int(max(300, min(share, 2400))))
        cmd = [sys.executable, str(package / "runtime" / "orchestrate.py"), "--blender", blender, "--package", str(package),
               "--work", str(work / "render_work"), "--scenes-out", str(out), "--engine", args.engine,
               "--only", str(sid), "--deadline-hours", f"{remaining:.3f}",
               "--scene-timeout", str(max(600, int(remaining * 3600)))]
        print(f"=== scene {sid}: rendering with {args.engine} (time left in this shard: {remaining:.2f} h)", flush=True)
        t_scene = time.time()
        rc = subprocess.run(cmd, env=env).returncode
        took = time.time() - t_scene
        mp4 = out / f"scene_{sid:03d}.mp4"
        if rc == 0 and mp4.is_file() and mp4.stat().st_size > 1024 and ffprobe_ok(mp4):
            ghapi.upload_asset(repo, release, token, mp4, name, "video/mp4")
            print(f"scene {sid}: uploaded {name} ({mp4.stat().st_size // 1024} KB)", flush=True)
            fr = max(1, frames_for.get(sid, 1))
            perf.append({"scene": sid, "frames": fr, "samples": samples, "seconds": round(took), "s_per_frame": round(took / fr, 1)})
            if governor and samples:       # আসল সময় দিয়ে হিসাব আপডেট (নতুন মাপে ৬০% গুরুত্ব)
                measured = (took / fr) / (FIXED_SHARE + (1 - FIXED_SHARE) * samples / float(base))
                tref = measured if not tref else 0.4 * tref + 0.6 * measured
            mp4.unlink(missing_ok=True)
        else:
            fail = out / "render_failure.json"
            detail = fail.read_text(encoding="utf-8")[:1500] if fail.is_file() else f"orchestrate exit code {rc}"
            fail.unlink(missing_ok=True)
            failures.append({"scene": sid, "error": detail})
            print(f"scene {sid}: FAILED — {detail[:600]}", flush=True)
        shutil.rmtree(work / "render_work", ignore_errors=True)   # ডিস্ক খালি রাখতে (frame PNG)

    if perf:
        rows = ["### Shard render speed", "| scene | frames | samples | time (s) | s/frame |", "|---|---|---|---|---|"] + \
               [f"| {r['scene']} | {r['frames']} | {r['samples'] or '-'} | {r['seconds']} | {r['s_per_frame']} |" for r in perf]
        ghapi.summary("\n".join(rows))
        print("PERF:", json.dumps(perf))
    if failures:
        ghapi.summary("### Shard failed scenes\n" + "\n".join(f"- scene {f['scene']}: {f['error'][:200]}" for f in failures))
        print("FAILED SCENES:", json.dumps(failures, ensure_ascii=False)[:2000])
        return 1
    print("Shard complete.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
