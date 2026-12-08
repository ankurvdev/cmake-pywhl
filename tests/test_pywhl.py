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

import importlib.util
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import zipfile
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename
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


def _host_platform_tag() -> str | None:
    """The platform tag of wheels built for this machine, or None where the toolchain decides it.

    macOS tags name the deployment target of the compiler, and Linux tags without glibc the version of musl.
    """
    if sys.platform == "win32":
        return {"win-amd64": "win_amd64", "win-arm64": "win_arm64", "win32": "win32"}[sysconfig.get_platform()]
    if sys.platform == "darwin":
        return None
    try:
        libc = os.confstr("CS_GNU_LIBC_VERSION") or ""
    except (OSError, ValueError):
        libc = ""
    if not libc.startswith("glibc "):
        return None
    major, minor = libc.removeprefix("glibc ").split(".")[:2]
    return f"manylinux_{major}_{minor}_{platform.machine()}"


def _installable_platforms() -> set[str]:
    """The platform tags of the wheels that pip installs into this Python."""
    return {tag.platform for tag in sys_tags()}


def _assert_wheel_tags(whl: Path) -> None:
    """The WHEEL file of a wheel lists the tags of its file name."""
    with zipfile.ZipFile(whl) as archive:
        [wheel_file] = [name for name in archive.namelist() if name.endswith(".dist-info/WHEEL")]
        lines = archive.read(wheel_file).decode().splitlines()
    listed = {line.removeprefix("Tag: ") for line in lines if line.startswith("Tag: ")}
    named = {str(tag) for tag in parse_wheel_filename(whl.name)[3]}
    if listed != named:
        pytest.fail(f"{wheel_file} of {whl.name} lists the tags {sorted(listed)}, not {sorted(named)}")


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
    for whl in build_dir.rglob("*.whl"):
        _assert_wheel_tags(whl)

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

    whls = [whl for whl in build_dir.rglob("*.whl") if ".editable" not in whl.name]
    if not whls:
        pytest.fail(f"all_whl produced no wheel under {build_dir}")
    expected = _host_platform_tag()
    for whl in whls:
        _assert_wheel_tags(whl)
        platforms = {tag.platform for tag in parse_wheel_filename(whl.name)[3]}
        if expected is None:
            if not platforms & _installable_platforms():
                pytest.fail(f"pip does not install {whl.name} on the machine that built it")
        elif platforms != {expected}:
            pytest.fail(f"{whl.name} is tagged for {sorted(platforms)}, not {expected}")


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


# Wheel tags
def _pywhl_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pywhl", REPO_ROOT / "src" / "pywhl.py")
    if spec is None or spec.loader is None:
        pytest.fail("Cannot load src/pywhl.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("wheel_name", "tags"),
    [
        ("pkg-1.0-cp312-abi3-manylinux_2_39_x86_64.whl", ["cp312-abi3-manylinux_2_39_x86_64"]),
        ("pkg-1.0-0.editable-py3-none-any.whl", ["py3-none-any"]),
        ("pkg-1.0.0-rc1-0.editable-py3-none-any.whl", ["py3-none-any"]),
        (
            "pkg-1.0-1-py2.py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            [
                "py2-none-manylinux_2_17_x86_64",
                "py2-none-manylinux2014_x86_64",
                "py3-none-manylinux_2_17_x86_64",
                "py3-none-manylinux2014_x86_64",
            ],
        ),
    ],
)
def test_wheel_tags_expand_the_tags_of_the_file_name(wheel_name: str, tags: list[str]) -> None:
    if (found := _pywhl_module().wheel_tags(wheel_name)) != tags:
        pytest.fail(f"wheel_tags({wheel_name!r}) returned {found}, not {tags}")


@pytest.mark.parametrize("name", ["pkg-1.0.tar.gz", "pkg-cp312-abi3-any.whl"])
def test_wheel_tags_reject_other_file_names(name: str) -> None:
    pywhl = _pywhl_module()
    with pytest.raises(pywhl.CMakeBuildWheelError):
        pywhl.wheel_tags(name)


_PLATFORM_TAG_PROJECT = """\
cmake_minimum_required(VERSION 3.20)
project(platform_tag LANGUAGES C)
include("${PYWHL_CONFIG}")
_pywhl_platform_tag(tag)
file(WRITE "${CMAKE_BINARY_DIR}/platform_tag.txt" "${tag}")
"""


def _configure_platform_tag(tmp_path: Path, args: list[str], *, languages: str = "C") -> tuple[str, str]:
    """Configure a project that only derives the platform tag; returns the tag and CMake's output."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "CMakeLists.txt").write_text(_PLATFORM_TAG_PROJECT.replace("LANGUAGES C", f"LANGUAGES {languages}"))
    config = tmp_path / "PyWhlConfig.cmake"
    _run([sys.executable, REPO_ROOT / "build.py", config])
    build = tmp_path / "build"
    result = _run(["cmake", "-S", project, "-B", build, f"-DPYWHL_CONFIG={config.as_posix()}", *args])
    return (build / "platform_tag.txt").read_text(), result.stdout + result.stderr


def _check_platform_tag(tag: str, output: str, expected: str, *, warns: bool) -> None:
    """Fail unless CMake tagged the wheels as expected, and warned exactly when PyPI rejects the tag."""
    if tag != expected:
        pytest.fail(f"Platform tag {tag!r}, not {expected!r}:\n{output}")
    if warns != bool(re.search(r"PyPI\s+rejects", output)):
        pytest.fail(f"PyWhl {'did not warn' if warns else 'warned'} that PyPI rejects {tag!r}:\n{output}")


def test_platform_tag_of_the_host(tmp_path: Path) -> None:
    tag, output = _configure_platform_tag(tmp_path, [])
    expected = _host_platform_tag()
    if expected is not None:
        _check_platform_tag(tag, output, expected, warns=False)
    elif tag not in _installable_platforms():
        pytest.fail(f"pip does not install wheels tagged {tag!r} on the machine that built them:\n{output}")


@pytest.mark.parametrize(
    ("languages", "override", "warns"),
    [
        ("C", "manylinux_2_28_x86_64.manylinux2014_x86_64", False),
        ("NONE", "manylinux_2_28_x86_64.manylinux2014_x86_64", False),
        ("NONE", "any", False),
        ("NONE", "linux_armv7l", False),
        ("NONE", "ios_13_0_arm64_iphoneos", False),
        ("NONE", "android_24_arm64_v8a", False),
        ("NONE", "pyemscripten_2026_0_wasm32", False),
        # PyPI checks each tag of a wheel.
        ("NONE", "linux_x86_64", True),
        ("NONE", "manylinux_2_28_x86_64.linux_x86_64", True),
    ],
)
def test_platform_tag_can_be_set(tmp_path: Path, languages: str, override: str, warns: bool) -> None:
    """A tag that is set needs no probe, so no C or C++ compiler either."""
    tag, output = _configure_platform_tag(tmp_path, [f"-DPYWHL_PLATFORM_TAG={override}"], languages=languages)
    _check_platform_tag(tag, output, override, warns=warns)


@pytest.mark.parametrize("override", ["linux-x86_64", "manylinux_2_28_x86_64..manylinux2014_x86_64"])
def test_platform_tag_that_is_set_must_be_a_tag(tmp_path: Path, override: str) -> None:
    with pytest.raises(RuntimeError, match=r"is\s+not\s+a\s+wheel\s+platform\s+tag"):
        _configure_platform_tag(tmp_path, [f"-DPYWHL_PLATFORM_TAG={override}"])


@pytest.mark.parametrize(
    ("languages", "args", "error"),
    [
        ("NONE", [], r"the\s+project\s+enables\s+neither"),
        # The macro breaks the probe's declaration of the tag, but none of CMake's checks of the compiler.
        ("C", ["-DCMAKE_C_FLAGS=-Dpywhl_tag=1"], r"cannot\s+compile"),
    ],
)
def test_platform_tag_needs_the_probe(tmp_path: Path, languages: str, args: list[str], error: str) -> None:
    """Configuring fails unless the probe compiles, or a tag is set."""
    with pytest.raises(RuntimeError, match=error):
        _configure_platform_tag(tmp_path, args, languages=languages)


@pytest.mark.skipif(
    sys.platform != "win32" or not os.environ.get("CMAKE_GENERATOR", "Visual Studio").startswith("Visual Studio"),
    reason="-A chooses the target platform of the Visual Studio generators, the default generators on Windows",
)
@pytest.mark.parametrize(
    ("generator_platform", "expected", "warns"),
    [
        ("x64", "win_amd64", False),
        ("ARM64", "win_arm64", False),
        ("Win32", "win32", False),
        # ARM64EC compilers define the x64 macros too, but the binaries run only on ARM64 Windows.
        ("ARM64EC", "win_arm64ec", True),
    ],
)
def test_platform_tag_of_a_windows_target(
    tmp_path: Path,
    generator_platform: str,
    expected: str,
    warns: bool,
) -> None:
    """The compiler's target names the tag, also when an x64 host builds for ARM64."""
    tag, output = _configure_platform_tag(tmp_path, ["-A", generator_platform])
    _check_platform_tag(tag, output, expected, warns=warns)


@pytest.mark.skipif(sys.platform != "darwin", reason="Apple's toolchains target macOS")
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # The deployment target names the oldest release, by its major version alone from macOS 11 on.
        (["-DCMAKE_OSX_ARCHITECTURES=arm64", "-DCMAKE_OSX_DEPLOYMENT_TARGET=12.3"], "macosx_12_0_arm64"),
        (["-DCMAKE_OSX_ARCHITECTURES=x86_64", "-DCMAKE_OSX_DEPLOYMENT_TARGET=10.15"], "macosx_10_15_x86_64"),
        # Macs with arm64 processors start at macOS 11.
        (["-DCMAKE_OSX_ARCHITECTURES=arm64", "-DCMAKE_OSX_DEPLOYMENT_TARGET=10.15"], "macosx_11_0_arm64"),
        # The compiler's flags set the deployment target too, and universal binaries load from the older
        # release of their two architectures.
        (
            [
                "-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64",
                "-DCMAKE_OSX_DEPLOYMENT_TARGET=",
                "-DCMAKE_C_FLAGS=-mmacosx-version-min=10.13",
            ],
            "macosx_10_13_universal2",
        ),
    ],
)
def test_platform_tag_of_a_macos_target(tmp_path: Path, args: list[str], expected: str) -> None:
    tag, output = _configure_platform_tag(tmp_path, args)
    _check_platform_tag(tag, output, expected, warns=False)


requires_clang_on_linux = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("clang") is None,
    reason="These tests compile for other targets with clang on Linux",
)

# The stdlib.h of each C library. glibc names its version, while musl names none, but marks the types that its
# headers define, and has defined __REDIR since 1.2.
_STDLIB_H = {
    "glibc-2.28": "#define __GLIBC__ 2\n#define __GLIBC_MINOR__ 28\n",
    "musl-1.1": "#define __DEFINED_size_t\n",
    "musl-1.2": "#define __DEFINED_size_t\n#define __REDIR(x, y)\n",
}


@requires_clang_on_linux
@pytest.mark.parametrize(
    ("target", "libc", "expected", "warns"),
    [
        # A cross build reads the C library of its sysroot's headers, not the host's, and the compiler
        # names the architecture, whatever CMAKE_SYSTEM_PROCESSOR calls it.
        ("aarch64-linux-gnu", "glibc-2.28", "manylinux_2_28_aarch64", False),
        ("i686-linux-gnu", "glibc-2.28", "manylinux_2_28_i686", False),
        ("armv7a-linux-gnueabihf", "glibc-2.28", "manylinux_2_28_armv7l", False),
        ("powerpc64le-linux-gnu", "glibc-2.28", "manylinux_2_28_ppc64le", False),
        ("powerpc64-linux-gnu", "glibc-2.28", "manylinux_2_28_ppc64", False),
        ("s390x-linux-gnu", "glibc-2.28", "manylinux_2_28_s390x", False),
        ("riscv64-linux-gnu", "glibc-2.28", "manylinux_2_28_riscv64", False),
        ("aarch64-linux-musl", "musl-1.2", "musllinux_1_2_aarch64", False),
        ("x86_64-linux-musl", "musl-1.1", "musllinux_1_1_x86_64", False),
        # pip installs manylinux wheels for LoongArch, which PyPI rejects.
        ("loongarch64-linux-gnu", "glibc-2.28", "manylinux_2_28_loongarch64", True),
    ],
)
def test_platform_tag_of_a_sysroot(tmp_path: Path, target: str, libc: str, expected: str, warns: bool) -> None:
    tag, output = _configure_platform_tag(tmp_path, _cross_build_args(tmp_path, target, libc))
    _check_platform_tag(tag, output, expected, warns=warns)


@requires_clang_on_linux
@pytest.mark.parametrize(
    "target",
    [
        # pip installs manylinux wheels for no other architecture, nor for armv7l without the hard-float ABI.
        "mips64el-linux-gnuabi64",
        "armv7a-linux-gnueabi",
    ],
)
def test_platform_tag_of_an_unknown_target(tmp_path: Path, target: str) -> None:
    with pytest.raises(RuntimeError, match=r"knows\s+no\s+platform\s+tag\s+for\s+this\s+target"):
        _configure_platform_tag(tmp_path, _cross_build_args(tmp_path, target, "glibc-2.28"))


def _cross_build_args(tmp_path: Path, target: str, libc: str) -> list[str]:
    """CMake arguments that cross compile for a target with clang, against the stdlib.h of a C library."""
    sysroot = tmp_path / "sysroot"
    (sysroot / "usr" / "include").mkdir(parents=True)
    (sysroot / "usr" / "include" / "stdlib.h").write_text(_STDLIB_H[libc])
    return [
        "-DCMAKE_SYSTEM_NAME=Linux",
        f"-DCMAKE_SYSTEM_PROCESSOR={target.split('-')[0]}",
        "-DCMAKE_C_COMPILER=clang",
        f"-DCMAKE_C_COMPILER_TARGET={target}",
        f"-DCMAKE_SYSROOT={sysroot.as_posix()}",
        "-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY",
    ]


@requires_clang_on_linux
@pytest.mark.parametrize(
    ("target", "expected"),
    [
        # The deployment target names the oldest release, by its major version alone from macOS 11 on.
        ("arm64-apple-macos12.3", "macosx_12_0_arm64"),
        ("x86_64-apple-macos26.1", "macosx_26_0_x86_64"),
        ("x86_64-apple-macos10.15", "macosx_10_15_x86_64"),
        # Releases before 10.10 take four digits in the compiler's macro.
        ("x86_64-apple-macos10.9", "macosx_10_9_x86_64"),
        # Macs with arm64 processors start at macOS 11.
        ("arm64-apple-macos10.15", "macosx_11_0_arm64"),
        ("x86_64-pc-windows-msvc", "win_amd64"),
        ("aarch64-pc-windows-msvc", "win_arm64"),
        ("i686-pc-windows-msvc", "win32"),
        ("x86_64-w64-windows-gnu", "win_amd64"),
    ],
)
def test_probe_of_a_target(tmp_path: Path, target: str, expected: str) -> None:
    """The probe names macOS and Windows targets from the compiler's predefined macros alone."""
    include = tmp_path / "include"
    include.mkdir()
    (include / "stdlib.h").write_text("")
    probe = tmp_path / "probe.o"
    source = REPO_ROOT / "src" / "platform_tag.c"
    _run(["clang", f"--target={target}", "-nostdinc", "-isystem", include, "-c", source, "-o", probe])
    tags = re.findall(rb"INFO:pywhl_tag\[([^\]]+)\]", probe.read_bytes())
    if tags != [expected.encode()]:
        pytest.fail(f"The probe names {tags} for {target}, not {expected}")
