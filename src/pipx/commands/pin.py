import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterator, List, Sequence, Tuple

from packaging.utils import canonicalize_name

from pipx import paths
from pipx.colors import bold
from pipx.constants import ExitCode
from pipx.emojis import sleep
from pipx.package_specifier import _parse_specifier
from pipx.pipx_metadata_file import PackageInfo
from pipx.util import PipxError, pipx_wrap, rmdir, safe_unlink
from pipx.venv import Venv

logger = logging.getLogger(__name__)


def _update_pin_info(venv: Venv, package_name: str, is_main_package: bool, unpin: bool) -> int:
    package_metadata = venv.package_metadata[package_name]
    venv.update_package_metadata(
        package_name=str(package_metadata.package),
        package_or_url=str(package_metadata.package_or_url),
        pip_args=package_metadata.pip_args,
        include_dependencies=package_metadata.include_dependencies,
        include_apps=package_metadata.include_apps,
        is_main_package=is_main_package,
        suffix=package_metadata.suffix,
        pinned=not unpin,
    )
    return 1


def pin(
    venv_dir: Path,
    verbose: bool,
    skip: Sequence[str],
    injected_only: bool = False,
) -> ExitCode:
    venv = Venv(venv_dir, verbose=verbose)
    try:
        main_package_metadata = venv.package_metadata[venv.main_package_name]
    except KeyError as e:
        raise PipxError(f"Package {venv.name} is not installed") from e

    if main_package_metadata.pinned:
        logger.warning(f"Package {main_package_metadata.package} already pinned {sleep}")
    elif injected_only or skip:
        pinned_packages_count = 0
        pinned_packages_list = []
        for package_name in venv.package_metadata:
            if package_name == venv.main_package_name or package_name in skip:
                continue

            if venv.package_metadata[package_name].pinned:
                print(f"{package_name} was pinned. Not modifying.")
                continue

            pinned_packages_count += _update_pin_info(venv, package_name, is_main_package=False, unpin=False)
            pinned_packages_list.append(f"{package_name} {venv.package_metadata[package_name].package_version}")

        if pinned_packages_count != 0:
            print(bold(f"Pinned {pinned_packages_count} packages in venv {venv.name}"))
            for package in pinned_packages_list:
                print("  -", package)
    else:
        for package_name in venv.package_metadata:
            if package_name == venv.main_package_name:
                _update_pin_info(venv, venv.main_package_name, is_main_package=True, unpin=False)
            else:
                _update_pin_info(venv, package_name, is_main_package=False, unpin=False)

    return ExitCode(0)


def unpin(venv_dir: Path, verbose: bool) -> ExitCode:
    venv = Venv(venv_dir, verbose=verbose)
    try:
        main_package_metadata = venv.package_metadata[venv.main_package_name]
    except KeyError as e:
        raise PipxError(f"Package {venv.name} is not installed") from e

    unpinned_packages_count = 0
    unpinned_packages_list = []

    for package_name in venv.package_metadata:
        if package_name == main_package_metadata.package and main_package_metadata.pinned:
            unpinned_packages_count += _update_pin_info(venv, package_name, is_main_package=True, unpin=True)
        elif venv.package_metadata[package_name].pinned:
            unpinned_packages_count += _update_pin_info(venv, package_name, is_main_package=False, unpin=True)
        unpinned_packages_list.append(package_name)

    if unpinned_packages_count != 0:
        print(bold(f"Unpinned {unpinned_packages_count} packages in venv {venv.name}"))
        for package in unpinned_packages_list:
            print("  -", package)
    else:
        logger.warning(f"No packages to unpin in venv {venv.name}")

    return ExitCode(0)


# ---------------------------------------------------------------------------
# Pinned package upgrade/reinstall support
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PinnedPackage:
    """A pinned distribution captured at the start of an upgrade/reinstall."""

    name: str
    version: str
    package_or_url: str
    is_main_package: bool


def _package_info_is_pinned(info: PackageInfo) -> bool:
    return bool(info.package) and info.pinned and bool(info.package_version)


def collect_pinned_packages(venv: Venv) -> Dict[str, PinnedPackage]:
    """Return the pinned distributions recorded in the venv metadata.

    The snapshot is taken from the metadata at the very beginning of an
    upgrade or reinstall operation, before anything in the environment is
    modified.
    """
    pinned: Dict[str, PinnedPackage] = {}
    main_info = venv.pipx_metadata.main_package
    if _package_info_is_pinned(main_info):
        assert main_info.package is not None and main_info.package_or_url is not None
        pinned[main_info.package] = PinnedPackage(
            name=main_info.package,
            version=main_info.package_version,
            package_or_url=main_info.package_or_url,
            is_main_package=True,
        )
    for info in venv.pipx_metadata.injected_packages.values():
        if _package_info_is_pinned(info):
            assert info.package is not None and info.package_or_url is not None
            pinned[info.package] = PinnedPackage(
                name=info.package,
                version=info.package_version,
                package_or_url=info.package_or_url,
                is_main_package=False,
            )
    return pinned


def get_installed_versions(venv: Venv) -> Dict[str, str]:
    """Map canonicalized distribution names to installed versions."""
    return {canonicalize_name(name): version for name, version in venv.list_installed_packages_with_versions().items()}


def verify_pinned_packages_installed(venv: Venv, pinned: Dict[str, PinnedPackage]) -> None:
    """Fail before mutating the venv if a pin cannot be honored.

    Every pinned distribution must still be installed, and its installed
    version must match the version recorded in the metadata snapshot.
    """
    installed = get_installed_versions(venv)
    problems: List[str] = []
    for pkg in pinned.values():
        actual = installed.get(canonicalize_name(pkg.name))
        if actual is None:
            problems.append(f"pinned package {pkg.name} {pkg.version} is not installed in venv {venv.name}")
        elif actual != pkg.version:
            problems.append(
                f"pinned package {pkg.name} version mismatch in venv {venv.name}: "
                f"metadata says {pkg.version}, installed version is {actual}"
            )
    if problems:
        raise PipxError(
            "Cannot continue because the environment does not match its pinned metadata. "
            "No changes were made:\n  - " + "\n  - ".join(problems),
            wrap_message=False,
        )


def write_pins_constraints_file(venv: Venv, pinned: Dict[str, PinnedPackage]) -> Path:
    """Write a pip constraints file locking every pinned distribution."""
    constraints_dir = paths.ctx.venvs / ".pin_constraints"
    constraints_dir.mkdir(parents=True, exist_ok=True)
    fd, constraints_path = tempfile.mkstemp(prefix=f"{venv.root.name}-", suffix=".txt", dir=str(constraints_dir))
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for pkg in sorted(pinned.values(), key=lambda p: canonicalize_name(p.name)):
            fh.write(f"{pkg.name}=={pkg.version}\n")
    return Path(constraints_path)


def _remove_temp_dir(path: Path) -> None:
    """Remove a temporary directory without touching anything around it.

    ``rmdir`` may move a non-empty directory into pipx's trash as a fallback,
    which is dangerous for temporary locations living next to real venvs (the
    parent directory is deliberately never empty). Use a direct recursive
    delete instead and only warn if it fails.
    """
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        logger.warning(f"Could not remove temporary directory {path}: {exc}")


def remove_constraints_file(constraints_file: Path) -> None:
    """Delete a constraints file and its scratch directory when now empty."""
    safe_unlink(constraints_file)
    try:
        constraints_file.parent.rmdir()
    except OSError:
        # Other concurrent operations may still be using the directory.
        pass


def pinned_spec(pkg: PinnedPackage) -> str:
    """Return a pip-installable spec that resolves to the pinned version.

    Plain distribution names are locked with an exact-version specifier while
    preserving any extras. Other sources (URLs, local paths/directories, VCS
    URLs) already identify a concrete distribution, so the original spec is
    reused and the exact version is enforced through the constraints file.
    """
    spec = pkg.package_or_url
    try:
        parsed = _parse_specifier(spec)
    except PipxError:
        return spec
    if parsed.valid_pep508 is None or parsed.valid_local_path is not None:
        return spec
    req = parsed.valid_pep508
    req.marker = None
    req.name = canonicalize_name(req.name)
    req.specifier = type(req.specifier)(f"=={pkg.version}")
    return str(req)


def _snapshot_exposed_symlinks(venv: Venv) -> List[Tuple[Path, Path]]:
    """Record (symlink, relative-target) pairs in bin/man dirs pointing at the venv."""
    recorded: List[Tuple[Path, Path]] = []
    for resource_dir in (paths.ctx.bin_dir, paths.ctx.man_dir):
        if not resource_dir.is_dir():
            continue
        for link in resource_dir.rglob("*"):
            if not link.is_symlink():
                continue
            try:
                target = link.readlink()
            except OSError:
                continue
            resolved_target = (link.parent / target).resolve()
            try:
                resolved_target.relative_to(venv.root.resolve())
            except ValueError:
                continue
            recorded.append((link, target))
    return recorded


def _restore_exposed_symlinks(recorded: List[Tuple[Path, Path]]) -> None:
    for link, target in recorded:
        try:
            if link.is_symlink() or link.exists():
                safe_unlink(link)
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)
        except OSError as exc:
            logger.warning(f"Could not restore exposed command {link}: {exc}")


@contextmanager
def preserve_pinned_venv(venv: Venv, pinned: Dict[str, PinnedPackage]) -> Iterator[None]:
    """Keep an entire pinned venv recoverable for the duration of a command.

    On any failure the venv directory, its pipx metadata and the commands it
    exposes are restored to the state captured when the command started, so a
    failed upgrade/reinstall can simply be retried after the underlying
    problem (e.g. an unavailable package source) is fixed.
    """
    if not pinned:
        yield
        return

    backup_root = Path(tempfile.mkdtemp(prefix=f"{venv.root.name}-backup-", dir=str(paths.ctx.venvs)))
    backup_dir = backup_root / venv.root.name
    symlinks = _snapshot_exposed_symlinks(venv)
    logger.info(f"Backing up pinned venv {venv.root} to {backup_dir}")
    shutil.copytree(venv.root, backup_dir, symlinks=True)

    def _rollback() -> None:
        logger.warning(
            pipx_wrap(
                f"""
                Rolling back changes to pinned venv {venv.name} after a
                failed operation. Restoring the original packages,
                interpreter and exposed commands.
                """
            )
        )
        if venv.root.exists():
            rmdir(venv.root, safe_rm=False)
        shutil.copytree(backup_dir, venv.root, symlinks=True)
        _restore_exposed_symlinks(symlinks)
        # The backup is no longer needed once the venv has been restored.
        _remove_temp_dir(backup_root)

    try:
        yield
    except BaseException:
        _rollback()
        raise
    else:
        _remove_temp_dir(backup_root)


def verify_pins_after_operation(venv: Venv, pinned: Dict[str, PinnedPackage]) -> None:
    """Ensure all pinned distributions are still installed at their locked versions."""
    installed = get_installed_versions(venv)
    problems: List[str] = []
    for pkg in pinned.values():
        actual = installed.get(canonicalize_name(pkg.name))
        if actual is None:
            problems.append(f"pinned package {pkg.name} is no longer installed in venv {venv.name}")
        elif actual != pkg.version:
            problems.append(f"pinned package {pkg.name} was changed from {pkg.version} to {actual} in venv {venv.name}")
    if problems:
        raise PipxError(
            "Refusing to keep an environment that violates its pins:\n  - " + "\n  - ".join(problems),
            wrap_message=False,
        )


def restore_pin_metadata(venv: Venv, pinned: Dict[str, PinnedPackage]) -> None:
    """Re-apply the pinned flag and locked source metadata after (re)installation.

    Installation rewrites each package's metadata entry, so the pin
    information would otherwise be silently dropped. Only the pin-related
    fields are forced back; freshly discovered apps, paths and the actually
    installed version are kept.
    """
    metadata = venv.pipx_metadata
    for pkg in pinned.values():
        if pkg.is_main_package:
            info = metadata.main_package
            if info.package is None or canonicalize_name(info.package) != canonicalize_name(pkg.name):
                raise PipxError(
                    f"Internal Error: expected main package {pkg.name} after reinstall but found "
                    f"{info.package!r} in venv {venv.name}.",
                    wrap_message=False,
                )
            if info.package_version != pkg.version:
                raise PipxError(
                    f"Pinned package {pkg.name} {pkg.version} could not be installed in venv {venv.name}; "
                    f"the environment now contains version {info.package_version}.",
                    wrap_message=False,
                )
            metadata.main_package = PackageInfo(
                **{**info.__dict__, "pinned": True, "package_or_url": pkg.package_or_url}
            )
        else:
            # Injected package dictionary keys may carry a suffix while
            # PackageInfo.package keeps the bare distribution name.
            injected_info = next(
                (
                    candidate
                    for candidate in metadata.injected_packages.values()
                    if candidate.package is not None
                    and canonicalize_name(candidate.package) == canonicalize_name(pkg.name)
                ),
                None,
            )
            if injected_info is None:
                raise PipxError(
                    f"Pinned injected package {pkg.name} {pkg.version} is missing after reinstall of venv {venv.name}.",
                    wrap_message=False,
                )
            if injected_info.package_version != pkg.version:
                raise PipxError(
                    f"Pinned injected package {pkg.name} {pkg.version} could not be installed in venv "
                    f"{venv.name}; the environment now contains version {injected_info.package_version}.",
                    wrap_message=False,
                )
            restored = PackageInfo(**{**injected_info.__dict__, "pinned": True, "package_or_url": pkg.package_or_url})
            for key, candidate in metadata.injected_packages.items():
                if candidate is injected_info:
                    metadata.injected_packages[key] = restored
                    break
    metadata.write()
