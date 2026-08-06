"""`python -m ba` entry point, so the tool works without an installed script."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
