import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


UPLOAD = Path(__file__).resolve().parents[1] / "bin/omarchy-mirror-upload"


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.log = self.root / "rclone.log"
        (self.root / "bin").mkdir()
        (self.root / "stage").mkdir()
        (self.root / "stage/lastsync").write_text("1792185002\n")

    def test_refuses_a_stage_without_a_snapshot(self):
        # A stage rsync did not finish has no lastsync: publishing it would
        # upload a partial tree and prune R2 against it.
        (self.root / "stage/lastsync").unlink()

        result = self.upload(failing_step="never")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lastsync", result.stderr)
        self.assertFalse(self.log.exists())

    def upload(self, failing_step):
        # rclone stand-in: record each call, and fail the one that publishes
        # the databases when asked to.
        rclone = self.root / "bin/rclone"
        rclone.write_text(
            "#!/bin/bash\n"
            f'echo "$1 $*" >> "{self.log}"\n'
            f'[[ "$*" == *"{failing_step}"* ]] && exit 1\n'
            "exit 0\n"
        )
        rclone.chmod(0o755)
        return subprocess.run(
            [str(UPLOAD), "--stage", f"{self.root}/stage/", "--r2", "omarchy:target"],
            capture_output=True,
            text=True,
            env={"PATH": f"{self.root}/bin:/usr/bin:/bin"},
        )

    def calls(self):
        return [line.split()[0] for line in self.log.read_text().splitlines()]

    def lines(self):
        return self.log.read_text().splitlines()

    def test_runs_every_step(self):
        result = self.upload(failing_step="never")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["copy", "copy", "copy", "copy", "sync"])

    def test_the_stamps_go_up_alone_after_the_databases(self):
        # A client or a downstream mirror reads lastsync to learn which
        # snapshot is served, so it must never arrive before the databases.
        result = self.upload(failing_step="never")

        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.lines()
        databases = [i for i, line in enumerate(lines) if "--include **/*.db*" in line]
        stamps = [i for i, line in enumerate(lines) if "--include /lastsync" in line]
        self.assertEqual(len(databases), 1)
        self.assertEqual(len(stamps), 1)
        self.assertLess(databases[0], stamps[0])
        self.assertNotIn("lastsync", lines[databases[0]])
        self.assertNotIn("lastupdate", lines[databases[0]])
        self.assertNotIn(".db", lines[stamps[0]])
        # Both stamps go up in that call, and the copies before it leave
        # them out: by excluding them, or by including only other files.
        self.assertIn("--include /lastupdate", lines[stamps[0]])
        for line in lines[:databases[0]]:
            if "--include" in line:
                self.assertNotIn("lastsync", line)
                self.assertNotIn("lastupdate", line)
            else:
                self.assertIn("--exclude /lastsync", line)
                self.assertIn("--exclude /lastupdate", line)

    def test_a_failed_database_upload_stops_before_the_stamps(self):
        result = self.upload(failing_step="--include **/*.db*")

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), ["copy", "copy", "copy"])
        self.assertFalse(any("--include /lastsync" in line for line in self.lines()))

    def test_bulk_passes_list_the_bucket_instead_of_no_traverse(self):
        result = self.upload(failing_step="never")

        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.lines()
        for idx in (0, 1, 4):
            self.assertIn("--fast-list", lines[idx])
            self.assertNotIn("--no-traverse", lines[idx])
            self.assertIn("--s3-no-head", lines[idx])
            self.assertIn("--s3-no-check-bucket", lines[idx])

    def test_metadata_and_stamp_passes_skip_full_bucket_listing(self):
        result = self.upload(failing_step="never")

        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.lines()
        db_line, stamp_line = lines[2], lines[3]
        for line in (db_line, stamp_line):
            self.assertIn("--no-traverse", line)
            self.assertNotIn("--fast-list", line)
            self.assertIn("--checksum", line)
            self.assertIn("--s3-no-head", line)
            self.assertIn("--s3-no-check-bucket", line)
        self.assertIn("--max-depth 1", stamp_line)

    def test_sig_pass_excludes_database_and_files_signatures(self):
        result = self.upload(failing_step="never")

        self.assertEqual(result.returncode, 0, result.stderr)
        sig_line = self.lines()[1]
        db_exclude = sig_line.index("--exclude **/*.db*")
        files_exclude = sig_line.index("--exclude **/*.files*")
        sig_include = sig_line.index("--include **/*.sig")
        self.assertLess(db_exclude, sig_include)
        self.assertLess(files_exclude, sig_include)


@unittest.skipUnless(shutil.which("rclone"), "needs rclone")
class UploadWithRcloneTest(unittest.TestCase):
    """The uploader against real rclone over local directories."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.stage = self.root / "stage"
        self.dest = self.root / "dest"
        self.stage.mkdir()
        self.dest.mkdir()

    def write(self, base, rel, text, mtime=1797443700):
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (mtime, mtime))

    def test_uploads_packages_sigs_dbs_stamps_and_prunes_obsolete(self):
        repo = "core/os/x86_64"
        # Existing destination state: obsolete package, stale .sig, old db/stamp
        # pinned to the same size and mtime as the new stage files to verify
        # checksum-based replacement on metadata and signatures.
        self.write(self.dest, f"{repo}/old-1-1-x86_64.pkg.tar.zst", "old-pkg")
        self.write(self.dest, f"{repo}/glibc-2.43-1-x86_64.pkg.tar.zst", "pkg-bytes")
        self.write(self.dest, f"{repo}/glibc-2.43-1-x86_64.pkg.tar.zst.sig", "old-sig")
        self.write(self.dest, f"{repo}/core.db", "old-db")
        self.write(self.dest, "lastsync", "1700000000\n")

        self.write(self.stage, f"{repo}/glibc-2.43-1-x86_64.pkg.tar.zst", "pkg-bytes")
        self.write(self.stage, f"{repo}/glibc-2.43-1-x86_64.pkg.tar.zst.sig", "new-sig")
        self.write(self.stage, f"{repo}/bash-5.3-1-x86_64.pkg.tar.zst", "bash-bytes")
        self.write(self.stage, f"{repo}/core.db", "new-db")
        self.write(self.stage, "lastsync", "1797443771\n")
        self.write(self.stage, "lastupdate", "1797443700\n")

        result = subprocess.run(
            [str(UPLOAD), "--stage", f"{self.stage}/", "--r2", str(self.dest)],
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.dest / f"{repo}/old-1-1-x86_64.pkg.tar.zst").exists())
        self.assertEqual((self.dest / f"{repo}/bash-5.3-1-x86_64.pkg.tar.zst").read_text(), "bash-bytes")
        self.assertEqual((self.dest / f"{repo}/glibc-2.43-1-x86_64.pkg.tar.zst.sig").read_text(), "new-sig")
        self.assertEqual((self.dest / f"{repo}/core.db").read_text(), "new-db")
        self.assertEqual((self.dest / "lastsync").read_text(), "1797443771\n")
        self.assertEqual((self.dest / "lastupdate").read_text(), "1797443700\n")


if __name__ == "__main__":
    unittest.main()
