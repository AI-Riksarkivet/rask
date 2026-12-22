"""Puts this directory on the import path, which `--import-mode=importlib` does not, for the bare imports between its files."""

import pathlib
import sys


sys.path.insert(0, str(pathlib.Path(__file__).parent))
