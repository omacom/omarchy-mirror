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

    def test_every_pass_lists_the_bucket_instead_of_no_traverse(self):
        result = self.upload(failing_step="never")

        self.assertEqual(result.returncode, 0, result.stderr)
        for line in self.lines():
            self.assertIn("--fast-list", line)
            self.assertNotIn("--no-traverse", line)


if __name__ == "__main__":
    unittest.main()
