"""Ownership of un-suffixed application commands shared by multiple venvs.

The ``app-owner`` command remembers which pipx virtual environment should
provide a command name in ``PIPX_BIN_DIR``.  A small JSON state file and an
advisory file lock make selection, installation, uninstallation, and listing
behave as if their owner-affecting critical sections were serialized.
"""

import json
import logging
import os
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

from pipx.constants import EXIT_CODE_OK, LINUX, ExitCode
from pipx.pipx_metadata_file import PipxMetadata
from pipx.util import PipxError

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is unavailable on Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

APP_OWNERS_FILENAME = "app_owners.json"
APP_OWNER_LOCK_FILENAME = ".app_owners.lock"


def validate_app_owner_token(value: str, label: str) -> str:
    """Validate NAME/VENV values accepted by ``pipx app-owner``."""
    if not isinstance(value, str) or not value:
        raise PipxError(f"{label} must be a non-empty string.")
    if "\x00" in value:
        raise PipxError(f"{label} must not contain NUL bytes.")
    if "/" in value:
        raise PipxError(f"{label} must not contain a path separator ('/').")
    if value in (".", ".."):
        raise PipxError(f"{label} must not be '.' or '..'.")
    return value


def parse_generation(value: Optional[str]) -> int:
    """Parse the required non-negative ``--expect`` generation."""
    if value is None:
        raise PipxError("The --expect N option is required.")
    try:
        generation = int(value, 10)
    except (TypeError, ValueError):
        raise PipxError(f"--expect must be a non-negative integer, got {value!r}.") from None
    if generation < 0:
        raise PipxError(f"--expect must be a non-negative integer, got {generation}.")
    return generation


class AppOwnerManager:
    """Read and update the persistent command-to-venv ownership table."""

    def __init__(self, home_dir: Path, bin_dir: Path) -> None:
        self.home_dir = Path(home_dir)
        self.bin_dir = Path(bin_dir)
        self.venvs_root = (self.home_dir / "venvs").resolve()
        self.state_path = self.home_dir / APP_OWNERS_FILENAME
        self.lock_path = self.home_dir / APP_OWNER_LOCK_FILENAME

    @contextmanager
    def exclusive_lock(self) -> Iterator[None]:
        with self._file_lock(shared=False):
            yield

    @contextmanager
    def shared_lock(self) -> Iterator[None]:
        with self._file_lock(shared=True):
            yield

    @contextmanager
    def _file_lock(self, *, shared: bool) -> Iterator[None]:
        if fcntl is None or not LINUX:
            # The feature is only exposed on Linux.  Keeping the manager usable
            # elsewhere also allows ``pipx list --json`` to import it safely.
            yield
            return

        self.home_dir.mkdir(parents=True, exist_ok=True)
        lock_file = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(
                lock_file.fileno(),
                fcntl.LOCK_SH if shared else fcntl.LOCK_EX,
            )
            yield
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            finally:
                lock_file.close()

    @staticmethod
    def _valid_token(value: Any) -> bool:
        return (
            isinstance(value, str)
            and bool(value)
            and "\x00" not in value
            and "/" not in value
            and value not in (".", "..")
        )

    def _read_state_locked(self) -> Dict[str, Dict[str, Any]]:
        try:
            raw_state = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise PipxError(f"Unable to read app owner state {self.state_path}: {exc}") from exc

        try:
            loaded_state = json.loads(raw_state)
        except json.JSONDecodeError as exc:
            raise PipxError(f"Invalid app owner state {self.state_path}: {exc}") from exc

        if not isinstance(loaded_state, dict):
            raise PipxError(f"Invalid app owner state {self.state_path}: expected a JSON object.")

        state: Dict[str, Dict[str, Any]] = {}
        for name, record in loaded_state.items():
            if not self._valid_token(name):
                raise PipxError(f"Invalid app owner state {self.state_path}: invalid command name {name!r}.")
            if not isinstance(record, dict):
                raise PipxError(f"Invalid app owner state {self.state_path}: record for {name!r} is not an object.")

            venv_name = record.get("venv")
            generation = record.get("generation")
            if not self._valid_token(venv_name):
                raise PipxError(
                    f"Invalid app owner state {self.state_path}: record for {name!r} has invalid venv {venv_name!r}."
                )
            if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
                raise PipxError(
                    f"Invalid app owner state {self.state_path}: record for {name!r} has invalid generation {generation!r}."
                )

            normalized: Dict[str, Any] = {"venv": venv_name, "generation": generation}
            # Internal marker used by uninstall/reinstall coordination.  It is
            # intentionally omitted from the public ``app_owners`` JSON.
            if record.get("uninstalled") is True:
                normalized["uninstalled"] = True
            state[name] = normalized

        return state

    def _write_state_locked(self, state: Dict[str, Dict[str, Any]]) -> None:
        self.home_dir.mkdir(parents=True, exist_ok=True)
        temporary_path = self.state_path.with_name(f".{self.state_path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        try:
            temporary_path.write_text(
                json.dumps(state, indent=4, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary_path, self.state_path)
        except OSError as exc:
            try:
                temporary_path.unlink()
            except OSError:
                pass
            raise PipxError(f"Unable to write app owner state {self.state_path}: {exc}") from exc

    def _venv_dir(self, venv_name: str) -> Path:
        return self.venvs_root / venv_name

    def _validate_target_locked(self, name: str, venv_name: str) -> Path:
        if not self.venvs_root.is_dir():
            raise PipxError(f"Virtual environment {venv_name!r} is not installed.")

        try:
            installed_venv_names = {path.name for path in self.venvs_root.iterdir() if path.is_dir()}
        except OSError as exc:
            raise PipxError(f"Unable to inspect installed virtual environments in {self.venvs_root}: {exc}") from exc

        if venv_name not in installed_venv_names:
            raise PipxError(f"Virtual environment {venv_name!r} is not a key in 'pipx list --json' venvs.")

        venv_dir = self._venv_dir(venv_name)
        metadata = PipxMetadata(venv_dir)
        main_package = metadata.main_package
        if main_package.package is None or name not in main_package.apps:
            raise PipxError(
                f"The main package metadata in virtual environment {venv_name!r} does not list command {name!r}."
            )

        executable = venv_dir / "bin" / name
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise PipxError(f"Command {name!r} in virtual environment {venv_name!r} is missing or is not executable.")

        return executable

    def _entry_points_to_record(self, entry: Path, record: Dict[str, Any], name: str) -> bool:
        if not entry.is_symlink():
            return False

        expected_executable = self._venv_dir(record["venv"]) / "bin" / name
        try:
            if os.path.samefile(entry, expected_executable):
                return True
        except OSError:
            pass

        # Also recognize a correctly published link when its target is currently
        # missing (for example, while a selected environment is being removed).
        try:
            link_target = Path(os.readlink(entry))
        except OSError:
            return False
        if not link_target.is_absolute():
            link_target = entry.parent / link_target
        return os.path.normpath(str(link_target)) == os.path.normpath(str(expected_executable))

    def _is_replaceable_existing_symlink(self, entry: Path, name: str) -> bool:
        """First selection may adopt an ordinary pipx same-command symlink."""
        if not entry.is_symlink():
            return False

        try:
            resolved_entry = entry.resolve(strict=True)
        except OSError:
            return False

        if resolved_entry.name != name or resolved_entry.parent.name != "bin":
            return False

        venv_dir = resolved_entry.parent.parent
        if venv_dir.parent != self.venvs_root or not venv_dir.name:
            return False

        try:
            self._validate_target_locked(name, venv_dir.name)
        except PipxError:
            return False
        return True

    def _replace_entry_atomically(self, entry: Path, target: Path) -> None:
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        temporary_entry = self.bin_dir / (f".{entry.name}.app-owner.{os.getpid()}.{secrets.token_hex(6)}.tmp")
        try:
            os.symlink(target, temporary_entry)
            os.replace(temporary_entry, entry)
        except OSError as exc:
            try:
                temporary_entry.unlink()
            except OSError:
                pass
            raise PipxError(f"Unable to publish {entry} for app owner: {exc}") from exc

    def select(self, name: str, venv_name: str, expected_generation: int) -> Dict[str, Any]:
        name = validate_app_owner_token(name, "NAME")
        venv_name = validate_app_owner_token(venv_name, "VENV")

        with self.exclusive_lock():
            state = self._read_state_locked()
            record = state.get(name)
            current_generation = int(record["generation"]) if record is not None else 0

            if expected_generation != current_generation:
                raise PipxError(
                    f"Generation mismatch for command {name!r}: current generation is "
                    f"{current_generation}, but --expect was {expected_generation}."
                )

            executable = self._validate_target_locked(name, venv_name)
            entry = self.bin_dir / name

            if os.path.lexists(entry):
                can_replace = False
                if entry.is_symlink():
                    if record is not None and self._entry_points_to_record(entry, record, name):
                        can_replace = True
                    elif record is None and self._is_replaceable_existing_symlink(entry, name):
                        can_replace = True

                if not can_replace:
                    raise PipxError(
                        f"Cannot select app owner for {name!r}: {entry!s} is occupied by "
                        "another file, directory, or link. Remove or replace it first."
                    )

            new_record: Dict[str, Any] = {
                "venv": venv_name,
                "generation": expected_generation + 1,
            }
            new_state = dict(state)
            new_state[name] = new_record

            # Commit the new generation before changing the entry.  The lock
            # remains held, so concurrent readers/writers cannot observe a
            # half-updated ownership transition.
            self._write_state_locked(new_state)
            try:
                self._replace_entry_atomically(entry, executable)
            except PipxError:
                self._write_state_locked(state)
                raise

            logger.info(
                "App owner for %s changed to venv %s at generation %s",
                name,
                venv_name,
                new_record["generation"],
            )
            return dict(new_record)

    def record_venv_uninstalled_locked(self, venv_name: str) -> None:
        """Apply the ownership consequences of a successful ``pipx uninstall``.

        The caller must hold :meth:`exclusive_lock`.
        """
        state = self._read_state_locked()
        changed = False

        for name, record in state.items():
            if record.get("venv") != venv_name:
                continue

            record["generation"] = int(record["generation"]) + 1
            record["uninstalled"] = True
            changed = True

            entry = self.bin_dir / name
            if self._entry_points_to_record(entry, record, name):
                try:
                    entry.unlink()
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logger.warning("Unable to remove app-owner entry %s: %s", entry, exc)

        if changed:
            self._write_state_locked(state)

    def should_skip_install_symlink_locked(self, destination: Path, source: Path) -> bool:
        """Return whether generic pipx symlink creation must not touch ``destination``.

        The caller must hold :meth:`exclusive_lock`.
        """
        state = self._read_state_locked()
        record = state.get(destination.name)
        if record is None:
            return False

        if record.get("uninstalled") is True:
            logger.info(
                "Skipping install link for %s: its previously selected venv was uninstalled; "
                "run 'pipx app-owner %s <VENV> --expect <generation>' to select it again.",
                destination.name,
                destination.name,
            )
            return True

        installing_venv = self._venv_name_from_app_path(source)
        if installing_venv == record.get("venv"):
            # Refreshing the currently selected environment may use the normal
            # pipx symlink path.  The caller holds the same owner lock.
            return False

        logger.warning(
            "Not replacing %s with command from venv %s; it is owned by pipx app-owner "
            "venv %s. Use 'pipx app-owner %s %s --expect <generation>' to change owner.",
            destination,
            installing_venv or "<unknown>",
            record.get("venv"),
            destination.name,
            record.get("venv"),
        )
        return True

    def _venv_name_from_app_path(self, app_path: Path) -> Optional[str]:
        try:
            resolved_path = Path(app_path).resolve()
        except OSError:
            resolved_path = Path(app_path).absolute()

        if resolved_path.parent.name != "bin":
            return None
        venv_dir = resolved_path.parent.parent
        if venv_dir.parent != self.venvs_root:
            return None
        return venv_dir.name

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self.shared_lock():
            state = self._read_state_locked()
            return {
                name: {
                    "venv": record["venv"],
                    "generation": record["generation"],
                    "state": self._state_for_locked(name, record),
                }
                for name, record in sorted(state.items())
            }

    def _state_for_locked(self, name: str, record: Dict[str, Any]) -> str:
        entry = self.bin_dir / name

        if self._entry_points_to_record(entry, record, name):
            expected_executable = self._venv_dir(record["venv"]) / "bin" / name
            if expected_executable.is_file() and os.access(expected_executable, os.X_OK) and os.access(entry, os.X_OK):
                return "active"
            return "inactive"

        if os.path.lexists(entry):
            return "blocked"
        return "inactive"


def run_app_owner_command(
    name: str,
    venv_name: str,
    expect: Optional[str],
    *,
    home_dir: Path,
    bin_dir: Path,
) -> ExitCode:
    """CLI entry point for ``pipx app-owner``."""
    validated_name = validate_app_owner_token(name, "NAME")
    validated_venv = validate_app_owner_token(venv_name, "VENV")
    expected_generation = parse_generation(expect)

    manager = AppOwnerManager(home_dir, bin_dir)
    record = manager.select(validated_name, validated_venv, expected_generation)
    print(f"App owner for {validated_name!r} is now venv {record['venv']!r} (generation {record['generation']}).")
    return EXIT_CODE_OK
