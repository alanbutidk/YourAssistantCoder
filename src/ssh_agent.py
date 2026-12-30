"""
YourAssistantCoder (yac) - ssh_agent.py
YAC-SSH-Agent: yac runs here, the agents read, write and run on a server.

The local project folder keeps .YAC (config, memory, history, rollback
snapshots). Only the code and the shell commands live on the server, so the
server needs nothing but sshd and a POSIX shell.
"""

import atexit
import hashlib
import os
import posixpath
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

from pfps import PFPS, SandboxViolation
from shell_exec import ShellExecutor


class SSHError(RuntimeError):
    pass


def parse_spec(spec: str, port: int = None, identity: str = None) -> dict:
    """'[user@]host:/path' (IPv6 as [::1]:/path) to a config dict."""
    spec = str(spec).strip()
    if spec.startswith("["):
        host, sep, path = spec[1:].partition("]:")
    elif "@[" in spec:
        user, _, rest = spec.partition("@[")
        host, sep, path = rest.partition("]:")
        host = f"{user}@{host}"
    else:
        host, sep, path = spec.partition(":")
    if not sep or not host or not path:
        raise ValueError("Use [user@]host:/path/to/project")
    # ssh would read a leading "-" as an option such as -oProxyCommand=...
    if host.startswith("-") or any(c.isspace() for c in host):
        raise ValueError(f"Bad host {host!r}")
    cfg = {"host": host, "path": path}
    if port:
        cfg["port"] = int(port)
    if identity:
        cfg["identity"] = str(Path(identity).expanduser().resolve())
    return cfg


# --- Session override ---------------------------------------------------------

_session = None  # None: use the project's saved setting. "off" or a dict.


def set_session(value):
    global _session
    _session = value


def active_config(project_config: dict):
    cfg = _session if _session is not None else project_config.get("ssh")
    return cfg if isinstance(cfg, dict) else None


# --- Connection ---------------------------------------------------------------

_control_dir = None


def _control_options() -> list:
    """Reuse one connection for all the small file operations. Windows'
    OpenSSH has no ControlMaster."""
    global _control_dir
    if os.name == "nt":
        return []
    if _control_dir is None:
        # Private and short: socket paths are limited to about 100 bytes.
        _control_dir = tempfile.mkdtemp(prefix="yac-", dir="/tmp")
        atexit.register(shutil.rmtree, _control_dir, ignore_errors=True)
    return [
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={_control_dir}/%C",
        "-o", "ControlPersist=60",
    ]


PROBE = """
uname -s; uname -r; uname -m
( . /etc/os-release 2>/dev/null; echo "$PRETTY_NAME"; echo "$BUILD_ID" )
command -v sw_vers >/dev/null 2>&1 && { sw_vers -productVersion; sw_vers -buildVersion; }
true
"""


class Remote:
    def __init__(self, cfg: dict):
        self.host = cfg["host"]
        self.path = cfg["path"]
        self.port = cfg.get("port")
        self.identity = cfg.get("identity")
        self.label = f"{self.host}:{self.path}"
        self._root = None
        self._os = None

    def _argv(self, script: str) -> list:
        # BatchMode: never hang on a password or host key question that the
        # agent loop or the TUI cannot show.
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        argv += _control_options()
        if self.port:
            argv += ["-p", str(self.port)]
        if self.identity:
            argv += ["-i", self.identity]
        # Always sh, whatever the login shell is (fish, csh, ...).
        return argv + ["--", self.host, f"sh -c {shlex.quote(script)}"]

    def run(self, script: str, data: bytes = None, timeout: int = 60):
        try:
            r = subprocess.run(
                self._argv(script),
                input=data if data is not None else b"",
                capture_output=True,
                timeout=timeout,
            )
        except FileNotFoundError:
            raise SSHError("No 'ssh' command found. Install the OpenSSH client.")
        except subprocess.TimeoutExpired:
            raise SSHError(f"Timed out after {timeout}s on {self.host}")
        if r.returncode == 255:  # ssh itself failed, not the remote command
            raise SSHError(
                f"SSH to {self.host} failed: {r.stderr.decode(errors='replace').strip()}\n"
                f"Key login must work without prompts. Try once by hand: ssh {self.host}"
            )
        return r

    @property
    def root(self) -> str:
        """The project folder on the server, with symlinks resolved."""
        if self._root is None:
            path = self.path
            if path == "~" or path.startswith("~/"):
                path = path[2:] or "."  # ssh already starts in $HOME
            r = self.run(f"cd -- {shlex.quote(path)} && pwd -P")
            if r.returncode != 0:
                raise SSHError(f"No folder {self.path!r} on {self.host}")
            self._root = r.stdout.decode().rstrip("\n")
        return self._root

    @property
    def os_line(self) -> str:
        if self._os is None:
            out = self.run(PROBE).stdout.decode(errors="replace").split("\n")
            out += [""] * 8
            system, kernel, machine, pretty, build_id, mac_ver, mac_build = out[:7]
            if system == "Darwin":
                name = f"macOS {mac_ver} (build {mac_build})"
            else:
                extra = f", build {build_id}" if build_id else ""
                name = f"{pretty or system} (kernel {kernel}{extra})"
            self._os = f"{name}, {machine}, shell: /bin/sh"
        return self._os


class _RemoteParent:
    def __init__(self, remote: Remote, rel: str):
        self.remote, self.rel = remote, rel

    def mkdir(self, parents=True, exist_ok=True):
        target = shlex.quote(self.rel or ".")
        r = self.remote.run(f"cd {shlex.quote(self.remote.root)} && mkdir -p -- {target}")
        if r.returncode != 0:
            raise OSError(r.stderr.decode(errors="replace").strip())


class RemotePath:
    """The few pathlib methods PFPS uses, for a file on the server."""

    def __init__(self, remote: Remote, rel: str, kind: str):
        self.remote, self.rel, self.kind = remote, rel, kind
        self.parent = _RemoteParent(remote, posixpath.dirname(rel))

    def exists(self) -> bool:
        return self.kind != "none"

    def is_dir(self) -> bool:
        return self.kind == "dir"

    def script(self, body: str) -> str:
        return f"cd {shlex.quote(self.remote.root)} || exit 1\np={shlex.quote('./' + self.rel)}\n{body}"

    def unlink(self):
        r = self.remote.run(self.script('rm -- "$p"'))
        if r.returncode != 0:
            raise OSError(r.stderr.decode(errors="replace").strip())

    def __str__(self):
        return f"{self.remote.label}/{self.rel}"


class RemoteShellExecutor(ShellExecutor):
    def __init__(self, project_root: str, remote: Remote, confirm_callback=None):
        super().__init__(project_root, confirm_callback)
        self.remote = remote
        self.where = remote.label

    def _execute(self, cmd: str):
        # timeout(1), where present, also stops the process on the server.
        inner = shlex.quote(cmd)
        r = self.remote.run(
            f"cd {shlex.quote(self.remote.root)} || exit 1\n"
            f"if command -v timeout >/dev/null 2>&1; then exec timeout 60 sh -c {inner}; "
            f"else exec sh -c {inner}; fi",
            timeout=75,
        )
        return (
            r.stdout.decode(errors="replace"),
            r.stderr.decode(errors="replace"),
            r.returncode,
        )


class RemotePFPS(PFPS):
    MAX_LISTING = 1_000_000

    def __init__(self, project_root: str, cfg: dict):
        super().__init__(project_root)
        self.remote = Remote(cfg)
        # Separate snapshots per server folder, so a rollback can never write
        # a local file's contents to the server or the other way round.
        key = hashlib.sha256(
            f"{cfg['host']}:{cfg.get('port', '')}:{cfg['path']}".encode()
        ).hexdigest()[:12]
        base = self.pfps_dir / "remote" / key
        self.chunks_dir = base / "ReadableChunks"
        self.tracked_dir = base / "tracked"
        self.chunks_dir.mkdir(parents=True, exist_ok=True)
        self.tracked_dir.mkdir(parents=True, exist_ok=True)

    # --- Where things are ----------------------------------------------------

    def describe_root(self) -> str:
        return f"{self.remote.root} on {self.remote.host} (over SSH)"

    def environment(self) -> str:
        return (
            f"Files and shell commands are on the remote server {self.remote.host}: "
            f"{self.remote.os_line}"
        )

    def make_shell(self, confirm_callback=None):
        return RemoteShellExecutor(str(self.root), self.remote, confirm_callback)

    # --- Files ---------------------------------------------------------------

    def SandboxPath(self, path: str) -> RemotePath:
        rel = posixpath.normpath(str(path).replace("\\", "/"))
        if posixpath.isabs(rel):
            rel = posixpath.relpath(rel, self.remote.root)
        if rel == ".." or rel.startswith("../"):
            raise SandboxViolation(f"[SANDBOX] Escape attempt blocked: {path!r}")
        if rel != "." and self._is_ignored(rel):
            raise SandboxViolation(f"[SANDBOX] Access to ignored path: {path!r}")
        # One round trip: refuse symlinks that lead out, and learn the type.
        r = self.remote.run(
            f"cd {shlex.quote(self.remote.root)} || exit 1\n"
            f"p={shlex.quote('./' + rel)}\n"
            f"root={shlex.quote(self.remote.root.rstrip('/'))}\n"
            '[ -L "$p" ] && exit 4\n'
            'd=$(dirname "$p")\n'
            'while [ ! -d "$d" ]; do d=$(dirname "$d"); done\n'
            '( cd "$d" && case "$(pwd -P)/" in "$root"/*) ;; *) exit 4 ;; esac ) || exit 4\n'
            'if [ -d "$p" ]; then echo dir; elif [ -e "$p" ]; then echo file; else echo none; fi'
        )
        if r.returncode == 4:
            raise SandboxViolation(f"[SANDBOX] Symlink or outside the project: {path!r}")
        if r.returncode != 0:
            raise SSHError(r.stderr.decode(errors="replace").strip())
        return RemotePath(self.remote, rel, r.stdout.decode().strip())

    def _read_exact(self, path: RemotePath) -> str:
        r = self.remote.run(path.script('cat -- "$p"'))
        if r.returncode != 0:
            raise FileNotFoundError(r.stderr.decode(errors="replace").strip())
        return r.stdout.decode("utf-8", errors="replace")

    def _write_exact(self, path: RemotePath, text: str):
        data = text.encode("utf-8")
        # Write beside the file and rename, so a dropped connection cannot
        # leave half a file. cp -p first keeps the file's mode.
        r = self.remote.run(
            path.script(
                't="$p.yac-tmp.$$"\n'
                'if [ -e "$p" ]; then cp -p -- "$p" "$t" || exit 1; fi\n'
                'cat > "$t" || exit 1\n'
                f'[ "$(wc -c < "$t")" -eq {len(data)} ] || {{ rm -f -- "$t"; exit 1; }}\n'
                'mv -f -- "$t" "$p"'
            ),
            data=data,
        )
        if r.returncode != 0:
            raise OSError(f"Remote write failed: {r.stderr.decode(errors='replace').strip()}")

    def _start_watchdog(self, filename: str, token):
        pass  # there is no local file to watch

    def ReadChunk(self, token, filename: str, chunk_key: str = "CHUNK_1") -> str:
        self.BuildVarFile(filename)  # the server's copy may have changed
        return super().ReadChunk(token, filename, chunk_key)

    def WriteChunk(self, token, filename: str, chunk_key: str, new_content: str):
        self.BuildVarFile(filename)
        return super().WriteChunk(token, filename, chunk_key, new_content)

    def ListFiles(self, token, subpath: str = ".") -> list:
        self._validate_token(token, "list_files", "*")
        top = self.SandboxPath(subpath)
        r = self.remote.run(
            top.script(
                'find "$p" \\( -name .git -o -name node_modules -o -name __pycache__ '
                "-o -name .YAC \\) -prune -o -type f -print0 | "
                f"head -c {self.MAX_LISTING}"
            )
        )
        names = r.stdout.decode("utf-8", errors="replace").split("\0")[:-1]
        rels = (posixpath.normpath(n) for n in names)
        return sorted(n for n in rels if not self._is_ignored(n))
