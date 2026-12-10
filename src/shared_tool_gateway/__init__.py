"""Shared Engineering Tool Gateway."""

from importlib.metadata import PackageNotFoundError, version

_DISTRIBUTION = "shared-engineering-tool-gateway"

try:
    # pyproject.toml is the single source of the version; installed metadata carries it.
    __version__ = version(_DISTRIBUTION)
except PackageNotFoundError:  # pragma: no cover - imported from an uninstalled source tree
    __version__ = "0.0.0+unknown"
