#!/usr/bin/env python3
"""Decide whether a published release should move the version on main.

Usage: check_release_version.py RELEASE_VERSION MAIN_MANIFEST

Prints `bump=false` when RELEASE_VERSION is older than the version in
MAIN_MANIFEST (main's manifest.json), and `bump=true` otherwise, in the form
GitHub Actions reads as a step output.
"""

import json
import re
import sys
from pathlib import Path

# The tag forms this project releases: 1.7.5, 1.7.5-beta.1, 1.6.6-beta3.
VERSION_PATTERN = re.compile(r"(\d+(?:\.\d+)*)(?:-beta[.-]?(\d+))?")


def _sort_key(version: str) -> tuple[tuple[int, ...], bool, int]:
    """Order versions by number, with a release after its own betas."""
    match = VERSION_PATTERN.fullmatch(version)
    if not match:
        raise ValueError(f"Unrecognised version: {version}")
    number, beta = match.groups()
    return tuple(map(int, number.split("."))), beta is None, int(beta or 0)


def should_bump(release: str, current: str) -> bool:
    """Return False if `release` is older than `current`, pre-releases included."""
    return _sort_key(release) >= _sort_key(current)


def main() -> None:
    """Compare the two versions and print the step output."""
    release, manifest_path = sys.argv[1:]
    current = json.loads(Path(manifest_path).read_text(encoding="utf-8"))["version"]
    bump = should_bump(release, current)
    if not bump:
        print(
            f"::warning::Release {release} is older than {current} on main; "
            "not opening a version bump pull request.",
            file=sys.stderr,
        )
    print(f"bump={str(bump).lower()}")


if __name__ == "__main__":
    main()
