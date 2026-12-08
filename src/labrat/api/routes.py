# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Expose LabRat's independent, versioned JSON API under ``/api``.

Public health checks remain accessible anonymously. Protected endpoints use
the same session identity as HTML pages but return JSON HTTP 401, not redirects.
"""

from flask import Blueprint, jsonify
from flask.typing import ResponseReturnValue

from labrat.auth.session import api_login_required, api_viewer_required, current_display, current_user

api_bp = Blueprint("api", __name__, url_prefix="/api")


@api_bp.get("/v1/health")
def health() -> ResponseReturnValue:
    """Report Flask API liveness without probing collectors or storage.

    Returns:
        ResponseReturnValue: HTTP 200 with service name and liveness status.
    """
    return jsonify(service="labrat", status="ok")


@api_bp.get("/v1/live")
def live() -> ResponseReturnValue:
    """Report that the server process answers, for liveness probes.

    Unlike ``/api/v1/health``, this answers 200 while LabRat is still
    starting or migrating (``labrat/startup.py`` serves it then), so a
    long migration never gets the container restarted.

    Returns:
        ResponseReturnValue: HTTP 200 with service name and ``ready`` startup state.
    """
    return jsonify(service="labrat", status="live", startup="ready")


@api_bp.get("/v1/session")
@api_viewer_required
def session_state() -> ResponseReturnValue:
    """Say whether this browser's session is still live.

    Every signed-in page, and a paired wall display, asks once a minute
    (``watchSession`` in ``main.js``); a 401 sends it to sign-in or back to
    pairing. A background read, so it never extends a user's session.

    Returns:
        ResponseReturnValue: ``{"kind": "user"}`` or ``{"kind": "display",
            "name": ...}``, or 401 when signed out.
    """
    if current_user() is not None:
        return jsonify(kind="user")
    display = current_display()
    return jsonify(kind="display", name=display["name"] if display else None)


@api_bp.get("/v1/me")
@api_login_required
def me() -> ResponseReturnValue:
    """Return the current user's safe profile fields as JSON.

    Returns:
        ResponseReturnValue: User ID, username, display name, and admin flag.
    """
    user = current_user()
    assert user is not None
    return jsonify(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_admin=user.is_admin,
    )
