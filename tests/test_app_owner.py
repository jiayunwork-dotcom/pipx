from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path  # noqa: TCH003
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest  # type: ignore[import-not-found]

from helpers import run_pipx_cli
from pipx import paths
from pipx.commands.common import _symlink_package_resource
from pipx.pipx_metadata_file import PackageInfo, PipxMetadata


@pytest.fixture()
def app_owner_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    home = tmp_path / "pipxhome"
    bin_dir = tmp_path / "bindir"
    man_dir = tmp_path / "mandir"
    shared_libs = tmp_path / "shared-libs"
    home.mkdir()
    bin_dir.mkdir()
    man_dir.mkdir()

    monkeypatch.setattr(paths, "OVERRIDE_PIPX_HOME", home)
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_BIN_DIR", bin_dir)
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_MAN_DIR", man_dir)
    monkeypatch.setattr(paths, "OVERRIDE_PIPX_SHARED_LIBS", shared_libs)
    paths.ctx.make_local()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")

    yield SimpleNamespace(home=home, bin_dir=bin_dir, man_dir=man_dir, tmp_path=tmp_path)

    paths.ctx.make_local()


def make_fake_venv(
    home: Path,
    venv_name: str,
    *,
    command: str = "shared",
    output: str,
    executable: bool = True,
    apps: Optional[List[str]] = None,
) -> Tuple[Path, Path]:
    venv_dir = home / "venvs" / venv_name
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    app_path = bin_dir / command
    app_path.write_text(f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(output)}\n", encoding="utf-8")
    app_path.chmod(0o755 if executable else 0o644)

    python_path = bin_dir / "python"
    if not python_path.exists():
        python_path.symlink_to(sys.executable)
    python3_path = bin_dir / "python3"
    if not python3_path.exists():
        python3_path.symlink_to(sys.executable)

    metadata = PipxMetadata(venv_dir, read=False)
    metadata.python_version = sys.version.split()[0]
    metadata.main_package = PackageInfo(
        package=f"package-{venv_name}",
        package_or_url=f"package-{venv_name}==1.0.0",
        pip_args=[],
        include_dependencies=False,
        include_apps=True,
        apps=apps if apps is not None else [command],
        app_paths=[app_path],
        apps_of_dependencies=[],
        app_paths_of_dependencies={},
        package_version="1.0.0",
    )
    metadata.write()
    return venv_dir, app_path


def read_list_json(capsys: pytest.CaptureFixture[str]) -> Dict[str, Any]:
    # Discard human-readable output from earlier CLI calls in this test.
    capsys.readouterr()
    assert run_pipx_cli(["list", "--json"]) == 0
    captured = capsys.readouterr()
    json_start = captured.out.find("{")
    assert json_start >= 0, captured.out
    return json.loads(captured.out[json_start:])


def run_shared_command(bin_dir: Path) -> str:
    process = subprocess.run(
        [str(bin_dir / "shared")],
        check=False,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert process.returncode == 0, process.stderr
    return process.stdout.strip()


def read_owner_state(home: Path) -> Dict[str, Dict[str, Any]]:
    return json.loads((home / "app_owners.json").read_text(encoding="utf-8"))


def test_two_envs_switch_same_command_and_generation(
    app_owner_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    home = app_owner_env.home
    bin_dir = app_owner_env.bin_dir
    env_a, app_a = make_fake_venv(home, "env-a", output="A")
    env_b, app_b = make_fake_venv(home, "env-b", output="B")

    # An ordinary pipx-created link from the first installed environment.
    entry = bin_dir / "shared"
    entry.symlink_to(app_a)

    assert run_pipx_cli(["app-owner", "shared", "env-b", "--expect", "0"]) == 0
    assert run_shared_command(bin_dir) == "B"
    data = read_list_json(capsys)
    assert data["app_owners"] == {"shared": {"venv": "env-b", "generation": 1, "state": "active"}}
    assert entry.resolve() == app_b.resolve()

    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "1"]) == 0
    assert run_shared_command(bin_dir) == "A"
    data = read_list_json(capsys)
    assert data["app_owners"] == {"shared": {"venv": "env-a", "generation": 2, "state": "active"}}
    assert entry.resolve() == app_a.resolve()

    # Selecting the same environment still consumes a generation.
    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "2"]) == 0
    assert run_shared_command(bin_dir) == "A"
    data = read_list_json(capsys)
    assert data["app_owners"] == {"shared": {"venv": "env-a", "generation": 3, "state": "active"}}
    assert read_owner_state(home)["shared"] == {"venv": "env-a", "generation": 3}


@pytest.mark.parametrize(
    ("name", "venv", "expect"),
    [
        ("", "env-a", "0"),
        ("bad/name", "env-a", "0"),
        (".", "env-a", "0"),
        ("..", "env-a", "0"),
        ("bad\0name", "env-a", "0"),
        ("shared", "missing-env", "0"),
        ("shared", "env-a", "-1"),
        ("shared", "env-a", "not-an-int"),
        ("shared", "env-a", ""),
    ],
)
def test_invalid_arguments_fail_without_change(
    app_owner_env: SimpleNamespace,
    name: str,
    venv: str,
    expect: str,
) -> None:
    make_fake_venv(app_owner_env.home, "env-a", output="A")

    argv = ["app-owner", name, venv, "--expect", expect]
    assert run_pipx_cli(argv) == 1
    assert not (app_owner_env.home / "app_owners.json").exists()
    assert not (app_owner_env.bin_dir / "shared").exists()


def test_missing_expect_fails(app_owner_env: SimpleNamespace) -> None:
    make_fake_venv(app_owner_env.home, "env-a", output="A")
    assert run_pipx_cli(["app-owner", "shared", "env-a"]) == 1
    assert not (app_owner_env.home / "app_owners.json").exists()


def test_metadata_and_executable_must_be_available(app_owner_env: SimpleNamespace) -> None:
    home = app_owner_env.home
    make_fake_venv(home, "metadata-only", command="other", output="OTHER", apps=["other"])
    make_fake_venv(home, "not-executable", command="shared", output="NOPE", executable=False)

    assert run_pipx_cli(["app-owner", "shared", "metadata-only", "--expect", "0"]) == 1
    assert run_pipx_cli(["app-owner", "shared", "not-executable", "--expect", "0"]) == 1
    assert not (home / "app_owners.json").exists()


def test_generation_mismatch_leaves_choice_unchanged(
    app_owner_env: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    home = app_owner_env.home
    bin_dir = app_owner_env.bin_dir
    _, app_a = make_fake_venv(home, "env-a", output="A")
    make_fake_venv(home, "env-b", output="B")

    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "0"]) == 0
    assert run_pipx_cli(["app-owner", "shared", "env-b", "--expect", "0"]) == 1
    assert run_pipx_cli(["app-owner", "shared", "env-b", "--expect", "99"]) == 1

    assert run_shared_command(bin_dir) == "A"
    data = read_list_json(capsys)
    assert data["app_owners"]["shared"] == {"venv": "env-a", "generation": 1, "state": "active"}
    assert (bin_dir / "shared").resolve() == app_a.resolve()
    assert read_owner_state(home)["shared"] == {"venv": "env-a", "generation": 1}


@pytest.mark.parametrize("occupancy", ["file", "directory", "foreign-symlink", "other-env-symlink"])
def test_blocked_entry_is_reported_and_selection_does_not_change(
    app_owner_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    occupancy: str,
) -> None:
    home = app_owner_env.home
    bin_dir = app_owner_env.bin_dir
    entry = bin_dir / "shared"
    make_fake_venv(home, "env-a", output="A")
    env_b, app_b = make_fake_venv(home, "env-b", output="B")

    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "0"]) == 0
    assert entry.is_symlink()

    entry.unlink()
    if occupancy == "file":
        entry.write_text("external regular file", encoding="utf-8")
    elif occupancy == "directory":
        entry.mkdir()
    elif occupancy == "foreign-symlink":
        entry.symlink_to("/usr/bin/true")
    else:
        entry.symlink_to(app_b)

    assert run_pipx_cli(["app-owner", "shared", "env-b", "--expect", "1"]) == 1

    data = read_list_json(capsys)
    assert data["app_owners"]["shared"] == {"venv": "env-a", "generation": 1, "state": "blocked"}
    assert read_owner_state(home)["shared"] == {"venv": "env-a", "generation": 1}

    if occupancy == "file":
        assert entry.read_text(encoding="utf-8") == "external regular file"
    elif occupancy == "directory":
        assert entry.is_dir()
    elif occupancy == "foreign-symlink":
        assert os.readlink(entry) == "/usr/bin/true"
    else:
        assert os.readlink(entry) == str(app_b)
        assert env_b.exists()


def test_force_install_of_another_env_cannot_take_over(app_owner_env: SimpleNamespace) -> None:
    home = app_owner_env.home
    bin_dir = app_owner_env.bin_dir
    _, app_a = make_fake_venv(home, "env-a", output="A")
    _, app_b = make_fake_venv(home, "env-b", output="B")

    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "0"]) == 0

    # This is the app-exposure step used by `pipx install --force`.
    _symlink_package_resource(bin_dir, app_b, force=True, executable=True)

    assert (bin_dir / "shared").resolve() == app_a.resolve()
    assert run_shared_command(bin_dir) == "A"
    assert read_owner_state(home)["shared"] == {"venv": "env-a", "generation": 1}


def test_uninstall_selected_then_reinstall_requires_reselect(
    app_owner_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = app_owner_env.home
    bin_dir = app_owner_env.bin_dir
    entry = bin_dir / "shared"
    _, app_a = make_fake_venv(home, "env-a", output="A")

    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "0"]) == 0
    assert run_shared_command(bin_dir) == "A"

    assert run_pipx_cli(["uninstall", "env-a"]) == 0
    assert not os.path.lexists(entry)

    data = read_list_json(capsys)
    assert data["app_owners"]["shared"] == {"venv": "env-a", "generation": 2, "state": "inactive"}
    assert read_owner_state(home)["shared"] == {
        "venv": "env-a",
        "generation": 2,
        "uninstalled": True,
    }

    # Recreate the same venv name and run the same exposure action as install.
    _, new_app_a = make_fake_venv(home, "env-a", output="A2")
    _symlink_package_resource(bin_dir, new_app_a, force=True, executable=True)
    assert not os.path.lexists(entry)

    data = read_list_json(capsys)
    assert data["app_owners"]["shared"] == {"venv": "env-a", "generation": 2, "state": "inactive"}

    # The old generation is now stale; the new current generation is 2.
    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "1"]) == 1
    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "2"]) == 0
    assert run_shared_command(bin_dir) == "A2"

    data = read_list_json(capsys)
    assert data["app_owners"]["shared"] == {"venv": "env-a", "generation": 3, "state": "active"}
    assert entry.resolve() == new_app_a.resolve()
    assert read_owner_state(home)["shared"] == {"venv": "env-a", "generation": 3}


def test_uninstall_other_venv_does_not_change_owner(
    app_owner_env: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = app_owner_env.home
    bin_dir = app_owner_env.bin_dir
    entry = bin_dir / "shared"
    _, app_a = make_fake_venv(home, "env-a", output="A")
    env_b, _ = make_fake_venv(home, "env-b", output="B")

    assert run_pipx_cli(["app-owner", "shared", "env-a", "--expect", "0"]) == 0
    assert entry.resolve() == app_a.resolve()

    assert run_pipx_cli(["uninstall", "env-b"]) == 0
    assert not env_b.exists()

    assert run_shared_command(bin_dir) == "A"
    data = read_list_json(capsys)
    assert data["app_owners"]["shared"] == {"venv": "env-a", "generation": 1, "state": "active"}
    assert entry.resolve() == app_a.resolve()
