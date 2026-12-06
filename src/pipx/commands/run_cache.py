"""The ``pipx run-cache`` command group.

The slot-limited run cache itself lives in :mod:`pipx.run_cache`; this module
exposes the command entry point alongside the other pipx commands.
"""

from pipx.run_cache import prune_run_cache

__all__ = ["prune_run_cache"]
