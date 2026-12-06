import sys
from pathlib import Path
from typing import List, Sequence

from packaging.utils import canonicalize_name

from pipx.commands.inject import inject_dep
from pipx.commands.install import install
from pipx.commands.pin import (
    collect_pinned_packages,
    pinned_spec,
    preserve_pinned_venv,
    remove_constraints_file,
    restore_pin_metadata,
    verify_pinned_packages_installed,
    verify_pins_after_operation,
    write_pins_constraints_file,
)
from pipx.commands.uninstall import uninstall
from pipx.constants import (
    EXIT_CODE_OK,
    EXIT_CODE_REINSTALL_INVALID_PYTHON,
    EXIT_CODE_REINSTALL_VENV_NONEXISTENT,
    ExitCode,
)
from pipx.emojis import error, sleep
from pipx.util import PipxError
from pipx.venv import Venv, VenvContainer


def reinstall(
    *,
    venv_dir: Path,
    local_bin_dir: Path,
    local_man_dir: Path,
    python: str,
    verbose: bool,
    force_reinstall_shared_libs: bool = False,
    python_flag_passed: bool = False,
) -> ExitCode:
    """Returns pipx exit code."""
    if not venv_dir.exists():
        print(f"Nothing to reinstall for {venv_dir.name} {sleep}")
        return EXIT_CODE_REINSTALL_VENV_NONEXISTENT

    try:
        Path(python).relative_to(venv_dir)
    except ValueError:
        pass
    else:
        print(
            f"{error} Error, the python executable would be deleted!",
            "Change it using the --python option or PIPX_DEFAULT_PYTHON environment variable.",
        )
        return EXIT_CODE_REINSTALL_INVALID_PYTHON

    venv = Venv(venv_dir, verbose=verbose)
    venv.check_upgrade_shared_libs(
        pip_args=venv.pipx_metadata.main_package.pip_args, verbose=verbose, force_upgrade=force_reinstall_shared_libs
    )

    # Snapshot pins from the metadata before anything is removed. The same
    # snapshot drives both the rollback (if the reinstall fails) and the
    # re-application of the pins once the new environment is ready.
    pinned_packages = collect_pinned_packages(venv)
    if pinned_packages:
        verify_pinned_packages_installed(venv, pinned_packages)
        constraints_file = write_pins_constraints_file(venv, pinned_packages)
    else:
        constraints_file = None

    # Keep every detail needed to recreate the environment after uninstall().
    main_package_name = venv.main_package_name
    main_package = venv.pipx_metadata.main_package
    venv_args = list(venv.pipx_metadata.venv_args)
    injected_packages = dict(venv.pipx_metadata.injected_packages)

    if main_package.package_or_url is not None:
        package_or_url = main_package.package_or_url
    else:
        package_or_url = main_package_name

    if main_package_name in pinned_packages:
        main_spec = pinned_spec(pinned_packages[main_package_name])
    else:
        main_spec = package_or_url

    try:
        with preserve_pinned_venv(venv, pinned_packages):
            uninstall(
                venv_dir,
                local_bin_dir,
                local_man_dir,
                verbose,
                update_app_owner_state=False,
            )

            # in case legacy original dir name
            venv_dir = venv_dir.with_name(canonicalize_name(venv_dir.name))

            # install main package first
            install(
                venv_dir,
                [main_package_name],
                [main_spec],
                local_bin_dir,
                local_man_dir,
                python,
                list(main_package.pip_args),
                venv_args,
                verbose,
                force=True,
                reinstall=True,
                include_dependencies=main_package.include_dependencies,
                preinstall_packages=[],
                suffix=main_package.suffix,
                python_flag_passed=python_flag_passed,
                constraints_file=constraints_file,
            )

            # now install injected packages
            for injected_name, injected_package in injected_packages.items():
                if injected_package.package_or_url is None:
                    # This should never happen, but package_or_url is type
                    #   Optional[str] so mypy thinks it could be None
                    raise PipxError(f"Internal Error injecting package {injected_package} into {venv.name}")
                injected_spec = (
                    pinned_spec(pinned_packages[injected_package.package])
                    if injected_package.package in pinned_packages
                    else injected_package.package_or_url
                )
                inject_dep(
                    venv_dir,
                    injected_name,
                    injected_spec,
                    list(injected_package.pip_args),
                    verbose=verbose,
                    include_apps=injected_package.include_apps,
                    include_dependencies=injected_package.include_dependencies,
                    force=True,
                    constraints_file=constraints_file,
                )

            if pinned_packages:
                new_venv = Venv(venv_dir, verbose=verbose)
                verify_pins_after_operation(new_venv, pinned_packages)
                restore_pin_metadata(new_venv, pinned_packages)
    finally:
        if constraints_file is not None:
            remove_constraints_file(constraints_file)

    # Any failure to install will raise PipxError, otherwise success
    return EXIT_CODE_OK


def reinstall_all(
    venv_container: VenvContainer,
    local_bin_dir: Path,
    local_man_dir: Path,
    python: str,
    verbose: bool,
    *,
    skip: Sequence[str],
    python_flag_passed: bool = False,
) -> ExitCode:
    """Returns pipx exit code."""
    failed: List[str] = []
    reinstalled: List[str] = []

    # iterate on all packages and reinstall them
    # for the first one, we also trigger
    # a reinstall of shared libs beforehand
    first_reinstall = True
    for venv_dir in venv_container.iter_venv_dirs():
        if venv_dir.name in skip:
            continue
        try:
            reinstall(
                venv_dir=venv_dir,
                local_bin_dir=local_bin_dir,
                local_man_dir=local_man_dir,
                python=python,
                verbose=verbose,
                force_reinstall_shared_libs=first_reinstall,
                python_flag_passed=python_flag_passed,
            )
        except PipxError as e:
            print(e, file=sys.stderr)
            failed.append(venv_dir.name)
        else:
            first_reinstall = False
            reinstalled.append(venv_dir.name)
    if len(reinstalled) == 0:
        print(f"No packages reinstalled after running 'pipx reinstall-all' {sleep}")
    if len(failed) > 0:
        raise PipxError(f"The following package(s) failed to reinstall: {', '.join(failed)}")
    # Any failure to install will raise PipxError, otherwise success
    return EXIT_CODE_OK
