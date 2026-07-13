#!/usr/bin/env python3
# lpm.py - LFF Linux Package Manager module
import os
import re
import sys
import json
import shutil
import requests
import zipfile
import subprocess
import venv
from pathlib import Path

# System-wide paths
LPM_BASE: Path = Path("/opt/lpm")
LPM_DIR: Path = LPM_BASE / "packages"
INSTALLED_PACKAGES_FILE: Path = LPM_BASE / "installed_packages.json"
PIP_VENV_DIR: Path = LPM_BASE / "pip_venv"

# Cached so we only ever run 'apt-get update' once per invocation of lpm,
# no matter how many packages/subsystems ask for it.
_APT_UPDATED: bool = False


def ensure_installed() -> None:
    """Ensures LPM is running from /usr/bin/lpm."""
    current_path: Path = Path(os.path.abspath(__file__))
    target_path: Path = Path("/usr/bin/lpm")

    if current_path != target_path:
        print(f"LPM is not installed system-wide at {target_path}.")
        ans: str = input("Would you like to install it there now? (requires sudo) [y/N]: ").strip().lower()
        if ans == 'y':
            try:
                subprocess.run(["sudo", "cp", str(current_path), str(target_path)], check=True)
                subprocess.run(["sudo", "chmod", "+x", str(target_path)], check=True)
                print(f"Successfully installed to {target_path}. Please run 'lpm' from now on.")
            except subprocess.CalledProcessError:
                print("Failed to install. Make sure you have sudo privileges.")
            sys.exit(0)
        else:
            print("Installation aborted. Exiting.")
            sys.exit(1)


def ensure_root() -> None:
    """Ensures the script is run with superuser privileges."""
    if os.geteuid() != 0:
        print("Error: This command modifies system directories and requires root privileges.")
        print("Please run with 'sudo lpm <command>'.")
        sys.exit(1)


def run_apt_update(force: bool = False) -> bool:
    """Runs 'apt-get update' once per lpm invocation (unless forced), before any apt-based install."""
    global _APT_UPDATED
    if _APT_UPDATED and not force:
        return True
    print("Updating system package definitions (apt-get update)...")
    try:
        subprocess.run(["apt-get", "update"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _APT_UPDATED = True
        return True
    except FileNotFoundError:
        print("Warning: 'apt-get' is not available on this system.")
        return False
    except subprocess.CalledProcessError as e:
        print(f"Warning: 'apt-get update' failed: {e}")
        return False


def ensure_system_dependencies() -> None:
    """Ensures host system packages required by LPM itself are completely available."""
    try:
        import ensurepip  # noqa: F401
    except ImportError:
        print("Required Python module 'ensurepip' is missing. Automatically resolving host dependencies...")
        if not run_apt_update():
            print("CRITICAL: Cannot update apt package lists. Please fix manually using: sudo apt install python3-venv")
            sys.exit(1)
        try:
            print("Installing python3-venv system package...")
            subprocess.run(["apt-get", "install", "-y", "python3-venv"], check=True)
            print("Host system dependencies successfully verified.")
        except subprocess.CalledProcessError as e:
            print(f"CRITICAL: Failed to automatically install required system packages: {e}")
            print("Please fix manually using: sudo apt install python3-venv")
            sys.exit(1)


def load_installed_packages() -> dict:
    if INSTALLED_PACKAGES_FILE.exists():
        try:
            with open(INSTALLED_PACKAGES_FILE, "r") as file:
                data = json.load(file)
                return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def save_installed_packages(packages: dict) -> None:
    LPM_BASE.mkdir(parents=True, exist_ok=True)
    with open(INSTALLED_PACKAGES_FILE, "w") as file:
        json.dump(packages, file, indent=4)


def setup_venv(package_dir: Path) -> tuple[str, str]:
    """Creates a virtual environment (if one doesn't already exist) and returns paths to its
    python and pip executables. Idempotent: safe to call multiple times, including in
    installer mode where a venv may already have been created earlier in the flow."""
    venv_dir: Path = package_dir / "venv"
    venv_python: Path = venv_dir / "bin" / "python"
    venv_pip: Path = venv_dir / "bin" / "pip"

    if venv_python.exists() and venv_pip.exists():
        print(f"Virtual environment already present at {venv_dir}, reusing it.")
        return str(venv_python), str(venv_pip)

    print(f"Setting up Python virtual environment at {venv_dir}...")
    try:
        # ARCHITECTURE FIX: Enable system_site_packages=True so that heavy C-extensions
        # or GUI modules installed via apt (like python3-pygame) map perfectly inside the sandbox.
        venv.create(venv_dir, with_pip=True, system_site_packages=True)
    except Exception as e:
        print(f"CRITICAL: Failed to generate isolated python workspace: {e}")
        raise

    return str(venv_python), str(venv_pip)


def get_pip_venv() -> tuple[str, str]:
    """Returns python/pip paths for the shared venv used for standalone 'lpm install <pip-pkg>'
    installs that don't belong to a specific LFF package. Created lazily and idempotently."""
    venv_python: Path = PIP_VENV_DIR / "bin" / "python"
    venv_pip: Path = PIP_VENV_DIR / "bin" / "pip"

    if venv_python.exists() and venv_pip.exists():
        return str(venv_python), str(venv_pip)

    print(f"Setting up shared pip virtual environment at {PIP_VENV_DIR}...")
    venv.create(PIP_VENV_DIR, with_pip=True, system_site_packages=True)
    return str(venv_python), str(venv_pip)


def download_file_with_progress(response: "requests.Response", dest_path: Path, package_name: str) -> None:
    """Streams an HTTP response to disk while printing a live progress bar. Used for
    downloading LFF-format package archives."""
    total: int = int(response.headers.get("Content-Length", 0) or 0)
    downloaded: int = 0
    chunk_size: int = 8192
    bar_width: int = 30

    with open(dest_path, "wb") as f:
        for chunk in response.iter_content(chunk_size=chunk_size):
            if not chunk:
                continue
            f.write(chunk)
            downloaded += len(chunk)

            if total > 0:
                fraction = min(downloaded / total, 1.0)
                filled = int(bar_width * fraction)
                bar = "#" * filled + "-" * (bar_width - filled)
                sys.stdout.write(
                    f"\rDownloading {package_name}: [{bar}] {fraction * 100:5.1f}% "
                    f"({downloaded / 1024:.0f} KiB / {total / 1024:.0f} KiB)"
                )
            else:
                sys.stdout.write(f"\rDownloading {package_name}: {downloaded / 1024:.0f} KiB")
            sys.stdout.flush()

    sys.stdout.write("\n")
    sys.stdout.flush()


def is_lff_package(package_name: str) -> bool:
    """Checks whether package_name exists as a repo in the LFF-Linux-Packages GitHub org."""
    api_url: str = f"https://api.github.com/repos/LFF-Linux-Packages/{package_name}"
    try:
        response = requests.get(api_url, timeout=10)
        return response.status_code == 200
    except requests.RequestException as e:
        print(f"Warning: could not reach GitHub to check for LFF package '{package_name}': {e}")
        return False


def package_exists_in_apt(package_name: str) -> bool:
    run_apt_update()
    try:
        result = subprocess.run(
            ["apt-cache", "show", package_name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except FileNotFoundError:
        return False


def install_via_apt(package_name: str) -> bool:
    run_apt_update()
    print(f"Installing '{package_name}' via apt...")
    try:
        subprocess.run(["apt-get", "install", "-y", package_name], check=True)
        return True
    except FileNotFoundError:
        print("'apt-get' is not available on this system.")
        return False
    except subprocess.CalledProcessError as e:
        print(f"apt install failed for '{package_name}': {e}")
        return False


def install_via_pip(package_name: str) -> bool:
    try:
        _, venv_pip = get_pip_venv()
    except Exception as e:
        print(f"Failed to prepare pip environment: {e}")
        return False

    print(f"Installing '{package_name}' via pip...")
    try:
        subprocess.run([venv_pip, "install", package_name], check=True)
        return True
    except subprocess.CalledProcessError as e:
        print(f"pip install failed for '{package_name}': {e}")
        return False


def lpm_install_system_package(package_name: str) -> bool:
    """Fallback path for packages that aren't in the LFF repository: try apt first
    (system packages), then fall back to pip."""
    print(f"'{package_name}' was not found in the LFF package repository.")
    print("Falling back to system package managers (apt prioritized over pip)...")

    if package_exists_in_apt(package_name):
        if install_via_apt(package_name):
            installed_packages = load_installed_packages()
            installed_packages[package_name] = {"type": "apt", "installed": True}
            save_installed_packages(installed_packages)
            print(f"Package '{package_name}' installed successfully via apt.")
            return True
        print(f"apt listed '{package_name}' but installation failed. Trying pip instead...")
    else:
        print(f"'{package_name}' not found via apt. Trying pip instead...")

    if install_via_pip(package_name):
        installed_packages = load_installed_packages()
        installed_packages[package_name] = {"type": "pip", "installed": True}
        save_installed_packages(installed_packages)
        print(f"Package '{package_name}' installed successfully via pip.")
        return True

    print(f"Failed to install '{package_name}': not found via LFF, apt, or pip.")
    return False


def lpm_install_lff_package(package_name: str) -> None:
    """Installs a package that lives in the LFF-Linux-Packages GitHub org."""
    repo_url: str = f"https://github.com/LFF-Linux-Packages/{package_name}/archive/refs/heads/main.zip"
    package_dir: Path = LPM_DIR / package_name

    installed_packages: dict = load_installed_packages()

    try:
        package_dir.mkdir(parents=True, exist_ok=True)
        response = requests.get(repo_url, stream=True, timeout=15)
        if response.status_code != 200:
            print(f"Failed to fetch package: {package_name}. Ensure it exists on GitHub.")
            shutil.rmtree(package_dir, ignore_errors=True)
            return

        zip_path: Path = package_dir / "package.zip"
        download_file_with_progress(response, zip_path, package_name)

        print(f"Extracting {package_name}...")
        with zipfile.ZipFile(zip_path, "r") as zip_ref:
            zip_ref.extractall(package_dir)
        zip_path.unlink()

        # Locate config.txt, requirements.txt, apt.txt
        config_path: Path | None = None
        config_dir: Path | None = None
        requirements_file: Path | None = None
        apt_file: Path | None = None

        for root, _, files in os.walk(package_dir):
            root_path = Path(root)
            if "config.txt" in files and not config_path:
                config_path = root_path / "config.txt"
                config_dir = root_path
            if "requirements.txt" in files and not requirements_file:
                requirements_file = root_path / "requirements.txt"
            if "apt.txt" in files and not apt_file:
                apt_file = root_path / "apt.txt"

        # Create (or reuse) a venv for Python isolation.
        venv_python, venv_pip = setup_venv(package_dir)

        installer_mode: bool = False
        installer_cmd: str | None = None
        installeddirpath: list[str] = []
        installedfilepath: list[str] = []
        installerdeb_files: list[str] = []

        # Parse Config
        if config_path and config_path.exists() and config_dir:
            try:
                config_vars: dict[str, str] = {}
                with open(config_path, "r") as cf:
                    for line in cf:
                        line = line.strip()
                        if not line or line.startswith("#"):
                            continue
                        if "=" in line:
                            k, v = line.split("=", 1)
                            config_vars[k.strip()] = v.strip()

                installer_cmd = config_vars.get("installer")
                installeddirpath_raw = config_vars.get("installeddirpath")
                installedfilepath_raw = config_vars.get("installedfilepath") or config_vars.get("installeddesktopfilepath")
                installerdeb = config_vars.get("installerdeb")

                # Track global paths explicitly
                if installeddirpath_raw:
                    installeddirpath = [
                        str((config_dir / dp.strip()).resolve()) if not os.path.isabs(dp.strip()) else str(dp.strip())
                        for dp in installeddirpath_raw.split(",") if dp.strip()
                    ]
                if installedfilepath_raw:
                    installedfilepath = [
                        str((config_dir / fp.strip()).resolve()) if not os.path.isabs(fp.strip()) else str(fp.strip())
                        for fp in installedfilepath_raw.split(",") if fp.strip()
                    ]

                if installer_cmd:
                    if not os.path.isabs(installer_cmd):
                        installer_cmd = str((config_dir / installer_cmd).resolve())
                    installer_mode = True

                if installerdeb:
                    installerdeb_files = [
                        str((config_dir / f.strip()).resolve()) if not os.path.isabs(f.strip()) else str(f.strip())
                        for f in installerdeb.split(",") if f.strip()
                    ]
            except Exception as e:
                print(f"Error reading config.txt: {e}")

        # Install package's custom APT dependencies (also applies in installer mode)
        if apt_file:
            print(f"\nFound target package system dependencies in {apt_file}")
            try:
                run_apt_update()
                with open(apt_file, "r") as f:
                    apt_packages = [line.strip() for line in f if line.strip()]
                for pkg in apt_packages:
                    print(f"Installing package system dependency: {pkg}")
                    subprocess.run(["apt-get", "install", "-y", pkg], check=True)
            except subprocess.CalledProcessError as e:
                print(f"Failed to install package system dependencies: {e}")
                raise

        # Install Python dependencies inside VENV (also applies in installer mode)
        if requirements_file:
            print(f"\nFound Python dependencies in {requirements_file}")
            try:
                subprocess.run([venv_pip, "install", "-r", str(requirements_file)], check=True)
            except subprocess.CalledProcessError as e:
                print(f"Failed to install python dependencies: {e}")
                raise

        # Handle installerdeb
        if installerdeb_files:
            print(f"\nInstallerDeb mode detected. Installing local .deb files: {', '.join(installerdeb_files)}")
            try:
                run_apt_update()
                apt_cmd: list[str] = ["apt-get", "install", "-y"] + installerdeb_files
                subprocess.run(apt_cmd, cwd=str(config_dir) if config_dir else None, check=True)
            except subprocess.CalledProcessError as e:
                print(f"Failed to install .deb files: {e}")
                raise

        # Run installer if present
        if installer_mode and installer_cmd is not None:
            print(f"\nRunning installer: {installer_cmd}")
            try:
                if installer_cmd.endswith('.py'):
                    subprocess.run([venv_python, installer_cmd], cwd=str(config_dir) if config_dir else None, check=True)
                else:
                    subprocess.run([installer_cmd], cwd=str(config_dir) if config_dir else None, check=True)
            except subprocess.CalledProcessError as e:
                print(f"Installer failed during execution: {e}")
                raise

        # Save package metadata registry
        pkginfo = {
            "type": "lff",
            "installer": installer_cmd,
            "installerdeb": installerdeb_files,
            "installeddirpath": installeddirpath,
            "installedfilepath": installedfilepath,
            "venv_path": str(package_dir / "venv"),
            "installed": True,
        }
        installed_packages[package_name] = pkginfo
        save_installed_packages(installed_packages)
        print(f"\nPackage {package_name} installed successfully in /opt/lpm/packages/{package_name}.")

    except Exception as e:
        print(f"\nError installing package {package_name}: {e}")
        print("Cleaning up failed workspace installations...")
        if package_dir.exists():
            shutil.rmtree(package_dir, ignore_errors=True)


def lpm_install_one(package_name: str) -> None:
    installed_packages: dict = load_installed_packages()
    if package_name in installed_packages:
        print(f"Package {package_name} is already installed.")
        return

    print(f"\n=== Installing package: {package_name} ===")
    if is_lff_package(package_name):
        lpm_install_lff_package(package_name)
    else:
        lpm_install_system_package(package_name)


def lpm_install(package_names: list[str]) -> None:
    ensure_root()
    ensure_system_dependencies()

    failures: list[str] = []
    for package_name in package_names:
        try:
            lpm_install_one(package_name)
        except Exception as e:
            print(f"Unexpected error installing '{package_name}': {e}")
            failures.append(package_name)

    if len(package_names) > 1:
        succeeded = [p for p in package_names if p not in failures]
        print("\n=== Install summary ===")
        if succeeded:
            print(f"Succeeded: {', '.join(succeeded)}")
        if failures:
            print(f"Failed: {', '.join(failures)}")


def lpm_remove_one(package_name: str) -> None:
    package_dir: Path = LPM_DIR / package_name
    installed_packages: dict = load_installed_packages()

    if package_name not in installed_packages and not package_dir.exists():
        print(f"Package {package_name} is not installed.")
        return

    print(f"\n=== Removing package: {package_name} ===")
    pkgdata: dict = installed_packages.get(package_name, {})
    pkgtype: str = pkgdata.get("type", "lff")

    if pkgtype == "apt":
        try:
            subprocess.run(["apt-get", "remove", "-y", package_name], check=True)
            print(f"Removed apt package: {package_name}")
        except subprocess.CalledProcessError as e:
            print(f"Failed to remove apt package {package_name}: {e}")
    elif pkgtype == "pip":
        try:
            _, venv_pip = get_pip_venv()
            subprocess.run([venv_pip, "uninstall", "-y", package_name], check=True)
            print(f"Removed pip package: {package_name}")
        except Exception as e:
            print(f"Failed to remove pip package {package_name}: {e}")
    else:
        installeddirpaths: list[str] = pkgdata.get("installeddirpath") or []
        installedfilepaths: list[str] = pkgdata.get("installedfilepath") or []

        for dp in installeddirpaths:
            path_obj = Path(dp)
            if path_obj.exists():
                try:
                    shutil.rmtree(path_obj)
                    print(f"Removed directory: {dp}")
                except Exception as e:
                    print(f"Skipped directory (error): {dp} - {e}")

        for fp in installedfilepaths:
            path_obj = Path(fp)
            if path_obj.exists():
                try:
                    path_obj.unlink()
                except Exception as e:
                    print(f"Skipped file (error): {fp} - {e}")
                else:
                    print(f"Removed file: {fp}")

        if package_dir.exists():
            try:
                shutil.rmtree(package_dir)
                print(f"Removed package base directory: {package_dir}")
            except Exception as e:
                print(f"Skipped package base directory (error): {package_dir} - {e}")

    if package_name in installed_packages:
        del installed_packages[package_name]
        save_installed_packages(installed_packages)

    print(f"Package {package_name} removed successfully.")


def lpm_remove(package_names: list[str]) -> None:
    ensure_root()

    failures: list[str] = []
    for package_name in package_names:
        try:
            lpm_remove_one(package_name)
        except Exception as e:
            print(f"Unexpected error removing '{package_name}': {e}")
            failures.append(package_name)

    if len(package_names) > 1:
        succeeded = [p for p in package_names if p not in failures]
        print("\n=== Removal summary ===")
        if succeeded:
            print(f"Succeeded: {', '.join(succeeded)}")
        if failures:
            print(f"Failed: {', '.join(failures)}")


def search_lff(query: str = "") -> list[str]:
    """Returns LFF package (repo) names whose name contains query (case-insensitive).
    An empty query returns the full catalog."""
    org_url: str = "https://api.github.com/orgs/LFF-Linux-Packages/repos"
    results: list[str] = []
    try:
        response = requests.get(org_url, timeout=10)
        if response.status_code != 200:
            print("Failed to fetch LFF package list. Ensure you have an internet connection.")
            return results
        repos = response.json()
        if isinstance(repos, list):
            q = query.lower().strip()
            for repo in repos:
                if isinstance(repo, dict) and "name" in repo:
                    name = repo["name"]
                    if not q or q in name.lower():
                        results.append(name)
    except requests.RequestException as e:
        print(f"Warning: failed to search LFF packages: {e}")
    return results


def lpm_search(query: str | None = None) -> None:
    if not query:
        print("Searching for available LFF packages...")
        lff_results = search_lff("")
        print("=== LFF packages ===")
        if lff_results:
            for name in lff_results:
                print(f"  - {name}")
                exit(0)

    print(f"Searching for '{query}' on LFF...")
    lff_results = search_lff(query) # type: ignore

    print("=== LFF packages ===")
    if lff_results:
        for name in lff_results:
            print(f"  - {name}")
    else:
        print("   (no matches)")


def main() -> None:
    ensure_installed()

    if len(sys.argv) < 2:
        print("Usage: lpm <command> [args]")
        print("Commands:")
        print("  install <package> [package2 ...]  (Requires sudo)")
        print("  remove <package> [package2 ...]   (Requires sudo)")
        print("  search [\"query text\"]")
        sys.exit(1)

    cmd: str = sys.argv[1]
    if cmd == "install" and len(sys.argv) >= 3:
        lpm_install(sys.argv[2:])
    elif cmd == "remove" and len(sys.argv) >= 3:
        lpm_remove(sys.argv[2:])
    elif cmd == "search":
        # Supports both 'lpm search "some text"' and 'lpm search some text'
        query: str | None = " ".join(sys.argv[2:]).strip() if len(sys.argv) > 2 else None
        lpm_search(query if query else None)
    else:
        print("Unknown command or missing arguments.")
        sys.exit(1)


if __name__ == "__main__":
    main()