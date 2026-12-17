#!/usr/bin/env python3
"""StreamVault launcher. Run `python streamvault.py --help` for commands."""
import sys

from streamvault.cli import main

if __name__ == "__main__":
    sys.exit(main())
