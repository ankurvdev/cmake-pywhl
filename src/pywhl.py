"""
PEP 517 A build-system independent format for source trees: https://peps.python.org/pep-0517/#build-backend-api
PEP 660 (Editable Installs): https://peps.python.org/pep-0660/#prepare-metadata-for-build-editable

Helper script for the CMake Module to generate wheels from CMake Projects
"""

import argparse
import configparser
import hashlib
import logging
import os
import platform
import re
import shutil
import site
import string
import sys
import zipfile
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

logging.basicConfig(format="%(asctime)s %(name)s [%(levelname)s] - %(message)s", level=logging.DEBUG)
log = logging.getLogger(__name__)


class CMakeBuildWheelError(RuntimeError):
    pass


class ModuleInfo:
    def __init__(self) -> None:
        self.file: Path = Path()
        self.name: str = ""
        self.src_root: Path = Path()
        self.data: dict[Path, Path | None] = {}
        self.scripts: dict[Path, Path | None] = {}
        self.targets: list[str] = []
        self.target_libs: list[Path] = []
        self.target_bins: list[Path] = []
        self.exclude_regex: re.Pattern[str] | None = None


@dataclass
class BuildInfo:
    file: Path
    name: str
    version: str
    src_root: Path
    license_file: Path
    modules: list[ModuleInfo]
    entry_points_file: Path | None = None
    metadata_template_file: Path | None = None


def wheel_tags(wheel_name: str) -> list[str]:
    """Expand the compressed tag set of a wheel file name into the Tag lines of its WHEEL file (PEP 427)."""
    # The tags are the last three fields; editable wheel names keep the dashes of a version.
    if not wheel_name.endswith(".whl") or wheel_name.count("-") < 4:  # noqa: PLR2004
        raise CMakeBuildWheelError(f"{wheel_name!r} is not a wheel file name")
    python_tags, abi_tags, platform_tags = wheel_name.removesuffix(".whl").rsplit("-", 3)[1:]
    return [
        f"{python_tag}-{abi_tag}-{platform_tag}"
        for python_tag in python_tags.split(".")
        for abi_tag in abi_tags.split(".")
        for platform_tag in platform_tags.split(".")
    ]


@dataclass
class Args:
    manifest: Path = Path()
    work_dir: Path = Path()
    dep_file: Path = Path()

    package: Path | None = None
    install: bool = False
    editable: bool = False
    force_reinstall: bool = False
    verbose: bool = False
    debug: bool = False
    quiet: bool = False


def parse_manifest(manifest: Path) -> BuildInfo:
    def read_config(fname: Path) -> dict[str, str]:
        try:
            with fname.open() as file:
                configreader = configparser.ConfigParser()
                configreader.read_file(file, fname.as_posix())
        except OSError as err:
            raise CMakeBuildWheelError(f"Failed to read manifest file: {fname.as_posix()}") from err

        return dict(configreader["DEFAULT"].items())

    build_info = read_config(manifest)

    def splitpaths(paths: str) -> list[Path]:
        return [Path(val) for val in filter(len, filter(None, paths.split(";")))]

    def splitstr(paths: str) -> list[str]:
        return list(filter(len, filter(None, paths.split(";"))))

    def create_source_dest_paths(paths: list[str]) -> dict[Path, Path | None]:
        return {
            Path(src): (Path(dst) if dst else None) for path in paths for src, dst in [([*path.split("@"), ""])[:2]]
        }

    def parse_manifest(manifest: Path) -> ModuleInfo:
        modconfig = read_config(manifest)
        modinfo = ModuleInfo()
        modinfo.file = manifest
        modinfo.name = modconfig["name"]
        modinfo.src_root = Path(modconfig["src_root"])
        modinfo.data = create_source_dest_paths(splitstr(modconfig["data"]))
        modinfo.scripts = create_source_dest_paths(splitstr(paths=modconfig["scripts"]))
        modinfo.target_libs = splitpaths(modconfig["target_libs"])
        modinfo.target_bins = splitpaths(modconfig["target_bins"])
        if modconfig.get("entry_points", "") != "":
            raise ValueError("`entry_points` not implemented/supported")
        # modinfo.entry_points = {}  # Not implemented.
        if (exclude_regex := modconfig.get("exclude_regex", "")) != "":
            modinfo.exclude_regex = re.compile(exclude_regex)

        return modinfo

    def path_or_none(val: str | None) -> Path | None:
        return None if val is None else Path(val)

    return BuildInfo(
        src_root=Path(build_info["src_root"]),
        file=manifest,
        name=build_info["name"],
        version=build_info["version"],
        license_file=Path(build_info["license_file"]),
        metadata_template_file=path_or_none(build_info.get("metadata_file")),
        entry_points_file=path_or_none(build_info.get("entry_points_file")),
        modules=[parse_manifest(file) for file in splitpaths(build_info["module_manifests"])],
    )


class CMakeBuildWheel:
    _instance: "CMakeBuildWheel | None" = None

    @classmethod
    def instance(cls) -> "CMakeBuildWheel":
        if cls._instance is None:
            raise CMakeBuildWheelError("Need manifest file to initialize")
        return cls._instance

    def __init__(self, args: Args):
        CMakeBuildWheel._instance = self
        self.args: Args = args
        self.work_dir: Path = args.work_dir
        tagpyversion = f"cp{sys.version_info.major}{sys.version_info.minor}"
        self.tag: str = f"{tagpyversion}-{tagpyversion}-{sys.platform}_{platform.machine()}"
        self.dependencies: set[Path] = {Path(__file__), Path(__file__).parent / "BuildWheel.cmake"}
        self.whl_file_name: Path | None = None

        # The manifests here are generated by BuildWheel.cmake corresponding to add_wheel_package calls
        # def load_manifest(self, manifest: Path) -> None:
        self.build_info: BuildInfo = parse_manifest(args.manifest)
        self.dependencies.update(mod.file for mod in self.build_info.modules)
        self.dependencies.add(self.build_info.file)
        self.dependencies.add(self.build_info.license_file)
        if self.build_info.metadata_template_file:
            self.dependencies.add(self.build_info.metadata_template_file)
        if self.build_info.entry_points_file:
            self.dependencies.add(self.build_info.entry_points_file)

    def _data_path_mapping(
        self,
        mod: ModuleInfo,
        name: Path | None,
        data_path: Path,
    ) -> Generator[tuple[Path, Path], None, None]:
        data_root = mod.src_root / data_path
        if not data_root.exists():
            raise CMakeBuildWheelError(f"Data path {data_root.as_posix()} not found")
        if data_root.is_dir():
            extname = f"{mod.name}/{name}" if name else mod.name
            for subpath in data_root.rglob(pattern="*"):
                yield (subpath, Path(extname) / subpath.relative_to(data_root).parent / subpath.name)
        else:
            extname: str = f"{mod.name}/{name}" if name else mod.name
            yield (data_root, Path(extname) / data_root.name)

    def _script_path_mapping(
        self,
        mod: ModuleInfo,
        name: Path | None,
        script_path: Path,
    ) -> Generator[tuple[Path, Path], None, None]:
        script_root = mod.src_root / script_path
        if not script_root.exists():
            raise CMakeBuildWheelError(f"Script {script_root.as_posix()} not found")
        if script_root.is_dir():
            extname = f"{mod.name}/{name}" if name else mod.name
            for subpath in script_root.rglob(pattern="*.py"):
                yield (subpath, Path(extname) / subpath.relative_to(script_root).parent / subpath.name)
        elif script_root.suffix == ".py":
            extname: str = f"{mod.name}/{name}" if name else mod.name
            yield (script_root, Path(extname) / script_root.name)
        else:
            raise CMakeBuildWheelError(f"Spec {script_root} is neither a dir or a .py file")

    def _build_editable_mapping(self) -> dict[str, str]:
        if not self.build_info.modules:
            raise ValueError("Empty self.build_info.modules")

        def whlpath_to_extmap(whlpath: Path) -> str:
            if whlpath.is_absolute():
                raise ValueError(f"whlpath {whlpath.as_posix()} is absolute")
            return (
                ".".join(whlpath.parent.parts)
                if whlpath.name == "__init__.py"
                else ".".join([*whlpath.parent.parts, whlpath.stem])
            )

        mapping = {whlpath_to_extmap(whlpath): fpath.as_posix() for fpath, whlpath in self._foreach_wheel_script()}

        for mod in self.build_info.modules:
            for target_lib in mod.target_libs:
                for libname in [
                    target_lib.stem,
                    re.sub(r".abi[0-9\.t]+", "", target_lib.stem),
                    re.sub(r"^lib", "", target_lib.stem),
                ]:
                    mapping[libname] = target_lib.as_posix()
                    mapping[mod.name + "." + libname] = target_lib.as_posix()
            for target_bin in mod.target_bins:
                mapping[target_bin.stem] = target_bin.as_posix()
                mapping[mod.name + "." + target_bin.stem] = target_bin.as_posix()
            for data_path in mod.data:
                mapping[data_path.name] = data_path.as_posix()
        return mapping

    def _generate_editable_finder(self, name: str) -> str:
        """Create a string containing the code for the MetaPathFinder and PathEntryFinder."""
        mapping = self._build_editable_mapping()
        namespaces: dict[str, str] = {}
        tmpl = (Path(__file__).parent / "editable_finder.py").read_text()
        tmpl = tmpl.replace(
            "MAPPING: dict[str, str] = {}  # TEMPLATE-SUBSTITUTION-MARKER",
            f"MAPPING: dict[str, str] = {mapping!r}",
        )
        tmpl = tmpl.replace(
            "NAMESPACES: dict[str, str] = {}  # TEMPLATE-SUBSTITUTION-MARKER",
            f"NAMESPACES: dict[str, str] = {namespaces!r}",
        )
        return tmpl.replace(
            'PATH_PLACEHOLDER: str = ".__path_hook__"  # TEMPLATE-SUBSTITUTION-MARKER',
            f'PATH_PLACEHOLDER: str = {name!r} + ".__path_hook__"',
        )

    def _recurse_path(
        self,
        mod: ModuleInfo,
        src_root: Path,
        fpath: Path,
        dest: Path,
        add_to_dependencies: bool = False,
    ) -> Generator[tuple[Path, Path], None, None]:
        if not fpath.exists() and (src_root / fpath).exists():
            fpath = src_root / fpath
        if not fpath.exists():
            raise CMakeBuildWheelError(f"File {fpath.as_posix()} or {(src_root / fpath).as_posix()} not found")

        if mod.exclude_regex and mod.exclude_regex.match(fpath.as_posix()):
            log.info(f"excluding {fpath}")
            return

        if fpath.is_dir():
            for subpath in os.scandir(fpath.as_posix()):
                if subpath.name == "__pycache__":
                    continue
                yield from self._recurse_path(
                    mod,
                    src_root,
                    Path(subpath.path),
                    dest / subpath.name,
                    add_to_dependencies=add_to_dependencies,
                )
        else:
            yield fpath, dest
            if add_to_dependencies:
                self.dependencies.add(fpath)

    def _foreach_wheel_script(self) -> Generator[tuple[Path, Path], None, None]:
        for mod in self.build_info.modules:
            for fpath, dest in mod.scripts.items():
                yield from self._script_path_mapping(mod, dest, fpath)

    def _foreach_wheel_data(self) -> Generator[tuple[Path, Path], None, None]:
        for mod in self.build_info.modules:
            for fpath, dest in mod.data.items():
                # There's could be too many files in data directory.
                # Skip adding them to dependency file list to avoid needles bloating
                # Just add the root directory
                self.dependencies.add(fpath)
                yield from self._data_path_mapping(mod, dest, fpath)

    def _foreach_wheel_file_item(self) -> Generator[tuple[Path, Path], None, None]:
        for mod in self.build_info.modules:
            log.info(f"Adding package {mod.name}")
            dest_root = Path(f"{mod.name}")
            for fpath in mod.target_libs:
                log.info(f"Adding package {mod.name} target_lib {fpath.as_posix()}")
                self.dependencies.add(fpath)
                for fpath1, dest1 in self._recurse_path(mod, mod.src_root, fpath, dest_root / fpath.name):
                    yield fpath1, dest1
            for fpath in mod.target_bins:
                log.info(f"Adding package {mod.name} target_bins {fpath.as_posix()}")
                self.dependencies.add(fpath)
                for fpath1, dest1 in self._recurse_path(mod, mod.src_root, fpath, dest_root / fpath.name):
                    yield fpath1, dest1
        yield from self._foreach_wheel_data()
        yield from self._foreach_wheel_script()

    def _editable_wheel_name(self) -> str:
        return f"{self.build_info.name}-{self.build_info.version}-0.editable-py3-none-any.whl"

    def _generate_wheel_content(
        self,
        wheel_name: str,
        editable: bool = False,
    ) -> Generator[tuple[Path, Path | None, str | None], None, None]:
        """
        Generates (dest path, source path, content) tuples for a binary distribution (wheel) named wheel_name.
        as per
        PEP 660 (Editable Installs) https://peps.python.org/pep-0660/#prepare-metadata-for-build-editable
        PEP 427 (Wheel) https://peps.python.org/pep-0427/#the-dist-info-directory
        See https://packaging.python.org/en/latest/specifications/binary-distribution-format/#file-contents

        """
        metadata_template = (
            self.build_info.metadata_template_file.read_text(encoding="utf-8")
            if self.build_info.metadata_template_file
            else "Metadata-Version: 2.1\nName: ${name}\nVersion: ${version}\nSummary: Wheel for ${name}"
        )
        records: list[tuple[str, str, str]] = []  # path, hash, size
        dist_info = Path(f"{self.build_info.name}-{self.build_info.version}.dist-info")

        def add_to_record(
            fpath: Path,
            src_file: Path | None,
            contents: str | None,
        ) -> tuple[Path, Path | None, str | None]:
            if src_file is not None:
                log.debug(f"Adding {src_file} => {fpath.as_posix()}")
                records.append(
                    (fpath.as_posix(), hashlib.sha256(src_file.read_bytes()).hexdigest(), str(src_file.stat().st_size)),
                )
            else:
                log.debug(f"Adding {fpath.as_posix()}")
                if contents is None:
                    raise ValueError(f"Cannot add empty file {fpath}")
                sha256sum = hashlib.sha256(contents.encode("utf-8")).hexdigest()
                records.append((fpath.as_posix(), sha256sum, str(len(contents))))
            return (fpath, src_file, contents)

        if re.search("^Version: .*", metadata_template, re.MULTILINE) is None:
            metadata_template = "Version: ${version}\n" + metadata_template
        else:
            metadata_template = re.sub(
                "^Version: .*",
                f"Version: {self.build_info.version}",
                metadata_template,
                flags=re.MULTILINE,
            )
        dist_info = Path(f"{self.build_info.name}-{self.build_info.version}.dist-info")
        template_info = self.__dict__ | self.build_info.__dict__
        yield add_to_record(
            dist_info / "METADATA",
            None,
            string.Template(metadata_template).substitute(template_info),
        )

        yield add_to_record(
            dist_info / "WHEEL",
            None,
            "Wheel-Version: 1.0\nRoot-Is-Purelib: false\n" + "".join(f"Tag: {tag}\n" for tag in wheel_tags(wheel_name)),
        )

        if self.build_info.license_file:
            yield add_to_record(dist_info / "LICENSE", None, self.build_info.license_file.read_text(encoding="utf-8"))
        package_names = [mod.name for mod in self.build_info.modules]
        yield add_to_record(dist_info / "top_level.txt", None, "\n".join(package_names) + "\n")

        if self.build_info.entry_points_file:
            yield add_to_record(dist_info / "entry_points.txt", self.build_info.entry_points_file, None)

        if editable:
            yield add_to_record(
                dist_info / "direct_url.json",
                None,
                string.Template('{"dir_info": {"editable": true}, "url": "file://${src_root}"}').substitute(
                    template_info,
                ),
            )

            editable_finder_module_name = f"__editable__{self.build_info.name}_finder"
            yield add_to_record(
                Path(f"__editable__{self.build_info.name}-{self.build_info.version}.pth"),
                None,
                string.Template(
                    "import ${editable_finder_module_name}; ${editable_finder_module_name}.install()",
                ).substitute(
                    {**template_info, "editable_finder_module_name": editable_finder_module_name},
                ),
            )
            yield add_to_record(
                Path(editable_finder_module_name + ".py"),
                None,
                self._generate_editable_finder(self.build_info.name),
            )
        else:
            for fpath, dest in self._foreach_wheel_file_item():
                yield add_to_record(dest, fpath, None)

        records.append(((dist_info / "RECORD").as_posix(), "", ""))
        record_contents = "\n".join([",".join(record) for record in records])
        yield (dist_info / "RECORD", None, record_contents)

    def _build_editable_at(self, out_dir: Path, _force_reinstall: bool) -> None:
        for fpath, src_file, contents in self._generate_wheel_content(self._editable_wheel_name(), editable=True):
            fabspath = out_dir / fpath
            fabspath.parent.mkdir(parents=True, exist_ok=True)
            if src_file is not None:
                _ = shutil.copyfile(src_file, fabspath)
            elif contents is not None:
                if not fabspath.exists() or fabspath.read_text(encoding="utf-8") != contents:
                    _ = fabspath.write_text(contents, encoding="utf-8")
            else:
                raise ValueError(f"Neither file nor contents found for {fpath.as_posix()}")

    def build_wheel(
        self,
        out_dir: Path,
        _config_settings: dict[str, object] | None = None,
        _metadata_directory: str | None = None,
    ) -> Path:
        if self.args.editable:
            whl_file = Path(out_dir) / self._editable_wheel_name()
        else:
            whl_file = Path(out_dir) / (
                self.whl_file_name or f"{self.build_info.name}-{self.build_info.version}-{self.tag}.whl"
            )
        with zipfile.ZipFile(whl_file, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=0) as archive:
            for fpath, src_file, contents in self._generate_wheel_content(whl_file.name, self.args.editable):
                if src_file is not None:
                    archive.write(src_file, fpath)
                elif contents is not None:
                    archive.writestr(fpath.as_posix(), contents.encode("utf-8"))
                else:
                    raise ValueError(f"Neither file nor contents found for {fpath.as_posix()}")
        log.info(f"Finished Creating {whl_file.as_posix()}")
        return whl_file

    def install(self, editable: bool, force_reinstall: bool = False) -> None:
        if editable:
            # The first one is the directory for the venv if we are in a venv
            # Windows returns venv path as the first element
            site_package_path = Path(next(p for p in site.getsitepackages() if Path(p).name == "site-packages"))
            self._build_editable_at(Path(site_package_path), force_reinstall)
        else:
            raise CMakeBuildWheelError("Python install ('install') Unsupported")

    def generate_depfile(self, depfile: Path, output: Path) -> None:
        contents = f"{output.as_posix()}: " + " ".join(fpath.as_posix() for fpath in self.dependencies)
        if depfile.exists() and depfile.read_text() == contents:
            return
        _ = depfile.write_text(contents, encoding="utf-8")

    @classmethod
    def main(cls) -> None:
        parser = argparse.ArgumentParser()
        _ = parser.add_argument("--manifest", type=Path, default=None, required=True, help="Manifest file")
        _ = parser.add_argument("--work-dir", type=Path, default=Path(), required=True, help="Working directory")
        _ = parser.add_argument("--package", type=Path, default=None, help="Build wheel")
        _ = parser.add_argument("--dep-file", type=Path, default=None, help="Emit Dependency File")
        _ = parser.add_argument("--install", action="store_true", help="Install in the python environment")
        _ = parser.add_argument("--editable", action="store_true", help="Editable install")
        _ = parser.add_argument("--force-reinstall", action="store_true", help="Editable install")
        _ = parser.add_argument("--verbose", action="store_true", help="Verbose")
        _ = parser.add_argument("--debug", action="store_true", help="LogLevel Debug")
        args = parser.parse_args(namespace=Args())

        args.verbose = args.verbose or os.environ.get("VERBOSE", "") not in ["0", ""]
        args.debug = args.debug or os.environ.get("PYWHL_DEBUG", "") not in ["0", ""]
        log.setLevel(logging.DEBUG if args.debug else (logging.INFO if args.verbose else logging.WARNING))
        instance = CMakeBuildWheel(args)

        if args.install:
            instance.install(args.editable, args.force_reinstall)
            if args.dep_file:
                instance.generate_depfile(args.dep_file, args.dep_file)
        if args.package:
            instance.whl_file_name = Path(args.package.name)
            whl_file: Path = instance.build_wheel(args.package.parent, None, None)
            if whl_file.as_posix() != args.package.as_posix():
                raise CMakeBuildWheelError(
                    f"Unexpected output file: {whl_file.as_posix()} != {args.package.as_posix()}",
                )
            if args.dep_file:
                instance.generate_depfile(args.dep_file, whl_file)


if __name__ == "__main__":
    CMakeBuildWheel.main()
