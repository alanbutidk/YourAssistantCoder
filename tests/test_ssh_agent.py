import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import pfps as P
import ssh_agent
from commands import parse_ssh_command
from permissions import issue_token


class Specs(unittest.TestCase):
    def test_parse(self):
        cfg = ssh_agent.parse_spec("root@box:/srv/app", port=2222)
        self.assertEqual(cfg, {"host": "root@box", "path": "/srv/app", "port": 2222})
        self.assertEqual(ssh_agent.parse_spec("u@[::1]:/a")["host"], "u@::1")

    def test_rejects_options_and_missing_path(self):
        for bad in ("-oProxyCommand=x:/a", "box", "box:", "a b:/c"):
            with self.assertRaises(ValueError):
                ssh_agent.parse_spec(bad)

    def test_slash_command(self):
        self.assertEqual(parse_ssh_command("/ssh"), "")
        self.assertEqual(parse_ssh_command("/ssh box:/a"), "box:/a")
        self.assertIsNone(parse_ssh_command("/sshd"))


@unittest.skipIf(os.name == "nt", "needs a POSIX shell to stand in for the server")
class RemoteFiles(unittest.TestCase):
    """The "server" is this machine: scripts run in sh instead of over ssh."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.server, self.local = base / "server", base / "local"
        self.server.mkdir()
        self.local.mkdir()
        original = ssh_agent.Remote._argv
        ssh_agent.Remote._argv = lambda remote, script: ["sh", "-c", script]
        self.addCleanup(setattr, ssh_agent.Remote, "_argv", original)
        self.addCleanup(ssh_agent.set_session, None)
        P.PFPS.RegisterProject("t", str(self.local), role="Owner")
        ssh_agent.set_session({"host": "box", "path": str(self.server)})
        self.pfps = P.PFPS.LoadProject(str(self.local))
        self.token = issue_token("Owner", "s")

    def test_write_and_rollback_on_the_server(self):
        (self.server / "a.txt").write_bytes(b"1\r\n")
        self.pfps.WriteFile(self.token, "a.txt", "2\n")
        self.assertEqual((self.server / "a.txt").read_bytes(), b"2\r\n")
        self.assertFalse((self.local / "a.txt").exists())
        self.pfps.Rollback("a.txt")
        self.assertEqual((self.server / "a.txt").read_bytes(), b"1\r\n")

    def test_shell_hostile_names_are_data(self):
        name = "it's $(touch PWNED).txt"
        self.pfps.CreateFile(self.token, name, "x")
        self.assertEqual(self.pfps.ListFiles(self.token).count(name), 1)
        self.assertFalse((self.server / "PWNED").exists())

    def test_escapes_are_blocked(self):
        (self.server / "out").symlink_to(self.local)
        for bad in ("../x", "/etc/passwd", "out/x"):
            with self.assertRaises(ssh_agent.SandboxViolation):
                self.pfps.WriteFile(self.token, bad, "x")

    def test_shell_runs_in_the_server_folder(self):
        out = self.pfps.make_shell(lambda c: True).run("pwd")
        self.assertEqual(out, str(self.server))

    def test_ssh_off_returns_to_local(self):
        ssh_agent.set_session("off")
        local = P.PFPS.LoadProject(str(self.local))
        self.assertNotIsInstance(local, ssh_agent.RemotePFPS)
        self.assertIn("this machine", local.environment())


if __name__ == "__main__":
    unittest.main()
