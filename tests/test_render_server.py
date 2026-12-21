import json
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
        self.assertEqual(plan_shards.auto_shards(22), 22)      # প্রতি সিনে একটি Job (একসাথে চলে max-parallel পর্যন্ত)
        self.assertEqual(plan_shards.auto_shards(60), 30)      # ৩৬-এর বেশি হলে ২ সিন করে
