"""Slot-limited persistent cache for ``pipx run --cache-slots``.

When ``pipx run`` is invoked with ``--cache-slots N --spec SPEC APP`` the
environment for the parameter group (SPEC, APP, selected interpreter and
installation options) is created inside ``$PIPX_HOME/run_cache/envs`` and
counts against a fixed, per-``PIPX_HOME`` slot limit.

The design is process-centric and works across separate CLI invocations:

* a small JSON state file describes each environment and its install state;
* lease files record the PID (and Linux process start time) of the pipx
  process that owns an environment.  The installing process keeps its lease
  for the whole install and, on Linux, ``os.execvpe`` turns that same process
  into the application, so the lease stays valid until the application exits
  (even if the application swaps programs inside the same process);
* a global ``.lock`` flock serializes slot accounting, environment creation
  and pruning decisions;
* identical parameter groups share one environment: concurrent callers wait
  for the single installation instead of creating duplicates;
* ``pipx run-cache prune`` removes every environment without a live lease,
  while environments still in use (creating call, installer or application)
  are always retained.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set

from pipx import constants, paths
from pipx.util import PipxError, rmdir

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is unavailable on Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

#: Directory (below PIPX_HOME) holding the fixed cap and the controlled envs.
RUN_CACHE_DIRNAME = "run_cache"
#: Alternate directory name accepted for environments created by other
#: tooling versions; pruning/reference scans also cover it.
RUN_CACHE_ALT_DIRNAMES = ("run-cache",)
CAP_FILENAME = "cap"
ENVS_DIRNAME = "envs"
LOCK_FILENAME = ".lock"
STATE_FILENAME = "state.json"
LEASES_DIRNAME = "leases"
LEASE_SUFFIX = ".lease"

STATUS_INSTALLING = "installing"
STATUS_READY = "ready"
STATUS_FAILED = "failed"

MODE_INSTALL = "install"
MODE_READY = "ready"
MODE_WAIT = "wait"

POSITIVE_DECIMAL_RE = re.compile(r"[0-9]+\Z")

#: How often a waiting caller re-checks the shared installation state.
WAIT_POLL_INTERVAL_SECONDS = 0.05


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_cache_slots_limit(value: Optional[str]) -> int:
    """Validate the raw ``--cache-slots`` value and return the positive int."""
    if value is None:
        raise PipxError("--cache-slots N requires a positive decimal integer N.")
    if not isinstance(value, str) or not POSITIVE_DECIMAL_RE.fullmatch(value):
        raise PipxError(f"--cache-slots N requires N to be a positive decimal integer, got {value!r}.")
    limit = int(value, 10)
    if limit < 1:
        raise PipxError(f"--cache-slots N requires N to be a positive decimal integer, got {value!r}.")
    return limit


def validate_cache_slots_args(args: Any) -> None:
    """Validate the purely argument-level constraints of ``run --cache-slots``.

    The fixed-cap check against the current PIPX_HOME happens later, in
    :class:`RunCacheManager.ensure_cap`, because it needs the resolved paths
    context and must not create anything for rejected invocations.
    """
    raw_limit = getattr(args, "cache_slots", None)
    if raw_limit is None:
        return

    parse_cache_slots_limit(raw_limit)

    if not getattr(args, "spec", None):
        raise PipxError(
            "--cache-slots requires --spec SPEC: the slot-managed cache only supports "
            "running an application from an explicit package specification."
        )

    conflicts: List[str] = []
    if getattr(args, "path", False):
        conflicts.append("--path")
    if getattr(args, "pypackages", False):
        conflicts.append("--pypackages")
    if getattr(args, "no_cache", False):
        conflicts.append("--no-cache")
    if getattr(args, "is_global", False):
        conflicts.append("--global")
    if conflicts:
        conflict_names = " ".join(conflicts)
        raise PipxError(
            f"--cache-slots manages its own slot-limited cache and cannot be combined "
            f"with the incompatible option(s): {conflict_names}."
        )


def _proc_stat_fields(pid: int) -> Optional[List[str]]:
    """Return the fields of /proc/<pid>/stat after the comm field."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return None
    # The comm field is wrapped in parentheses and may itself contain spaces
    # or parentheses; everything after the closing ')' is deterministic.
    closing = stat_text.rfind(")")
    if closing < 0:
        return None
    return stat_text[closing + 2 :].split()


def process_starttime(pid: int) -> Optional[int]:
    """Return the Linux ``starttime`` field (clock ticks after boot) for pid."""
    fields = _proc_stat_fields(pid)
    if fields is None:
        return None
    # After ')': field 3 (state) is index 0; starttime is field 22 -> index 19.
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


def process_is_alive(pid: int, expected_starttime: Optional[int] = None) -> bool:
    """Whether a process with ``pid`` is still running.

    A zombie process has already terminated and no longer uses any files, so
    it is reported as dead (its parent may not have reaped it yet).  When
    ``expected_starttime`` is supplied (Linux only), a PID reused by an
    unrelated process is reported as dead.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists but is owned by another user.
        return True
    except OSError:
        return False

    if sys.platform.startswith("linux"):
        fields = _proc_stat_fields(pid)
        if fields is not None:
            # Field 3 (state) is the first field after the comm.
            if fields and fields[0] == "Z":
                return False
            if expected_starttime is not None:
                try:
                    current_starttime = int(fields[19])
                except (IndexError, ValueError):
                    current_starttime = None
                if current_starttime is not None and current_starttime != expected_starttime:
                    return False
    return True


@dataclass
class Lease:
    path: Path
    pid: int
    starttime: Optional[int]
    role: str

    def release(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.debug("Unable to remove lease %s: %s", self.path, exc)


@dataclass
class EnvClaim:
    env_id: str
    env_dir: Path
    mode: str
    state: Dict[str, Any]
    lease: Optional[Lease] = None


class RunCacheManager:
    """Owns the slot cap, environment directories, leases and pruning."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.root = self.home / RUN_CACHE_DIRNAME
        self.cap_path = self.root / CAP_FILENAME
        self.envs_root = self.root / ENVS_DIRNAME
        self.lock_path = self.root / LOCK_FILENAME

    # ------------------------------------------------------------------ locks

    @contextmanager
    def global_lock(self) -> Iterator[None]:
        """Serialize slot accounting, state transitions and pruning."""
        self.root.mkdir(parents=True, exist_ok=True)
        lock_file = open(self.lock_path, "a+", encoding="utf-8")
        try:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            lock_file.close()

    # -------------------------------------------------------------------- cap

    def ensure_cap(self, limit: int) -> int:
        """Persist the fixed cap on first valid use; reject cap changes."""
        with self.global_lock():
            if self.cap_path.exists():
                try:
                    raw = self.cap_path.read_text(encoding="utf-8").strip()
                    current = int(raw, 10)
                except (OSError, ValueError) as exc:
                    raise PipxError(
                        f"Unable to read the fixed run-cache slot limit from {self.cap_path}: {exc}"
                    ) from exc
                if current != limit:
                    raise PipxError(
                        f"The run-cache slot limit for {self.home} is fixed at {current} "
                        f"(see {self.cap_path}) and cannot be changed to {limit}. "
                        "The cap is preserved by 'pipx run-cache prune'."
                    )
                return current

            self.root.mkdir(parents=True, exist_ok=True)
            temporary = self.cap_path.with_name(f".{CAP_FILENAME}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
            try:
                temporary.write_text(f"{limit}\n", encoding="utf-8")
                os.replace(temporary, self.cap_path)
            except OSError as exc:
                try:
                    temporary.unlink()
                except OSError:
                    pass
                raise PipxError(f"Unable to persist run-cache slot limit {limit}: {exc}") from exc
            logger.info("Fixed run-cache slot limit for %s at %s", self.home, limit)
            return limit

    # ------------------------------------------------------------------ groups

    @staticmethod
    def make_group(
        *,
        spec: str,
        app: str,
        python: str,
        pip_args: List[str],
        venv_args: List[str],
    ) -> Dict[str, Any]:
        return {
            "spec": spec,
            "app": app,
            "python": python,
            "pip_args": list(pip_args),
            "venv_args": list(venv_args),
        }

    @staticmethod
    def group_id(group: Dict[str, Any]) -> str:
        payload = json.dumps(group, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def env_dir_for_id(self, env_id: str) -> Path:
        return self.envs_root / env_id

    def env_dir_for_group(self, group: Dict[str, Any]) -> Path:
        return self.env_dir_for_id(self.group_id(group))

    # ------------------------------------------------------------------ state

    def _read_state(self, env_dir: Path) -> Optional[Dict[str, Any]]:
        state_path = env_dir / STATE_FILENAME
        try:
            raw = state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Unable to read run-cache state %s: %s", state_path, exc)
            return None
        try:
            state = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Invalid run-cache state in %s; treating environment as stale", state_path)
            return None
        return state if isinstance(state, dict) else None

    @staticmethod
    def _write_state_atomic(env_dir: Path, state: Dict[str, Any]) -> None:
        env_dir.mkdir(parents=True, exist_ok=True)
        state_path = env_dir / STATE_FILENAME
        temporary = state_path.with_name(f".{STATE_FILENAME}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        try:
            temporary.write_text(json.dumps(state, indent=4, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(temporary, state_path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise PipxError(f"Unable to write run-cache state {state_path}: {exc}") from exc

    def write_state(self, env_dir: Path, state: Dict[str, Any]) -> None:
        with self.global_lock():
            self._write_state_atomic(env_dir, state)

    def mark_ready(
        self,
        env_id: str,
        *,
        resolved_app: str,
        resolved_app_filename: str,
    ) -> None:
        env_dir = self.env_dir_for_id(env_id)
        with self.global_lock():
            state = self._read_state(env_dir) or {"id": env_id}
            state.update(
                {
                    "status": STATUS_READY,
                    "updated_at": _now_iso(),
                    "resolved_app": resolved_app,
                    "resolved_app_filename": resolved_app_filename,
                    "error": None,
                }
            )
            self._write_state_atomic(env_dir, state)

    def mark_failed(self, env_id: str, error: BaseException) -> None:
        env_dir = self.env_dir_for_id(env_id)
        with self.global_lock():
            state = self._read_state(env_dir) or {"id": env_id}
            state.update(
                {
                    "status": STATUS_FAILED,
                    "updated_at": _now_iso(),
                    "error": f"{type(error).__name__}: {error}"[:1000],
                }
            )
            try:
                self._write_state_atomic(env_dir, state)
            except PipxError:
                logger.debug("Could not mark run-cache environment %s failed", env_id, exc_info=True)

    # ------------------------------------------------------------------ leases

    def _add_lease_locked(self, env_dir: Path, role: str) -> Lease:
        leases_dir = env_dir / LEASES_DIRNAME
        leases_dir.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        starttime = process_starttime(pid)
        token = secrets.token_hex(6)
        lease_path = leases_dir / f"{pid}.{starttime if starttime is not None else 0}.{token}{LEASE_SUFFIX}"
        lease = Lease(path=lease_path, pid=pid, starttime=starttime, role=role)
        payload = {
            "pid": pid,
            "starttime": starttime,
            "role": role,
            "created_at": _now_iso(),
        }
        temporary = lease_path.with_name(f".{lease_path.name}.tmp")
        temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, lease_path)
        return lease

    def add_run_lease(self, env_id: str) -> Lease:
        env_dir = self.env_dir_for_id(env_id)
        with self.global_lock():
            return self._add_lease_locked(env_dir, role="run")

    @staticmethod
    def env_has_live_lease(env_dir: Path) -> bool:
        """Return True if any lease file references a still-running process."""
        leases_dir = env_dir / LEASES_DIRNAME
        if not leases_dir.is_dir():
            return False
        for lease_path in leases_dir.glob(f"*{LEASE_SUFFIX}"):
            try:
                data = json.loads(lease_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            pid = data.get("pid")
            if isinstance(pid, int) and process_is_alive(pid, data.get("starttime")):
                return True
        return False

    @classmethod
    def env_is_protected(cls, env_dir: Path) -> bool:
        """An environment is in use while one of its lease holders is alive."""
        return cls.env_has_live_lease(env_dir)

    @staticmethod
    def _sweep_stale_leases(env_dir: Path) -> int:
        removed = 0
        leases_dir = env_dir / LEASES_DIRNAME
        if not leases_dir.is_dir():
            return 0
        for lease_path in leases_dir.glob(f"*{LEASE_SUFFIX}"):
            try:
                data = json.loads(lease_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            pid = data.get("pid")
            if isinstance(pid, int) and process_is_alive(pid, data.get("starttime")):
                continue
            try:
                lease_path.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    # ------------------------------------------------------------ discovery

    def iter_env_dirs(self) -> Iterator[Path]:
        if not self.envs_root.is_dir():
            return
        try:
            entries = list(self.envs_root.iterdir())
        except OSError:
            return
        for entry in sorted(entries, key=lambda p: self._mtime(p)):
            if entry.is_dir() and not entry.name.startswith("."):
                yield entry

    @staticmethod
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _describe(self, env_dir: Path) -> Dict[str, str]:
        state: Dict[str, Any] = self._read_state(env_dir) or {}
        group_value = state.get("group")
        group: Dict[str, Any] = group_value if isinstance(group_value, dict) else {}
        resolved_app = state.get("resolved_app")
        app = group.get("app") or (resolved_app if isinstance(resolved_app, str) else "")
        spec = group.get("spec")
        return {
            "id": env_dir.name,
            "app": str(app or ""),
            "spec": str(spec or ""),
        }

    # ------------------------------------------------------- slot allocation

    def _installer_active(self, state: Dict[str, Any], env_dir: Path) -> bool:
        pid = state.get("installer_pid")
        if isinstance(pid, int) and pid > 0:
            return process_is_alive(pid, state.get("installer_starttime"))
        return self.env_has_live_lease(env_dir)

    def _pick_idle_victim(self, env_dirs: List[Path]) -> Optional[Path]:
        idle = [env_dir for env_dir in env_dirs if not self.env_is_protected(env_dir)]
        if not idle:
            return None
        # Evict the oldest idle environment first.
        return min(idle, key=lambda d: (self._state_created_key(d), self._mtime(d)))

    def _state_created_key(self, env_dir: Path) -> str:
        state = self._read_state(env_dir)
        if state is not None and isinstance(state.get("created_at"), str):
            return str(state["created_at"])
        return ""

    def _evict_to_free_slot_locked(self, env_dirs: List[Path], limit: int) -> None:
        current = list(env_dirs)
        while len(current) >= limit:
            victim = self._pick_idle_victim(current)
            if victim is None:
                raise PipxError(
                    f"The run-cache slot limit of {limit} environment(s) for {self.home} "
                    "is reached and every controlled environment is still in use. "
                    "Wait for the running application(s) to exit, or run "
                    "'pipx run-cache prune' to remove idle environments, then retry."
                )
            logger.info("Evicting idle run-cache environment %s to free a slot", victim.name)
            rmdir(victim, safe_rm=True)
            # The slot is freed from the accounting perspective regardless of
            # the best-effort deletion path (rmdir falls back to the trash).
            current.remove(victim)

    def prepare(self, group: Dict[str, Any], limit: int) -> EnvClaim:
        """Claim the environment for ``group``.

        Returns an :class:`EnvClaim` whose ``mode`` is one of
        ``install`` (this caller must perform the installation),
        ``ready`` (a completed environment can be run directly) or
        ``wait`` (another process is installing; call
        :meth:`wait_for_install`).

        The cap is fixed/verified and slot accounting is performed atomically
        under the global lock.
        """
        self.ensure_cap(limit)
        env_id = self.group_id(group)
        env_dir = self.env_dir_for_id(env_id)

        with self.global_lock():
            state = self._read_state(env_dir) if env_dir.exists() else None

            if state is not None and state.get("status") == STATUS_READY:
                lease = self._add_lease_locked(env_dir, role="run")
                logger.info("Reusing ready run-cache environment %s", env_id)
                return EnvClaim(env_id, env_dir, MODE_READY, state, lease)

            if state is not None and state.get("status") == STATUS_INSTALLING and self._installer_active(state, env_dir):
                logger.info("Waiting for concurrent installation of run-cache environment %s", env_id)
                return EnvClaim(env_id, env_dir, MODE_WAIT, state)

            # No environment, a failed/corrupt attempt, or an installation
            # whose owning process is gone: this caller becomes the installer
            # (or retries the failed group).
            existing_env_dirs = list(self.iter_env_dirs())
            target_already_counted = env_dir in existing_env_dirs

            if not target_already_counted:
                self._evict_to_free_slot_locked(existing_env_dirs, limit)

            # Start from a clean directory so a partial previous attempt cannot
            # be mistaken for a usable environment.
            if env_dir.exists():
                shutil.rmtree(env_dir, ignore_errors=True)
            env_dir.mkdir(parents=True, exist_ok=True)
            (env_dir / LEASES_DIRNAME).mkdir(parents=True, exist_ok=True)

            previous_attempt = int(state.get("attempt", 0)) if state else 0
            now = _now_iso()
            pid = os.getpid()
            new_state: Dict[str, Any] = {
                "id": env_id,
                "group": group,
                "status": STATUS_INSTALLING,
                "attempt": previous_attempt + 1,
                "created_at": (state or {}).get("created_at", now),
                "updated_at": now,
                "installer_pid": pid,
                "installer_starttime": process_starttime(pid),
                "resolved_app": None,
                "resolved_app_filename": None,
                "error": None,
            }
            self._write_state_atomic(env_dir, new_state)
            lease = self._add_lease_locked(env_dir, role="install")
            return EnvClaim(env_id, env_dir, MODE_INSTALL, new_state, lease)

    def wait_for_install(self, claim: EnvClaim) -> Dict[str, Any]:
        """Block until the installation shared by ``claim`` reaches a verdict."""
        env_dir = claim.env_dir
        installer_pid = claim.state.get("installer_pid")
        installer_starttime = claim.state.get("installer_starttime")

        while True:
            state = self._read_state(env_dir)
            status = (state or {}).get("status")
            if status == STATUS_READY:
                return state or {}
            if status == STATUS_FAILED:
                raise PipxError(
                    "The concurrent installation of the same run-cache environment failed; "
                    "this call exits with status 1. Run the same command again to retry."
                )
            if isinstance(installer_pid, int) and not process_is_alive(installer_pid, installer_starttime):
                raise PipxError(
                    "The concurrent installation of the same run-cache environment was "
                    "interrupted when its process exited; this call exits with status 1. "
                    "Run the same command again to retry."
                )
            time.sleep(WAIT_POLL_INTERVAL_SECONDS)

    # --------------------------------------------------------------- pruning

    def prune_idle(self) -> List[Dict[str, str]]:
        """Remove every controlled environment with no live holder.

        Environments referenced by a live process are retained.  The fixed
        cap file and lock/state infrastructure are never removed.
        """
        removed: List[Dict[str, str]] = []
        with self.global_lock():
            for env_dir in list(self.iter_env_dirs()):
                if self.env_is_protected(env_dir):
                    self._sweep_stale_leases(env_dir)
                    logger.info("Keeping in-use run-cache environment %s", env_dir.name)
                    continue
                info = self._describe(env_dir)
                logger.info("run-cache prune removing idle environment %s", env_dir.name)
                rmdir(env_dir, safe_rm=True)
                removed.append(info)

        # Also clean up environments living under the alternate hyphen layout
        # when that directory exists (same protection rules apply).
        for alt_root_name in RUN_CACHE_ALT_DIRNAMES:
            alt_root = self.home / alt_root_name
            for env_dir in self._iter_alt_env_dirs(alt_root):
                if self.env_is_protected(env_dir):
                    continue
                info = self._describe(env_dir)
                rmdir(env_dir, safe_rm=True)
                removed.append(info)

        return removed

    @staticmethod
    def _iter_alt_env_dirs(alt_root: Path) -> Iterator[Path]:
        candidates: List[Path] = []
        envs_subdir = alt_root / ENVS_DIRNAME
        if envs_subdir.is_dir():
            candidates.extend(p for p in envs_subdir.iterdir() if p.is_dir())
        if alt_root.is_dir():
            candidates.extend(
                entry for entry in alt_root.iterdir() if entry.is_dir() and (entry / STATE_FILENAME).exists()
            )
        for env_dir in candidates:
            if env_dir.name != ENVS_DIRNAME:
                yield env_dir

    # ------------------------------------------------- interpreter references

    def referenced_interpreter_roots(self) -> Set[Path]:
        """Return standalone interpreter dirs (``PIPX_HOME/py/<name>``)
        referenced by any managed environment, including placeholders and
        idle environments.
        """
        py_root = paths.ctx.standalone_python_cachedir
        roots: Set[Path] = set()
        for env_dir in list(self.iter_env_dirs()):
            references: List[str] = []
            state = self._read_state(env_dir)
            if state and isinstance(state.get("group"), dict):
                python_ref = state["group"].get("python")
                if isinstance(python_ref, str) and python_ref:
                    references.append(python_ref)
            metadata_path = env_dir / "pipx_metadata.json"
            if metadata_path.is_file():
                try:
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    metadata = {}
                source = metadata.get("source_interpreter")
                if isinstance(source, str) and source:
                    references.append(source)
            for reference in references:
                root = self._interpreter_root_for_reference(Path(reference), py_root)
                if root is not None:
                    roots.add(root)

        # Alternate layout, too.
        for alt_root_name in RUN_CACHE_ALT_DIRNAMES:
            for env_dir in self._iter_alt_env_dirs(self.home / alt_root_name):
                state = self._read_state(env_dir)
                if state and isinstance(state.get("group"), dict):
                    python_ref = state["group"].get("python")
                    if isinstance(python_ref, str) and python_ref:
                        root = self._interpreter_root_for_reference(Path(python_ref), py_root)
                        if root is not None:
                            roots.add(root)
        return roots

    @staticmethod
    def _interpreter_root_for_reference(reference: Path, py_root: Path) -> Optional[Path]:
        """Map an interpreter path to the ``py/<interpreter-dir>`` root it belongs to."""
        # First try without resolving symlinks: python-build-standalone layouts
        # keep bin/python3 as a symlink inside the interpreter directory.
        try:
            relative = reference.absolute().relative_to(py_root.absolute())
        except ValueError:
            relative = None
        if relative is not None and relative.parts:
            return py_root.absolute() / relative.parts[0]

        # Then resolve (covers relative references and external symlink chains
        # that still point back inside the standalone tree).
        try:
            resolved_reference = reference.resolve(strict=False)
            relative_resolved = resolved_reference.relative_to(py_root.resolve())
        except (OSError, ValueError):
            return None
        if relative_resolved.parts:
            return py_root.resolve() / relative_resolved.parts[0]
        return None


def prune_run_cache() -> constants.ExitCode:
    """CLI entry point for ``pipx run-cache prune``."""
    manager = RunCacheManager(paths.ctx.home)
    removed = manager.prune_idle()
    if removed:
        print("Successfully removed idle run-cache environment(s):")
        for info in removed:
            label = info.get("app") or info.get("id") or "environment"
            spec = info.get("spec")
            if spec:
                print(f" - {label} ({spec}) [{info['id']}]")
            else:
                print(f" - {info['id']}")
    else:
        print("Nothing to remove")
    return constants.EXIT_CODE_OK
