# -*- coding: utf-8 -*-
"""Runner-এর Hardware চিনে Blender-এর কোন Render Engine ব্যবহার হবে তা বাস্তবে পরীক্ষা করে ঠিক করে।

নিয়ম (আগে থেকে ধরে নেওয়া হয় না — ছোট রেন্ডারে পরীক্ষা হয়):
  * Dedicated GPU নেই (GitHub Standard Runner)  → Cycles CPU মূল পথ। Eevee শুধু তুলনার জন্য মাপা হয় (compare=1),
    এবং Eevee-কে জোর করে চালানো হয় না। Cycles CPU ব্যর্থ হলে তবেই কাজ করা Eevee-তে যাওয়া হয়।
  * GPU আছে → Eevee ও Cycles GPU দুটোই একই সিনে মাপা হয়; যেটা দ্রুত ও QC পাস করে সেটা বাছাই (সমান হলে Cycles GPU)।
  * ENGINE ইনপুটে কিছু জোর করে দিলে (cycles-cpu / eevee / cycles-gpu) সেটাই, কিন্তু probe পাস করতে হবে।
আউটপুট: engine_report.json (Hardware, প্রতিটি Engine-এর probe/সিনের সময়, ছবির তুলনা, সিদ্ধান্তের কারণ)।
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
from types import SimpleNamespace
from typing import Dict, List

from . import ghapi
from .common import blender_command, import_orchestrate


def hardware() -> Dict:
    info: Dict = {"cpu_count": os.cpu_count(), "gpu": None}
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                info["cpu_model"] = line.split(":", 1)[1].strip()
                break
        mem = {l.split(":")[0]: l.split(":")[1].split()[0] for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l}
        info["ram_gb"] = round(int(mem.get("MemTotal", 0)) / 1024 / 1024, 1)
    except Exception:
        pass
    try:
        info["disk_free_gb"] = round(shutil.disk_usage("/").free / 1e9, 1)
    except Exception:
        pass
    try:
        p = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=30)
        if p.returncode == 0 and p.stdout.strip():
            info["gpu"] = p.stdout.strip().splitlines()[0]
    except Exception:
        pass
    return info


def image_stats(path: Path) -> Dict:
    try:
        import numpy as np
        from PIL import Image
        a = np.asarray(Image.open(path).convert("RGB"), dtype=np.float32) / 255.0
        lum = 0.2126 * a[..., 0] + 0.7152 * a[..., 1] + 0.0722 * a[..., 2]
        gx, gy = np.abs(np.diff(lum, axis=1)), np.abs(np.diff(lum, axis=0))
        return {"mean_lum": round(float(lum.mean()), 4), "contrast_std": round(float(lum.std()), 4),
                "edge_energy": round(float(gx.mean() + gy.mean()), 5)}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:200]}


def image_diff(a: Path, b: Path) -> float:
    try:
        import numpy as np
        from PIL import Image
        x = np.asarray(Image.open(a).convert("RGB"), dtype=np.float32) / 255.0
        y = np.asarray(Image.open(b).convert("RGB"), dtype=np.float32) / 255.0
        if x.shape != y.shape:
            return -1.0
        return round(float(np.abs(x - y).mean()), 4)
    except Exception:
        return -1.0


def probe(orch, blender: str, runner: Path, work: Path, engine: str) -> Dict:
    f = work / f"probe_{engine}.json"
    f.unlink(missing_ok=True)
    t = time.time()
    try:
        orch.run_blender(blender, runner, ["--probe", "1", "--engine", engine, "--work", str(work)], timeout=420)
    except subprocess.TimeoutExpired:
        return {"engine": engine, "ok": False, "error": "probe timeout (420s)"}
    res = json.loads(f.read_text()) if f.exists() else {"engine": engine, "ok": False, "error": "no probe output (Blender crashed)"}
    res["wall_seconds"] = round(time.time() - t, 1)
    return res


def scene_trial(orch, blender: str, runner: Path, package: Path, work: Path, engine: str, sid: int, frames: int, out_dir: Path) -> Dict:
    """একই সিন (প্রথম সিন) অল্প ফ্রেমে রেন্ডার করে সময় ও ছবি নেয় (Engine তুলনার জন্য)।"""
    args = SimpleNamespace(blender=blender, scene_timeout=int(os.getenv("SCENE_TIMEOUT_SECONDS", "1800")))
    w = work / f"trial_{engine}"
    shutil.rmtree(w, ignore_errors=True)
    t = time.time()
    status = orch.render_one(sid, frames, args, runner, package, w, engine)
    res = {"engine": engine, "ok": bool(status.get("ok")), "seconds": round(time.time() - t, 1), "frames": frames}
    if res["ok"]:
        src = w / f"frames_{sid:03d}" / "f_0001.png"
        if src.is_file():
            dst = out_dir / f"compare_{engine}.png"
            shutil.copy2(src, dst)
            res["image"] = dst.name
            res.update(image_stats(dst))
        res["seconds_per_frame"] = round(res["seconds"] / max(1, frames), 2)
    else:
        res["error"] = str(status.get("error"))[:500]
        res["kind"] = status.get("kind")
    shutil.rmtree(w, ignore_errors=True)
    return res


def decide(hw: Dict, policy: str, probes: Dict[str, Dict], trials: Dict[str, Dict]) -> Dict:
    ok = lambda name: bool(probes.get(name, {}).get("ok")) and (name not in trials or trials[name].get("ok"))
    if policy and policy != "auto":
        if not ok(policy):
            raise RuntimeError(f"Forced engine '{policy}' did not pass its test: {probes.get(policy)} {trials.get(policy)}")
        return {"engine": policy, "reason": f"forced by input ({policy})"}
    if not hw.get("gpu"):
        # একই সিনে মাপা সময়ে Eevee অন্তত ১৫% দ্রুত হলে Eevee; নাহলে Cycles
        e, c = trials.get("eevee", {}), trials.get("cycles-cpu", {})
        # ছোট পরীক্ষায় Eevee দ্রুত দেখালেও আসল সিনে GPU ছাড়া crash করেছে, তাই শুধু অনুমতি দিলে ব্যবহার
        if os.getenv("ALLOW_EEVEE_CPU", "0") == "1" and ok("eevee") and e.get("ok") and c.get("ok") and e.get("seconds", 1e9) <= 0.85 * c.get("seconds", 0):
            return {"engine": "eevee", "reason": f"Eevee was faster on the same scene ({e['seconds']}s vs Cycles {c['seconds']}s)"}
        if ok("cycles-cpu"):
            return {"engine": "cycles-cpu", "reason": "no dedicated GPU: Cycles CPU is the main path (Eevee is never forced without a GPU)"}
        if ok("eevee"):
            return {"engine": "eevee", "reason": "Cycles CPU failed its test but Eevee works here, using Eevee as last resort"}
        raise RuntimeError("No Blender render engine worked on this runner: " + json.dumps(probes)[:1200])
    gpu_ok = [e for e in ("cycles-gpu", "eevee") if ok(e)]
    if gpu_ok:
        best = min(gpu_ok, key=lambda e: (trials.get(e, {}).get("seconds", probes[e].get("seconds", 1e9)), e != "cycles-gpu"))
        return {"engine": best, "reason": "GPU present: picked the faster working engine on the same scene"}
    if ok("cycles-cpu"):
        return {"engine": "cycles-cpu", "reason": "GPU present but GPU engines failed; Cycles CPU used"}
    raise RuntimeError("No Blender render engine worked on this runner: " + json.dumps(probes)[:1200])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--blender", required=True, help="blender executable path")
    ap.add_argument("--package", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--policy", default="auto")
    ap.add_argument("--compare", default="0")
    ap.add_argument("--out", required=True, help="engine_report.json path")
    ap.add_argument("--upload-tag", default="")
    args = ap.parse_args()

    package, work, out = Path(args.package), Path(args.work), Path(args.out)
    work.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    orch = import_orchestrate(package)
    runner = package / "runtime" / "blender_runner.py"
    blender = blender_command(args.blender)

    version = subprocess.run([args.blender, "--version"], capture_output=True, text=True, timeout=120).stdout.splitlines()[0]
    hw = hardware()
    print("Hardware:", json.dumps(hw, ensure_ascii=False), flush=True)
    plan = json.loads((package / "visual_plan.json").read_text(encoding="utf-8"))
    first = int(plan["scenes"][0]["unit"])

    forced = args.policy if args.policy != "auto" else ""
    candidates: List[str] = [forced] if forced else (["eevee", "cycles-gpu", "cycles-cpu"] if hw.get("gpu") else ["cycles-cpu", "eevee"])
    if args.compare == "1" and "eevee" not in candidates:
        candidates.append("eevee")                      # GPU ছাড়া: শুধু তুলনার জন্য মাপা হয়, নির্বাচিত হয় না
    if "cycles-cpu" not in candidates and not forced:
        candidates.append("cycles-cpu")

    probes: Dict[str, Dict] = {}
    for eng in candidates:
        probes[eng] = probe(orch, blender, runner, work, eng)
        print("probe", eng, json.dumps({k: probes[eng].get(k) for k in ("ok", "seconds", "wall_seconds", "error")}), flush=True)

    trials: Dict[str, Dict] = {}
    need_trials = args.compare == "1" or bool(hw.get("gpu"))
    if need_trials:
        frames = int(os.getenv("COMPARE_FRAMES", "4"))
        for eng in candidates:
            if probes[eng].get("ok"):
                trials[eng] = scene_trial(orch, blender, runner, package, work, eng, first, frames, out.parent)
                print("scene trial", eng, json.dumps({k: trials[eng].get(k) for k in ("ok", "seconds", "seconds_per_frame", "error")}), flush=True)
        names = [e for e in trials if trials[e].get("ok") and trials[e].get("image")]
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                trials[a].setdefault("diff_vs", {})[b] = image_diff(out.parent / trials[a]["image"], out.parent / trials[b]["image"])

    speed: Dict[str, Dict] = {}
    if not trials and os.getenv("MEASURE_SPF", "1") == "1":      # প্রকৃত সিনের প্রতি-ফ্রেম সময় মাপা (শুধু তথ্য; ব্যর্থ হলে কিছুই থামে না)
        os.environ["RENDER_SKIP_QC"] = "1"                       # মাপার সময় সিন-QC বন্ধ (৪ ফ্রেমে "কিছু নড়ছে না" ভুল ধরা পড়ত)
        for eng in ("cycles-cpu", "cycles-gpu", "eevee"):
            if eng in probes and probes[eng].get("ok"):
                try:
                    speed[eng] = scene_trial(orch, blender, runner, package, work, eng, first, int(os.getenv("COMPARE_FRAMES", "4")), out.parent)
                except Exception as exc:                          # noqa: BLE001
                    speed[eng] = {"ok": False, "error": str(exc)[:300]}
                print("speed trial", eng, json.dumps({k: speed[eng].get(k) for k in ("ok", "seconds", "seconds_per_frame", "error")}), flush=True)
        os.environ.pop("RENDER_SKIP_QC", None)
        trials.update({k: v for k, v in speed.items() if v.get("ok")})   # শুধু সফল মাপ রিপোর্টে যায়; ব্যর্থ মাপ ইঞ্জিন বাতিল করে না
    decision = decide(hw, forced, probes, trials)
    report = {"blender": version, "hardware": hw, "policy": forced or "auto", "probes": probes, "scene_trials": {**trials, **{k: v for k, v in speed.items() if not v.get("ok")}}, **decision}
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ghapi.set_output("engine", decision["engine"])
    print(f"ENGINE CHOSEN: {decision['engine']} — {decision['reason']}", flush=True)

    rows = ["### Render engine report", f"- Blender: `{version}`", f"- Hardware: {hw.get('cpu_count')} CPU, {hw.get('ram_gb')} GB RAM, GPU: {hw.get('gpu') or 'none'}",
            f"- **Chosen: `{decision['engine']}`** — {decision['reason']}", "", "| engine | probe | scene trial (s) | s/frame |", "|---|---|---|---|"]
    for eng in candidates:
        t = trials.get(eng, {})
        rows.append(f"| {eng} | {'OK' if probes[eng].get('ok') else 'FAILED'} | {t.get('seconds', '-')} | {t.get('seconds_per_frame', '-')} |")
    ghapi.summary("\n".join(rows))

    if args.upload_tag:
        try:
            repo, token = ghapi.repo_and_token()
            release = ghapi.get_release(repo, ghapi.valid_tag(args.upload_tag), token)
            ghapi.upload_asset(repo, release, token, out, "engine_report.json", "application/json")
        except Exception as exc:
            print("Could not upload engine_report.json (continuing):", str(exc)[:200], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
