# LPM

LPM is a small, cross-distribution package manager for packages published as `.lpm` files on GitHub Releases. It installs package files under the user's data directory, keeps Python dependencies in a separate virtual environment for each package, and can install dependencies through the host distribution's package manager or supported language package managers.

## Install the wheel

Python 3.11 or newer is required. Build and install LPM inside a virtual environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install build
mkdir -p build/tmp build/wheels
TMPDIR=build/tmp .venv/bin/python -m build --wheel --outdir build/wheels
.venv/bin/python -m pip install build/wheels/lff_linux_lpm-1.0.0-py3-none-any.whl
```

The wheel has no runtime Python dependencies. `lpm` is installed as a command-line entry point in `.venv/bin`. Add that directory to `PATH` to use it. LPM package commands default to `~/.local/bin`.

## Commands

```sh
lpm search cube
lpm install classicube 1.4.0
lpm install app 2.3.1 --repo ExampleOrg
lpm list
lpm remove classicube
lpm build ./my-package 2.3.1
lpm build ExampleOrg/my-package 2.3.1
```

Install resolves `https://github.com/OWNER/REPOSITORY/releases/tag/vVERSION` (or the exact version tag if it has no `v`) and downloads a `.lpm` asset. Asset names may be `REPOSITORY-VERSION.lpm`, `REPOSITORY_VERSION.lpm`, or `REPOSITORY.lpm`. The default owner is `LFF-Linux-Packages`. Use `--repo OWNER/REPOSITORY` to select a custom repository.

`lpm build` accepts a local source directory or a GitHub repository. A GitHub build downloads the requested version's source archive. Each source must contain an `lpm.toml` whose package version matches the requested version. The output is `build/packages/NAME-VERSION.lpm` unless `--output` is specified. Temporary build files go under `build/tmp`.

## Package format

An `.lpm` file is a ZIP archive containing `lpm.toml` and package files. Build places source files under `payload/` in the archive. Example:

```toml
[package]
name = "example"
version = "1.0.0"
description = "Example application"

[dependencies]
python = ["requests>=2.31"]
npm = ["some-cli@^2"]
cargo = ["ripgrep"]
gem = ["rake"]
go = ["golang.org/x/tools/cmd/goimports@latest"]

apt = ["libx11-6"]
dnf = ["libX11"]

[commands]
example = ["python", "payload/main.py"]
```

`[dependencies]` language arrays install in package-local locations. Python dependencies use a `.venv` with system site packages disabled. `system = ["package"]` is shorthand when the package name is the same across distributions. For differing names, set one or more of `apt`, `dnf`, `yum`, `pacman`, `zypper`, `apk`, `xbps`, or `brew` arrays. LPM selects the matching host package manager. LPM requires sudo when the command needs sudo.

`[commands]` maps executable names to argument arrays. Paths beginning with `payload/` resolve inside the installed package. LPM creates wrappers in `~/.local/bin`. Avoid shell command strings. Commands are launched as argument arrays.

## Host package managers

LPM detects APT, DNF, YUM, Pacman, Zypper, APK, XBPS, and Homebrew. Package recipes can also declare package-local npm, Cargo, RubyGems, Go, and Python dependencies. LPM checks for a language tool only when a package declares dependencies for it. If that tool is missing, LPM asks before installing it through the detected host package manager. LPM does not replace the host's package manager or install its own runtime into system Python.

## Paths and configuration

Packages and registry data default to `$XDG_DATA_HOME/lpm` or `~/.local/share/lpm`. `LPM_HOME` overrides that directory. Command wrappers default to `~/.local/bin`. `LPM_BIN_DIR` overrides it. The GitHub package search command currently searches the default `LFF-Linux-Packages` organization.
