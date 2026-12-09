"""macOS 原生 Seatbelt 物理沙箱执行器与进程组确定性回收引擎（独立零耦合实现）。

核心理念（Capability by Construction）：
- 默认所有命令跑在 macOS Seatbelt `workspace-write + network=off` 强隔离下：
  1. 只能写当前工作区与会话专属临时目录，`.git/` 目录在沙箱层强制只读（防止篡改 git hooks/历史）；
  2. `$HOME` 隐私根（`.ssh`/`.aws`/`.gnupg`/Keychain/浏览器配置）与 `.env*`/私钥在内核层禁止读写；
  3. 禁止 AppleEvents / LaunchServices IPC 代理逃逸与全部网络访问（`deny network*`）；
  4. 自动发现并前置工作区 `.venv/bin`、`venv/bin`、`node_modules/.bin`。
- 因此常规本地编译、pytest、ruff、脚本执行默认 **0 审批打断**；
- 只有请求 `network=True`、越界或命中高危破坏性命令（如 `git push`、`rm -rf`）才触发精确审批。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import platform
import re
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from v3.types import RiskTier

HOST_HOME_PRIVATE_SUBPATHS = (
    ".aws",
    ".claude",
    ".codex",
    ".config",
    ".docker",
    ".gnupg",
    ".kube",
    ".ssh",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Arc",
)

IPC_DENY_CLAUSES = (
    "(deny appleevent-send)",
    "(deny lsopen)",
    '(deny mach-lookup (global-name "com.apple.coreservices.appleevents"))',
    '(deny mach-lookup (global-name "com.apple.coreservices.launchservicesd"))',
    '(deny mach-lookup (global-name "com.apple.CoreServices.coreservicesd"))',
    '(deny mach-lookup (global-name "com.apple.coreservices.quarantine-resolver"))',
    '(deny mach-lookup (global-name "com.apple.lsd.open"))',
)

SECRET_REGEX_CLAUSES = (
    r'(deny file-read* (regex #"(^|/)\.env(\.[^/]*)?$"))',
    r'(deny file-write* (regex #"(^|/)\.env(\.[^/]*)?$"))',
    r'(deny file-read* (regex #"(^|/)[^/]*\.(pem|key|p12|pfx)$"))',
    r'(deny file-write* (regex #"(^|/)[^/]*\.(pem|key|p12|pfx)$"))',
)

_DESTRUCTIVE_COMMAND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsudo\b"), "uses privilege escalation (sudo)"),
    (re.compile(r"\bgit\s+push\b"), "pushes commits to a remote repository"),
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "discards working tree changes via git reset --hard"),
    (re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f"), "permanently deletes untracked files"),
    (
        re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f\s+(/|~|\.\.)"),
        "recursive delete outside workspace",
    ),
    (re.compile(r"\blaunchctl\b|\bosascript\b"), "invokes macOS host control service"),
)


@dataclass(frozen=True, slots=True)
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    confined_by_seatbelt: bool
    duration_ms: float

    def format_for_model(self, *, max_chars: int = 24_000) -> str:
        badge = "seatbelt" if self.confined_by_seatbelt else "unconfined"
        status = "TIMED_OUT" if self.timed_out else f"exit={self.exit_code}"
        parts = [f"[{status} · {badge} · {self.duration_ms:.0f}ms]"]
        combined = self.stdout
        if self.stderr:
            combined = (
                f"{combined}\n[stderr]\n{self.stderr}" if combined else f"[stderr]\n{self.stderr}"
            )
        combined = combined.strip()
        if not combined:
            parts.append("(no output)")
        elif len(combined) > max_chars:
            head = max_chars // 2
            tail = max_chars - head
            omitted = len(combined) - max_chars
            parts.append(
                f"{combined[:head]}\n... [{omitted} chars omitted] ...\n{combined[-tail:]}"
            )
        else:
            parts.append(combined)
        return "\n".join(parts)


def _escape_sbpl(path: str) -> str:
    if any(ch in path for ch in ("\x00", "\n", "\r", '"', "\\")):
        raise ValueError(f"unsafe path for Seatbelt profile: {path!r}")
    return path


class SeatbeltSandbox:
    """macOS Seatbelt 动态策略编译、风险分级与进程组隔离执行器。"""

    def __init__(
        self,
        workspace: Path,
        *,
        state_dir: Path,
        host_home: Path | None = None,
        sandbox_binary: str = "/usr/bin/sandbox-exec",
    ) -> None:
        self.workspace = Path(workspace).resolve(strict=True)
        self.state_dir = Path(state_dir).resolve(strict=False)
        self.host_home = (host_home or Path.home()).resolve(strict=True)
        self.sandbox_binary = sandbox_binary
        digest = hashlib.sha256(str(self.workspace).encode("utf-8")).hexdigest()[:12]
        base_tmp = Path(tempfile.gettempdir()).resolve(strict=True) / f"fa-v3-sbx-{digest}"
        self.temp_dir = base_tmp / "tmp"
        self.sandbox_home = base_tmp / "home"
        self.temp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.sandbox_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._seatbelt_available: bool | None = None

    @property
    def available(self) -> bool:
        if self._seatbelt_available is None:
            self._seatbelt_available = self._probe_seatbelt()
        return self._seatbelt_available

    def _probe_seatbelt(self) -> bool:
        if platform.system() != "Darwin" or not Path(self.sandbox_binary).is_file():
            return False
        probe_profile = "(version 1)\n(allow default)\n(deny file-write*)\n(deny network*)\n"
        try:
            completed = subprocess.run(
                [self.sandbox_binary, "-p", probe_profile, "/usr/bin/true"],
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            return completed.returncode == 0
        except OSError:
            return False

    def auto_toolchain_paths(self) -> tuple[str, ...]:
        found: list[str] = []
        for rel in (".venv/bin", "venv/bin", "node_modules/.bin"):
            candidate = self.workspace / rel
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if resolved.is_dir() and resolved.is_relative_to(self.workspace):
                found.append(str(resolved))
        return tuple(found)

    def classify_command(
        self,
        command: str,
        *,
        network: bool = False,
        read_only: bool = False,
    ) -> tuple[RiskTier, str]:
        if not command or not command.strip() or "\x00" in command:
            return RiskTier.DENIED, "empty or malformed command"
        for pattern, reason in _DESTRUCTIVE_COMMAND_PATTERNS:
            if pattern.search(command):
                return RiskTier.NEEDS_APPROVAL, reason
        if network:
            return RiskTier.NEEDS_APPROVAL, "requests live external network access"
        if not self.available:
            if read_only:
                return RiskTier.NEEDS_APPROVAL, "macOS Seatbelt unavailable in current environment"
            return RiskTier.NEEDS_APPROVAL, "unconfined shell execution (Seatbelt unavailable)"
        return RiskTier.SAFE_AUTO, "confined by macOS Seatbelt (workspace-only, network off)"

    def compile_profile(self, *, read_only: bool = False, network: bool = False) -> str:
        clauses: list[str] = [
            "(version 1)",
            "(allow default)",
            "(deny file-write*)",
            *IPC_DENY_CLAUSES,
            '(allow file-write* (literal "/dev/null"))',
        ]
        if not read_only:
            clauses.append(f'(allow file-write* (subpath "{_escape_sbpl(str(self.workspace))}"))')
            clauses.append(f'(allow file-write* (subpath "{_escape_sbpl(str(self.temp_dir))}"))')
        else:
            # 只读命令仍允许在隔离 temp_dir 写编译器/pytest 临时缓存，禁止触碰工作区任何字节
            clauses.append(f'(allow file-write* (subpath "{_escape_sbpl(str(self.temp_dir))}"))')

        # 无论何种模式，.git 元数据目录与 v3 WAL 状态目录一律禁止沙箱子进程篡改
        git_dir = self.workspace / ".git"
        if git_dir.exists():
            clauses.append(f'(deny file-write* (subpath "{_escape_sbpl(str(git_dir))}"))')
        clauses.append(f'(deny file-read* (subpath "{_escape_sbpl(str(self.state_dir))}"))')
        clauses.append(f'(deny file-write* (subpath "{_escape_sbpl(str(self.state_dir))}"))')

        # 封锁 $HOME 敏感凭据目录（除非工作区本身位于某测试目录外，避免自锁）
        for rel in HOST_HOME_PRIVATE_SUBPATHS:
            priv = self.host_home / rel
            priv_str = str(priv)
            if not str(self.workspace).startswith(priv_str + "/"):
                clauses.append(f'(deny file-read* (subpath "{_escape_sbpl(priv_str)}"))')
                clauses.append(f'(deny file-write* (subpath "{_escape_sbpl(priv_str)}"))')

        clauses.extend(SECRET_REGEX_CLAUSES)
        if not network:
            clauses.append("(deny network*)")
        return "\n".join(clauses) + "\n"

    def build_clean_env(self) -> dict[str, str]:
        base_path = os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        toolchains = self.auto_toolchain_paths()
        effective_path = (
            os.pathsep.join([*toolchains, base_path]) if toolchains else base_path
        )
        env = {
            "PATH": effective_path,
            "HOME": str(self.sandbox_home),
            "TMPDIR": str(self.temp_dir),
            "LANG": os.environ.get("LANG", "en_US.UTF-8"),
            "LC_ALL": os.environ.get("LC_ALL", "en_US.UTF-8"),
            "TERM": "dumb",
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1",
        }
        if toolchains and toolchains[0].endswith("/bin"):
            env["VIRTUAL_ENV"] = str(Path(toolchains[0]).parent)
        return env

    async def run(
        self,
        command: str,
        *,
        cwd: str = ".",
        timeout_seconds: float = 60.0,
        read_only: bool = False,
        network: bool = False,
    ) -> CommandResult:
        target_cwd = (self.workspace / cwd).resolve(strict=True)
        if target_cwd != self.workspace and not target_cwd.is_relative_to(self.workspace):
            raise ValueError(f"cwd {cwd!r} escapes workspace")

        confined = self.available
        if confined:
            profile = self.compile_profile(read_only=read_only, network=network)
            argv = [self.sandbox_binary, "-p", profile, "/bin/sh", "-c", command]
        else:
            argv = ["/bin/sh", "-c", command]

        started = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(target_cwd),
            env=self.build_clean_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        timed_out = False
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=max(1.0, min(timeout_seconds, 600.0)),
            )
        except TimeoutError:
            timed_out = True
            await _reap_process_group(proc)
            stdout_b, stderr_b = b"", b"command timed out and its process group was terminated"
        except asyncio.CancelledError:
            await _reap_process_group(proc)
            raise

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return CommandResult(
            command=command,
            exit_code=-1 if timed_out else (proc.returncode if proc.returncode is not None else -1),
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            timed_out=timed_out,
            confined_by_seatbelt=confined,
            duration_ms=elapsed_ms,
        )


async def _reap_process_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=0.5)
        return
    except TimeoutError:
        pass
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=1.0)
