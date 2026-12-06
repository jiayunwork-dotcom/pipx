import json
import subprocess
from pathlib import Path

from helpers import get_venv_installed_version, get_venv_pipx_metadata, run_pipx_cli
from package_info import PKG
from pipx import paths


def test_upgrade_keeps_pinned_injected_package_without_include_injected(pipx_temp_env, capsys):
    # The main package is upgraded, but an injected package is pinned. Even
    # though `--include-injected` is not passed, the pin must be protected
    # against changes pulled in by the main package's upgrade.
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["inject", "pylint", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pylint", "--injected-only"])

    assert not run_pipx_cli(["upgrade", "pylint"])

    assert get_venv_installed_version("pylint", "black") == "22.8.0"
    metadata = get_venv_pipx_metadata("pylint")
    black_info = metadata["injected_packages"]["black"]
    assert black_info["pinned"] is True
    assert black_info["package_version"] == "22.8.0"
    assert black_info["package_or_url"] == PKG["black"]["spec"]


def test_upgrade_include_injected_keeps_pins(pipx_temp_env, caplog):
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["inject", "pylint", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pylint"])

    assert not run_pipx_cli(["upgrade", "pylint", "--include-injected"])

    assert "Not upgrading pinned package pylint" in caplog.text
    assert "Not upgrading pinned package black in venv pylint" in caplog.text
    assert get_venv_installed_version("pylint", "pylint") == "3.0.4"
    assert get_venv_installed_version("pylint", "black") == "22.8.0"

    metadata = get_venv_pipx_metadata("pylint")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["main_package"]["package_or_url"] == PKG["pylint"]["spec"]
    assert metadata["injected_packages"]["black"]["pinned"] is True


def test_upgrade_fails_when_pinned_version_does_not_match_environment(pipx_temp_env):
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["isort"]["spec"].replace("5.6.4", "5.13.2")])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    metadata_path = Path(paths.ctx.venvs) / "pycowsay" / "pipx_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["injected_packages"]["isort"]["package_version"] = "5.6.4"
    metadata_path.write_text(json.dumps(metadata, indent=4, sort_keys=True), encoding="utf-8")

    assert run_pipx_cli(["upgrade", "pycowsay"]) == 1

    # Nothing was modified: the actually installed package and the metadata
    # both remain as they were.
    assert get_venv_installed_version("pycowsay", "isort") == "5.13.2"
    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["injected_packages"]["isort"]["pinned"] is True
    assert metadata["injected_packages"]["isort"]["package_version"] == "5.6.4"


def test_upgrade_fails_when_pinned_package_is_missing(pipx_temp_env, capsys):
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["isort"]["spec"].replace("5.6.4", "5.13.2")])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    venv_python = Path(paths.ctx.venvs) / "pycowsay" / "bin" / "python"
    subprocess.run([str(venv_python), "-m", "pip", "uninstall", "-y", "isort"], check=True, capture_output=True)

    assert run_pipx_cli(["upgrade", "pycowsay"]) == 1
    assert "is not installed" in capsys.readouterr().err

    # The pin itself and the rest of the environment survive the failed run.
    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["injected_packages"]["isort"]["pinned"] is True
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"


def test_upgrade_keeps_pin_compatible_result_instead_of_upgrading(pipx_temp_env):
    # pylint 3.0.4 requires astroid 3.0.x while the cached upgrade target
    # pylint 3.1.0 requires astroid>=3.1.0. With astroid pinned at 3.0.3, the
    # only pin-compatible result is the already installed version, so pip must
    # keep pylint at 3.0.4 rather than moving either distribution.
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["inject", "--force", "pylint", "astroid==3.0.3"])
    assert not run_pipx_cli(["pin", "pylint", "--injected-only"])

    assert not run_pipx_cli(["upgrade", "pylint"])

    assert get_venv_installed_version("pylint", "pylint") == "3.0.4"
    assert get_venv_installed_version("pylint", "astroid") == "3.0.3"
    metadata = get_venv_pipx_metadata("pylint")
    assert metadata["main_package"]["package_version"] == "3.0.4"
    assert metadata["injected_packages"]["astroid"]["pinned"] is True


def test_upgrade_failure_rolls_back_pinned_environment(pipx_temp_env, tmp_path):
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["isort"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    # Make the main package's recorded install source unresolvable. The
    # upgrade cannot produce an install result, which must abort with exit 1
    # while fully preserving the pinned environment.
    metadata_path = Path(paths.ctx.venvs) / "pycowsay" / "pipx_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["main_package"]["package_or_url"] = str(tmp_path / "vanished-project")
    metadata_path.write_text(json.dumps(metadata, indent=4, sort_keys=True), encoding="utf-8")

    assert run_pipx_cli(["upgrade", "pycowsay"]) == 1

    assert _venv_is_intact("pycowsay")
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"
    assert get_venv_installed_version("pycowsay", "isort") == "5.6.4"
    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["injected_packages"]["isort"]["pinned"] is True
    assert (Path(paths.ctx.bin_dir) / "pycowsay").exists()
    assert not list(Path(paths.ctx.venvs).glob("pycowsay-backup-*"))


def _venv_is_intact(venv_name: str) -> bool:
    return (Path(paths.ctx.venvs) / venv_name / "bin" / "python").exists()


def test_upgrade_without_pins_behaves_as_before(pipx_temp_env, capsys):
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["upgrade", "pylint"])
    captured = capsys.readouterr()
    assert "upgraded package pylint from 3.0.4 to 3.1.0" in captured.out
