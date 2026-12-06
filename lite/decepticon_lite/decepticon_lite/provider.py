"""Local sandbox provider — run the harness on the host, no Docker.

Implements the sandbox daemon's HTTP route surface entirely in-process,
so ``SandboxDaemonClient`` (the transport-agnostic layer every agent
tool consumes) works unchanged against plain host subprocesses:

* ``/execute``              — subprocess.run, merged stdout+stderr
* ``/execute_tmux``         — same execution + per-session log;
                              auto-backgrounds at the daemon's
                              AUTO_BACKGROUND_SECONDS like the real
                              TmuxSessionManager
* ``/start_background``     — background subprocess + BackgroundJobTracker
* ``/poll_completion``      — job status for the session
* ``/kill_session``         — terminate the session's running job
* ``/upload_files``         — write bytes under the workspace root
* ``/download_files``       — read bytes back (base64)
* ``/read_session_log_diff``,
  ``/reset_session_log_offset``,
  ``/session_log_path``     — per-session log bookkeeping

Shell selection via ``DECEPTICON_LITE_SHELL``: ``cmd`` (default),
``powershell``, ``bash``. Workspace root via ``DECEPTICON_LITE_WORKSPACE``
(default ``~/.decepticon-lite/workspace``).
"""

from __future__ import annotations

import base64
import os
import subprocess
import threading
import time
from pathlib import Path

from decepticon.backends.daemon_client import (
    SandboxDaemonClient,
    SandboxError,
    _mirror_key,
    _normalize_workspace,
)
from decepticon_sandbox.kernel import (
    AUTO_BACKGROUND_SECONDS,
    BackgroundJob,
    MAX_OUTPUT_CHARS,
)

_WORKSPACE_DEFAULT = "~/.decepticon-lite/workspace"
_SESSIONS_SUBDIR = "sessions"


class _Response:
    """Minimal shim matching the ``.json()`` contract of an httpx Response."""

    def __init__(self, data: dict) -> None:
        self._data = data

    def json(self) -> dict:
        return self._data


class _JobState:
    """Bookkeeping for one background subprocess."""

    def __init__(self, command: str, session: str, key: str, workspace_path: str) -> None:
        self.command = command
        self.session = session
        self.key = key
        self.workspace_path = workspace_path
        self.proc: subprocess.Popen | None = None
        self.output = ""
        self.exit_code: int | None = None
        self.finished = threading.Event()
        self.started_at = time.time()
        self.killed = False


class LocalDaemon:
    """In-process emulation of the sandbox daemon routes."""

    def __init__(
        self,
        workspace_root: str | os.PathLike | None = None,
        shell: str = "cmd",
        default_timeout: float = 120.0,
    ) -> None:
        self.root = Path(workspace_root or os.path.expanduser(_WORKSPACE_DEFAULT)).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.sessions_dir = self.root / _SESSIONS_SUBDIR
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.shell = shell.strip().lower()
        self.default_timeout = default_timeout
        self._lock = threading.RLock()
        self._logs: dict[str, str] = {}
        self._offsets: dict[str, int] = {}
        self._jobs: dict[str, _JobState] = {}  # mirror_key -> state

    # ── helpers ───────────────────────────────────────────────────────────
    def _session_dir(self, session: str, workspace_path: str | None) -> Path:
        slug = _mirror_key(session, workspace_path).replace(":", "_")
        d = self.sessions_dir / slug
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _log_key(self, session: str, workspace_path: str | None) -> str:
        return _mirror_key(session, workspace_path)

    def _append_log(self, log_key: str, text: str) -> None:
        with self._lock:
            self._logs[log_key] = self._logs.get(log_key, "") + text

    def _read_log(self, log_key: str) -> str:
        with self._lock:
            return self._logs.get(log_key, "")

    def _log_to_disk(self, session: str, workspace_path: str | None) -> str:
        d = self._session_dir(session, workspace_path)
        p = d / "session.log"
        p.write_text(self._read_log(self._log_key(session, workspace_path)), encoding="utf-8", errors="replace")
        return str(p)

    def _shell_command(self, command: str) -> list[str] | str:
        if self.shell == "powershell":
            return [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                command,
            ]
        if self.shell == "bash":
            return ["bash", "-lc", command]
        # cmd (Windows default): shell=True uses COMSPEC
        return command

    def _run_capture(self, command: str, timeout: float | None, cwd: Path):
        merged = ""
        exit_code = None
        truncated = False
        try:
            proc = subprocess.run(
                self._shell_command(command),
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                timeout=timeout,
                shell=self.shell == "cmd",
            )
            merged = proc.stdout or ""
            exit_code = proc.returncode
        except subprocess.TimeoutExpired as exc:
            merged = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            merged += (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            merged += f"\n[timeout after {timeout}s]"
            exit_code = 124
        if len(merged) > MAX_OUTPUT_CHARS:
            merged = merged[:MAX_OUTPUT_CHARS]
            truncated = True
        return merged, exit_code, truncated

    def _start_job(self, command: str, session: str, workspace_path: str | None) -> _JobState:
        key = _mirror_key(session, workspace_path)
        ws = _normalize_workspace(workspace_path)
        state = _JobState(command, session, key, ws)
        log_key = self._log_key(session, workspace_path)
        initial_markers = len(self._read_log(log_key))

        def _run() -> None:
            try:
                proc = subprocess.Popen(
                    self._shell_command(command),
                    cwd=str(self.root),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    shell=self.shell == "cmd",
                )
                state.proc = proc
                out, _ = proc.communicate()
                state.output = out or ""
                state.exit_code = proc.returncode
            except Exception as exc:  # noqa: BLE001 - background job must never crash the daemon
                state.output = f"[background job failed: {exc}]"
                state.exit_code = 1
            if len(state.output) > MAX_OUTPUT_CHARS:
                state.output = state.output[:MAX_OUTPUT_CHARS]
            self._append_log(log_key, state.output)
            state.finished.set()

        t = threading.Thread(target=_run, daemon=True, name=f"lite-bg-{session}")
        self._jobs[key] = state
        t.start()
        self.tracker_register(state, initial_markers)
        return state

    def tracker_register(self, state: _JobState, initial_markers: int) -> None:
        self._tracker.register(
            session=state.session,
            command=state.command,
            initial_markers=initial_markers,
            key=state.key,
            workspace_path=state.workspace_path,
        )

    # ── route implementations ────────────────────────────────────────────
    def handle_execute(self, payload: dict) -> dict:
        timeout = payload.get("timeout") or self.default_timeout
        output, exit_code, truncated = self._run_capture(
            payload.get("command", ""), float(timeout), self.root
        )
        return {"output": output, "exit_code": exit_code, "truncated": truncated}

    def handle_execute_tmux(self, payload: dict) -> dict:
        command = payload.get("command", "")
        session = payload.get("session", "main")
        workspace_path = payload.get("workspace_path")
        log_key = self._log_key(session, workspace_path)
        timeout = payload.get("timeout") or self.default_timeout

        # Auto-background contract: long commands move to a background job
        # at AUTO_BACKGROUND_SECONDS, mirroring the real daemon.
        wait = min(float(timeout), float(AUTO_BACKGROUND_SECONDS))
        deadline = time.time() + wait
        state = self._start_job(command, session, workspace_path)
        state.finished.wait(max(0.1, deadline - time.time()))
        if state.finished.is_set():
            output = f"[done exit={state.exit_code}] {state.output}" if command else ""
        else:
            output = (
                f"[command continues in background (session '{session}'); "
                "poll_completion will report completion]"
            )
        self._append_log(log_key, output)
        return {"output": output}

    def handle_start_background(self, payload: dict) -> dict:
        self._start_job(
            payload.get("command", ""),
            payload.get("session", "main"),
            payload.get("workspace_path"),
        )
        return {}

    def handle_poll_completion(self, payload: dict) -> dict:
        session = payload.get("session", "main")
        workspace_path = payload.get("workspace_path")
        key = _mirror_key(session, workspace_path)
        state = self._jobs.get(key)
        if state is None:
            return {"job": None}
        status = "completed" if state.finished.is_set() else "running"
        job = BackgroundJob(
            session=session,
            key=key,
            command=state.command,
            initial_markers=0,
            started_at=state.started_at,
            workspace_path=state.workspace_path,
            status=status,
            exit_code=state.exit_code,
            completed_at=time.time() if state.finished.is_set() else None,
            consumed=False,
        )
        if state.finished.is_set():
            self._tracker.mark_complete(
                session=session, exit_code=state.exit_code if state.exit_code is not None else -1, key=key
            )
            del self._jobs[key]
        return {"job": {
            "session": job.session,
            "key": job.key,
            "command": job.command,
            "initial_markers": job.initial_markers,
            "started_at": job.started_at,
            "workspace_path": job.workspace_path,
            "status": job.status,
            "exit_code": job.exit_code,
            "completed_at": job.completed_at,
            "consumed": job.consumed,
        }}

    def handle_kill_session(self, payload: dict) -> dict:
        session = payload.get("session", "main")
        workspace_path = payload.get("workspace_path")
        key = _mirror_key(session, workspace_path)
        state = self._jobs.get(key)
        if state is not None and state.proc is not None and state.proc.poll() is None:
            state.killed = True
            state.proc.terminate()
        self._jobs.pop(key, None)
        return {}

    def handle_read_session_log_diff(self, payload: dict) -> dict:
        session = payload.get("session", "main")
        workspace_path = payload.get("workspace_path")
        log_key = self._log_key(session, workspace_path)
        with self._lock:
            log = self._logs.get(log_key, "")
            offset = self._offsets.get(log_key, 0)
            diff = log[offset:]
            self._offsets[log_key] = len(log)
        return {"diff": diff}

    def handle_reset_session_log_offset(self, payload: dict) -> dict:
        log_key = self._log_key(payload.get("session", "main"), payload.get("workspace_path"))
        with self._lock:
            self._offsets[log_key] = len(self._logs.get(log_key, ""))
        return {}

    def handle_session_log_path(self, payload: dict) -> dict:
        p = self._log_to_disk(payload.get("session", "main"), payload.get("workspace_path"))
        return {"path": p}

    def handle_upload_files(self, payload: dict) -> dict:
        out = []
        for item in payload.get("files", []):
            rel = item["path"]
            dest = (self.root / rel.lstrip("/")).resolve()
            if self.root not in dest.parents and dest != self.root:
                out.append({"path": rel, "error": "path escapes the workspace root"})
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(base64.b64decode(item["data_b64"]))
                out.append({"path": rel, "error": None})
            except OSError as exc:
                out.append({"path": rel, "error": str(exc)})
        return {"files": out}

    def handle_download_files(self, payload: dict) -> dict:
        out = []
        for rel in payload.get("paths", []):
            p = (self.root / rel.lstrip("/")).resolve()
            if self.root not in p.parents and p != self.root:
                out.append({"path": rel, "data_b64": None, "error": "path escapes the workspace root"})
                continue
            try:
                data = p.read_bytes()
                out.append({"path": rel, "data_b64": base64.b64encode(data).decode("ascii"), "error": None})
            except OSError as exc:
                out.append({"path": rel, "data_b64": None, "error": str(exc)})
        return {"files": out}

    def set_tracker(self, tracker) -> None:
        """Receive the SandboxDaemonClient-owned BackgroundJobTracker."""
        self._tracker = tracker


_ROUTES = {
    "/execute": "handle_execute",
    "/execute_tmux": "handle_execute_tmux",
    "/start_background": "handle_start_background",
    "/poll_completion": "handle_poll_completion",
    "/kill_session": "handle_kill_session",
    "/read_session_log_diff": "handle_read_session_log_diff",
    "/reset_session_log_offset": "handle_reset_session_log_offset",
    "/session_log_path": "handle_session_log_path",
    "/upload_files": "handle_upload_files",
    "/download_files": "handle_download_files",
}


class LocalSandbox(SandboxDaemonClient):
    """SandboxDaemonClient whose transport is the in-process LocalDaemon."""

    def __init__(
        self,
        *,
        workspace_root: str | os.PathLike | None = None,
        shell: str = "cmd",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self._daemon = LocalDaemon(
            workspace_root=workspace_root, shell=shell, default_timeout=timeout
        )
        self._daemon.set_tracker(self._jobs)

    @property
    def id(self) -> str:  # noqa: D102 - BaseSandbox contract
        return f"local:{self._daemon.root}"

    def close(self) -> None:  # noqa: D102 - BaseSandbox contract
        return None

    def _request(self, method: str, path: str, **kwargs):
        handler = _ROUTES.get(path)
        if handler is None:
            raise SandboxError(f"local sandbox: unknown route {path!r}")
        payload = kwargs.get("json") or {}
        return _Response(getattr(self._daemon, handler)(payload))


def build_local_sandbox(run_config: dict | None = None) -> LocalSandbox:
    """Entry-point factory: ``(run_config) -> sandbox backend``."""
    cfg = run_config or {}
    shell = cfg.get("shell") or os.getenv("DECEPTICON_LITE_SHELL", "cmd")
    root = cfg.get("workspace_root") or os.getenv("DECEPTICON_LITE_WORKSPACE")
    timeout = float(cfg.get("timeout") or os.getenv("DECEPTICON_LITE_DEFAULT_TIMEOUT", "120"))
    return LocalSandbox(workspace_root=root, shell=shell, timeout=timeout)
