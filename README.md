# blender-render-engine

A small **rendering server** for a private video project. It contains **no 3D engine of its own**:
every run downloads the **official Blender** from <https://www.blender.org/download/> (pinned version, SHA-256 verified),
runs the Blender Python scenes it receives from the private repository, assembles the final MP4 with FFmpeg and sends it back.

> Anything creative (script, voice, storyboard, Blender scene code, captions) is produced in the private repository.
> This repository only *renders*.

## How it works

```
private repo ──(Release: render_package.zip + job.json, then repository_dispatch)──▶ this repo
this repo: download package (fine-grained token) → verify SHA-256 + manifest → install official Blender
           → detect hardware, test engines (Cycles CPU / Eevee / Cycles GPU) → render scenes in parallel shards
           → every finished scene is saved in the private Release (so a failed run can resume)
           → FFmpeg final assembly → verify MP4 → upload to the private Release → repository_dispatch "render-done"
private repo: verifies again, posts to Facebook, deletes the Release
```

* No package or video is ever committed here or stored as a public Actions artifact. They live only in a temporary **private** Release.
* Workflows: `render-main.yml` (daily video), `render-test.yml` (2–3 s test), both call `render-core.yml` (one shared logic).
* Triggers are only `repository_dispatch`, `workflow_dispatch` and `push` (self-test). **No `pull_request` workflow can see a secret.**

## Required repository secrets (Settings → Secrets and variables → Actions)

| Secret | Purpose |
|---|---|
| `PRIVATE_REPO` | name of the private repository, e.g. `owner/fb-auto-post` |
| `PRIVATE_REPO_TOKEN` | fine-grained token limited to the private repository, **Contents: Read and write** |
| `GEMINI_API_KEY` *(optional)* | lets the runtime repair small Blender-script errors automatically |

See `SETUP_GUIDE_BN.md` in the private repository for the step-by-step guide (Bangla).

## Engine policy

* No dedicated GPU (GitHub standard runners): **Cycles CPU** is the main path; Eevee is only measured for comparison (`compare=1`) and is never forced.
* GPU present: Eevee and Cycles GPU are timed on the same scene; the faster working one is used.
* Everything measured is written to `engine_report.json`.

## Limits and policy (read this)

GitHub-hosted standard runners for public repositories are free, but **not unlimited**: a job may run at most 6 hours,
a runner has 4 vCPU / 16 GB RAM / 14 GB SSD, and GitHub's terms restrict using Actions for purposes unrelated to producing, testing,
deploying or publishing the repository's project. Heavy daily rendering is a grey area; GitHub may throttle or restrict it.
Keep the workload modest and have a fallback (self-hosted runner or a small rented server) ready.

## Local checks

```
pip install -r requirements.txt
python -m unittest discover -s tests -v
```
