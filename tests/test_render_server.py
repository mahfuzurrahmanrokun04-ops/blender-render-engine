import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from render_server import ghapi, install_blender, plan_shards, validate_package  # noqa: E402


class TagTests(unittest.TestCase):
    def test_valid_and_invalid_tags(self):
        self.assertEqual(ghapi.valid_tag("render-job-20261220-110000-ab12cd34"), "render-job-20261220-110000-ab12cd34")
        self.assertEqual(ghapi.valid_tag("render-test-20261220-110000-ab12cd34"), "render-test-20261220-110000-ab12cd34")
        for bad in ("", "main", "render-job-1; rm -rf /", "render-job-20261220-110000-ZZ", "../x"):
            with self.assertRaises(SystemExit):
                ghapi.valid_tag(bad)


class ShardTests(unittest.TestCase):
    PLAN = {"scenes": [{"unit": i, "duration": 3 + i % 4} for i in range(1, 23)]}

    def test_every_scene_exactly_once(self):
        m = plan_shards.build_matrix(self.PLAN, [], 6)
        ids = [int(x) for s in m["include"] for x in s["scenes"].split(",")]
        self.assertEqual(sorted(ids), list(range(1, 23)))
        self.assertEqual(len(m["include"]), 6)

    def test_resume_skips_done(self):
        m = plan_shards.build_matrix(self.PLAN, [1, 2, 3], 6)
        ids = [int(x) for s in m["include"] for x in s["scenes"].split(",")]
        self.assertNotIn(1, ids)
        self.assertEqual(len(ids), 19)

    def test_all_done_gives_one_empty_shard(self):
        m = plan_shards.build_matrix(self.PLAN, list(range(1, 23)), 6)
        self.assertEqual(m, {"include": [{"shard": 1, "scenes": ""}]})

    def test_never_more_shards_than_scenes(self):
        m = plan_shards.build_matrix({"scenes": [{"unit": 1, "duration": 3}]}, [], 6)
        self.assertEqual(len(m["include"]), 1)


class BlenderInstallTests(unittest.TestCase):
    def test_official_urls(self):
        u = install_blender.urls_for("5.3.0")
        self.assertEqual(u[0]["archive"], "https://download.blender.org/release/Blender5.3/blender-5.3.0-linux-x64.tar.xz")
        self.assertEqual(u[0]["sha"], "https://download.blender.org/release/Blender5.3/blender-5.3.0.sha256")

    def test_checksum_file_parsing(self):
        h = "a" * 64
        body = f"{'b'*64}  blender-5.3.0-windows-x64.zip\n{h}  blender-5.3.0-linux-x64.tar.xz\n"
        resp = mock.Mock(status_code=200, text=body)
        with mock.patch.object(install_blender.requests, "get", return_value=resp):
            self.assertEqual(install_blender.expected_hash("u", "blender-5.3.0-linux-x64.tar.xz"), h)
        with mock.patch.object(install_blender.requests, "get", return_value=mock.Mock(status_code=404, text="")):
            self.assertIsNone(install_blender.expected_hash("u", "x"))


class PackageValidationTests(unittest.TestCase):
    def make(self, d: Path):
        for sub in ("voice", "scenes", "runtime"):
            (d / sub).mkdir(parents=True)
        for n in validate_package.REQUIRED_RUNTIME:
            (d / "runtime" / n).write_text("# x\n")
        (d / "voice/narration.wav").write_bytes(b"0" * 4000)
        (d / "scenes/scene_001.py").write_text("import bpy\n")
        (d / "captions.ass").write_text("[Script Info]\n")
        (d / "project.json").write_text(json.dumps({"width": 540, "height": 960, "fps": 30, "duration": 3.0}))
        (d / "visual_plan.json").write_text(json.dumps({"scenes": [{"unit": 1, "duration": 3.0}]}))
        files = {p.relative_to(d).as_posix(): {"sha256": validate_package.sha256_file(p)} for p in d.rglob("*") if p.is_file()}
        (d / "manifest.json").write_text(json.dumps({"job_id": "j", "scenes": [1], "files": files}))

    def test_good_package_passes(self):
        with tempfile.TemporaryDirectory() as t:
            self.make(Path(t))
            self.assertEqual(validate_package.validate(Path(t))["job_id"], "j")

    def test_tampered_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            self.make(d)
            (d / "scenes/scene_001.py").write_text("import bpy\nprint('changed')\n")
            with self.assertRaises(RuntimeError) as cm:
                validate_package.validate(d)
            self.assertIn("checksum mismatch", str(cm.exception))

    def test_missing_scene_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            self.make(d)
            (d / "scenes/scene_001.py").unlink()
            with self.assertRaises(RuntimeError):
                validate_package.validate(d)

    def test_secret_in_package_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            self.make(d)
            (d / "scenes/scene_001.py").write_text("KEY='AIza" + "x" * 35 + "'\n")
            m = json.loads((d / "manifest.json").read_text())
            m["files"]["scenes/scene_001.py"]["sha256"] = validate_package.sha256_file(d / "scenes/scene_001.py")
            (d / "manifest.json").write_text(json.dumps(m))
            with self.assertRaises(RuntimeError) as cm:
                validate_package.validate(d)
            self.assertIn("possible secret", str(cm.exception))
            self.assertNotIn("AIza", str(cm.exception))

    def test_duration_mismatch_is_rescaled_not_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            self.make(d)
            (d / "project.json").write_text(json.dumps({"width": 540, "height": 960, "fps": 30, "duration": 10.0}))
            (d / "visual_plan.json").write_text(json.dumps({"scenes": [{"unit": 1, "duration": 3.0}, {"unit": 2, "duration": 4.0}]}))
            (d / "scenes/scene_002.py").write_text("import bpy\n")
            files = {p.relative_to(d).as_posix(): {"sha256": validate_package.sha256_file(p)} for p in d.rglob("*") if p.is_file() and p.name != "manifest.json"}
            (d / "manifest.json").write_text(json.dumps({"job_id": "j", "scenes": [1, 2], "files": files}))
            validate_package.validate(d)
            plan = json.loads((d / "visual_plan.json").read_text())
            self.assertAlmostEqual(sum(s["duration"] for s in plan["scenes"]), 10.0, places=2)
            validate_package.validate(d)          # দ্বিতীয়বার যাচাইও পাস করে


class ReviewOverlayTests(unittest.TestCase):
    def test_good_reviewed_code_is_applied_and_unsafe_code_is_ignored(self):
        from render_server import fetch_package
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "runtime").mkdir()
            (d / "scenes").mkdir()
            (d / "runtime" / "scene_validate.py").write_text(
                "def validate_python(code):\n    if 'import os' in code:\n        raise ValueError('unsafe')\n    return code\n")
            for i in (1, 2):
                (d / "scenes" / f"scene_{i:03d}.py").write_text("old\n")
            new = {"repaired_scene_001.py": "new = 1", "repaired_scene_002.py": "import os"}
            def fake(asset, dest, token):
                Path(dest).write_text(new[asset])
            with mock.patch.object(fetch_package.ghapi, "download_asset", fake):
                n = fetch_package.apply_reviewed_scenes(d, {"scenes": [1, 2]}, {k: k for k in new}, "t")
            self.assertEqual(n, 1)
            self.assertEqual((d / "scenes" / "scene_001.py").read_text(), "new = 1\n")
            self.assertEqual((d / "scenes" / "scene_002.py").read_text(), "old\n")


class EngineChoiceTests(unittest.TestCase):
    def test_eevee_only_when_clearly_faster_without_gpu(self):
        from render_server.detect_engine import decide
        probes = {"eevee": {"ok": True}, "cycles-cpu": {"ok": True}}
        pick = lambda e, c: decide({}, "", probes, {"eevee": {"ok": True, "seconds": e}, "cycles-cpu": {"ok": True, "seconds": c}})["engine"]
        self.assertEqual(pick(200, 340), "cycles-cpu")            # GPU ছাড়া Eevee আর ডিফল্ট নয় (crash করত)
        with mock.patch.dict(os.environ, {"ALLOW_EEVEE_CPU": "1"}):
            self.assertEqual(pick(200, 340), "eevee")
        self.assertEqual(pick(330, 340), "cycles-cpu")
        self.assertEqual(decide({}, "", probes, {})["engine"], "cycles-cpu")


class RetryWorkflowTests(unittest.TestCase):
    def test_attempt_chain_and_nonfatal_speed_trial(self):
        try:
            import yaml
        except ImportError:
            self.skipTest('PyYAML not installed')
        wf = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        core = yaml.safe_load((wf / "render-core.yml").read_text(encoding="utf-8"))
        jobs = core["jobs"]
        for n in (1, 2, 3):
            self.assertEqual(jobs[f"attempt{n}"]["uses"], "./.github/workflows/render-shards.yml")
        self.assertIn("review", jobs["attempt1"]["needs"])
        self.assertTrue(jobs["review"]["continue-on-error"])
        self.assertIn("attempt1", jobs["attempt2"]["needs"])
        self.assertIn("attempt2", jobs["attempt3"]["needs"])
        self.assertIn("attempt3", jobs["finish"]["needs"])
        self.assertNotIn("attempt1", jobs["report-failure"]["needs"])
        shards = yaml.safe_load((wf / "render-shards.yml").read_text(encoding="utf-8"))
        self.assertFalse(shards["jobs"]["render"]["strategy"]["fail-fast"])
        self.assertEqual(shards["jobs"]["render"]["strategy"]["max-parallel"], 18)
        src = (Path(__file__).resolve().parents[1] / "render_server" / "detect_engine.py").read_text(encoding="utf-8")
        self.assertIn("RENDER_SKIP_QC", src)
        self.assertIn("except Exception", src.split("speed: Dict")[1].split("decision = decide")[0])


if __name__ == "__main__":
    unittest.main()


class GovernorTests(unittest.TestCase):
    def setUp(self):
        from render_server import render_shard
        self.rs = render_shard

    def test_plenty_of_time_keeps_full_quality(self):
        self.assertEqual(self.rs.choose_samples(frames_left=200, hours_left=5.0, tref=10.0, base=32), 32)

    def test_tight_time_lowers_samples_but_never_below_floor(self):
        s = self.rs.choose_samples(frames_left=500, hours_left=5.0, tref=60.0, base=32)
        self.assertLess(s, 32)
        self.assertGreaterEqual(s, 8)
        self.assertEqual(self.rs.choose_samples(frames_left=5000, hours_left=1.0, tref=100.0, base=32), 8)

    def test_chosen_samples_fit_the_budget_when_possible(self):
        frames, hours, tref = 400, 5.0, 45.0
        s = self.rs.choose_samples(frames, hours, tref, 32)
        self.assertLessEqual(frames * self.rs.per_frame_seconds(tref, s, 32), hours * 3600 * self.rs.SAFETY)

    def test_respects_project_ceiling(self):
        self.assertEqual(self.rs.choose_samples(10, 5.0, 1.0, base=16), 16)


class AutoShardTests(unittest.TestCase):
    def test_auto_shards(self):
        self.assertEqual(plan_shards.auto_shards(1), 1)
        self.assertEqual(plan_shards.auto_shards(18), 18)
        self.assertEqual(plan_shards.auto_shards(22), 18)      # ২২ সিন → ১৮ ভারসাম্যপূর্ণ Job
        self.assertEqual(plan_shards.auto_shards(60, cap=16), 16)


class ShardMetadataTests(unittest.TestCase):
    PLAN = {"scenes": [{"unit": i, "duration": d} for i, d in enumerate([6.4, 3.2, 8.0, 5.5, 4.1, 7.7, 2.9, 6.0, 5.2, 4.4, 9.1, 3.8, 6.6, 5.0, 4.9, 7.2, 3.3, 6.1, 5.8, 4.6, 8.4, 5.4], 1)]}

    def test_22_scenes_into_18_balanced_shards_cover_every_frame_once(self):
        m = plan_shards.build_matrix(self.PLAN, [], 18, 30)["include"]
        self.assertEqual(len(m), 18)
        seen = []
        for row in m:
            for part in row["frame_ranges"].split(";"):
                sid, rng = part.split(":")
                a, b = map(int, rng.split("-"))
                seen.append((a, b))
        seen.sort()
        self.assertEqual(seen[0][0], 1)
        for (a1, b1), (a2, b2) in zip(seen, seen[1:]):
            self.assertEqual(a2, b1 + 1)                       # ফাঁক বা ওভারল্যাপ নেই
        total_s = sum(s["duration"] for s in self.PLAN["scenes"])
        self.assertAlmostEqual(seen[-1][1], round(total_s * 30), delta=2)

    def test_done_scenes_are_skipped_and_few_scenes_do_not_create_empty_jobs(self):
        plan = {"scenes": self.PLAN["scenes"][:5]}
        m = plan_shards.build_matrix(plan, [1, 2], plan_shards.auto_shards(3), 30)["include"]
        self.assertEqual(len(m), 3)
        self.assertEqual(sorted(x for r in m for x in r["scenes"].split(",")), ["3", "4", "5"])


class UniformSamplesTests(unittest.TestCase):
    def _report(self, spf):
        import tempfile, json as _j
        d = Path(tempfile.mkdtemp())
        (d / "r.json").write_text(_j.dumps({"engine": "cycles-cpu", "scene_trials": {"cycles-cpu": {"seconds_per_frame": spf}}}))
        (d / "project.json").write_text(_j.dumps({"cycles_samples": 32}))
        return d

    def test_heavier_shard_gives_lower_but_uniform_samples(self):
        d = self._report(85.2)
        few = plan_shards.uniform_samples({"include": [{"frames": 205}]}, str(d / "r.json"), d)
        many = plan_shards.uniform_samples({"include": [{"frames": 410}]}, str(d / "r.json"), d)
        self.assertGreater(few, many)
        self.assertGreaterEqual(many, 8)

    def test_missing_report_returns_zero(self):
        d = self._report(10)
        self.assertEqual(plan_shards.uniform_samples({"include": [{"frames": 100}]}, str(d / "nope.json"), d), 0)

    def test_ceiling_is_respected(self):
        from render_server import render_shard
        self.assertEqual(render_shard.choose_samples(10, 5.0, 1.0, 32, ceiling=16), 16)
