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


def auto_shards(n_scenes: int, cap: int = 36) -> int:
    """প্রতি সিনের জন্য আলাদা Job (সর্বোচ্চ `cap`টি)। একসাথে কয়টা চলবে তা workflow-র max-parallel (১৮) ঠিক করে, বাকিগুলো লাইনে অপেক্ষা করে।
    কেন: ছোট Job মানে ৬ ঘণ্টার সীমা থেকে নিরাপদ, আর প্রতিটি সিন পুরো সময়-বাজেটে সর্বোচ্চ মানে (বেশি samples) রেন্ডার হয়।
    সিন `cap`-এর বেশি হলে কয়েকটি সিন এক Job-এ জোড়া হয়।"""
    n = max(1, int(n_scenes))
    k = -(-n // max(1, cap))
    return -(-n // k)


def build_matrix(plan: dict, done: List[int], shards: int) -> dict:
    durations = {int(s["unit"]): float(s.get("duration", 1)) for s in plan["scenes"] if int(s["unit"]) not in set(done)}
    groups = balance(durations, shards) if durations else []
    if not groups:
        return {"include": [{"shard": 1, "scenes": ""}]}
    return {"include": [{"shard": i + 1, "scenes": ",".join(str(x) for x in g)} for i, g in enumerate(groups)]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--package", required=True)
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--shards", default="auto")
    ap.add_argument("--mode", default="main")
    args = ap.parse_args()
    plan = json.loads((Path(args.package) / "visual_plan.json").read_text(encoding="utf-8"))
    repo, token = ghapi.repo_and_token()
    release = ghapi.get_release(repo, ghapi.valid_tag(args.release_tag), token)
    done = sorted(int(m.group(1)) for n in ghapi.assets_by_name(release) if (m := re.match(r"^done_scene_(\d+)\.mp4$", n)))
    pending = len(plan["scenes"]) - len(done)
    cap = int(os.getenv("MAX_SHARDS", "36"))
    want = str(args.shards or "auto").strip().lower()
    shards = 1 if args.mode == "test" else (auto_shards(pending, cap) if want in ("auto", "") else int(want))
    matrix = build_matrix(plan, done, shards)
    print("Already rendered scenes:", done or "none")
    print("Shard plan:", json.dumps(matrix))
    ghapi.set_output("matrix", json.dumps(matrix, separators=(",", ":")))
    ghapi.set_output("shard_count", str(len(matrix["include"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
