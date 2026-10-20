"""CLI entrypoint: ``python -m providers.nrc.module``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
