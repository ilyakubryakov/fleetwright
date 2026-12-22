import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from fleetwright import isolation

IMAGE = "sha256:" + "a" * 64


class ExecutorTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_create_inspects_exact_mounts_and_does_not_pass_host_environment(self):
        workspace, output, hooks = [self.root / name for name in ("workspace", "output", "hooks")]
        executor = isolation.Executor("/usr/bin/podman", IMAGE, "/worker")
        name = "fleetwright-task-" + "a" * 12 + "-" + "b" * 12
        mounts = [{"Type": "bind", "Source": str(path.resolve()), "Destination": target}
                  for path, target in ((workspace, "/work"), (output, "/output"))]
        inspected = subprocess.CompletedProcess([], 0, stdout=json.dumps(mounts).encode())
        with patch.object(isolation, "call", side_effect=[None, inspected]) as run:
            args = executor.create(name, workspace, output, hooks, 31, agent="codex", profile=None,
                                   args=("-I", "/work/tool.py"))
            create = run.call_args_list[0].args
        self.assertIn("--network=none", create)
        self.assertIn("--cap-drop=ALL", create)
        self.assertIn("--http-proxy=false", create)
        self.assertNotIn("--preserve-fds", create)
        self.assertNotIn("--preserve-fd", create)
        self.assertEqual(create[-3:], (IMAGE, "-I", "/work/tool.py"))
        self.assertEqual(args, ["/usr/bin/podman", "--remote=false", "--default-mounts-file=/dev/null",
                                "start", "--attach", "--interactive", name])
        with patch.dict(os.environ, {"FLEETWRIGHT_FAKE_TOKEN": "fixture", "CONTAINER_HOST": "unused"}):
            self.assertNotIn("FLEETWRIGHT_FAKE_TOKEN", isolation.runtime_env())
            self.assertNotIn("CONTAINER_HOST", isolation.runtime_env())
        mounts.append({"Type": "bind", "Source": "/unexpected", "Destination": "/elsewhere"})
        inspected.stdout = json.dumps(mounts).encode()
        with patch.object(isolation, "call", side_effect=[None, inspected]), self.assertRaisesRegex(ValueError, "unexpected mounts"):
            executor.create(name, workspace, output, hooks, 31, agent="codex", profile=None)

    def test_rejects_unpinned_image_and_unapproved_result_types(self):
        with self.assertRaisesRegex(ValueError, "full sha256"):
            isolation.Executor.load({"isolated_executor": {"codex": {"image": "tag:latest", "entrypoint": "/worker"}}},
                                    "codex")
        (self.root / "seed").write_text("Fixture", encoding="utf-8")
        for kind in ("symlink", "hardlink", "git"):
            with self.subTest(kind=kind):
                path = self.root / (".Git" if kind == "git" else "unexpected")
                if kind == "symlink":
                    path.symlink_to(self.root / "seed")
                elif kind == "hardlink":
                    os.link(self.root / "seed", path)
                else:
                    path.touch()
                with self.assertRaises(ValueError):
                    isolation.scan(self.root, {})
                path.unlink()

    @unittest.skipUnless(shutil.which("git"), "git required")
    def test_snapshot_returns_a_patch_and_leaves_linked_git_metadata_unmounted(self):
        target = self.root / "worktree"
        target.mkdir()
        (target / ".git").write_text("gitdir: /outside", encoding="utf-8")
        (target / ".gitattributes").write_text("*.txt -text\n", encoding="utf-8")
        (target / "seed.txt").write_text("Before\n", encoding="utf-8")
        state = self.root / "state"
        state.mkdir()
        with isolation.snapshot(state, target) as (source, output, _hooks, metadata, baseline):
            self.assertFalse((source / ".git").exists())
            self.assertFalse(metadata.is_relative_to(source))
            (source / "seed.txt").write_text("After\n", encoding="utf-8")
            (output / "final.md").write_text("Fixture done\n", encoding="utf-8")
            diff, ignored = isolation.result(state, source, output, metadata, baseline)
            self.assertEqual(ignored, [])
            self.assertIn(b"-Before\n+After\n", diff)
            self.assertNotIn(b"gitattributes", diff)
            self.assertEqual((target / "seed.txt").read_text(encoding="utf-8"), "Before\n")
            (source / ".gitattributes").write_text("* filter=unexpected\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Git attributes"):
                isolation.result(state, source, output, metadata, baseline)
        self.assertFalse(source.exists())

    @unittest.skipUnless(shutil.which("git"), "git required")
    def test_isolated_worker_reports_ignored_output_and_requires_a_final_message(self):
        target = self.root / "checkout"
        target.mkdir()
        (target / ".gitignore").write_text("*.log\n", encoding="utf-8")
        state = self.root / "state"
        state.mkdir()
        with isolation.snapshot(state, target) as (source, output, _hooks, metadata, baseline):
            (source / "build.log").write_text("Fixture output\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "did not write /output/final.md"):
                isolation.result(state, source, output, metadata, baseline)
            (output / "final.md").write_text("Fixture done\n", encoding="utf-8")
            diff, ignored = isolation.result(state, source, output, metadata, baseline)
            self.assertEqual(diff, b"")
            self.assertEqual(ignored, ["build.log"])

    @unittest.skipUnless(shutil.which("git"), "git required")
    def test_scoped_snapshot_projects_inputs_and_rejects_writes_outside_prefix(self):
        with self.assertRaisesRegex(ValueError, "normalized repo-relative paths"):
            isolation.path_roots({"read_paths": ["src/../other"]}, "read_paths")
        self.assertEqual(isolation.path_roots({"read_paths": []}, "read_paths"), ())
        self.assertIsNone(isolation.path_roots({}, "read_paths"))
        target = self.root / "checkout"
        package = target / "package"
        package.mkdir(parents=True)
        (package / "visible.txt").write_text("Fixture visible\n", encoding="utf-8")
        (package / "hidden.txt").write_text("Fixture hidden\n", encoding="utf-8")
        (target / "other.txt").write_text("Fixture excluded\n", encoding="utf-8")
        state = self.root / "state"
        state.mkdir()
        inputs = (PurePosixPath("package/visible.txt"),)
        outputs = (PurePosixPath("package/result.txt"),)
        with isolation.snapshot(state, target, read_paths=inputs) as (source, output, _hooks, metadata, baseline):
            self.assertEqual([path.name for path in (source / "package").iterdir()], ["visible.txt"])
            self.assertFalse((source / "other.txt").exists())
            (output / "final.md").write_text("Fixture done\n", encoding="utf-8")
            (source / "package/result.txt").write_text("Fixture output\n", encoding="utf-8")
            diff, ignored = isolation.result(state, source, output, metadata, baseline, write_paths=outputs)
            self.assertEqual(ignored, [])
            self.assertIn(b"package/result.txt", diff)
            self.assertNotIn(b"package/hidden.txt", diff)
            (source / "package/visible.txt").unlink()
            with self.assertRaisesRegex(ValueError, "exceeds write_paths"):
                isolation.result(state, source, output, metadata, baseline, write_paths=outputs)

    @unittest.skipUnless(sys.platform == "linux", "rootless fixture is Linux-only")
    def test_log_cap_stops_a_worker(self):
        argv = [sys.executable, "-c", "import sys; sys.stdout.write('x' * 4096)"]
        with ((self.root / "stdout").open("wb") as out, (self.root / "stderr").open("wb") as err,
              subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc,
              patch.object(isolation, "MAX_LOG", 100), self.assertRaisesRegex(ValueError, "log limit")):
            isolation.wait_bounded(proc, out, err, 10)

    def test_scratch_guard_counts_both_mounts_and_does_not_follow_links(self):
        source, output = (self.root / name for name in isolation.SCRATCH_DIRS[:2])
        source.mkdir()
        output.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "unrelated").touch()
        (source / "link").symlink_to(outside, target_is_directory=True)
        (output / "first").touch()
        isolation.scratch_usage(source, output, limits=(2, isolation.MAX_RESULT))
        (output / "second").touch()
        with self.assertRaisesRegex(ValueError, "scratch exceeds"):
            isolation.scratch_usage(source, output, limits=(2, isolation.MAX_RESULT))
        with patch.object(isolation, "MAX_ENTRIES", 2), patch.object(isolation, "MAX_RESULT", 1):
            limits = isolation.scratch_limits(source, output)
            self.assertEqual(limits[0], 1027)
            self.assertGreater(limits[1], 16 * 1024 * 1024)
            isolation.scratch_usage(source, output, limits=limits)

    def test_cleanup_removes_private_worker_directories_without_following_links(self):
        source = self.root / isolation.SCRATCH_DIRS[0]
        locked = source / "locked"
        locked.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir(mode=0o750)
        (locked / "link").symlink_to(outside, target_is_directory=True)
        locked.chmod(0)
        isolation.clean_scratch(self.root)
        self.assertFalse(source.exists())
        self.assertEqual(outside.stat().st_mode & 0o777, 0o750)
