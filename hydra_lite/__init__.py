"""Hydra lite edition: a single-host, database-free, user-scoped scheduler."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("hydra-jobs")
except PackageNotFoundError:
    # Images and manual source checkouts can run without installing project metadata.
    import tomllib
    from pathlib import Path

    metadata = Path(__file__).resolve().parents[1] / "pyproject.toml"
    try:
        with metadata.open("rb") as handle:
            __version__ = tomllib.load(handle)["project"]["version"]
    except (OSError, KeyError, ValueError):
        __version__ = "unknown"
