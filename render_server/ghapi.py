# -*- coding: utf-8 -*-
"""Private repository-র Release-এর সঙ্গে কথা বলার ছোট সাহায্যকারী (শুধু requests)।

নিরাপত্তা:
  * token কখনো print হয় না (GitHub নিজেও Secret মান লগে ***** করে দেয়)।
  * Public repo-র Actions Artifact ব্যবহার হয় না, কারণ Public repo-র Artifact যে কেউ নামাতে পারে।
    প্যাকেজ ও রেন্ডার-করা ভিডিও শুধু Private repo-র Release-এ থাকে।
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Dict, Optional

import requests

API = os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")
TAG_RE = re.compile(r"^render-(job|test)-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")
MAX_ASSET_BYTES = 1_900_000_000


def valid_tag(tag: str) -> str:
    """release tag-এর আকার কড়াভাবে যাচাই (Dispatch-এর ইনপুট শেলে/URL-এ যাওয়ার আগে)।"""
    if not TAG_RE.match(tag or ""):
        raise SystemExit(f"Invalid release tag: {tag!r}")
    return tag


def env_required(name: str) -> str:
    v = os.getenv(name, "").strip()
    if not v:
        raise SystemExit(f"Missing required secret/env: {name}")
    return v


def repo_and_token():
    repo = env_required("PRIVATE_REPO")
    if "/" not in repo:
        repo = f"{os.getenv('GITHUB_REPOSITORY_OWNER', '').strip()}/{repo}"
    return repo, env_required("PRIVATE_REPO_TOKEN")


def _headers(token: str, accept: str = "application/vnd.github+json") -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}


def request(method: str, url: str, token: str, retries: int = 4, ok_404: bool = False, **kw) -> Optional[requests.Response]:
    kw.setdefault("timeout", 180)
    last = None
    for attempt in range(1, retries + 1):
        try:
            r = requests.request(method, url, headers=_headers(token), **kw)
        except requests.RequestException as exc:
            last = str(exc)[:200]
            time.sleep(4 * attempt)
            continue
        if r.status_code == 404 and ok_404:
            return None
        if r.status_code >= 500 or r.status_code == 429:
            last = f"HTTP {r.status_code}"
            time.sleep(5 * attempt)
            continue
        if r.status_code >= 300:
            raise RuntimeError(f"GitHub API {method} {url.split('?')[0].split('/repos/')[-1]} failed: HTTP {r.status_code} {r.text[:300]}")
        return r
    raise RuntimeError(f"GitHub API {method} unreachable after {retries} tries: {last}")


def get_release(repo: str, tag: str, token: str) -> dict:
    r = request("GET", f"{API}/repos/{repo}/releases/tags/{tag}", token, ok_404=True)
    if r is None:
        raise RuntimeError(f"Release '{tag}' was not found in the private repository (already published and deleted, or wrong tag, or the token cannot see the repo)")
    return r.json()


def assets_by_name(release: dict) -> Dict[str, dict]:
    return {a["name"]: a for a in release.get("assets", [])}


def refresh_assets(repo: str, release_id: int, token: str) -> Dict[str, dict]:
    r = request("GET", f"{API}/repos/{repo}/releases/{release_id}", token)
    return assets_by_name(r.json())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_asset(asset: dict, dest: Path, token: str) -> Path:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, 4):
        try:
            with requests.get(asset["url"], headers=_headers(token, "application/octet-stream"), stream=True, timeout=(30, 300)) as r:
                if r.status_code >= 300:
                    raise RuntimeError(f"download of {asset['name']} failed: HTTP {r.status_code}")
                with dest.open("wb") as f:
                    for chunk in r.iter_content(8 * 1024 * 1024):
                        if chunk:
                            f.write(chunk)
            if "size" in asset and dest.stat().st_size != int(asset["size"]):
                raise RuntimeError(f"download of {asset['name']} incomplete: {dest.stat().st_size} of {asset['size']} bytes")
            return dest
        except Exception:
            dest.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(5 * attempt)
    return dest


def delete_asset(repo: str, asset_id: int, token: str) -> None:
    request("DELETE", f"{API}/repos/{repo}/releases/assets/{asset_id}", token, ok_404=True)


def upload_asset(repo: str, release: dict, token: str, path: Path, name: str, content_type: str) -> dict:
    """একই নামের পুরোনো asset মুছে নতুনটা তোলে, তারপর আকার মিলিয়ে যাচাই করে।"""
    path = Path(path)
    size = path.stat().st_size
    if size >= MAX_ASSET_BYTES:
        raise RuntimeError(f"{name} is {size} bytes: too large for a GitHub Release asset")
    existing = refresh_assets(repo, release["id"], token).get(name)
    if existing:
        delete_asset(repo, existing["id"], token)
    url = release["upload_url"].split("{")[0]
    last = ""
    for attempt in range(1, 4):
        with path.open("rb") as f:
            r = requests.post(url, params={"name": name}, data=f, timeout=1800,
                              headers={**_headers(token), "Content-Type": content_type})
        if r.status_code < 300:
            got = r.json()
            if int(got.get("size", size)) != size:
                raise RuntimeError(f"upload of {name} is incomplete: GitHub stored {got.get('size')} of {size} bytes")
            return got
        last = f"HTTP {r.status_code} {r.text[:300]}"
        if r.status_code < 500:
            break
        time.sleep(5 * attempt)
        stale = refresh_assets(repo, release["id"], token).get(name)
        if stale:
            delete_asset(repo, stale["id"], token)
    raise RuntimeError(f"upload of {name} failed: {last}")


def dispatch(repo: str, token: str, event_type: str, payload: dict) -> None:
    request("POST", f"{API}/repos/{repo}/dispatches", token, json={"event_type": event_type, "client_payload": payload})


def set_output(name: str, value: str) -> None:
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def summary(text: str) -> None:
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")
