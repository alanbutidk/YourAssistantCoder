import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

import pfps as P
from commands import parse_git_command
from permissions import issue_token
from shell_exec import ShellExecutor


class PFPSFixes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pfps = P.PFPS(str(self.root))
        self.pfps.config = {"role": "Owner", "ignore": []}
        self.token = issue_token("Owner", "s")
        patcher = mock.patch.object(P, "notify_suspicious_chain")
        patcher.start()
        self.addCleanup(patcher.stop)

    def put(self, name, text):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_similar_paths_keep_separate_history(self):
        nested = self.put("a/b.py", "nested\n")
        flat = self.put("a_b.py", "flat\n")
        self.pfps.WriteFile(self.token, "a/b.py", "n2\n")
        self.pfps.WriteFile(self.token, "a_b.py", "f2\n")
        self.pfps.Rollback("a/b.py")
        self.assertEqual(nested.read_text(), "nested\n")
        self.assertEqual(flat.read_text(), "f2\n")

    def test_rollback_accepts_another_spelling_of_the_path(self):
        path = self.put("x.py", "1\n")
        self.pfps.WriteFile(self.token, "x.py", "2\n")
        self.pfps.Rollback("./x.py")
        self.assertEqual(path.read_text(), "1\n")

    def test_old_history_folder_is_migrated(self):
        path = self.put("a/b.py", "1\n")
        self.pfps.WriteFile(self.token, "a/b.py", "2\n")
        (self.pfps.tracked_dir / "a%2Fb.py").rename(self.pfps.tracked_dir / "a_b.py")
        self.pfps.Rollback("a/b.py")
        self.assertEqual(path.read_text(), "1\n")

    def test_write_chunk_does_not_glue_lines(self):
        path = self.put("f.py", "".join(f"l{i}\n" for i in range(10)))
        self.pfps.WriteChunk(self.token, "f.py", "CHUNK_1", "NEW")
        self.assertTrue(path.read_text().startswith("NEW\nl2\n"))

    def test_write_chunk_with_form_feed_is_lossless(self):
        text = "a\n\x0c\nb\nc\nd\ne\nf\ng\nh\ni\n"
        path = self.put("g.py", text)
        chunk = self.pfps.ReadChunkVar("g.py")["CHUNK_5"][1]
        self.pfps.WriteChunk(self.token, "g.py", "CHUNK_5", chunk)
        self.assertEqual(path.read_bytes().decode(), text)

    def test_parallel_deltas_are_all_kept(self):
        self.put("r.py", "x\n")

        def work():
            for _ in range(25):
                self.pfps._record_delta("r.py", P.Delta("READ", "s", "t"))

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        deltas = self.pfps._file_track_dir("r.py") / "deltas"
        self.assertEqual(len(list(deltas.glob("*.delta"))), 100)


class OtherFixes(unittest.TestCase):
    def test_gitpush_without_space_is_not_a_command(self):
        self.assertIsNone(parse_git_command("/gitpush"))
        self.assertEqual(parse_git_command("/git push"), "git push")

    @unittest.skipIf(os.name == "nt", "uses printf")
    def test_shell_output_that_is_not_utf8(self):
        out = ShellExecutor(".", lambda c: True).run("printf '\\377ok'")
        self.assertIn("ok", out)

    def test_frozen_launcher_runs_the_binary_directly(self):
        text = (SRC / "yac_for_executable.sh").read_text()
        self.assertNotIn("python3 \"REPLACE", text)

    def test_cli_errors_exit_non_zero(self):
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(
                [sys.executable, str(SRC / "yac.py"), "log", "--path", d],
                capture_output=True,
                cwd=d,
            )
        self.assertEqual(r.returncode, 1)


if __name__ == "__main__":
    unittest.main()
