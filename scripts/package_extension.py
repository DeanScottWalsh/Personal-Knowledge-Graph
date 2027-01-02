#!/usr/bin/env python3
"""Package the Chromium ZIP and/or Firefox XPI for the account-import extension."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import extension_package  # noqa: E402


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Build release archives for the Edge/Chrome and Firefox account-import extension.",
    )
    parser.add_argument(
        "--extension-dir", default=str(extension_package.DEFAULT_EXTENSION_DIR),
        help="Extension folder containing manifest.json (default: extension/)",
    )
    parser.add_argument(
        "--output-dir", default=str(extension_package.DEFAULT_OUTPUT_DIR),
        help="Folder for release archives (default: dist/)",
    )
    parser.add_argument(
        "--target", choices=("chromium", "firefox", "all"), default="all",
        help="Build the Chromium ZIP, Firefox XPI, or both (default: all)",
    )
    parser.add_argument(
        "--output", default=None,
        help="Explicit archive path (only with --target chromium or --target firefox)",
    )
    args = parser.parse_args(argv)
    try:
        built = extension_package.build_release_packages(
            extension_dir=args.extension_dir,
            output_dir=args.output_dir,
            target=args.target,
            output_path=args.output,
        )
    except (OSError, ValueError) as error:
        print(f"Could not package extension: {error}", file=sys.stderr)
        return 1
    for target in built:
        print(f"Built {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
