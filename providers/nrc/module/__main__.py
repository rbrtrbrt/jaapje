"""CLI entrypoint: ``python -m providers.nrc.module``."""

import sys

from providers.nrc.module.nrc import cli

if __name__ == "__main__":
    sys.exit(cli())
