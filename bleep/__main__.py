"""Allow ``python -m bleep`` to launch the CLI."""

import sys

from bleep.cli import main

# O1-MAIN-1: guard the launch so running via ``python -m bleep`` still executes the CLI
# (its __name__ is "__main__"), while merely *importing* this module — e.g. pkgutil
# submodule enumeration, pytest collection, doc/coverage tooling — does NOT run main()
# and raise SystemExit.
if __name__ == "__main__":
    sys.exit(main())
