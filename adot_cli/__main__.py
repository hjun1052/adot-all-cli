"""Allow running via `python -m adot_cli` on any platform."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
