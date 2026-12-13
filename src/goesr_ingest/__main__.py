"""Allow ``python -m goesr_ingest``."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
