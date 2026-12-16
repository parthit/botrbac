"""`python -m scoped_drive_mcp`: the same as `botrbac serve`."""

import sys

from botrbac_cli.main import main

if __name__ == "__main__":
    sys.exit(main(["serve", *sys.argv[1:]]))
