import fcntl
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest


BIN = Path(__file__).resolve().parents[1] / "bin"
PROMOTE = BIN / "omarchy-mirror-promote"
API = runpy.run_path(str(PROMOTE))
OCT_7 = 1791398870
OCT_20 = 1792494243
OCT_25 = 1792926243


def rclone_env(root, extra_path=None):
    config = Path(root) / "rclone.conf"
    config.touch()
    path = f"{extra_path}:{os.environ['PATH']}" if extra_path else os.environ["PATH"]
    return {
        **os.environ,
        "PATH": path,
        "TMPDIR": str(root),
        "RCLONE_CONFIG": str(config),
        "RCLONE_CONFIG_OMARCHY_TYPE": "local",
    }


def tree_snapshot(root):
    result = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


class PromoteHelpersTest(unittest.TestCase):
    def test_normalize_and_distinct_remotes(self):
        norm = API["validate_distinct_remotes"]
        err = API["PromoteError"]
        self.assertEqual(
            norm("omarchy:omarchy-mirror/", "omarchy:omarchy-mirror-rc/"),
            ("omarchy:omarchy-mirror", "omarchy:omarchy-mirror-rc"),
        )
        for pair in (
            ("omarchy:bucket", "omarchy:bucket/"),
            ("omarchy:bucket/./", "omarchy:bucket"),
            ("omarchy:bucket", "omarchy:bucket/sub"),
            ("omarchy:bucket/sub", "omarchy:bucket"),
            ("local-only", "omarchy:bucket"),
            ("omarchy:../escape", "omarchy:bucket"),
            ("omarchy:bad\nname", "omarchy:bucket"),
        ):
            with self.assertRaises(err, msg=f"expected refusal for {pair}"):
                norm(*pair)

    def test_file_classification_is_a_disjoint_partition(self):
        samples = [
            ("lastsync", "stamp"),
            ("lastupdate", "stamp"),
            ("aarch64/core/lastsync", "stamp"),
            ("core/os/x86_64/core.db", "index"),
            ("core/os/x86_64/core.db.tar.gz", "index"),
            ("core/os/x86_64/core.db.sig", "index"),
            ("core/os/x86_64/core.files", "index"),
            ("core/os/x86_64/core.files.tar.gz.sig", "index"),
            ("aarch64/extra/extra.db", "index"),
            ("core/os/x86_64/glibc-2.43-1-x86_64.pkg.tar.zst", "package"),
            ("core/os/x86_64/ffmpeg-2:7.1-1-x86_64.pkg.tar.zst.sig", "package"),
            ("extra/os/x86_64/foo.db.1-1-x86_64.pkg.tar.zst", "package"),
        ]
        for path, expected in samples:
            flags = [
                ("stamp", API["is_stamp"](path)),
                ("index", API["is_index"](path)),
                ("package", API["is_package"](path)),
            ]
            active = [name for name, val in flags if val]
            self.assertEqual(active, [expected], f"{path} classified as {active}")

    def test_parse_stamp_accepts_only_positive_integers(self):
        parse = API["parse_stamp"]
        self.assertEqual(parse("1792494243\n"), 1792494243)
        self.assertEqual(parse("1792494243\r\n"), 1792494243)
        for bad in ("", "\n", "0\n", "-1\n", "abc\n", "123 456\n", "123\n456\n"):
            self.assertIsNone(parse(bad), f"unexpectedly accepted {bad!r}")

    def test_safe_rel_path_rejects_traversal_and_newlines(self):
        safe = API["safe_rel_path"]
        err = API["PromoteError"]
        self.assertEqual(safe("core/os/x86_64/ffmpeg-2:7.1-1-x86_64.pkg.tar.zst"),
                         "core/os/x86_64/ffmpeg-2:7.1-1-x86_64.pkg.tar.zst")
        for bad in ("", "/abs/path", "../escape", "core/../../escape", "a\nb", "a\x00b"):
            with self.assertRaises(err, msg=f"expected refusal for {bad!r}"):
                safe(bad)

    def test_leading_slash_buckets_share_lock_and_count_as_same(self):
        self.assertEqual(API["lock_path_for"]("omarchy:bucket"), API["lock_path_for"]("omarchy:/bucket"))
        with self.assertRaises(API["PromoteError"]):
            API["validate_distinct_remotes"]("omarchy:bucket", "omarchy:/bucket")

    def test_object_matches_does_not_accept_missing_hash_against_known_md5(self):
        Obj = API["RemoteObject"]
        self.assertTrue(API["object_matches"](Obj("a", 10, "abc"), Obj("a", 10, "abc")))
        self.assertTrue(API["object_matches"](Obj("a", 10, ""), Obj("a", 10, "")))
        self.assertFalse(API["object_matches"](Obj("a", 10, "abc"), Obj("a", 10, "")))
        self.assertFalse(API["object_matches"](Obj("a", 10, ""), Obj("a", 10, "abc")))


class WrapperContractTest(unittest.TestCase):
    def test_sync_rc_promotes_edge_bucket_to_rc_bucket(self):
        text = (BIN / "omarchy-mirror-sync-rc").read_text()
        self.assertIn("omarchy-mirror-promote", text)
        self.assertIn("--from omarchy:omarchy-mirror", text)
        self.assertIn("--to omarchy:omarchy-mirror-rc", text)
        self.assertNotIn("arch.mirror.constant.com", text)
        self.assertNotIn("omarchy-mirror-sync ", text)

    def test_sync_stable_from_rc_promotes_rc_bucket_to_stable_bucket(self):
        text = (BIN / "omarchy-mirror-sync-stable-from-rc").read_text()
        self.assertIn("omarchy-mirror-promote", text)
        self.assertIn("--from omarchy:omarchy-mirror-rc", text)
        self.assertIn("--to omarchy:omarchy-mirror-stable", text)
        self.assertNotIn("omarchy-mirror-copy-stage", text)

    def test_promote_arm_delegates_to_unified_promote(self):
        text = (BIN / "omarchy-mirror-promote-arm").read_text()
        self.assertIn('exec "$SCRIPT_DIR/omarchy-mirror-promote"', text)

    def test_nothing_stages_rc_or_stable_from_upstream(self):
        for script in BIN.iterdir():
            if script.is_file():
                text = script.read_text(errors="ignore")
                for channel in ("rc", "stable"):
                    self.assertFalse(
                        "omarchy-mirror-sync" in text and f"/mnt/arch-mirror-{channel}/" in text,
                        f"{script.name} stages {channel} from upstream",
                    )

    def test_channel_wrappers_reject_bucket_overrides(self):
        for name in ("omarchy-mirror-sync-rc", "omarchy-mirror-sync-stable-from-rc"):
            res = subprocess.run(
                [str(BIN / name), "--from", "omarchy:other"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0, f"{name} accepted --from override")

    def test_x86_wrappers_load_env_file_only_when_caller_env_unset(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "omarchy-mirror-promote"
        stub.write_text(
            "#!/bin/bash\n"
            "printf 'KEY=%s|CFG=%s|ARGS=%s\\n' "
            "\"${RCLONE_CONFIG_OMARCHY_ACCESS_KEY_ID:-}\" "
            "\"${RCLONE_CONFIG:-}\" \"$*\"\n"
        )
        stub.chmod(0o755)
        env_file = root / "r2-x86.env"
        env_file.write_text("RCLONE_CONFIG_OMARCHY_ACCESS_KEY_ID=from-file\n")

        for name in ("omarchy-mirror-sync-rc", "omarchy-mirror-sync-stable-from-rc"):
            wrapper = bin_dir / name
            shutil.copy2(BIN / name, wrapper)

            res = subprocess.run(
                [str(wrapper)],
                capture_output=True,
                text=True,
                env={"PATH": "/usr/bin:/bin", "OMARCHY_MIRROR_X86_ENV": str(env_file)},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("KEY=from-file|", res.stdout, name)

            res = subprocess.run(
                [str(wrapper)],
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "OMARCHY_MIRROR_X86_ENV": str(env_file),
                    "RCLONE_CONFIG_OMARCHY_ACCESS_KEY_ID": "from-caller",
                },
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("KEY=from-caller|", res.stdout, name)

            res = subprocess.run(
                [str(wrapper)],
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "OMARCHY_MIRROR_X86_ENV": str(env_file),
                    "RCLONE_CONFIG": "/tmp/custom.conf",
                },
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("KEY=|CFG=/tmp/custom.conf|", res.stdout, name)

            res = subprocess.run(
                [str(wrapper)],
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "OMARCHY_MIRROR_X86_ENV": str(env_file),
                    "RCLONE_CONFIG_OMARCHY_TYPE": "local",
                },
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("KEY=|CFG=|", res.stdout, name)

    def test_x86_service_and_setup_use_isolated_env_and_mount_guard(self):
        repo_root = BIN.parent
        unit = (repo_root / "config/omarchy-mirror-sync.service").read_text()
        self.assertIn("RequiresMountsFor=/mnt/arch-mirror", unit)
        self.assertIn("EnvironmentFile=-/etc/omarchy-mirror/r2-x86.env", unit)

        setup = (repo_root / "bin/setup").read_text()
        self.assertNotIn("*mirror*", setup)
        self.assertNotIn("rclone.conf", setup)
        self.assertIn("/etc/omarchy-mirror/r2-x86.env", setup)
        self.assertFalse((repo_root / "config/rclone.conf").exists())


@unittest.skipUnless(shutil.which("rclone"), "needs rclone")
class PromoteTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.env = rclone_env(self.root)

    def make_x86_bucket(self, name, lastsync=None, release=1, repos=("core", "extra"),
                        lastupdate=None, extra_pkgs=()):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        for repo in repos:
            rdir = path / repo / "os/x86_64"
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / f"{repo}.db").write_text(f"{name}-{repo}-db-{release}\n")
            (rdir / f"{repo}.db.tar.gz").write_text(f"{name}-{repo}-db-gz-{release}\n")
            (rdir / f"{repo}.files").write_text(f"{name}-{repo}-files-{release}\n")
            pkg = f"{repo}-pkg-1:{release}.0-1-x86_64.pkg.tar.zst"
            (rdir / pkg).write_text(f"body-{repo}-{release}\n")
            (rdir / f"{pkg}.sig").write_text(f"sig-{repo}-{release}\n")
        for rel, body in extra_pkgs:
            p = path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        if lastsync is not None:
            (path / "lastsync").write_text(f"{lastsync}\n")
        if lastupdate is not None:
            (path / "lastupdate").write_text(f"{lastupdate}\n")
        return path

    def make_arm_bucket(self, name, lastsync=None, core_lastsync=None, release=1, repos=("core", "extra")):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        for repo in repos:
            rdir = path / "aarch64" / repo
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / f"{repo}.db").write_text(f"{name}-{repo}-arm-db-{release}\n")
            (rdir / f"{repo}.files").write_text(f"{name}-{repo}-arm-files-{release}\n")
            pkg = f"{repo}-arm-1:{release}.0-1-aarch64.pkg.tar.xz"
            (rdir / pkg).write_text(f"arm-body-{repo}-{release}\n")
            (rdir / f"{pkg}.sig").write_text(f"arm-sig-{repo}-{release}\n")
            if core_lastsync is not None:
                (rdir / "lastsync").write_text(f"{core_lastsync}\n")
        if lastsync is not None:
            (path / "lastsync").write_text(f"{lastsync}\n")
        return path

    def promote(self, source, target, env=None):
        return subprocess.run(
            [str(PROMOTE), "--from", f"omarchy:{source}", "--to", f"omarchy:{target}"],
            capture_output=True,
            text=True,
            env=env or self.env,
        )

    def test_x86_exact_parity_including_lastupdate_and_epoch_colons(self):
        edge = self.make_x86_bucket("edge", OCT_20, release=2, lastupdate=OCT_20)
        rc = self.make_x86_bucket("rc", OCT_7, release=1, lastupdate=OCT_7)

        result = self.promote(edge, rc)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))

    def test_arm_exact_parity_with_repo_stamps(self):
        edge = self.make_arm_bucket("arm-edge", OCT_20, OCT_20, release=2)
        rc = self.make_arm_bucket("arm-rc", OCT_7, OCT_7, release=1)

        result = self.promote(edge, rc)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))

    def test_bootstrap_empty_target_and_idempotent_rerun(self):
        edge = self.make_x86_bucket("edge", OCT_20, release=2)
        empty = self.root / "empty"
        empty.mkdir()

        first = self.promote(edge, empty)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(tree_snapshot(empty), tree_snapshot(edge))

        second = self.promote(edge, empty)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(tree_snapshot(empty), tree_snapshot(edge))

    def test_updates_same_named_modified_sig_and_package(self):
        edge = self.make_x86_bucket("edge", OCT_20, release=1)
        rc = self.make_x86_bucket("rc", OCT_7, release=1)
        (edge / "core/os/x86_64/core-pkg-1:1.0-1-x86_64.pkg.tar.zst.sig").write_text("NEW-SIG!\n")
        (rc / "core/os/x86_64/core-pkg-1:1.0-1-x86_64.pkg.tar.zst.sig").write_text("OLD-SIG!\n")

        result = self.promote(edge, rc)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))

    def test_refuses_same_bucket_and_overlapping_paths(self):
        edge = self.make_x86_bucket("edge", OCT_20, release=2)
        before = tree_snapshot(edge)

        for dst in (str(edge), f"{edge}/", f"{edge}/./"):
            res = self.promote(edge, dst)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("same", res.stderr.lower())

        sub = edge / "sub"
        sub.mkdir()
        res = self.promote(edge, sub)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(tree_snapshot(edge), before)

    def test_refuses_backwards_promotion(self):
        rc = self.make_x86_bucket("rc", OCT_7, release=1)
        stable = self.make_x86_bucket("stable", OCT_20, release=2)
        before = tree_snapshot(stable)

        result = self.promote(rc, stable)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"serves a newer snapshot ({OCT_20}) than", result.stderr)
        self.assertEqual(tree_snapshot(stable), before)

    def test_refuses_missing_corrupt_or_zero_lastsync_on_source_or_target(self):
        edge = self.make_x86_bucket("edge", OCT_20, release=2)
        rc = self.make_x86_bucket("rc", OCT_7, release=1)
        before_rc = tree_snapshot(rc)

        for bad in (None, "", "not-a-number\n", "0\n", "-100\n", "123\n456\n"):
            if bad is None:
                (edge / "lastsync").unlink(missing_ok=True)
            else:
                (edge / "lastsync").write_text(bad)
            res = self.promote(edge, rc)
            self.assertNotEqual(res.returncode, 0, f"source lastsync={bad!r}")
            self.assertEqual(tree_snapshot(rc), before_rc)

        (edge / "lastsync").write_text(f"{OCT_20}\n")
        for bad in (None, "", "corrupt\n", "0\n"):
            if bad is None:
                (rc / "lastsync").unlink(missing_ok=True)
            else:
                (rc / "lastsync").write_text(bad)
            snap = tree_snapshot(rc)
            res = self.promote(edge, rc)
            self.assertNotEqual(res.returncode, 0, f"target lastsync={bad!r}")
            self.assertEqual(tree_snapshot(rc), snap)

    def test_refuses_corrupt_root_lastsync_even_when_arm_core_stamp_exists(self):
        edge = self.make_arm_bucket("arm-edge", OCT_20, OCT_20, release=2)
        rc = self.make_arm_bucket("arm-rc", OCT_7, OCT_7, release=1)
        (rc / "lastsync").write_text("corrupt\n")
        snap = tree_snapshot(rc)

        res = self.promote(edge, rc)

        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(tree_snapshot(rc), snap)

    def test_refuses_source_missing_core_db_or_zero_byte_db_or_missing_target_repo(self):
        rc = self.make_x86_bucket("rc", OCT_7, release=1, repos=("core", "extra"))
        before = tree_snapshot(rc)

        s1 = self.make_x86_bucket("s1", OCT_20, release=2, repos=("extra",))
        self.assertNotEqual(self.promote(s1, rc).returncode, 0)
        self.assertEqual(tree_snapshot(rc), before)

        s2 = self.make_x86_bucket("s2", OCT_20, release=2, repos=("core", "extra"))
        (s2 / "core/os/x86_64/core.db").write_bytes(b"")
        self.assertNotEqual(self.promote(s2, rc).returncode, 0)
        self.assertEqual(tree_snapshot(rc), before)

        s3 = self.make_x86_bucket("s3", OCT_20, release=2, repos=("core",))
        res = self.promote(s3, rc)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("extra/os/x86_64/extra.db", res.stderr)
        self.assertEqual(tree_snapshot(rc), before)

    def test_strict_4_phase_ordering_and_crash_safety(self):
        for fail_phase in (None, 1, 2, 3, 4):
            with self.subTest(fail_phase=fail_phase):
                sub = self.root / f"phase_{fail_phase}"
                sub.mkdir()
                edge = self.make_x86_bucket(f"phase_{fail_phase}/edge", OCT_20, release=2)
                rc = self.make_x86_bucket(f"phase_{fail_phase}/rc", OCT_7, release=1)
                wrap_dir = sub / "bin"
                wrap_dir.mkdir()
                log = sub / "ops.log"
                real_rclone = shutil.which("rclone")
                wrapper = wrap_dir / "rclone"
                wrapper.write_text(
                    "#!/usr/bin/env python3\n"
                    "import subprocess, sys\n"
                    f"REAL = {real_rclone!r}\n"
                    f"LOG = {str(log)!r}\n"
                    f"RC = {str(rc)!r}\n"
                    f"FAIL = {fail_phase!r}\n"
                    "args = sys.argv[1:]\n"
                    "cmd = args[0] if args else ''\n"
                    "dst = args[2] if cmd == 'copy' and len(args) > 2 else (args[1] if cmd == 'delete' and len(args) > 1 else '')\n"
                    "targets_rc = dst.endswith(RC)\n"
                    "if targets_rc and cmd in ('copy', 'delete'):\n"
                    "    files = []\n"
                    "    if '--files-from-raw' in args:\n"
                    "        idx = args.index('--files-from-raw')\n"
                    "        files = open(args[idx+1]).read().splitlines()\n"
                    "    if cmd == 'delete':\n"
                    "        phase = 4\n"
                    "    elif any(f.endswith('lastsync') or f == 'lastupdate' for f in files):\n"
                    "        phase = 3\n"
                    "    elif any('.db' in f or '.files' in f for f in files):\n"
                    "        phase = 2\n"
                    "    else:\n"
                    "        phase = 1\n"
                    "    with open(LOG, 'a') as fh:\n"
                    "        fh.write(f'{phase}:{cmd}:{len(files)}\\n')\n"
                    "    if FAIL == phase:\n"
                    "        sys.stderr.write(f'injected failure at phase {phase}\\n')\n"
                    "        sys.exit(1)\n"
                    "sys.exit(subprocess.call([REAL] + args))\n"
                )
                wrapper.chmod(0o755)
                env = rclone_env(sub, extra_path=wrap_dir)
                res = self.promote(edge, rc, env=env)
                phases = [int(line.split(":")[0]) for line in log.read_text().splitlines()]

                if fail_phase is None:
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(phases, [1, 2, 3, 4])
                    self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))
                elif fail_phase == 1:
                    self.assertNotEqual(res.returncode, 0)
                    self.assertEqual(phases, [1])
                    self.assertEqual((rc / "lastsync").read_text(), f"{OCT_7}\n")
                    self.assertEqual((rc / "core/os/x86_64/core.db").read_text(), "phase_1/rc-core-db-1\n")
                    self.assertTrue((rc / "core/os/x86_64/core-pkg-1:1.0-1-x86_64.pkg.tar.zst").exists())
                elif fail_phase == 2:
                    self.assertNotEqual(res.returncode, 0)
                    self.assertEqual(phases, [1, 2])
                    self.assertEqual((rc / "lastsync").read_text(), f"{OCT_7}\n")
                    self.assertTrue((rc / "core/os/x86_64/core-pkg-1:1.0-1-x86_64.pkg.tar.zst").exists())
                    self.assertTrue((rc / "core/os/x86_64/core-pkg-1:2.0-1-x86_64.pkg.tar.zst").exists())
                elif fail_phase == 3:
                    self.assertNotEqual(res.returncode, 0)
                    self.assertEqual(phases, [1, 2, 3])
                    self.assertEqual((rc / "lastsync").read_text(), f"{OCT_7}\n")
                    self.assertTrue((rc / "core/os/x86_64/core-pkg-1:1.0-1-x86_64.pkg.tar.zst").exists())
                    self.assertTrue((rc / "core/os/x86_64/core-pkg-1:2.0-1-x86_64.pkg.tar.zst").exists())
                elif fail_phase == 4:
                    self.assertNotEqual(res.returncode, 0)
                    self.assertEqual(phases, [1, 2, 3, 4])
                    self.assertEqual((rc / "lastsync").read_text(), f"{OCT_20}\n")
                    retry = self.promote(edge, rc)
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))

    def test_mid_flight_source_mutation_never_publishes_dangling_db_or_prunes_wrong_snapshot(self):
        sub = self.root / "race"
        sub.mkdir()
        edge = self.make_x86_bucket("race/edge", OCT_20, release=2)
        rc = self.make_x86_bucket("race/rc", OCT_7, release=1)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        marker = sub / "mutated"
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            f"EDGE = Path({str(edge)!r})\n"
            f"RC = {str(rc)!r}\n"
            f"MARKER = Path({str(marker)!r})\n"
            "args = sys.argv[1:]\n"
            "status = subprocess.call([REAL] + args)\n"
            "if status == 0 and args[:1] == ['copy'] and len(args) > 2 and args[2].endswith(RC) and not MARKER.exists():\n"
            "    MARKER.write_text('1')\n"
            "    for repo in ('core', 'extra'):\n"
            "        rdir = EDGE / repo / 'os/x86_64'\n"
            "        (rdir / f'{repo}-pkg-1:3.0-1-x86_64.pkg.tar.zst').write_text(f'body-{repo}-3\\n')\n"
            "        (rdir / f'{repo}-pkg-1:3.0-1-x86_64.pkg.tar.zst.sig').write_text(f'sig-{repo}-3\\n')\n"
            "        (rdir / f'{repo}.db').write_text(f'race/edge-{repo}-db-3\\n')\n"
            "        (rdir / f'{repo}.db.tar.gz').write_text(f'race/edge-{repo}-db-gz-3\\n')\n"
            "        (rdir / f'{repo}.files').write_text(f'race/edge-{repo}-files-3\\n')\n"
            f"    (EDGE / 'lastsync').write_text('{OCT_25}\\n')\n"
            "    for repo in ('core', 'extra'):\n"
            "        rdir = EDGE / repo / 'os/x86_64'\n"
            "        (rdir / f'{repo}-pkg-1:2.0-1-x86_64.pkg.tar.zst').unlink()\n"
            "        (rdir / f'{repo}-pkg-1:2.0-1-x86_64.pkg.tar.zst.sig').unlink()\n"
            "sys.exit(status)\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))

        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertTrue(marker.exists())
        self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))
        self.assertEqual((rc / "lastsync").read_text(), f"{OCT_25}\n")

    def test_concurrent_edge_prune_of_obsolete_package_retries_cleanly(self):
        # Edge's hourly upload prunes obsolete packages in its final step without
        # changing DBs or lastsync. If promote started before that prune finished,
        # the vanished package triggers a clean retry instead of a fatal error.
        sub = self.root / "edge_prune"
        sub.mkdir()
        obsolete_rel = "core/os/x86_64/old-obsolete-1.0-1-x86_64.pkg.tar.zst"
        edge = self.make_x86_bucket(
            "edge_prune/edge", OCT_20, release=2, extra_pkgs=[(obsolete_rel, "obsolete\n")]
        )
        rc = self.make_x86_bucket("edge_prune/rc", OCT_7, release=1)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        marker = sub / "pruned"
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            f"OBS = Path({str(edge / obsolete_rel)!r})\n"
            f"RC = {str(rc)!r}\n"
            f"MARKER = Path({str(marker)!r})\n"
            "args = sys.argv[1:]\n"
            "if args[:1] == ['copy'] and len(args) > 2 and args[2].endswith(RC) and not MARKER.exists():\n"
            "    MARKER.write_text('1')\n"
            "    OBS.unlink()\n"
            "sys.exit(subprocess.call([REAL] + args))\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))

        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertTrue(marker.exists())
        self.assertEqual(tree_snapshot(rc), tree_snapshot(edge))
        self.assertFalse((rc / obsolete_rel).exists())

    def test_silent_target_drop_refuses_phase2(self):
        # If rclone exits 0 in Phase 1 without writing a package that still exists
        # on source, the post-Phase-1 target check must fail before Phase 2.
        sub = self.root / "drop"
        sub.mkdir()
        edge = self.make_x86_bucket("drop/edge", OCT_20, release=2)
        rc = self.make_x86_bucket("drop/rc", OCT_7, release=1)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            f"RC = {str(rc)!r}\n"
            "args = sys.argv[1:]\n"
            "if args[:1] == ['copy'] and len(args) > 2 and args[2].endswith(RC) and '--files-from-raw' in args:\n"
            "    idx = args.index('--files-from-raw')\n"
            "    files = open(args[idx+1]).read().splitlines()\n"
            "    if any('.pkg.tar.' in f for f in files):\n"
            "        sys.exit(0)  # silently drop Phase 1 writes\n"
            "sys.exit(subprocess.call([REAL] + args))\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))

        self.assertNotEqual(res.returncode, 0)
        self.assertIn("missing or mismatched after Phase 1", res.stderr)
        self.assertEqual((rc / "lastsync").read_text(), f"{OCT_7}\n")
        self.assertEqual((rc / "core/os/x86_64/core.db").read_text(), "drop/rc-core-db-1\n")

    def test_concurrent_promote_on_same_target_is_refused(self):
        edge = self.make_x86_bucket("edge", OCT_20, release=2)
        rc = self.make_x86_bucket("rc", OCT_7, release=1)
        before = tree_snapshot(rc)
        norm_to = f"omarchy:{rc.as_posix()}"
        lock_path = API["lock_path_for"](norm_to)
        # If running non-root, lock_path_for uses tempfile.gettempdir(); match TMPDIR.
        if not (os.path.isdir("/run/lock") and os.access("/run/lock", os.W_OK)):
            lock_path = self.root / lock_path.name
        self.addCleanup(lock_path.unlink, missing_ok=True)
        with open(lock_path, "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = self.promote(edge, rc)

        self.assertNotEqual(res.returncode, 0)
        self.assertIn("already being promoted", res.stderr)
        self.assertEqual(tree_snapshot(rc), before)


    def test_phase1_error_is_preserved_when_source_probe_also_fails(self):
        sub = self.root / "outage"
        sub.mkdir()
        edge = self.make_x86_bucket("outage/edge", OCT_20, release=2)
        rc = self.make_x86_bucket("outage/rc", OCT_7, release=1)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        outage = sub / "outage.flag"
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            f"RC = {str(rc)!r}\n"
            f"OUTAGE = Path({str(outage)!r})\n"
            "args = sys.argv[1:]\n"
            "if OUTAGE.exists() and args[:1] == ['lsjson']:\n"
            "    sys.stderr.write('simulated R2 503 on lsjson\\n')\n"
            "    sys.exit(1)\n"
            "if args[:1] == ['copy'] and len(args) > 2 and args[2].endswith(RC):\n"
            "    OUTAGE.write_text('1')\n"
            "    sys.stderr.write('simulated R2 503 on copy\\n')\n"
            "    sys.exit(7)\n"
            "sys.exit(subprocess.call([REAL] + args))\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))

        self.assertNotEqual(res.returncode, 0)
        self.assertIn("rclone copy failed", res.stderr)
        self.assertNotIn("rclone lsjson failed", res.stderr)

    def test_source_mutation_during_phase2_still_finishes_phase4_prune_of_frozen_snap0(self):
        sub = self.root / "phase2_drift"
        sub.mkdir()
        edge = self.make_x86_bucket("phase2_drift/edge", OCT_20, release=2)
        rc = self.make_x86_bucket("phase2_drift/rc", OCT_7, release=1)
        expected_snap0 = tree_snapshot(edge)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        marker = sub / "mutated"
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            f"EDGE = Path({str(edge)!r})\n"
            f"RC = {str(rc)!r}\n"
            f"MARKER = Path({str(marker)!r})\n"
            "args = sys.argv[1:]\n"
            "status = subprocess.call([REAL] + args)\n"
            "if status == 0 and args[:1] == ['copy'] and len(args) > 2 and args[2].endswith(RC) and '--files-from-raw' in args and not MARKER.exists():\n"
            "    fl = args[args.index('--files-from-raw') + 1]\n"
            "    if fl.endswith('index.files'):\n"
            "        MARKER.write_text('1')\n"
            f"        (EDGE / 'lastsync').write_text('{OCT_25}\\n')\n"
            "        (EDGE / 'core/os/x86_64/core.db').write_text('phase2_drift/edge-core-db-3\\n')\n"
            "sys.exit(status)\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))

        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertTrue(marker.exists())
        self.assertNotIn("retrying", res.stderr)
        self.assertEqual(tree_snapshot(rc), expected_snap0)
        self.assertFalse((rc / "core/os/x86_64/core-pkg-1:1.0-1-x86_64.pkg.tar.zst").exists())

    def test_read_bucket_stamp_surfaces_rclone_cat_error_and_handles_binary_lastsync(self):
        sub = self.root / "stamp_err"
        sub.mkdir()
        edge = self.make_x86_bucket("stamp_err/edge", OCT_20, release=2)
        rc = self.make_x86_bucket("stamp_err/rc", OCT_7, release=1)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            "args = sys.argv[1:]\n"
            "if args[:1] == ['cat']:\n"
            "    sys.stderr.write('simulated 403 AccessDenied\\n')\n"
            "    sys.exit(1)\n"
            "sys.exit(subprocess.call([REAL] + args))\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("simulated 403 AccessDenied", res.stderr)

        # Binary garbage in lastsync must produce a clean PromoteError, not UnicodeDecodeError.
        edge2 = self.make_x86_bucket("stamp_err/edge_bin", OCT_20, release=2)
        (edge2 / "lastsync").write_bytes(b"\xff\xfe\x00\n")
        res2 = self.promote(edge2, rc)
        self.assertNotEqual(res2.returncode, 0)
        self.assertNotIn("Traceback", res2.stderr)
        self.assertIn("no readable lastsync", res2.stderr)

    def test_drift_checks_after_freeze_use_files_from_not_full_metadata_scan(self):
        sub = self.root / "scan_count"
        sub.mkdir()
        edge = self.make_x86_bucket("scan_count/edge", OCT_20, release=2)
        rc = self.make_x86_bucket("scan_count/rc", OCT_7, release=1)
        wrap_dir = sub / "bin"
        wrap_dir.mkdir()
        log_file = sub / "lsjson.log"
        real_rclone = shutil.which("rclone")
        wrapper = wrap_dir / "rclone"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import subprocess, sys\n"
            f"REAL = {real_rclone!r}\n"
            f"LOG = Path({str(log_file)!r})\n"
            "args = sys.argv[1:]\n"
            "if args[:1] == ['lsjson'] and '--include' in args:\n"
            "    with LOG.open('a') as fh:\n"
            "        fh.write(' '.join(args) + '\\n')\n"
            "sys.exit(subprocess.call([REAL] + args))\n"
        )
        wrapper.chmod(0o755)

        res = self.promote(edge, rc, env=rclone_env(sub, extra_path=wrap_dir))
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        meta_scans = log_file.read_text().splitlines()
        self.assertEqual(len(meta_scans), 1, f"expected 1 pre_meta scan, got {len(meta_scans)}")


if __name__ == "__main__":
    unittest.main()
