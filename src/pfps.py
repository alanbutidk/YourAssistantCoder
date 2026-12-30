"""
YourAssistantCoder (yac) - pfps.py
Python File Protection System.
Sandbox, chunking, git-like tracking, write locks.
"""

import fnmatch
import hashlib
import io
import json
import os
import re
import time
import threading
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional

from permissions import AllowToken, issue_token
from notify import (
    notify_contention,
    notify_agent_resumed,
    notify_suspicious_chain,
    notify_dirty_session,
)


# --- Exceptions -------------------------------------------------------------


class SandboxViolation(Exception):
    pass


class PermissionError_(Exception):
    pass


class TokenExpired(Exception):
    pass


class TokenInvalid(Exception):
    pass


class LockConflict(Exception):
    pass


# --- Lock States ------------------------------------------------------------


class LockState:
    Free = "free"
    AgentHolds = "agent"
    UserHolds = "user"
    Contention = "contention"


# --- Delta record ------------------------------------------------------------


@dataclass
class Delta:
    op: str  # INSERT | DELETE | CREATE | REMOVE
    session: str
    timestamp: str
    at_line: Optional[int] = None
    content: Optional[str] = None
    lines: Optional[int] = None
    snapshot: Optional[str] = None
    chunk_ref: Optional[str] = None
    full: bool = False  # snapshot is the whole file as it was before this op


# --- PFPS Core ---------------------------------------------------------------


class PFPS:
    MAX_CHUNKS = 5
    MAX_SESSION_OPS = 200

    # Suspicious op chains to watch for (per file)
    SUSPICIOUS_CHAINS = [
        ["READ", "DELETE", "CREATE"],  # delete + recreate
        ["WRITE", "WRITE", "WRITE"],  # runaway rewrite
        ["CREATE", "DELETE"],  # probe
    ]

    def __init__(self, project_root: str):
        self.root = Path(project_root).resolve()
        self.yac_dir = self.root / ".YAC"
        self.pfps_dir = self.yac_dir / ".PFPS"
        self.skills_dir = self.yac_dir / ".SKILLS"
        self.chunks_dir = self.pfps_dir / "ReadableChunks"
        self.tracked_dir = self.pfps_dir / "tracked"
        self.ams_dir = self.pfps_dir / "ams"
        self.hist_dir = self.yac_dir / ".AI_HIST"
        self.mem_dir = self.yac_dir / ".AI_MEM"

        for d in [
            self.pfps_dir,
            self.chunks_dir,
            self.tracked_dir,
            self.ams_dir,
            self.skills_dir,
            self.hist_dir,
            self.mem_dir,
        ]:
            d.mkdir(parents=True, exist_ok=True)

        self.sandbox_json = self.pfps_dir / "sandbox.json"
        self.config: dict = {}

        self._locks: dict[str, dict] = {}  # filename -> lock info
        self._op_chains: dict[str, list] = {}  # filename -> recent ops
        self._session_op_count: int = 0
        self._session_id: str = ""
        self._sleep_events: dict[str, threading.Event] = {}
        self._watchers: dict[str, any] = {}
        self._var_lock = threading.RLock()

    # --- Registration --------------------------------------------------------

    @classmethod
    def RegisterProject(
        cls,
        name: str,
        root: str,
        role: str = "Editor",
        allow_print: bool = False,
        track_files: list = None,
        ignore: list = None,
        files_scope: list = None,
    ) -> "PFPS":
        instance = cls(root)
        config = {
            "name": name,
            "root": str(instance.root),
            "role": role,
            "allow_print": allow_print,
            "track_files": track_files or ["*.py", "*.js", "*.ts", "*.md", "*.*"],
            "ignore": ignore or ["__pycache__", ".env", ".git", "node_modules"],
            "files_scope": files_scope or [],
            "registered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        instance.config = config
        with open(instance.sandbox_json, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)

        # Copy every bundled skill into the project's .YAC/.SKILLS dir
        instance._install_bundled_skills()

        # Write a yac.bat/yac.sh launcher into the project root and make
        # sure it's gitignored, so `git push` never ships it by accident.
        instance._install_launcher_script()

        # Take initial HEAD snapshot of all tracked files
        instance._snapshot_all()
        return instance

    def _install_bundled_skills(self):
        """Copy every bundled skill in src/SKILLS/*.md into this project's
        .YAC/.SKILLS folder, so every new project starts with the full set
        of skills available locally (and editable per-project from there).

        Previously this only copied DEFAULT.md, which meant every other
        bundled skill (CODE_STYLE.md, etc.) silently never made it into
        new projects even though DefaultSkillContent() globs and loads
        every *.md file it finds. Copy the whole set, and never clobber
        a file the user has already edited in the project.
        """
        import shutil

        bundled_dir = Path(__file__).resolve().parent / "SKILLS"
        if not bundled_dir.is_dir():
            return

        for bundled_skill in sorted(bundled_dir.glob("*.md")):
            target_skill = self.skills_dir / bundled_skill.name
            try:
                if target_skill.exists():
                    # Don't overwrite a skill the user may have customized
                    # for this project.
                    continue
                shutil.copyfile(bundled_skill, target_skill)
            except OSError:
                pass

    LAUNCHER_PLACEHOLDER = "REPLACE_WITH_ME_FILE_PLACEHOLDER"

    def _install_launcher_script(self):
        """Write a yac.bat (Windows) or yac.sh (Linux/Mac) into the project
        root, so the project can be driven with `./yac ...` / `yac.bat ...`
        without remembering where the real yac lives.

        Two source templates exist for each OS: one for running yac.py
        under a plain python interpreter (yac.[ext]), and one for a
        frozen/compiled yac executable (yac_for_executable.[ext]). Both
        contain the literal text REPLACE_WITH_ME_FILE_PLACEHOLDER, which
        gets swapped for the real path before the file is copied in.

        If yac is running frozen (PyInstaller: sys.frozen, or Nuitka:
        __main__.__compiled__), the executable template is used and the
        placeholder is replaced with sys.executable. Otherwise the plain
        template is used and the placeholder is replaced with the path to
        yac.py, invoked via the system python.

        Either way the file that lands in the project is always named
        yac.bat / yac.sh, never yac_for_executable.*, so callers only ever
        need to know one name.
        """
        import sys
        import stat

        # __compiled__ is a Nuitka-injected attribute on whichever module
        # was actually compiled as the entry point (yac.py), not on every
        # module in the program. Checking globals() here would check
        # pfps.py's own namespace, which never gets it. Check __main__
        # instead, since that's yac.py at runtime either way.
        main_module = sys.modules.get("__main__")
        is_nuitka_compiled = bool(getattr(main_module, "__compiled__", False))

        # PyInstaller sets sys.frozen; Nuitka deliberately does not, so
        # this only ever catches the PyInstaller case.
        is_pyinstaller_frozen = bool(getattr(sys, "frozen", False))

        is_frozen = is_pyinstaller_frozen or is_nuitka_compiled
        is_windows = os.name == "nt"

        ext = ".bat" if is_windows else ".sh"
        template_name = ("yac_for_executable" if is_frozen else "yac") + ext
        template_path = Path(__file__).resolve().parent / template_name
        if not template_path.exists():
            return

        if is_frozen:
            replacement = sys.executable
        else:
            # __file__ here would resolve to pfps.py itself, not the CLI
            # entry point. What we actually want is the path to yac.py,
            # which always lives next to this file.
            replacement = str(Path(__file__).resolve().parent / "yac.py")
        target_path = self.root / ("yac" + ext)

        if target_path.exists():
            # Don't clobber a launcher the user may have customized.
            self._ensure_gitignored(target_path.name)
            return

        try:
            template_text = template_path.read_text(encoding="utf-8")
            script_text = template_text.replace(self.LAUNCHER_PLACEHOLDER, replacement)
            target_path.write_text(script_text, encoding="utf-8")
            if not is_windows:
                current = os.stat(target_path).st_mode
                os.chmod(
                    target_path, current | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                )
        except OSError:
            return

        self._ensure_gitignored(target_path.name)

    def _ensure_gitignored(self, entry: str):
        """Make sure `entry` (e.g. yac.bat or yac.sh) is listed in this
        project's .gitignore, so it never gets pushed. Creates the file
        if it doesn't exist yet, appends to it with a marker comment if
        it does, and does nothing if the entry is already present."""
        gitignore_path = self.root / ".gitignore"
        marker = f"{entry}  # added by yac init: do not push the launcher script"

        try:
            if not gitignore_path.exists():
                gitignore_path.write_text(marker + "\n", encoding="utf-8")
                return

            existing = gitignore_path.read_text(encoding="utf-8")
            for raw_line in existing.splitlines():
                # An entry counts as already present whether it was added
                # by us before (with the trailing comment) or added by
                # the user themselves as a bare pattern.
                pattern = raw_line.split("#", 1)[0].strip()
                if pattern == entry:
                    return

            separator = "" if existing.endswith("\n") or not existing else "\n"
            with open(gitignore_path, "a", encoding="utf-8") as f:
                f.write(f"{separator}{marker}\n")
        except OSError:
            pass

    # --- Where commands run (RemotePFPS in ssh_agent.py overrides these) -------

    def describe_root(self) -> str:
        return str(self.root)

    def environment(self) -> str:
        from osinfo import local_os

        return f"Files and shell commands are on this machine: {local_os()}"

    def make_shell(self, confirm_callback=None):
        from shell_exec import ShellExecutor

        return ShellExecutor(str(self.root), confirm_callback)

    @classmethod
    def LoadProject(cls, root: str) -> "PFPS":
        # Check before constructing: PFPS.__init__ creates the .YAC folders,
        # and a failed load must not leave them behind in a random directory.
        if not (Path(root).resolve() / ".YAC" / ".PFPS" / "sandbox.json").exists():
            raise FileNotFoundError(
                f"No PFPS project found at {root}. Run 'yac init' first."
            )
        instance = cls(root)
        with open(instance.sandbox_json, encoding="utf-8") as f:
            instance.config = json.load(f)

        import ssh_agent

        remote = ssh_agent.active_config(instance.config)
        if remote:
            config = instance.config
            instance = ssh_agent.RemotePFPS(root, remote)
            instance.config = config

        # Check for dirty session
        instance._check_dirty_session()
        return instance

    # --- Session -------------------------------------------------------------

    def start_session(self, session_id: str):
        self._session_id = session_id
        self._session_op_count = 0
        self._op_chains.clear()
        # Mark session as active (dirty until WorkingStop commits it)
        session_file = self.ams_dir / "active_session.json"
        with open(session_file, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "session_id": session_id,
                    "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "clean": False,
                },
                f,
            )

    def commit_session(self):
        """Called by WorkingStop - marks session as cleanly finished."""
        session_file = self.ams_dir / "active_session.json"
        if session_file.exists():
            with open(session_file, encoding="utf-8") as f:
                data = json.load(f)
            data["clean"] = True
            data["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            with open(session_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)

    def _check_dirty_session(self):
        session_file = self.ams_dir / "active_session.json"
        if session_file.exists():
            with open(session_file, encoding="utf-8") as f:
                data = json.load(f)
            if not data.get("clean", True):
                notify_dirty_session(data.get("session_id", "unknown"))

    def _increment_ops(self, token: AllowToken) -> bool:
        """Returns False if op limit exceeded."""
        from notify import notify_op_limit

        self._session_op_count += 1
        if self._session_op_count >= self.MAX_SESSION_OPS:
            notify_op_limit(self._session_id, self.MAX_SESSION_OPS)
            return False
        return True

    # --- Path safety ---------------------------------------------------------

    def SandboxPath(self, path: str) -> Path:
        """Resolve path and ensure it stays inside the sandbox."""
        resolved = (self.root / path).resolve()
        # Symlink check
        try:
            real = resolved.resolve(strict=False)
        except Exception:
            real = resolved
        if not real.is_relative_to(self.root):
            raise SandboxViolation(
                f"[SANDBOX] Escape attempt blocked: {path!r} resolves outside sandbox"
            )
        # Only block explicitly ignored paths, never block normal files
        rel = str(resolved.relative_to(self.root))
        if self._is_ignored(rel):
            raise SandboxViolation(f"[SANDBOX] Access to ignored path: {path!r}")
        return resolved

    def _is_ignored(self, rel: str) -> bool:
        """True for yac's own .YAC folder (never reachable by the agent) and for
        anything matching the project's `ignore` list.

        Entries match whole path components, not substrings. The old substring
        test made ".git" hide .gitignore and .github, and ".env" hide any file
        with "environment" in its name. Dotted entries still cover their usual
        variants (.env.local, prod.env, .git.bak)."""
        parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
        if ".YAC" in parts:
            return True
        joined = "/".join(parts)
        for ig in self.config.get("ignore", []):
            entry = str(ig).replace("\\", "/").strip("/")
            if not entry:
                continue
            if "/" in entry:
                if joined == entry or joined.startswith(entry + "/"):
                    return True
                continue
            dotted = entry.startswith(".") and len(entry) > 1
            for part in parts:
                if part == entry or fnmatch.fnmatch(part, entry):
                    return True
                if dotted and (part.startswith(entry + ".") or part.endswith(entry)):
                    return True
        return False

    def AMSLocation(self, subdir: str = ".ams") -> Path:
        return self.pfps_dir / subdir

    def DefaultSkillContent(self) -> str:
        """Return the project's default skill text (.YAC/.SKILLS/DEFAULT.md),
        falling back to the bundled src/SKILLS/DEFAULT.md if the project
        copy is missing for any reason (e.g. project created before this
        feature existed)."""
        project_skill = list(self.skills_dir.glob("*.md"))

        if project_skill and all(skill.exists() for skill in project_skill):
            return "\n\n".join(
                skill.read_text(encoding="utf-8") for skill in project_skill
            )

        bundled_skill = Path(__file__).resolve().parent / "SKILLS" / "DEFAULT.md"
        if bundled_skill.exists():
            return bundled_skill.read_text(encoding="utf-8")

        return ""

    # --- AI history (.YAC/.AI_HIST) -------------------------------------------
    #
    # Automatic, append-only record of what happened each session: the
    # prompt, a short summary of what the agent did, and when. This is not
    # for the agent to curate - it is a plain log written by run_agent()
    # itself so a later session can be told "here is what we were doing".

    HIST_FILE = "sessions.log"
    MAX_HIST_SESSIONS_IN_CONTEXT = 8

    def _hist_path(self) -> Path:
        return self.hist_dir / self.HIST_FILE

    def AppendHistory(self, session_id: str, prompt: str, summary: str):
        """Append one session's record to .AI_HIST/sessions.log."""
        entry = {
            "session": session_id,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "prompt": prompt,
            "summary": summary,
        }
        try:
            with open(self._hist_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    def RecentHistory(self, limit: int = None) -> list:
        """Return the most recent history entries, oldest first, as dicts."""
        limit = limit or self.MAX_HIST_SESSIONS_IN_CONTEXT
        path = self._hist_path()
        if not path.exists():
            return []
        entries = []
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return []
        return entries[-limit:]

    def RecentHistoryText(self, limit: int = None) -> str:
        """Render recent history as readable text for the system prompt."""
        entries = self.RecentHistory(limit)
        if not entries:
            return ""
        lines = []
        for e in entries:
            lines.append(
                f"[{e.get('timestamp', '?')}] session {e.get('session', '?')}\n"
                f"  asked: {e.get('prompt', '')}\n"
                f"  did:   {e.get('summary', '')}"
            )
        return "\n".join(lines)

    # --- AI memory (.YAC/.AI_MEM) ---------------------------------------------
    #
    # Agent-curated notes, distinct from history. The agent writes here only
    # when it decides something is worth remembering long-term (or the user
    # asks it to remember something), and reads it back at the start of
    # every session. One flat file per project for now.

    MEM_FILE = "memory.md"

    def _mem_path(self) -> Path:
        return self.mem_dir / self.MEM_FILE

    def ReadMemory(self) -> str:
        path = self._mem_path()
        if not path.exists():
            return ""
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def WriteMemory(self, content: str):
        """Overwrite the memory file entirely. The agent is expected to
        read-then-write (via ReadMemory + AppendMemory, or by composing
        the full new content itself) rather than blindly clobber notes."""
        try:
            self._mem_path().write_text(content, encoding="utf-8")
        except OSError:
            pass

    def AppendMemory(self, note: str):
        """Add one note to memory.md with a timestamp heading."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
        entry = f"\n## {stamp}\n{note.strip()}\n"
        try:
            with open(self._mem_path(), "a", encoding="utf-8") as f:
                f.write(entry)
        except OSError:
            pass

    # --- Token validation ----------------------------------------------------

    def _validate_token(self, token: AllowToken, tool: str, filename: str):
        if token.expired:
            from notify import notify_token_expired

            notify_token_expired(token.role, token.session_id)
            raise TokenExpired(f"Token expired for role {token.role!r}")
        if not token.valid:
            raise TokenInvalid("Token has been revoked")
        if not token.can_use_tool(tool):
            raise PermissionError_(
                f"[DENIED] Token level {token.level!r} cannot use {tool!r}"
            )
        if filename != "*" and not token.can_touch_file(filename):
            raise PermissionError_(
                f"[DENIED] Token scope does not include {filename!r}"
            )

    # --- Chunking ------------------------------------------------------------

    def _compute_chunks(self, filepath: Path) -> list[tuple[str, str]]:
        """Split file into up to 5 even chunks. Returns list of (range_label, content)."""
        # newline=None gives the same universal newlines a text-mode read did.
        lines = io.StringIO(self._read_exact(filepath), newline=None).readlines()

        total = len(lines)
        if total == 0:
            return [("lines 0-0", "")]

        chunk_size = max(1, total // self.MAX_CHUNKS)
        remainder = total % self.MAX_CHUNKS
        chunks = []

        start = 0
        for i in range(self.MAX_CHUNKS):
            extra = 1 if i == self.MAX_CHUNKS - 1 else 0
            end = start + chunk_size + (remainder if extra else 0)
            end = min(end, total)
            if start >= total:
                break
            label = f"lines {start + 1}-{end}"
            content = "".join(lines[start:end])
            chunks.append((label, content))
            start = end

        return chunks

    def _var_path(self, filename: str) -> Path:
        """Where a file's chunk (.var) file lives."""
        return self.chunks_dir / f"_{self._safe_name(filename)}.var"

    def _rel_name(self, filename: str) -> str:
        """One spelling per file: "./a.py", "a.py", "x/../a.py" and the
        absolute path all become "a.py"."""
        root = str(self.root)
        full = os.path.normpath(os.path.join(root, filename.replace("\\", "/")))
        return os.path.relpath(full, root).replace(os.sep, "/")

    def _safe_name(self, filename: str) -> str:
        """Flatten a path into one file name without collisions. Turning "/"
        into "_" made a/b.py and a_b.py share history, so rolling one back
        could restore the other's contents."""
        return self._rel_name(filename).replace("%", "%25").replace("/", "%2F")

    @staticmethod
    def _read_exact(path: Path) -> str:
        """Read a file without newline translation, so snapshots restore
        byte-for-byte (CRLF stays CRLF)."""
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
            return f.read()

    @staticmethod
    def _write_exact(path: Path, text: str):
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    @staticmethod
    def _match_newlines(text: str, reference: Optional[str]) -> str:
        """Give `text` the line endings of the file it is going into: CRLF if
        most of `reference` is CRLF, LF if it is LF, the platform's for a new
        file. Text mode did this implicitly and wrongly (LF files became CRLF
        on Windows, CRLF files became LF elsewhere)."""
        text = text.replace("\r\n", "\n")
        if reference:
            if reference.count("\r\n") * 2 > reference.count("\n"):
                return text.replace("\n", "\r\n")
            return text
        if reference is None and os.linesep != "\n":
            return text.replace("\n", os.linesep)
        return text

    def BuildVarFile(self, filename: str):
        """Create/refresh the .var file for a tracked file."""
        with self._var_lock:
            return self._build_var_file(filename)

    def _build_var_file(self, filename: str):
        filepath = self.SandboxPath(filename)
        chunks = self._compute_chunks(filepath)
        var_path = self._var_path(filename)

        lines = [
            f"# YAC ReadableChunks - {filename}\n",
            f"# Generated: {time.strftime('%Y-%m-%dT%H:%M:%S')}\n\n",
        ]
        for i, (label, content) in enumerate(chunks, 1):
            # Use json.dumps for safe embedding: it produces a Python-literal-
            # compatible double-quoted string, escaping newlines, tabs,
            # backslashes, quotes, and control characters. The previous
            # hand-rolled escaping (backslash/quote only) left raw newlines
            # inside a single-line string literal, which made the generated
            # .var file a SyntaxError for virtually any real multi-line
            # chunk - breaking exec() in ReadChunkVar and, with it, every
            # read_chunk/write_chunk tool call.
            # A JSON array is also a valid Python literal, so the file stays
            # readable, but ReadChunkVar parses it as JSON and never exec()s it.
            lines.append(f"CHUNK_{i} = {json.dumps([label, content])}\n")

        with open(var_path, "w", encoding="utf-8") as f:
            f.writelines(lines)

        return var_path

    _CHUNK_LINE = re.compile(r"^(CHUNK_\d+) = (.*)$")

    @classmethod
    def _parse_var_source(cls, source: str) -> dict:
        result = {}
        for line in source.split("\n"):
            m = cls._CHUNK_LINE.match(line)
            if not m:
                continue
            raw = m.group(2).strip()
            if raw.startswith("(") and raw.endswith(")"):
                raw = "[" + raw[1:-1] + "]"  # older files wrote a tuple
            label, content = json.loads(raw)
            result[m.group(1)] = (label, content)
        return result

    def ReadChunkVar(self, filename: str) -> dict[str, tuple]:
        """Load chunk vars for a file into a dict: {'CHUNK_1': (label, content), ...}

        The .var file is plain data and is parsed as JSON. It used to be
        exec()'d, which meant anything able to write into .YAC (including the
        agent, before .YAC was off limits) could run code on the next read, and
        it turned emoji and other non-BMP characters into lone surrogates."""
        var_path = self._var_path(filename)
        if not var_path.exists():
            self.BuildVarFile(filename)

        for attempt in (1, 2):
            with self._var_lock:
                with open(var_path, encoding="utf-8") as f:
                    source = f.read()
            try:
                parsed = self._parse_var_source(source)
                break
            except (ValueError, TypeError):
                if attempt == 2:
                    raise
                self.BuildVarFile(filename)  # damaged or hand-edited: regenerate

        result = {}
        for i in range(1, self.MAX_CHUNKS + 1):
            key = f"CHUNK_{i}"
            if key in parsed:
                result[key] = parsed[key]
        return result

    # --- Git-like tracking ---------------------------------------------------

    def _file_hash(self, filepath: Path) -> str:
        try:
            data = self._read_exact(filepath)
        except FileNotFoundError:
            return "0" * 64
        return hashlib.sha256(data.encode("utf-8")).hexdigest()[:16]

    def _file_track_dir(self, filename: str) -> Path:
        rel = self._rel_name(filename)
        d = self.tracked_dir / self._safe_name(filename)
        # Keep history recorded under the old "_" naming, unless that name
        # belongs to a real file of its own.
        legacy_name = rel.replace("/", "_")
        legacy = self.tracked_dir / legacy_name
        if (
            not d.exists()
            and legacy != d
            and legacy.is_dir()
            and not (self.root / legacy_name).exists()
        ):
            legacy.rename(d)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _iter_files(self, top: Path):
        """Every non-ignored file under `top`, as Paths in sorted order.
        Ignored folders are pruned instead of walked, so a huge node_modules
        or .git no longer costs a full traversal on every call."""
        found = []
        for cur, dirs, files in os.walk(top):
            rel_dir = os.path.relpath(cur, self.root)
            dirs[:] = [d for d in dirs if not self._is_ignored(os.path.join(rel_dir, d))]
            for name in files:
                if not self._is_ignored(os.path.join(rel_dir, name)):
                    found.append(Path(cur) / name)
        return sorted(found)

    def _snapshot_all(self):
        patterns = self.config.get("track_files", ["*"])
        for f in self._iter_files(self.root):
            rel = str(f.relative_to(self.root))
            track_all = "*" in patterns
            if track_all or any(fnmatch.fnmatch(f.name, p) for p in patterns):
                self._write_head(rel, f)

    def _write_head(self, filename: str, filepath: Path):
        track_dir = self._file_track_dir(filename)
        head_path = track_dir / "HEAD"
        h = self._file_hash(filepath)
        with open(head_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "hash": h,
                    "last_session": self._session_id,
                    "last_op": "SNAPSHOT",
                    "last_modified": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "clean": True,
                },
                f,
                indent=2,
            )

    def _record_delta(self, filename: str, delta: Delta):
        # Team agents run in threads: without the lock two of them could pick
        # the same delta number and one snapshot was lost.
        with self._var_lock:
            self._write_delta(filename, delta)

    def _write_delta(self, filename: str, delta: Delta):
        track_dir = self._file_track_dir(filename)
        deltas_dir = track_dir / "deltas"
        deltas_dir.mkdir(exist_ok=True)
        existing = [int(p.stem) for p in deltas_dir.glob("*.delta") if p.stem.isdigit()]
        index = (max(existing) if existing else 0) + 1
        delta_path = deltas_dir / f"{index:04d}.delta"
        with open(delta_path, "w", encoding="utf-8") as f:
            json.dump(asdict(delta), f, indent=2)

        # Update HEAD
        head_path = track_dir / "HEAD"
        filepath = self.SandboxPath(filename)
        h = self._file_hash(filepath)
        with open(head_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "hash": h,
                    "last_session": self._session_id,
                    "last_op": delta.op,
                    "last_modified": delta.timestamp,
                    "clean": False,
                },
                f,
                indent=2,
            )

        # Append to history log
        history = track_dir / "history.log"
        with open(history, "a", encoding="utf-8") as f:
            f.write(f"[{delta.timestamp}] {delta.op:8s} session={self._session_id}\n")

    # --- Op chain monitor ----------------------------------------------------

    def _record_op(self, filename: str, op: str) -> bool:
        """
        Track op sequence per file. Returns False if suspicious chain detected.
        """
        chain = self._op_chains.setdefault(filename, [])
        chain.append(op)
        if len(chain) > 6:
            chain.pop(0)

        for pattern in self.SUSPICIOUS_CHAINS:
            plen = len(pattern)
            if chain[-plen:] == pattern:
                notify_suspicious_chain(filename, chain[-plen:])
                return False  # Caller should prompt user to terminate
        return True

    # --- Write lock + watchdog -----------------------------------------------

    def _lock_path(self, filename: str) -> Path:
        return self._file_track_dir(filename) / "write.lock"

    def _acquire_lock(self, filename: str, holder: str, token: AllowToken):
        lock_p = self._lock_path(filename)
        if lock_p.exists():
            with open(lock_p, encoding="utf-8") as f:
                existing = json.load(f)
            if existing["held_by"] == LockState.UserHolds:
                raise LockConflict(f"User holds write lock on {filename}")
        with open(lock_p, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "held_by": holder,
                    "session": token.session_id,
                    "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "file": filename,
                },
                f,
            )

    def _release_lock(self, filename: str):
        lock_p = self._lock_path(filename)
        if lock_p.exists():
            lock_p.unlink()

    def _start_watchdog(self, filename: str, token: AllowToken):
        """Watch for user editing the file while agent holds lock."""
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler

            filepath = self.SandboxPath(filename)

            class Handler(FileSystemEventHandler):
                def __init__(inner_self):
                    inner_self.sleep_start = None

                def on_modified(inner_self, event):
                    if Path(event.src_path).resolve() == filepath.resolve():
                        lock_p = self._lock_path(filename)
                        if lock_p.exists():
                            with open(lock_p, encoding="utf-8") as f:
                                lock_data = json.load(f)
                            if lock_data["held_by"] == LockState.AgentHolds:
                                # User started editing - sleep agent
                                inner_self.sleep_start = time.time()
                                with open(lock_p, "w", encoding="utf-8") as f:
                                    json.dump(
                                        {**lock_data, "held_by": LockState.UserHolds}, f
                                    )
                                notify_contention(filename)
                                ev = self._sleep_events.get(filename)
                                if ev:
                                    ev.clear()

                def on_closed(inner_self, event):
                    if Path(event.src_path).resolve() == filepath.resolve():
                        lock_p = self._lock_path(filename)
                        if lock_p.exists():
                            with open(lock_p, encoding="utf-8") as f:
                                lock_data = json.load(f)
                            if lock_data["held_by"] == LockState.UserHolds:
                                # User done - wake agent
                                sleep_duration = time.time() - (
                                    inner_self.sleep_start or time.time()
                                )
                                token.extend(sleep_duration)
                                with open(lock_p, "w", encoding="utf-8") as f:
                                    json.dump(
                                        {**lock_data, "held_by": LockState.AgentHolds},
                                        f,
                                    )
                                # Recompute chunks since user may have edited
                                self.BuildVarFile(filename)
                                notify_agent_resumed(filename)
                                ev = self._sleep_events.get(filename)
                                if ev:
                                    ev.set()

            observer = Observer()
            observer.schedule(Handler(), str(filepath.parent), recursive=False)
            observer.start()
            self._watchers[filename] = observer
            self._sleep_events[filename] = threading.Event()
            self._sleep_events[filename].set()  # start as "awake"
        except ImportError:
            pass  # watchdog not installed, skip file watching

    def _stop_watchdog(self, filename: str):
        obs = self._watchers.pop(filename, None)
        if obs:
            obs.stop()
            obs.join()
        self._sleep_events.pop(filename, None)

    def _wait_if_sleeping(self, filename: str):
        ev = self._sleep_events.get(filename)
        if ev and not ev.is_set():
            ev.wait()  # block until user releases file

    # --- File operations -----------------------------------------------------

    def ReadChunk(
        self, token: AllowToken, filename: str, chunk_key: str = "CHUNK_1"
    ) -> str:
        self._validate_token(token, "read_chunk", filename)
        if not self._increment_ops(token):
            raise RuntimeError("Session op limit reached")
        self._wait_if_sleeping(filename)
        self._record_op(filename, "READ")

        # Auto-build var file if missing
        if not self._var_path(filename).exists():
            self.BuildVarFile(filename)

        chunks = self.ReadChunkVar(filename)
        if chunk_key not in chunks:
            available = list(chunks.keys())
            raise KeyError(
                f"Chunk {chunk_key!r} not found in {filename}. Available: {available}"
            )

        self._record_delta(
            filename,
            Delta(
                op="READ",
                session=self._session_id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                chunk_ref=chunk_key,
            ),
        )
        label, content = chunks[chunk_key]
        return f"[{label}]\n{content}"

    def WriteChunk(
        self, token: AllowToken, filename: str, chunk_key: str, new_content: str
    ):
        self._validate_token(token, "write_chunk", filename)
        if not self._increment_ops(token):
            raise RuntimeError("Session op limit reached")
        self._wait_if_sleeping(filename)

        filepath = self.SandboxPath(filename)
        self._acquire_lock(filename, LockState.AgentHolds, token)
        self._start_watchdog(filename, token)

        try:
            chunks = self.ReadChunkVar(filename)
            if chunk_key not in chunks:
                raise KeyError(f"Chunk {chunk_key!r} not found")

            label, old_content = chunks[chunk_key]
            # Parse line range from label e.g. "lines 1-60"
            parts = label.replace("lines ", "").split("-")
            start_line = int(parts[0]) - 1
            end_line = int(parts[1])

            # Rollback restores whole files, so the snapshot must be the whole
            # file. It used to be just the old chunk, which made `yac rollback`
            # replace the entire file with that one chunk.
            before = self._read_exact(filepath)
            # Split only on real newlines, like _compute_chunks does.
            # str.splitlines() also splits on form feeds and U+2028, which
            # shifted the line range and corrupted the file.
            all_lines = io.StringIO(before, newline="").readlines()

            new_text = self._match_newlines(new_content, before)
            # Don't glue the chunk's last line onto the line that follows.
            if new_text and end_line < len(all_lines):
                if not new_text.endswith(("\n", "\r")):
                    new_text += self._match_newlines("\n", before)
            new_lines = io.StringIO(new_text, newline="").readlines()
            all_lines[start_line:end_line] = new_lines

            self._write_exact(filepath, "".join(all_lines))

            # Rebuild var file
            self.BuildVarFile(filename)

            ok = self._record_op(filename, "WRITE")
            self._record_delta(
                filename,
                Delta(
                    op="WRITE",
                    session=self._session_id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                    at_line=start_line + 1,
                    chunk_ref=chunk_key,
                    snapshot=before,
                    full=True,
                ),
            )
            return ok  # False = suspicious chain detected
        finally:
            self._release_lock(filename)
            self._stop_watchdog(filename)

    def AppendChunk(self, token: AllowToken, filename: str, content: str):
        self._validate_token(token, "append_chunk", filename)
        if not self._increment_ops(token):
            raise RuntimeError("Session op limit reached")
        self._wait_if_sleeping(filename)

        filepath = self.SandboxPath(filename)
        self._acquire_lock(filename, LockState.AgentHolds, token)

        try:
            before = self._read_exact(filepath)
            before_lines = before.count("\n") + (
                0 if not before or before.endswith("\n") else 1
            )
            self._write_exact(filepath, before + self._match_newlines(content, before))

            self.BuildVarFile(filename)
            ok = self._record_op(filename, "WRITE")
            self._record_delta(
                filename,
                Delta(
                    op="INSERT",
                    session=self._session_id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                    at_line=before_lines + 1,
                    content=content,
                    snapshot=before,
                    full=True,
                ),
            )
            return ok
        finally:
            self._release_lock(filename)

    def CreateFile(self, token: AllowToken, filename: str, content: str = ""):
        self._validate_token(token, "create_file", filename)
        if not self._increment_ops(token):
            raise RuntimeError("Session op limit reached")

        filepath = self.SandboxPath(filename)
        if filepath.exists():
            raise FileExistsError(f"{filename} already exists")

        filepath.parent.mkdir(parents=True, exist_ok=True)
        self._write_exact(filepath, self._match_newlines(content, None))

        self.BuildVarFile(filename)
        ok = self._record_op(filename, "CREATE")
        self._record_delta(
            filename,
            Delta(
                op="CREATE",
                session=self._session_id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                content=content,
                full=True,
            ),
        )
        return ok

    def WriteFile(self, token: AllowToken, filename: str, content: str):
        """Replace (or create) a whole file: the agent's write_file tool.

        write_file used to open the file itself in agent.py, which skipped the
        token check (a Viewer project could still write), the file scope, the
        op limit and the snapshot, so `yac rollback` could not undo it."""
        self._validate_token(token, "write_file", filename)
        if not self._increment_ops(token):
            raise RuntimeError("Session op limit reached")
        self._wait_if_sleeping(filename)

        filepath = self.SandboxPath(filename)
        if filepath.is_dir():
            raise IsADirectoryError(f"{filename} is a directory")

        existed = filepath.exists()
        before = self._read_exact(filepath) if existed else None

        # Keep the file's own line endings. Opening in text mode converted
        # every LF file to CRLF on Windows and CRLF files to LF elsewhere,
        # turning a small edit into a whole-file diff.
        text = self._match_newlines(content, before)

        filepath.parent.mkdir(parents=True, exist_ok=True)
        self._write_exact(filepath, text)
        self.BuildVarFile(filename)
        # Feed the suspicious-chain monitor like the chunk tools do. False
        # makes AMS.UseTool ask the user whether to terminate the agent.
        ok = self._record_op(filename, "WRITE" if existed else "CREATE")
        self._record_delta(
            filename,
            Delta(
                op="WRITE" if existed else "CREATE",
                session=self._session_id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                snapshot=before,
                full=True,
            ),
        )
        return ok

    def DeleteFile(self, token: AllowToken, chunk_key: str, filename: str):
        """chunk_key is passed for AMS logging context (which chunk was last read)."""
        self._validate_token(token, "delete_file", filename)
        if not self._increment_ops(token):
            raise RuntimeError("Session op limit reached")
        self._wait_if_sleeping(filename)

        filepath = self.SandboxPath(filename)
        if not filepath.exists():
            raise FileNotFoundError(f"{filename} does not exist")

        # Snapshot before delete for rollback
        snapshot = self._read_exact(filepath)

        filepath.unlink()

        # Remove var file
        var_path = self._var_path(filename)
        if var_path.exists():
            var_path.unlink()

        ok = self._record_op(filename, "DELETE")
        self._record_delta(
            filename,
            Delta(
                op="DELETE",
                session=self._session_id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                chunk_ref=chunk_key,
                snapshot=snapshot,
                full=True,
            ),
        )
        return ok

    def ListFiles(self, token: AllowToken, subpath: str = ".") -> list[str]:
        self._validate_token(token, "list_files", "*")
        dirpath = self.SandboxPath(subpath)
        result = []
        track = self.config.get("track_files", ["*.py"])

        for f in self._iter_files(dirpath):
            rel = str(f.relative_to(self.root))
            result.append(rel)
            # Auto-build var file so agent can read chunks immediately. Skip
            # it when the existing one is newer than the file: this runs at the
            # start of every agent, and rebuilding every file each time is slow.
            if any(fnmatch.fnmatch(f.name, p) for p in track):
                try:
                    var = self._var_path(rel)
                    if var.exists() and var.stat().st_mtime >= f.stat().st_mtime:
                        continue
                    self.BuildVarFile(rel)
                except Exception:
                    pass
        return result

    # --- Rollback ------------------------------------------------------------

    def Rollback(self, filename: str, to_session: str = None):
        """
        Roll back a file to before a given session touched it.
        If to_session is None, rolls back the last change. Each call undoes one
        change: the delta it used is retired, so calling it again steps back
        further instead of re-applying the same snapshot.
        """
        track_dir = self._file_track_dir(filename)
        deltas_dir = track_dir / "deltas"
        deltas = sorted(deltas_dir.glob("*.delta"))

        if not deltas:
            raise ValueError(f"No deltas recorded for {filename}")

        for delta_path in reversed(deltas):
            with open(delta_path, encoding="utf-8") as f:
                d = json.load(f)
            if d["op"] == "READ":
                continue
            if to_session and d["session"] != to_session:
                continue

            filepath = self.SandboxPath(filename)
            snapshot = d.get("snapshot")
            exact = bool(d.get("full"))

            if d["op"] == "CREATE" and snapshot is None:
                # The change created the file, so undoing it removes it.
                if filepath.exists():
                    filepath.unlink()
                var = self._var_path(filename)
                if var.exists():
                    var.unlink()
            elif snapshot is not None and (exact or d["op"] == "DELETE"):
                filepath.parent.mkdir(parents=True, exist_ok=True)
                if not exact:
                    snapshot = self._match_newlines(snapshot, None)
                self._write_exact(filepath, snapshot)
                self.BuildVarFile(filename)
            else:
                # Written by an older yac that stored only the touched chunk;
                # restoring it would overwrite the whole file with that chunk.
                raise ValueError(
                    f"Cannot roll back {filename}: the last change "
                    f"({d['op']}) was recorded without a full-file snapshot."
                )

            delta_path.rename(str(delta_path) + ".rolled")
            return True

        raise ValueError(f"No change to roll back for {filename}")

