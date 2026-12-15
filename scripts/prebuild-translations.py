"""Build or install a trusted bundle of Frappe translations from a bench root."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pilot.core.app.translation_assets import build, install

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["build", "install"])
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--app")
    args = parser.parse_args()
    if args.app and not args.app.isidentifier():
        parser.error("Invalid app module")
    action = build if args.action == "build" else install
    action(Path.cwd(), args.bundle.resolve(), args.app)
