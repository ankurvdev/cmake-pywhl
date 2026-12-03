"""
Integration test for cmake_pywhl.

Each subdirectory of tests/ that contains a CMakeLists.txt is a test case.
Each test folder must provide:

  CMakeLists.txt                          — cmake project with an `all_whl` target
  pyproject.toml                          — project build config
  tests/whl_install_test.py               — functional test run in both venvs
  tests/whl_install_files.txt             — glob patterns expected in runtime-venv site-packages
  tests/inplace_install_patterns.txt      — glob patterns expected in build-venv site-packages
  tests/inplace_py_edit_test.py   — run right after py_edit.patch (pre-rebuild)
  tests/inplace_cpp_edit_test.py  — run after cmake rebuild following cpp_edit.patch
  tests/inplace_py_add_test.py    — run after cmake rebuild following py_add.patch
  patches/py_edit.patch           — modifies local source files (e.g. Python scripts)
  patches/cpp_edit.patch          — patch applied to the FetchContent source repo
  patches/py_add.patch            — adds a new .py file + updates CMakeLists.txt
"""

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from setuptools_scm import get_version

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent


# Low-level helpers
def _run(
    cmd: list[str | Path],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [str(c) for c in cmd],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed (cwd={cwd or Path.cwd()}):\n"
            f"  {shlex.join(str(c) for c in cmd)}\n"
            f"--- stdout ---\n{result.stdout}\n"
            f"--- stderr ---\n{result.stderr}",
        )
    return result


def _log(msg: str) -> None:
    pass


def _make_venv(path: Path) -> None:
    _run([sys.executable, "-m", "venv", path])


def _venv_python(venv: Path) -> Path:
    if sys.platform == "win32":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _site_packages(venv: Path) -> Path:
    result = _run(
        # Windows returns venv path as the first element
        [
            _venv_python(venv),
            "-c",
            (
                "import site, pathlib;"
                "print(next(p for p in site.getsitepackages() if pathlib.Path(p).name == 'site-packages'))"
            ),
        ],
    )
    return Path(result.stdout.strip())


def _editable_files(sp: Path) -> list[Path]:
    return list(sp.glob("__editable__*.pth")) + list(sp.glob("__editable__*_finder.py"))


_UV = shutil.which("uv")
requires_uv = pytest.mark.skipif(_UV is None, reason="uv is required for the build-backend tests")
requires_ninja = pytest.mark.skipif(shutil.which("ninja") is None, reason="Ninja is required for the fresh-tree test")


def _uv_pip_install(
    python: Path,
    args: list[str | Path],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `uv pip install --python <python> <args...>` (raises on non-zero exit)."""
    return _run([str(_UV), "pip", "install", "--python", python, *args], env=env)


def _mtimes(files: list[Path]) -> dict[Path, float]:
    return {f: f.stat().st_mtime for f in files if f.exists()}


# Build-phase helpers
def _cmake_configure(
    source_dir: Path,
    build_dir: Path,
    python: Path,
    cmake_prefix: Path,
    *,
    generator: str | None = None,
) -> None:
    _run(
        [
            "cmake",
            source_dir,
            "-B",
            build_dir,
            *(["-G", generator] if generator else []),
            f"-DPython3_EXECUTABLE={python}",
            f"-DCMAKE_PREFIX_PATH={cmake_prefix}",
            f"-DFETCHCONTENT_BASE_DIR={(build_dir / '_fetchcontent').as_posix()}",
        ],
    )


def _cmake_build(build_dir: Path, target: str | None = None) -> None:
    cmd: list[str | Path] = ["cmake", "--build", build_dir, "--config", "Release"]
    if target:
        cmd += ["--target", target]
    _run(cmd)


def _setup_build(
    source_copy: Path,
    folder_name: str,
    build_dir: Path,
    build_venv: Path,
) -> tuple[Path, list[Path], list[Path]]:
    """Configure cmake, build extension + editable install + wheels.

    Returns (build_site_packages, editable_files, whl_files).
    """
    folder_copy = source_copy / "tests" / folder_name
    _make_venv(build_venv)
    build_python = _venv_python(build_venv)

    _cmake_configure(folder_copy, build_dir, build_python, cmake_prefix=source_copy)
    _cmake_build(build_dir)  # extension + editable install (ALL targets)
    _cmake_build(build_dir, "all_whl")  # generate .whl files

    build_sp = _site_packages(build_venv)
    editable = _editable_files(build_sp)
    whls = [whl for whl in build_dir.rglob("*.whl") if ".editable" not in whl.name]
    return build_sp, editable, whls


# Pattern-check helpers
def _assert_patterns_present(sp: Path, patterns_file: Path, *, label: str) -> list[str]:
    """Check every pattern in patterns_file exists under sp. Returns the patterns."""
    if not patterns_file.exists():
        return []
    patterns = [ln.strip() for ln in patterns_file.read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    for pattern in patterns:
        if not list(sp.glob(str(Path(pattern)))):
            files = "\n\t".join([f.as_posix() for f in sp.rglob("*") if f.is_file()])
            pytest.fail(f"[{label}] Expected pattern not found in {sp}: {pattern!r}. Files found: \n\t{files}")
    return patterns


def _assert_patterns_absent(sp: Path, patterns: list[str], *, label: str) -> None:
    for pattern in patterns:
        if list(sp.glob(str(Path(pattern)))):
            files = "\n\t".join([f.as_posix() for f in sp.rglob("*") if f.is_file()])
            pytest.fail(
                f"[{label}] Pattern {pattern!r} should NOT be present in {sp}"
                f" (editable install redirects to source instead of copying files). Files found: \n\t{files}",
            )


# Patch-phase helpers
@dataclass
class _TestCtx:
    source_copy: Path
    build_dir: Path
    build_python: Path
    patches_dir: Path
    test_scripts: Path
    editable_files: list[Path]


def _apply_patch(patch_file: Path, repo_root: Path) -> None:
    _run(["git", "-C", str(repo_root), "apply", "--whitespace=nowarn", str(patch_file)])


def _test_edit(ctx: _TestCtx) -> None:
    """Apply py_edit.patch + cpp_edit.patch, verify two-stage rebuild behaviour.

    Pre-rebuild  — Python changes are visible immediately; C++ is not yet recompiled.
    Post-rebuild — C++ changes are visible; editable install files are NOT regenerated
                   (cmake correctly detects them as up-to-date).
    """
    _apply_patch(ctx.patches_dir / "py_edit.patch", ctx.source_copy)

    # Apply upstream patch (e.g. C++ change) to the FetchContent source repo if present
    upstream_patch = ctx.patches_dir / "cpp_edit.patch"
    upstream_src = next((ctx.build_dir / "_fetchcontent").rglob("*/.git")).parent
    _run(["git", "-C", str(upstream_src), "apply", "--whitespace=nowarn", str(upstream_patch)])

    # Pre-rebuild: Python change visible, C++ unchanged
    pre_test = ctx.test_scripts / "inplace_py_edit_test.py"
    if pre_test.exists():
        _run([ctx.build_python, pre_test])

    # Rebuild: recompiles C++ but must NOT touch the editable install files
    ts_before = _mtimes(ctx.editable_files)
    _cmake_build(ctx.build_dir)
    ts_after = _mtimes(ctx.editable_files)

    for f in ctx.editable_files:
        if ts_before.get(f) != ts_after.get(f):
            pytest.fail(
                f"Editable install file {f.name} was unexpectedly regenerated after a "
                "source-only change (cmake should have considered it up-to-date)",
            )

    # Post-rebuild: C++ change now visible
    post_test = ctx.test_scripts / "inplace_cpp_edit_test.py"
    if post_test.exists():
        _run([ctx.build_python, post_test])


def _test_py_add(ctx: _TestCtx) -> None:
    """Apply py_add.patch, rebuild, verify editable was regenerated, run add test."""
    patch = ctx.patches_dir / "py_add.patch"
    if not patch.exists():
        return

    _apply_patch(patch, ctx.source_copy)

    ts_before = _mtimes(ctx.editable_files)
    _cmake_build(ctx.build_dir)
    ts_after = _mtimes(ctx.editable_files)

    if not any(ts_before.get(f) != ts_after.get(f) for f in ctx.editable_files):
        pytest.fail(
            "Expected editable install files to be regenerated after adding a new "
            "Python file (finder mapping must be updated)",
        )

    add_test = ctx.test_scripts / "inplace_py_add_test.py"
    if add_test.exists():
        _run([ctx.build_python, add_test])


# Parametrize over every folder that has a CMakeLists.txt
def _test_folder_names() -> list[str]:
    return [
        d.name
        for d in TESTS_DIR.iterdir()
        if d.is_dir() and not d.name.startswith(("_", ".")) and (d / "CMakeLists.txt").exists()
    ]


@pytest.fixture(params=_test_folder_names())
def folder_name(request: pytest.FixtureRequest) -> str:
    return request.param  # type: ignore[return-value]


def _backend_folder_names() -> list[str]:
    """Test folders that also ship a pyproject.toml (i.e. build via the PEP 517 backend)."""
    return [name for name in _test_folder_names() if (TESTS_DIR / name / "pyproject.toml").exists()]


@pytest.fixture(params=_backend_folder_names())
def backend_folder_name(request: pytest.FixtureRequest) -> str:
    return request.param  # type: ignore[return-value]


# Main integration test
def test_cmake_pywhl(folder_name: str, tmp_path: Path) -> None:
    folder = TESTS_DIR / folder_name
    test_scripts = folder / "tests"
    patches_dir = folder / "patches"

    source_copy = tmp_path / "source"
    build_dir = tmp_path / "build"
    build_venv = tmp_path / "build_venv"
    runtime_venv = tmp_path / "runtime_venv"
    build_dir.mkdir()

    _log("copying repo source tree")
    shutil.copytree(
        REPO_ROOT,
        source_copy,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
    )
    _log("building PyWhlConfig.cmake")
    _run([sys.executable, source_copy / "build.py", source_copy / "PyWhlConfig.cmake"])

    # 1. cmake configure + build
    _log("cmake configure + build")
    build_sp, editable, whl_files = _setup_build(source_copy, folder_name, build_dir, build_venv)
    build_python = _venv_python(build_venv)
    _log(f"editable files: {[f.name for f in editable]}")
    _log(f"wheel files: {[f.name for f in whl_files]}")

    if not editable:
        pytest.fail("No editable install files (*.pth / *_finder.py) found in build venv")
    if not whl_files:
        pytest.fail("No .whl files found in build directory after cmake build")

    # 2. Install wheels into runtime venv
    _log("installing wheels into runtime venv")
    _make_venv(runtime_venv)
    runtime_python = _venv_python(runtime_venv)
    _run([runtime_python, "-m", "pip", "install", "--no-index", *whl_files])
    runtime_sp = _site_packages(runtime_venv)

    # 3. Verify file presence
    _log("checking installed file patterns")
    whl_patterns = _assert_patterns_present(
        runtime_sp,
        test_scripts / "whl_install_files.txt",
        label="runtime-venv",
    )
    _assert_patterns_present(
        build_sp,
        test_scripts / "inplace_install_patterns.txt",
        label="build-venv",
    )

    # 4. Editable install: whl files must NOT be directly in build venv
    _assert_patterns_absent(build_sp, whl_patterns, label="build-venv editable check")

    # 5. Functional test in build venv (via editable install)
    _log("functional test — build venv (editable install)")
    whl_install_test = test_scripts / "whl_install_test.py"
    if whl_install_test.exists():
        _run([build_python, whl_install_test])

    ctx = _TestCtx(
        source_copy=source_copy,
        build_dir=build_dir,
        build_python=build_python,
        patches_dir=patches_dir,
        test_scripts=test_scripts,
        editable_files=editable,
    )

    # 6. Source-change patch: visible immediately, no editable regeneration on rebuild
    _log("patch phase — py_edit + cpp_edit")
    _test_edit(ctx)

    # 7. File-add patch: editable must be regenerated on rebuild
    _log("patch phase — py_add")
    _test_py_add(ctx)

    # 8. Delete build venv + source to prove wheel is self-contained
    _log("removing build venv + source; verifying wheel is self-contained")
    shutil.rmtree(build_venv)
    shutil.rmtree(source_copy / "tests" / folder_name)

    # 9. Functional test in runtime venv (standalone wheel install)
    _log("functional test — runtime venv (wheel install)")
    if whl_install_test.exists():
        _run([runtime_python, whl_install_test])


@requires_ninja
def test_all_whl_builds_in_a_fresh_ninja_tree(folder_name: str, tmp_path: Path) -> None:
    """`all_whl` is the first target built after configuring a Ninja tree."""
    source_copy = tmp_path / "source"
    build_dir = tmp_path / "build"
    build_venv = tmp_path / "build_venv"
    shutil.copytree(
        REPO_ROOT,
        source_copy,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
    )
    _run([sys.executable, source_copy / "build.py", source_copy / "PyWhlConfig.cmake"])
    _make_venv(build_venv)

    _cmake_configure(
        source_copy / "tests" / folder_name,
        build_dir,
        _venv_python(build_venv),
        source_copy,
        generator="Ninja",
    )
    _cmake_build(build_dir, "all_whl")

    if not [whl for whl in build_dir.rglob("*.whl") if ".editable" not in whl.name]:
        pytest.fail(f"all_whl produced no wheel under {build_dir}")


# PEP 517 build-backend tests (cmake_pywhl.build)
def _prepare_backend_env(tmp_path: Path) -> tuple[Path, Path]:
    """Copy the repo, create a venv, and install the cmake_pywhl build backend into it.

    The backend must live in the target venv so that `uv pip install --no-build-isolation`
    can import `cmake_pywhl.build` when building a test folder's wheel.

    Returns (source_copy, venv).
    """
    source_copy = tmp_path / "source"
    venv = tmp_path / "venv"
    shutil.copytree(
        REPO_ROOT,
        source_copy,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
    )
    _make_venv(venv)
    # Preserve the checkout's resolved version when installing the Gitless copy.
    env = {
        **os.environ,
        "SETUPTOOLS_SCM_PRETEND_VERSION_FOR_CMAKE_PYWHL": get_version(root=REPO_ROOT),
    }
    _uv_pip_install(_venv_python(venv), [source_copy], env=env)  # provides cmake_pywhl.build
    return source_copy, venv


@requires_uv
def test_build_backend(backend_folder_name: str, tmp_path: Path) -> None:
    """`uv pip install tests/<folder>` builds + installs a wheel via cmake_pywhl.build."""
    source_copy, venv = _prepare_backend_env(tmp_path)
    python = _venv_python(venv)
    test_scripts = TESTS_DIR / backend_folder_name / "tests"
    folder_copy = source_copy / "tests" / backend_folder_name

    patterns_file = test_scripts / "whl_install_files.txt"
    whl_install_test = test_scripts / "whl_install_test.py"
    if not patterns_file.exists() and not whl_install_test.exists():
        pytest.fail(
            f"{backend_folder_name!r} provides no way to verify the backend build: expected "
            f"{patterns_file.name} and/or {whl_install_test.name} under {test_scripts}",
        )

    _log("building wheel via build backend (uv pip install)")
    _uv_pip_install(python, ["--no-build-isolation", folder_copy])

    backend_sp = _site_packages(venv)
    _assert_patterns_present(backend_sp, patterns_file, label="backend-venv")

    _log("functional test — backend venv (wheel install)")
    if whl_install_test.exists():
        _run([python, whl_install_test])


@requires_uv
def test_build_backend_editable_unsupported(backend_folder_name: str, tmp_path: Path) -> None:
    """Editable installs via the backend must fail, pointing the user at the cmake module."""
    source_copy, venv = _prepare_backend_env(tmp_path)
    python = _venv_python(venv)
    folder_copy = source_copy / "tests" / backend_folder_name

    _log("editable install via build backend (expected to fail)")
    result = subprocess.run(
        [str(_UV), "pip", "install", "--python", str(python), "--no-build-isolation", "-e", str(folder_copy)],
        capture_output=True,
        text=True,
        check=False,
    )
    combined = result.stdout + result.stderr

    if result.returncode == 0:
        pytest.fail(f"Editable install unexpectedly succeeded:\n{combined}")
    if "Editable builds not supported by the build" not in combined:
        pytest.fail(f"Editable failure did not report the expected message:\n{combined}")
    if "PyWhlConfig.cmake" not in combined:
        pytest.fail(f"Editable failure did not point the user at PyWhlConfig.cmake:\n{combined}")
