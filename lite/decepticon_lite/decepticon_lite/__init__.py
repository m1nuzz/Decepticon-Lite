"""Decepticon Lite — run the Decepticon harness without Docker.

This package registers a ``local`` sandbox provider under the
``decepticon.sandbox_providers`` entry-point group. Set
``DECEPTICON_SANDBOX_PROVIDER=local`` and the agents' bash/filesystem
tools execute directly on the host machine (subprocess), with no
container, VM or tmux requirement.
"""

__version__ = "0.1.0"
