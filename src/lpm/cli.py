"""Command-line interface for LPM."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import venv
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from . import __version__

DEFAULT_REPOSITORY = "LFF-Linux-Packages"
BUILD_DIR = Path(os.environ.get("LPM_BUILD_DIR", "build"))
USER_DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "lpm"
BASE_DIR = Path(os.environ.get("LPM_HOME", USER_DATA))
PACKAGES_DIR = BASE_DIR / "packages"
BIN_DIR = Path(os.environ.get("LPM_BIN_DIR", Path.home() / ".local/bin"))
REGISTRY = BASE_DIR / "installed.json"
USER_AGENT = f"lpm/{__version__}"
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


class LPMError(Exception):
    """An actionable package manager error."""


def http_json(url: str) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise LPMError(f"Could not read {url}: {exc}") from exc


def download(url: str, target: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, target.open("wb") as output:
            shutil.copyfileobj(response, output, length=1024 * 1024)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        target.unlink(missing_ok=True)
        raise LPMError(f"Download failed: {exc}") from exc


def package_repository(value: str) -> tuple[str, str]:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme in {"https", "http"}:
        if parsed.hostname not in {"github.com", "www.github.com"}:
            raise LPMError("Only GitHub repository URLs are supported for remote repositories")
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) < 2:
            raise LPMError("Repository URL must include an owner and repository")
        return parts[0], parts[1].removesuffix(".git")
    parts = value.strip("/").split("/")
    if len(parts) == 1:
        return DEFAULT_REPOSITORY, parts[0]
    if len(parts) == 2:
        return parts[0], parts[1]
    raise LPMError("Use PACKAGE, OWNER/PACKAGE, or a GitHub repository URL")


def validate_manifest(raw: bytes) -> dict[str, Any]:
    try:
        manifest = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise LPMError(f"Invalid lpm.toml: {exc}") from exc
    package = manifest.get("package")
    if not isinstance(package, dict):
        raise LPMError("lpm.toml must contain a [package] section")
    name, version = package.get("name"), package.get("version")
    if not isinstance(name, str) or not SAFE_NAME.fullmatch(name):
        raise LPMError("package.name must contain only letters, digits, dot, underscore, plus, or hyphen")
    if not isinstance(version, str) or not version.strip():
        raise LPMError("package.version must be a non-empty string")
    if not SAFE_NAME.fullmatch(version):
        raise LPMError("package.version may contain only letters, digits, dot, underscore, plus, or hyphen")
    dependencies = manifest.get("dependencies", {})
    if not isinstance(dependencies, dict):
        raise LPMError("[dependencies] must contain package lists")
    for manager, packages in dependencies.items():
        if manager not in {"system", "python", "npm", "cargo", "gem", "go", "apt", "dnf", "yum", "pacman", "zypper", "apk", "xbps", "brew"}:
            raise LPMError(f"Unsupported dependency group: {manager}")
        if not isinstance(packages, list) or not all(isinstance(item, str) and item.strip() for item in packages):
            raise LPMError(f"dependencies.{manager} must be an array of non-empty strings")
    commands = manifest.get("commands", {})
    if not isinstance(commands, dict) or any(not SAFE_NAME.fullmatch(key) for key in commands):
        raise LPMError("[commands] keys must be valid command names")
    for command, argv in commands.items():
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise LPMError(f"commands.{command} must be a non-empty string array")
    return manifest


def _safe_member(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name:
        raise LPMError(f"Unsafe archive path: {name}")
    return path


def extract_lpm(archive: Path, destination: Path) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(archive) as source:
            members = source.infolist()
            for member in members:
                _safe_member(member.filename)
            manifest_member = next((item for item in members if item.filename == "lpm.toml"), None)
            if manifest_member is None:
                raise LPMError("The .lpm archive has no lpm.toml manifest")
            manifest = validate_manifest(source.read(manifest_member))
            for member in members:
                if member.filename != "lpm.toml":
                    extracted = Path(source.extract(member, destination))
                    mode = member.external_attr >> 16
                    if mode & 0o111:
                        extracted.chmod(mode & 0o777)
    except (zipfile.BadZipFile, OSError, KeyError) as exc:
        if isinstance(exc, LPMError):
            raise
        raise LPMError(f"Invalid .lpm archive: {exc}") from exc
    return manifest


def github_release_asset(owner: str, repo: str, version: str) -> tuple[str, str]:
    tags = [version] if version.startswith("v") else [f"v{version}", version]
    release = None
    tag = tags[0]
    for tag in tags:
        url = f"https://api.github.com/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(repo)}/releases/tags/{urllib.parse.quote(tag)}"
        try:
            release = http_json(url)
            break
        except LPMError:
            continue
    if release is None:
        raise LPMError(f"No GitHub release found for {owner}/{repo} at {', '.join(tags)}")
    if not isinstance(release, dict) or not isinstance(release.get("assets"), list):
        raise LPMError(f"GitHub release {owner}/{repo}@{tag} has no downloadable assets")
    expected = {f"{repo}-{version}.lpm", f"{repo}_{version}.lpm", f"{repo}.lpm"}
    assets = release["assets"]
    match = next((asset for asset in assets if isinstance(asset, dict) and asset.get("name") in expected), None)
    if match is None:
        match = next((asset for asset in assets if isinstance(asset, dict) and str(asset.get("name", "")).endswith(".lpm")), None)
    if not match or not isinstance(match.get("browser_download_url"), str):
        raise LPMError(f"Release {owner}/{repo}@{tag} has no .lpm asset")
    asset_name = Path(str(match.get("name", "package.lpm"))).name
    return match["browser_download_url"], asset_name


def load_registry() -> dict[str, Any]:
    try:
        data = json.loads(REGISTRY.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise LPMError(f"Cannot read installed package registry {REGISTRY}: {exc}") from exc


def save_registry(registry: dict[str, Any]) -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    temp = REGISTRY.with_suffix(".tmp")
    temp.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
    temp.replace(REGISTRY)


def detect_system_manager() -> tuple[str, list[str]]:
    candidates = [
        ("apt-get", ["apt-get", "install", "-y"]),
        ("dnf", ["dnf", "install", "-y"]),
        ("yum", ["yum", "install", "-y"]),
        ("pacman", ["pacman", "-S", "--needed", "--noconfirm"]),
        ("zypper", ["zypper", "--non-interactive", "install"]),
        ("apk", ["apk", "add"]),
        ("xbps-install", ["xbps-install", "-y"]),
        ("brew", ["brew", "install"]),
    ]
    for executable, command in candidates:
        if shutil.which(executable):
            return executable, command
    raise LPMError("No supported host package manager found (apt, dnf, yum, pacman, zypper, apk, xbps, brew)")


def run_command(args: list[str], *, cwd: Path | None = None) -> None:
    try:
        subprocess.run(args, cwd=cwd, check=True)
    except FileNotFoundError as exc:
        raise LPMError(f"Required command is missing: {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        raise LPMError(f"Command failed with exit code {exc.returncode}: {' '.join(args)}") from exc


def install_system_packages(manager: str, command: list[str], packages: list[str]) -> None:
    install_command = command + packages
    if manager != "brew" and os.geteuid() != 0:
        sudo = shutil.which("sudo")
        if not sudo:
            raise LPMError(f"LPM requires sudo to install system packages with {manager}")
        install_command = [sudo, *install_command]
    try:
        run_command(install_command)
    except LPMError:
        if manager != "apt-get":
            raise
        update_command = ["apt-get", "update"]
        if os.geteuid() != 0:
            update_command.insert(0, shutil.which("sudo") or "sudo")
        run_command(update_command)
        run_command(install_command)


def ensure_language_manager(manager: str) -> str:
    executables = {"npm": "npm", "cargo": "cargo", "gem": "gem", "go": "go"}
    executable = executables[manager]
    existing = shutil.which(executable)
    if existing:
        return existing

    system_manager, command = detect_system_manager()
    manager_key = {"apt-get": "apt", "xbps-install": "xbps"}.get(system_manager, system_manager)
    package_names = {
        "npm": {"apt": ["npm"], "dnf": ["npm"], "yum": ["npm"], "pacman": ["npm"], "zypper": ["npm"], "apk": ["npm"], "xbps": ["nodejs-npm"], "brew": ["node"]},
        "cargo": {"apt": ["cargo"], "dnf": ["cargo"], "yum": ["cargo"], "pacman": ["rust"], "zypper": ["cargo"], "apk": ["cargo"], "xbps": ["cargo"], "brew": ["rust"]},
        "gem": {"apt": ["ruby"], "dnf": ["rubygems"], "yum": ["rubygems"], "pacman": ["ruby"], "zypper": ["ruby"], "apk": ["ruby"], "xbps": ["ruby"], "brew": ["ruby"]},
        "go": {"apt": ["golang-go"], "dnf": ["golang"], "yum": ["golang"], "pacman": ["go"], "zypper": ["go"], "apk": ["go"], "xbps": ["go"], "brew": ["go"]},
    }
    packages = package_names[manager].get(manager_key)
    if not packages:
        raise LPMError(f"{manager} is required by this package. Install it with your system package manager and retry")
    if not sys.stdin.isatty():
        raise LPMError(f"{manager} is required by this package. Install it with {system_manager} and retry")

    answer = input(f"This package needs {manager}. Install it with {system_manager}? [y/N]: ").strip().lower()
    if answer not in {"y", "yes"}:
        raise LPMError(f"{manager} is required by this package. Install it and retry")

    install_system_packages(system_manager, command, packages)
    executable = shutil.which(executables[manager])
    if not executable:
        raise LPMError(f"{manager} installation completed, but {executables[manager]} is not available on PATH")
    return executable


def install_dependencies(manifest: dict[str, Any], directory: Path) -> dict[str, str]:
    dependencies = manifest.get("dependencies", {})
    bins: dict[str, str] = {}
    system_map = {"apt-get": "apt", "xbps-install": "xbps"}
    manager_name, manager_command = detect_system_manager() if any(
        dependencies.get(name) for name in ("system", "apt", "dnf", "yum", "pacman", "zypper", "apk", "xbps", "brew")
    ) else ("", [])
    system = dependencies.get(system_map.get(manager_name, manager_name), []) or dependencies.get("system", [])
    if system:
        install_system_packages(manager_name, manager_command, system)
    elif any(dependencies.get(name) for name in ("apt", "dnf", "yum", "pacman", "zypper", "apk", "xbps", "brew")):
        raise LPMError(f"The recipe has no dependencies for detected system package manager {manager_name}")

    python_packages = dependencies.get("python", [])
    if python_packages:
        environment = directory / ".venv"
        venv.EnvBuilder(with_pip=True, system_site_packages=False).create(environment)
        python = environment / "bin/python"
        run_command([str(python), "-m", "pip", "install", "--disable-pip-version-check", *python_packages])
        bins["python"] = str(environment / "bin")

    npm_packages = dependencies.get("npm", [])
    if npm_packages:
        npm = ensure_language_manager("npm")
        prefix = directory / "npm"
        prefix.mkdir(parents=True, exist_ok=True)
        run_command([npm, "install", "--prefix", str(prefix), *npm_packages])
        bins["npm"] = str(prefix / "node_modules/.bin")

    cargo_packages = dependencies.get("cargo", [])
    if cargo_packages:
        cargo = ensure_language_manager("cargo")
        root = directory / "cargo"
        root.mkdir(parents=True, exist_ok=True)
        for package in cargo_packages:
            run_command([cargo, "install", "--root", str(root), package])
        bins["cargo"] = str(root / "bin")

    gem_packages = dependencies.get("gem", [])
    if gem_packages:
        gem = ensure_language_manager("gem")
        root = directory / "gem"
        run_command([gem, "install", "--install-dir", str(root), *gem_packages])
        bins["gem"] = str(root / "bin")

    go_packages = dependencies.get("go", [])
    if go_packages:
        go = ensure_language_manager("go")
        root = directory / "go/bin"
        root.mkdir(parents=True, exist_ok=True)
        for package in go_packages:
            environment = os.environ.copy()
            environment["GOBIN"] = str(root)
            try:
                subprocess.run([go, "install", package], cwd=directory, env=environment, check=True)
            except subprocess.CalledProcessError as exc:
                raise LPMError(f"Go dependency install failed: {package}") from exc
        bins["go"] = str(root)
    return bins


def install_package(package: str, version: str, repository: str) -> None:
    if not SAFE_NAME.fullmatch(package):
        raise LPMError("Package names may contain only letters, digits, dot, underscore, plus, or hyphen")
    if not SAFE_NAME.fullmatch(version):
        raise LPMError("Versions may contain only letters, digits, dot, underscore, plus, or hyphen")
    owner, repo = package_repository(repository + "/" + package if "/" not in repository else repository)
    url, asset_name = github_release_asset(owner, repo, version)
    PACKAGES_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lpm-") as temporary:
        archive = Path(temporary) / asset_name
        download(url, archive)
        target = PACKAGES_DIR / package
        staging = PACKAGES_DIR / f".{package}.staging"
        backup = PACKAGES_DIR / f".{package}.backup"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(backup, ignore_errors=True)
        staging.mkdir(parents=True)
        try:
            manifest = extract_lpm(archive, staging)
            metadata = manifest["package"]
            if metadata["name"].lower() != package.lower():
                raise LPMError(f"Requested {package}, but archive identifies itself as {metadata['name']}")
            if metadata["version"] != version:
                raise LPMError(f"Requested version {version}, but archive contains {metadata['version']}")
            existing = load_registry().get(package, {})
            owned = set(existing.get("commands", []))
            for command in manifest.get("commands", {}):
                wrapper = BIN_DIR / command
                if wrapper.exists() and command not in owned:
                    raise LPMError(f"Cannot create {wrapper}. A file already exists")
            if target.exists():
                target.replace(backup)
            staging.replace(target)
            try:
                bins = install_dependencies(manifest, target)
                registry = load_registry()
                create_command_wrappers(manifest, target, bins, package)
                registry[package] = {
                    "version": version,
                    "repository": f"{owner}/{repo}",
                    "path": str(target),
                    "bins": bins,
                    "commands": list(manifest.get("commands", {})),
                }
                save_registry(registry)
                for old_command in existing.get("commands", []):
                    if old_command not in manifest.get("commands", {}):
                        (BIN_DIR / old_command).unlink(missing_ok=True)
                shutil.rmtree(backup, ignore_errors=True)
            except Exception:
                shutil.rmtree(target, ignore_errors=True)
                if backup.exists():
                    backup.replace(target)
                raise
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    print(f"Installed {package} {version}.")


def create_command_wrappers(manifest: dict[str, Any], package_dir: Path, bins: dict[str, str], package: str) -> None:
    commands = manifest.get("commands", {})
    if not commands:
        return
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    for name, argv in commands.items():
        wrapper = BIN_DIR / name
        owned_commands = load_registry().get(package, {}).get("commands", [])
        if wrapper.exists() and name not in owned_commands:
            raise LPMError(f"Cannot create {wrapper}. A regular file already exists")
        python = package_dir / ".venv/bin/python"
        if argv[0] in {"python", "python3"} and python.exists():
            argv = [str(python), *argv[1:]]
        resolved = [str((package_dir / arg).resolve()) if arg.startswith("payload/") else arg for arg in argv]
        path = os.pathsep.join([*bins.values(), os.environ.get("PATH", "")])
        script = f"#!/bin/sh\nPATH={shlex.quote(path)}\nexport PATH\n"
        if "gem" in bins:
            gem_home = str(Path(bins["gem"]).parent)
            script += f"GEM_HOME={shlex.quote(gem_home)}\nGEM_PATH=\"$GEM_HOME${{GEM_PATH:+:$GEM_PATH}}\"\nexport GEM_HOME GEM_PATH\n"
        script += f"exec {shlex_join(resolved)} \"$@\"\n"
        wrapper.write_text(script, encoding="utf-8")
        wrapper.chmod(0o755)


def shlex_join(args: list[str]) -> str:
    return shlex.join(args)


def build_package(repository: str, version: str, output: Path) -> None:
    parsed = urllib.parse.urlparse(repository)
    source = Path(repository).expanduser().resolve()
    if parsed.scheme not in {"http", "https"} and source.is_dir():
        _build_from_directory(source, version, output)
        return
    owner, repo = package_repository(repository)
    url = f"https://api.github.com/repos/{owner}/{repo}/zipball/{urllib.parse.quote(version)}"
    temporary_root = BUILD_DIR / "tmp"
    temporary_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lpm-build-", dir=temporary_root) as temporary:
        source_root = Path(temporary) / "source"
        source_root.mkdir()
        archive = Path(temporary) / "source.zip"
        download(url, archive)
        with zipfile.ZipFile(archive) as zip_source:
            for member in zip_source.infolist():
                _safe_member(member.filename)
            roots = {PurePosixPath(member.filename).parts[0] for member in zip_source.infolist() if member.filename}
            if len(roots) != 1:
                raise LPMError("GitHub source archive has an unexpected directory layout")
            zip_source.extractall(source_root)
        _build_from_directory(source_root / next(iter(roots)), version, output)


def _build_from_directory(source: Path, version: str, output: Path) -> None:
    manifest_path = source / "lpm.toml"
    if not manifest_path.is_file():
        raise LPMError(f"Package source has no lpm.toml: {source}")
    raw = manifest_path.read_bytes()
    manifest = validate_manifest(raw)
    package = manifest["package"]
    if package["version"] != version:
        raise LPMError(f"Source declares version {package['version']}, requested {version}")
    output.mkdir(parents=True, exist_ok=True)
    artifact = output / f"{package['name']}-{version}.lpm"
    with zipfile.ZipFile(artifact, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.write(manifest_path, "lpm.toml")
        for path in sorted(source.rglob("*")):
            if path.is_file() and path != manifest_path and not ({".git", ".venv", "venv", "__pycache__", "dist"} & set(path.parts)):
                relative = path.relative_to(source).as_posix()
                _safe_member(relative)
                archive.write(path, f"payload/{relative}")
    print(f"Built {artifact}")


def remove_package(package: str) -> None:
    registry = load_registry()
    metadata = registry.get(package)
    if not metadata:
        raise LPMError(f"{package} is not installed")
    package_dir = Path(metadata["path"])
    shutil.rmtree(package_dir, ignore_errors=False)
    for name in metadata.get("commands", []):
        path = BIN_DIR / name
        if path.is_file():
            path.unlink()
    registry.pop(package, None)
    save_registry(registry)
    print(f"Removed {package}.")


def search(query: str) -> None:
    url = f"https://api.github.com/orgs/{urllib.parse.quote(DEFAULT_REPOSITORY)}/repos?per_page=100"
    results = [repo["name"] for repo in http_json(url) if isinstance(repo, dict) and query.lower() in repo.get("name", "").lower()]
    print("\n".join(results) if results else "No packages found.")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lpm", description="Cross-distribution package manager")
    parser.add_argument("--version", action="version", version=f"lpm {__version__}")
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install", help="Install a versioned .lpm release asset")
    install.add_argument("package")
    install.add_argument("version", help="Release version, for example 1.2.0")
    install.add_argument("--repo", default=DEFAULT_REPOSITORY, help="GitHub owner or owner/repository (default: LFF-Linux-Packages)")
    remove = commands.add_parser("remove", help="Remove an LPM package")
    remove.add_argument("package")
    commands.add_parser("list", help="List installed packages")
    find = commands.add_parser("search", help="Search the default GitHub package organization")
    find.add_argument("query", nargs="?", default="")
    build = commands.add_parser("build", help="Build a .lpm archive from a local source or GitHub repository")
    build.add_argument("repository", help="Local directory, owner/repository, or GitHub URL")
    build.add_argument("version")
    build.add_argument("--output", type=Path, default=BUILD_DIR / "packages")
    return parser


def main() -> None:
    args = make_parser().parse_args()
    try:
        if args.action == "install":
            install_package(args.package, args.version, args.repo)
        elif args.action == "remove":
            remove_package(args.package)
        elif args.action == "list":
            for name, info in load_registry().items():
                print(f"{name} {info.get('version', '')}")
        elif args.action == "search":
            search(args.query)
        elif args.action == "build":
            build_package(args.repository, args.version, args.output)
    except (LPMError, OSError) as exc:
        print(f"lpm: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
