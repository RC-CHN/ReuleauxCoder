"""Installed package version shared by the public API and clients."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("reuleauxcoder")
except PackageNotFoundError:
    __version__ = "0.0.0"
