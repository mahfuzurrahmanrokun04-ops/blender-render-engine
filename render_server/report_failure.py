# -*- coding: utf-8 -*-
"""Render ব্যর্থ হলে কারণ Private Release-এ render_failure.json হিসেবে রাখে (best effort) — প্যাকেজ ও শেষ-হওয়া সিন অক্ষত থাকে।
আবার চালাতে: এই repo-র Actions > ব্যর্থ run > 'Re-run failed jobs'; অথবা 'Render main video' workflow হাতে চালান (একই release_tag)।"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import ghapi


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release-tag", required=True)
    ap.add_argument("--stage", default="unknown")
    args = ap.parse_args()
    try:
        repo, token = ghapi.repo_and_token()
        release = ghapi.get_release(repo, ghapi.valid_tag(args.release_tag), token)
        run_url = f"{os.getenv('GITHUB_SERVER_URL', 'https://github.com')}/{os.getenv('GITHUB_REPOSITORY', '')}/actions/runs/{os.getenv('GITHUB_RUN_ID', '')}"
        body = {"release_tag": args.release_tag, "stage": args.stage, "run_url": run_url,
                "when_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "how_to_retry": "Public repo > Actions > failed run > Re-run failed jobs (finished scenes are kept)"}
        p = Path("render_failure.json")
        p.write_text(json.dumps(body, indent=2), encoding="utf-8")
        ghapi.upload_asset(repo, release, token, p, "render_failure.json", "application/json")
        print("Failure note saved in the private release.")
    except Exception as exc:
        print("Could not save failure note (not critical):", str(exc)[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
