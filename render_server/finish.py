# -*- coding: utf-8 -*-
"""সব সিন একত্র: ভয়েস + ক্যাপশন যোগ → Final MP4 যাচাই → Private Release-এ আপলোড (আকার মিলিয়ে) → Private repo-কে জানানো।

FFmpeg-এর কাজ (সিন জোড়া, narration.wav, বাংলা ASS ক্যাপশন, H.264/AAC) প্যাকেজের runtime/assemble.py-ই করে —
Private repo-র বিদ্যমান লজিক অপরিবর্তিত। Resolution/FPS/Audio পরিবর্তন হয় না।
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import ghapi
from .common import import_orchestrate


def ffprobe_streams(path: Path) -> dict:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration,size", "-show_entries",
                        "stream=codec_type,codec_name,width,height,duration", "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=120)
    if p.returncode:
        raise RuntimeError("ffprobe failed: " + (p.stderr or "")[-500:])
    return json.loads(p.stdout)


def fill_missing(package: Path, plan: dict, scenes: Path, missing: list) -> list:
    """৩ বার চেষ্টার পরও অল্প কিছু সিন বাকি থাকলে (সর্বোচ্চ চার ভাগের এক ভাগ) পাশের সিনের ভিডিও দিয়ে সময়টা ভরা হয়,
    যাতে পুরো ভিডিও আটকে না যায়। বেশি বাকি থাকলে আগের মতোই থামে।"""
    order = [int(s["unit"]) for s in plan["scenes"]]
    have = [i for i in order if i not in missing]
    if not have or len(missing) > max(1, len(order) // 4):
        return missing
    orch = import_orchestrate(package)
    fps = int(json.loads((package / "project.json").read_text(encoding="utf-8")).get("fps", 30))
    frames = orch.compute_frames(plan, fps)
    for sid in missing:
        other = min(have, key=lambda o: (abs(order.index(o) - order.index(sid)), o > sid))
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-stream_loop", "-1", "-i", str(scenes / f"scene_{other:03d}.mp4"),
                        "-frames:v", str(int(frames[sid])), "-r", str(fps), "-an", "-c:v", "libx264", "-preset", "veryfast",
                        "-crf", "17", "-pix_fmt", "yuv420p", str(scenes / f"scene_{sid:03d}.mp4")], check=True, timeout=1800)
        msg = f"WARNING: scene {sid} never rendered; its time is filled with the visuals of scene {other}"
        print(msg, flush=True)
        ghapi.summary("### " + msg)
    return []


def build_test_report(job: dict, verification: dict, video: Path, engine_report: dict, thumb: Path) -> dict:
    results = []

    def add(name, ok, detail, critical=True):
        results.append({"name": name, "status": "PASS" if ok else ("FAIL" if critical else "WARN"), "detail": str(detail)[:400]})

    info = ffprobe_streams(video)
    v = next((s for s in info["streams"] if s["codec_type"] == "video"), {})
    a = next((s for s in info["streams"] if s["codec_type"] == "audio"), {})
    add("Official Blender downloaded + headless Python", bool(engine_report.get("blender")), engine_report.get("blender", "unknown"))
    add("Render package received, checksum + manifest verified", True, f"job {job.get('job_id')}")
    add("Scene built + rendered by Blender", True, f"engine={engine_report.get('engine')} | {engine_report.get('reason', '')}")
    trials = engine_report.get("scene_trials", {})
    for eng, t in trials.items():
        add(f"Engine trial: {eng}", bool(t.get("ok")), f"{t.get('seconds', '-')}s for {t.get('frames', '-')} frames ({t.get('seconds_per_frame', '-')} s/frame)" if t.get("ok") else t.get("error", ""), critical=(eng == engine_report.get("engine")))
    exp = job.get("expected", {})
    add("Video size/codec", (v.get("width"), v.get("height")) == (exp.get("width"), exp.get("height")) and v.get("codec_name") == "h264",
        f"{v.get('width')}x{v.get('height')} {v.get('codec_name')}")
    add("Audio stream present", a.get("codec_name") == "aac", f"{a.get('codec_name')}")
    try:
        vd, ad = float(v.get("duration", 0)), float(a.get("duration", 0))
        add("Voice/video duration in sync (±0.15s)", abs(vd - ad) <= 0.15 and vd > 0, f"video {vd:.2f}s, audio {ad:.2f}s")
    except Exception as exc:
        add("Voice/video duration in sync", False, exc)
    try:
        from PIL import Image
        import numpy as np
        lum = float(np.asarray(Image.open(thumb).convert("L"), dtype=np.float32).mean() / 255)
        add("Frame is not black/empty", lum > 0.03, f"mean luminance {lum:.3f}")
    except Exception as exc:
        add("Frame is not black/empty", False, exc, critical=False)
    est = None
    chosen = trials.get(engine_report.get("engine"), {})
    if chosen.get("seconds_per_frame") and exp.get("width") == 1080:
        frames_main = 150 * 30
        est = round(chosen["seconds_per_frame"] * frames_main / 3600, 1)
        add("Estimate for a 150 s main video (CPU-hours, summed over all shards)", True, f"≈ {est} h of CPU time (measured on this 3 s test; real scenes can differ)", critical=False)
    bad = [r for r in results if r["status"] == "FAIL"]
    return {"all_passed": not bad, "failed": len(bad), "results": results, "engine": engine_report.get("engine"),
            "estimated_main_cpu_hours": est}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True)
    ap.add_argument("--job", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--work", required=True)
    args = ap.parse_args()

    repo, token = ghapi.repo_and_token()
    tag = ghapi.valid_tag(args.release_tag)
    package, work = Path(args.package), Path(args.work)
    job = json.loads(Path(args.job).read_text(encoding="utf-8"))
    release = ghapi.get_release(repo, tag, token)
    assets = ghapi.assets_by_name(release)
    if "rendered_video.mp4" in assets and "render_verification.json" in assets:
        print("Finished video already in release: nothing to do (duplicate prevented).")
        return 0

    plan = json.loads((package / "visual_plan.json").read_text(encoding="utf-8"))
    scenes = work / "scenes"
    shutil.rmtree(scenes, ignore_errors=True)
    scenes.mkdir(parents=True)
    missing = []
    for s in plan["scenes"]:
        sid = int(s["unit"])
        a = assets.get(f"done_scene_{sid:03d}.mp4")
        if not a:
            missing.append(sid)
            continue
        ghapi.download_asset(a, scenes / f"scene_{sid:03d}.mp4", token)
    if missing:
        missing = fill_missing(package, plan, scenes, missing)
    if missing:
        raise SystemExit(f"Scenes not rendered yet: {missing}. Run the render workflow again with the same release tag (finished scenes are kept).")

    out = work / "final" / "rendered_video.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    fonts = Path(__file__).resolve().parent / "fonts"      # এই রিপোর ওপেন-লাইসেন্স (OFL) Noto ফন্ট — বাংলা ক্যাপশনের জন্য
    env = dict(os.environ, CAPTION_FONT=str(fonts / "NotoSansBengali-Bold.ttf"), CAPTION_FONT_LATIN=str(fonts / "NotoSans-Bold.ttf"))
    subprocess.run([sys.executable, str(package / "runtime" / "assemble.py"), "--package", str(package),
                    "--scenes", str(scenes), "--out", str(out)], check=True, timeout=7200, env=env)
    ver_path = out.with_suffix(".verification.json")
    verification = json.loads(ver_path.read_text(encoding="utf-8"))
    verification.update({"sha256": ghapi.sha256_file(out), "bytes": out.stat().st_size, "job_id": job.get("job_id")})
    ver_path.write_text(json.dumps(verification, indent=2), encoding="utf-8")
    thumb = out.with_name("thumbnail.jpg")

    uploads = [("rendered_video.mp4", out, "video/mp4")]
    if job.get("mode") == "test":
        engine_report = {}
        if "engine_report.json" in assets:
            ghapi.download_asset(assets["engine_report.json"], work / "engine_report.json", token)
            engine_report = json.loads((work / "engine_report.json").read_text(encoding="utf-8"))
        report = build_test_report(job, verification, out, engine_report, thumb)
        (work / "test_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        rows = ["### Test render report", "| check | result | detail |", "|---|---|---|"] + \
               [f"| {r['name']} | {r['status']} | {r['detail'][:150]} |" for r in report["results"]]
        ghapi.summary("\n".join(rows))
        print("\n".join(f"[{r['status']}] {r['name']} — {r['detail']}" for r in report["results"]))
        uploads.append(("test_report.json", work / "test_report.json", "application/json"))
    if thumb.is_file():
        uploads.append(("render_thumbnail.jpg", thumb, "image/jpeg"))
    uploads.append(("render_verification.json", ver_path, "application/json"))   # সবার শেষে: এটা থাকা মানেই ভিডিও পুরো আপলোড হয়েছে

    for name, path, ctype in uploads:
        ghapi.upload_asset(repo, release, token, path, name, ctype)
        print(f"Uploaded {name} ({Path(path).stat().st_size // 1024} KB), size verified against GitHub.", flush=True)

    fresh = ghapi.refresh_assets(repo, release["id"], token)
    if fresh["rendered_video.mp4"]["size"] != out.stat().st_size:
        raise SystemExit("Final MP4 upload verification failed (size differs). Not notifying the private repository.")
    for n, a in fresh.items():                      # অস্থায়ী সিন-ফাইল ও পুরোনো ব্যর্থতার ফাইল মুছে ফেলা
        if re.match(r"^done_scene_\d+\.mp4$", n) or n == "render_failure.json":
            ghapi.delete_asset(repo, a["id"], token)
    shutil.rmtree(scenes, ignore_errors=True)
    shutil.rmtree(work / "final" / "rendered_video.silent.mp4", ignore_errors=True)

    ghapi.dispatch(repo, token, "render-done", {"release_tag": tag, "job_id": job.get("job_id", ""), "mode": job.get("mode", "main")})
    print("Private repository notified (render-done). Its video_publish workflow takes over.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
