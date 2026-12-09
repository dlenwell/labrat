# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""LabRat: a local-first homelab inventory and telemetry application.

This package provides the backend components for LabRat, including
the Flask web application, infrastructure inventory, and eventually
the background discovery and telemetry collectors.

Used by: app, collector.__main__, pages.settings_backup, startup.
"""

from functools import cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from labrat.build import Build

__version__ = "0.5.7"


def release_version() -> str:
    """Return the release this code builds toward.

    ``__version__``, which the release script keeps equal to
    ``pyproject.toml``; installed metadata can lag behind an editable
    checkout until it is reinstalled.

    Returns:
        str: The version, such as ``0.5.5``.
    """
    return __version__


@cache
def app_build() -> "Build":
    """Return the running build: version, commit, pull request, and link.

    Read once per process (see ``labrat.build``).

    Returns:
        Build: The running build.
    """
    from labrat.build import current

    return current(release_version())


def app_version() -> str:
    """Return the running version, as the footer, leases, and exports show it.

    A release's plain version (``0.5.5``), or between releases a development
    version naming the commit (``0.5.5.dev10+gbf44259``; ``labrat.build``).

    Returns:
        str: The version.
    """
    return app_build().version
