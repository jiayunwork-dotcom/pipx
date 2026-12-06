import json
import subprocess
import sys
from pathlib import Path

from helpers import get_venv_installed_version, get_venv_pipx_metadata, run_pipx_cli
from package_info import PKG
from pipx import paths


def _venv_python(venv_name: str) -> Path:
    return Path(paths.ctx.venvs) / venv_name / "bin" / "python"


def test_reinstall_preserves_pins_and_sources(pipx_temp_env):
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["inject", "pylint", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pylint"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pylint"])

    # The pinned distributions are still installed at exactly the locked versions.
    assert get_venv_installed_version("pylint", "pylint") == "3.0.4"
    assert get_venv_installed_version("pylint", "black") == "22.8.0"

    metadata = get_venv_pipx_metadata("pylint")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["main_package"]["package_version"] == "3.0.4"
    assert metadata["main_package"]["package_or_url"] == PKG["pylint"]["spec"]
    assert metadata["injected_packages"]["black"]["pinned"] is True
    assert metadata["injected_packages"]["black"]["package_version"] == "22.8.0"
    assert metadata["injected_packages"]["black"]["package_or_url"] == PKG["black"]["spec"]

    # The exposed commands still exist.
    for app in ("pylint", "pylint-config", "pyreverse", "symilar"):
        assert (Path(paths.ctx.bin_dir) / app).exists()


def test_reinstall_uses_requested_interpreter_and_keeps_pins(pipx_temp_env):
    assert not run_pipx_cli(["install", PKG["pycowsay"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    # The new environment runs on the requested interpreter.
    completed = subprocess.run(
        [str(_venv_python("pycowsay")), "-c", "import sys; print(sys.executable)"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert Path(completed.stdout.strip()).resolve() == Path(sys.executable).resolve()

    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["main_package"]["package_version"] == "0.0.0.2"
    assert metadata["main_package"]["package_or_url"] == PKG["pycowsay"]["spec"]
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"


def test_reinstall_keeps_bare_source_when_originally_installed_by_name(pipx_temp_env):
    # A name-only install records the bare distribution name as its source;
    # pinning locks the version for reinstall while preserving that source.
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["pin", "pycowsay"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])

    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["main_package"]["package_or_url"] == "pycowsay"
    assert metadata["main_package"]["package_version"] == "0.0.0.2"
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"


def test_reinstall_preflight_failure_leaves_environment_untouched(pipx_temp_env):
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", "isort==5.13.2"])
    assert not run_pipx_cli(["pin", "pycowsay", "--injected-only"])

    metadata_path = Path(paths.ctx.venvs) / "pycowsay" / "pipx_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["injected_packages"]["isort"]["package_version"] = "5.6.4"
    metadata_path.write_text(json.dumps(metadata, indent=4, sort_keys=True), encoding="utf-8")

    assert run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"]) == 1

    # The venv was never uninstalled: interpreter, packages and metadata remain.
    assert _venv_python("pycowsay").exists()
    assert get_venv_installed_version("pycowsay", "isort") == "5.13.2"
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"
    assert (Path(paths.ctx.bin_dir) / "pycowsay").exists()
    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["injected_packages"]["isort"]["pinned"] is True


def test_reinstall_failure_rolls_back_and_can_be_retried(pipx_temp_env, monkeypatch):
    assert not run_pipx_cli(["install", "pycowsay"])
    assert not run_pipx_cli(["inject", "pycowsay", PKG["black"]["spec"]])
    assert not run_pipx_cli(["pin", "pycowsay"])

    # Point pip at an unreachable index so the reinstall cannot fetch the
    # pinned distributions after the old venv has been removed.
    monkeypatch.setenv("PIP_INDEX_URL", "http://127.0.0.1:9/simple/")

    assert run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"]) == 1

    # Full rollback: original interpreter, packages, metadata and commands.
    assert _venv_python("pycowsay").exists()
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"
    assert get_venv_installed_version("pycowsay", "black") == "22.8.0"
    assert (Path(paths.ctx.bin_dir) / "pycowsay").exists()
    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["injected_packages"]["black"]["pinned"] is True
    # No leftover backup directory.
    assert not list(Path(paths.ctx.venvs).glob("pycowsay-backup-*"))

    # Once the package source is available again, the retry succeeds and the
    # pins are still honored.
    monkeypatch.delenv("PIP_INDEX_URL", raising=False)
    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pycowsay"])
    assert get_venv_installed_version("pycowsay", "pycowsay") == "0.0.0.2"
    assert get_venv_installed_version("pycowsay", "black") == "22.8.0"
    metadata = get_venv_pipx_metadata("pycowsay")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["injected_packages"]["black"]["pinned"] is True


def test_reinstall_without_pins_behaves_as_before(pipx_temp_env):
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pylint"])

    metadata = get_venv_pipx_metadata("pylint")
    assert metadata["main_package"]["pinned"] is False
    assert get_venv_installed_version("pylint", "pylint") == "3.0.4"


def test_unpin_then_reinstall_drops_version_lock(pipx_temp_env):
    assert not run_pipx_cli(["install", PKG["pylint"]["spec"]])
    assert not run_pipx_cli(["pin", "pylint"])
    assert not run_pipx_cli(["unpin", "pylint"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, "pylint"])

    metadata = get_venv_pipx_metadata("pylint")
    assert metadata["main_package"]["pinned"] is False
    # The original source is reused; the local server only carries the cached
    # version, which reinstall picks up through the unchanged package spec.
    assert metadata["main_package"]["package_or_url"] == PKG["pylint"]["spec"]


def test_reinstall_keeps_pins_with_suffix(pipx_temp_env):
    suffix = "_pin"
    assert not run_pipx_cli(["install", PKG["black"]["spec"], "--suffix", suffix])
    assert not run_pipx_cli(["inject", f"black{suffix}", PKG["isort"]["spec"]])
    assert not run_pipx_cli(["pin", f"black{suffix}"])

    assert not run_pipx_cli(["reinstall", "--python", sys.executable, f"black{suffix}"])

    metadata = get_venv_pipx_metadata(f"black{suffix}")
    assert metadata["main_package"]["pinned"] is True
    assert metadata["main_package"]["package_version"] == "22.8.0"
    assert metadata["main_package"]["package_or_url"] == PKG["black"]["spec"]
    isort_info = next(iter(metadata["injected_packages"].values()))
    assert isort_info["pinned"] is True
    assert isort_info["package_version"] == "5.6.4"
    assert isort_info["package_or_url"] == PKG["isort"]["spec"]

    assert get_venv_installed_version(f"black{suffix}", "black") == "22.8.0"
    assert get_venv_installed_version(f"black{suffix}", "isort") == "5.6.4"
    assert (Path(paths.ctx.bin_dir) / f"black{suffix}").exists()
