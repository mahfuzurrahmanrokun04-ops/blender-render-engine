# -*- coding: utf-8 -*-
"""Render Package যাচাই: ফাইল সব আছে কি, manifest-এর SHA-256 মেলে কি, secret ঢুকে গেছে কি।
কোনো একটা না মিললে রেন্ডার শুরুই হয় না (নষ্ট/অসম্পূর্ণ প্যাকেজে ঘণ্টার পর ঘণ্টা CPU খরচ হয় না)।"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import List

REQUIRED_RUNTIME = ("blender_runner.py", "orchestrate.py", "repair.py", "scene_validate.py",
                    "scene_rules.py", "gemini_rest.py", "assemble.py", "caption_render.py")
REQUIRED_FILES = ("manifest.json", "project.json", "visual_plan.json", "captions.ass", "voice/narration.wav")
SECRET_PATTERNS = [re.compile(p) for p in (
    r"AIza[0-9A-Za-z_\-]{30,}", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b",
    r"github_pat_[A-Za-z0-9_]{30,}", r"\bEAA[A-Za-z0-9]{40,}\b", r"-----BEGIN [A-Z ]*PRIVATE KEY-----")]
TEXT_SUFFIXES = {".py", ".json", ".ass", ".srt", ".txt", ".md"}


def sha256_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def validate(package: Path) -> dict:
    """সমস্যা থাকলে RuntimeError (সব সমস্যা একসাথে)। ঠিক থাকলে manifest dict ফেরত দেয়।"""
    package = Path(package)
    errors: List[str] = []
    for rel in REQUIRED_FILES:
        if not (package / rel).is_file():
            errors.append(f"missing file: {rel}")
    for name in REQUIRED_RUNTIME:
        if not (package / "runtime" / name).is_file():
            errors.append(f"missing runtime file: runtime/{name}")
    if errors:
        raise RuntimeError("Invalid render package: " + "; ".join(errors))

    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    project = json.loads((package / "project.json").read_text(encoding="utf-8"))
    plan = json.loads((package / "visual_plan.json").read_text(encoding="utf-8"))

    for rel, meta in (manifest.get("files") or {}).items():
        p = package / rel
        if not p.is_file():
            errors.append(f"manifest lists a missing file: {rel}")
        elif sha256_file(p) != meta.get("sha256"):
            errors.append(f"checksum mismatch (file changed or corrupted): {rel}")
    if not manifest.get("files"):
        errors.append("manifest has no file list")

    scene_ids = [int(s["unit"]) for s in plan.get("scenes", [])]
    if not scene_ids:
        errors.append("visual_plan.json has no scenes")
    for sid in scene_ids:
        if not (package / "scenes" / f"scene_{sid:03d}.py").is_file():
            errors.append(f"missing scene code: scenes/scene_{sid:03d}.py")
    if sorted(scene_ids) != sorted(int(x) for x in manifest.get("scenes", scene_ids)):
        errors.append("scene list in manifest and visual_plan.json differ")

    for key in ("width", "height", "fps", "duration"):
        if not project.get(key):
            errors.append(f"project.json missing {key}")
    total = sum(float(s.get("duration", 0)) for s in plan.get("scenes", []))
    if project.get("duration") and total > 0 and abs(total - float(project["duration"])) > 0.05:
        # সময় না মিললে ভিডিও থামে না: ভয়েসই আসল মাপ, তাই সিনের সময় ভয়েসের সাথে সমানুপাতে মিলিয়ে নেওয়া হয়
        voice = float(project["duration"])
        scenes = plan["scenes"]
        k = voice / total
        acc = 0.0
        for i, sc in enumerate(scenes):
            d = round(float(sc.get("duration", 0)) * k, 3) if i < len(scenes) - 1 else round(voice - acc, 3)
            sc["duration"] = max(0.1, d)
            acc += sc["duration"]
        (package / "visual_plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        if "visual_plan.json" in (manifest.get("files") or {}):       # একই ফোল্ডার আবার যাচাই হলে checksum যেন না ভাঙে
            manifest["files"]["visual_plan.json"]["sha256"] = sha256_file(package / "visual_plan.json")
            (package / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"WARNING: scene durations were {total:.2f}s but voice is {voice:.2f}s; rescaled scene durations to the voice (video continues)", flush=True)
    if (package / "voice" / "narration.wav").stat().st_size < 1000:
        errors.append("narration.wav is empty")

    for p in package.rglob("*"):                      # defence-in-depth: Private repo-ও একবার দেখেছে
        if p.is_file() and p.suffix.lower() in TEXT_SUFFIXES and p.name != "manifest.json":
            text = p.read_text(encoding="utf-8", errors="ignore")
            if any(rx.search(text) for rx in SECRET_PATTERNS):
                errors.append(f"possible secret found in {p.relative_to(package).as_posix()} (not printed)")
    if errors:
        raise RuntimeError("Invalid render package: " + "; ".join(errors[:12]))
    return manifest
