"""Allow ``python -m webscraper``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
