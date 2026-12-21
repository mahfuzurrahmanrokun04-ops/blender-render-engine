# -*- coding: utf-8 -*-
"""সিনগুলো কয়েকটি Job-এ ভাগ করে (GitHub-এর প্রতি Job-এর ৬ ঘণ্টার সীমা এড়াতে + দ্রুত শেষ করতে)।

আগে শেষ হওয়া সিন (Release-এ done_scene_NNN.mp4) বাদ যায় → Render ব্যর্থ হলে আবার চালালে শুধু বাকিটা রেন্ডার হয় (Resume)।
সবকটি শেষ হয়ে থাকলে একটি ফাঁকা Shard থাকে (matrix খালি থাকতে পারে না)।
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, List

from . import ghapi


def balance(durations: Dict[int, float], shards: int) -> List[List[int]]:
    """Longest-first greedy: প্রতিটি Shard-এ মোট সময় প্রায় সমান রাখে।"""
    shards = max(1, min(int(shards), len(durations) or 1))
    bins: List[List[int]] = [[] for _ in range(shards)]
    load = [0.0] * shards
    for sid, dur in sorted(durations.items(), key=lambda kv: (-kv[1], kv[0])):
        i = load.index(min(load))
        bins[i].append(sid)
        load[i] += dur
    return [sorted(b) for b in bins if b]


def auto_shards(n_scenes: int, cap: int = 18) -> int:
    """Job সংখ্যা = min(বাকি সিন, cap)। ডিফল্ট cap = ১৮ (১৬ও দেওয়া যায়)। সিন ১৮-র কম হলে অকারণে ফাঁকা Job চালানো হয় না;
    বেশি হলে সিনগুলো খরচ (দৈর্ঘ্য) অনুযায়ী ১৮টি ভারসাম্যপূর্ণ ভাগে (LPT) যায়।"""
    return max(1, min(int(n_scenes), max(1, int(cap))))


def scene_frames(plan: dict, fps: int) -> dict:
    """orchestrate.compute_frames-এর হুবহু একই সূত্র (ক্রমযোজিত rounding, সিন ≥ ২ ফ্রেম) — প্রতিটি সিনের গ্লোবাল ফ্রেম-সীমা।"""
    out, cum, prev = {}, 0.0, 0
    for spec in plan["scenes"]:
        cum += float(spec["duration"])
        end = int(round(cum * fps))
        n = max(2, end - prev)
        out[int(spec["unit"])] = (prev + 1, prev + n)
        prev += n
    return out


def build_matrix(plan: dict, done: List[int], shards: int, fps: int = 30) -> dict:
    durations = {int(s["unit"]): float(s.get("duration", 1)) for s in plan["scenes"] if int(s["unit"]) not in set(done)}
    groups = balance(durations, shards) if durations else []
    if not groups:
        return {"include": [{"shard": 1, "scenes": ""}]}
    frames = scene_frames(plan, fps)
    include = []
    for i, g in enumerate(groups):
        ranges = ";".join(f"{sid}:{frames[sid][0]}-{frames[sid][1]}" for sid in g)
        include.append({"shard": i + 1, "scenes": ",".join(str(x) for x in g),
                        "frames": sum(frames[sid][1] - frames[sid][0] + 1 for sid in g),
                        "expected_seconds": round(sum(durations[sid] for sid in g), 2),
                        "frame_ranges": ranges, "outputs": ",".join(f"done_scene_{sid:03d}.mp4" for sid in g)})
    return {"include": include}


def uniform_samples(matrix: dict, report_path: str, package: Path, budget_h: float = 4.9) -> int:
    """সবচেয়ে ভারী Shard ৬ ঘণ্টার সীমায় ধরবে এমন সর্বোচ্চ samples — সব Shard-এ একই, যাতে ভিডিওর সব দৃশ্যের মান সমান থাকে।
    প্রকৃত সিনের প্রতি-ফ্রেম সময় engine_report.json-এর scene_trials থেকে; না থাকলে 0 (প্রতি Shard নিজে মেপে ঠিক করবে)।"""
    try:
        rep = json.loads(Path(report_path).read_text(encoding="utf-8"))
        eng = rep.get("engine", "")
        spf = float(rep["scene_trials"][eng]["seconds_per_frame"])
        project = json.loads((package / "project.json").read_text(encoding="utf-8"))
        base = int(project.get("cycles_samples", 32))
        heaviest = max(int(r.get("frames", 0)) for r in matrix["include"])
        if not eng.startswith("cycles") or heaviest <= 0:
            return 0
        from .render_shard import choose_samples
        return choose_samples(heaviest, budget_h, spf, base)
    except Exception as exc:
        print("uniform samples: not computed (", exc, ")", flush=True)
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--shards", default="18")
    ap.add_argument("--mode", default="main")
    ap.add_argument("--engine-report", default="")
    args = ap.parse_args()
    plan = json.loads((Path(args.package) / "visual_plan.json").read_text(encoding="utf-8"))
    repo, token = ghapi.repo_and_token()
    release = ghapi.get_release(repo, ghapi.valid_tag(args.release_tag), token)
    done = sorted(int(m.group(1)) for n in ghapi.assets_by_name(release) if (m := re.match(r"^done_scene_(\d+)\.mp4$", n)))
    pending = len(plan["scenes"]) - len(done)
    cap = int(os.getenv("MAX_SHARDS", "18"))
    want = str(args.shards or "auto").strip().lower()
    shards = 1 if args.mode == "test" else auto_shards(pending, cap if want in ("auto", "") else int(want))
    fps = int(json.loads((Path(args.package) / "project.json").read_text(encoding="utf-8")).get("fps", 30))
    matrix = build_matrix(plan, done, shards, fps)
    print("Already rendered scenes:", done or "none")
    print("Shard plan:", json.dumps(matrix))
    rows = ["### Render shard plan", "| shard | scenes | frames | expected video s | outputs |", "|---|---|---|---|---|"] + \
           [f"| {m['shard']} | {m['scenes'] or '-'} | {m.get('frames', 0)} | {m.get('expected_seconds', 0)} | {m.get('outputs', '')} |" for m in matrix["include"]]
    ghapi.summary("\n".join(rows))
    samples = uniform_samples(matrix, args.engine_report, Path(args.package))
    ghapi.set_output("samples", str(samples))
    ghapi.summary(f"**Uniform Cycles samples for every shard: {samples or 'project default'}** (chosen from the heaviest shard so all scenes keep the same quality)")
    ghapi.set_output("matrix", json.dumps(matrix, separators=(",", ":")))
    ghapi.set_output("shard_count", str(len(matrix["include"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
