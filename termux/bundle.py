#!/usr/bin/env python3
"""Build or install the allowlisted cleanup-only Termux bundle.

The one allowlist is ``bundle-manifest.txt`` beside this file. Only the files
listed there are copied: the manual cleanup entry, the portable shared engine
dependencies, the setup guide and the two synthetic repair fixtures. This
helper never fetches, installs or upgrades anything; it only copies regular
files from the checkout.
"""

import argparse
import os
import shutil
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent
DEFAULT_MANIFEST = HERE / "bundle-manifest.txt"
DEFAULT_INSTALL = Path.home() / "tg-ui-automation"


class BundleError(Exception):
    """The manifest, checkout or destination cannot be used safely."""


def validate_manifest(entries):
    """Return checked relative paths, or raise BundleError."""
    clean = []
    seen = set()
    for raw in entries:
        if not isinstance(raw, str):
            raise BundleError("A manifest entry is not text.")
        text = raw.strip()
        if not text:
            raise BundleError("A manifest entry is empty.")
        if "\\" in text or text.startswith("/") or ":" in text:
            raise BundleError(
                f"The manifest entry '{raw}' must be a relative path using '/'."
            )
        parts = text.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise BundleError(
                f"The manifest entry '{raw}' leaves the checkout or is malformed."
            )
        if text in seen:
            raise BundleError(f"The manifest entry '{text}' is repeated.")
        seen.add(text)
        clean.append(text)
    if not clean:
        raise BundleError("The bundle manifest lists no files.")
    return tuple(clean)


def load_manifest(manifest_path=DEFAULT_MANIFEST):
    """Read the allowlist file and return checked relative paths."""
    path = Path(manifest_path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise BundleError(f"The bundle manifest could not be read: {error}") from error
    entries = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        entries.append(stripped)
    return validate_manifest(entries)


def validate_checkout(checkout_root=DEFAULT_ROOT, entries=None):
    """Prove every manifest entry is a regular file in the checkout."""
    root = Path(checkout_root).resolve()
    checked = validate_manifest(load_manifest() if entries is None else entries)
    for relative in checked:
        current = root
        parts = relative.split("/")
        for part in parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise BundleError(
                    f"The checkout path '{relative}' passes through a link."
                )
        source = current / parts[-1]
        if source.is_symlink():
            raise BundleError(f"The source '{relative}' is a link.")
        if not source.is_file():
            raise BundleError(f"The source '{relative}' is missing or not a file.")
    return checked


def _copy_regular(source, destination):
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = destination.with_name(
        destination.name + ".part-" + os.getpid().__str__() + "-" + uuid.uuid4().hex[:8]
    )
    try:
        shutil.copyfile(str(source), str(temporary))
        try:
            os.chmod(str(temporary), 0o600)
        except OSError:
            pass
        os.replace(str(temporary), str(destination))
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def _destination_folder(destination, *, must_be_empty):
    target = Path(destination)
    if target.is_symlink():
        raise BundleError(f"The destination '{target}' is a link.")
    if target.exists():
        if not target.is_dir():
            raise BundleError(f"The destination '{target}' is not a folder.")
        if must_be_empty and any(target.iterdir()):
            raise BundleError(
                f"The bundle destination '{target}' must be new or empty."
            )
    else:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(str(target), 0o700)
    except OSError:
        pass
    return target


def _copy_list(checkout_root, destination, entries):
    root = Path(checkout_root).resolve()
    target = Path(destination)
    copied = []
    for relative in entries:
        source = root.joinpath(*relative.split("/"))
        _copy_regular(source, target.joinpath(*relative.split("/")))
        copied.append(relative)
    return tuple(copied)


def build_bundle(destination, *, checkout_root=DEFAULT_ROOT, manifest_path=DEFAULT_MANIFEST):
    """Create a new bundle folder holding exactly the allowlisted files."""
    entries = load_manifest(manifest_path)
    validate_checkout(checkout_root, entries)
    target = _destination_folder(destination, must_be_empty=True)
    return _copy_list(checkout_root, target, entries)


def install_bundle(destination, *, checkout_root=DEFAULT_ROOT, manifest_path=DEFAULT_MANIFEST):
    """Install or update only the allowlisted files in *destination*."""
    entries = load_manifest(manifest_path)
    validate_checkout(checkout_root, entries)
    target = _destination_folder(destination, must_be_empty=False)
    return _copy_list(checkout_root, target, entries)


def _parser():
    parser = argparse.ArgumentParser(
        prog="bundle.py",
        description=(
            "Copy the allowlisted cleanup-only Termux bundle from this checkout. "
            "This helper never fetches or installs packages."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="print the allowlisted bundle paths")
    commands.add_parser("validate", help="check the allowlist and checkout files")
    build = commands.add_parser("build", help="write a new bundle folder")
    build.add_argument("destination")
    install = commands.add_parser("install", help="copy into the installed folder")
    install.add_argument("destination", nargs="?", default=str(DEFAULT_INSTALL))
    return parser


def main(argv=None):
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "list":
            for relative in load_manifest():
                print(relative)
            return 0
        if arguments.command == "validate":
            entries = validate_checkout()
            print(f"The bundle allowlist is valid: {len(entries)} files.")
            return 0
        if arguments.command == "build":
            copied = build_bundle(arguments.destination)
            print(f"Built the Termux bundle at '{arguments.destination}': {len(copied)} files.")
            return 0
        if arguments.command == "install":
            copied = install_bundle(arguments.destination)
            print(f"Installed the Termux cleanup at '{arguments.destination}': {len(copied)} files.")
            return 0
    except BundleError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
