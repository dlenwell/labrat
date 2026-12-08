# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Let administrators pair and revoke wall displays in Settings."""

from flask import Blueprint, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue

from labrat.auth.session import login_required, require_admin_form, session_factory
from labrat.displays import DisplayError, list_displays, pair, revoke

displays_settings_bp = Blueprint("display_settings", __name__, url_prefix="/settings/displays")


def displays_context() -> dict:
    """Gather what the Wall displays panel shows.

    Returns:
        dict: The paired displays, revoked ones included.
    """
    with session_factory()() as db:
        return {"wall_displays": list_displays(db)}


def _panel(status: int = 200, **extra: object) -> ResponseReturnValue:
    """Render Settings on its Wall displays panel.

    Args:
        status: The HTTP status.
        **extra: An error and the submitted form.

    Returns:
        ResponseReturnValue: The page.
    """
    return render_template("private/settings.html", panel="displays", **displays_context(), **extra), status


@displays_settings_bp.post("")
@login_required
def create() -> ResponseReturnValue:
    """Pair the display showing the submitted code.

    Returns:
        ResponseReturnValue: A redirect back to the panel, or the form error.
    """
    viewer = require_admin_form()
    try:
        with session_factory().begin() as db:
            pair(db, code=request.form.get("code", ""), name=request.form.get("name", ""),
                 actor_id=viewer.id, actor_name=viewer.username)
    except DisplayError as exc:
        return _panel(400, display_error=str(exc), display_form=request.form)
    return redirect(url_for("private.settings", panel="displays", saved="display-paired"))


@displays_settings_bp.post("/<int:display_id>/revoke")
@login_required
def remove(display_id: int) -> ResponseReturnValue:
    """Revoke a display; its screen goes back to showing a pairing code.

    Args:
        display_id: The display's row id.

    Returns:
        ResponseReturnValue: A redirect back to the panel, or its error.
    """
    viewer = require_admin_form()
    try:
        with session_factory().begin() as db:
            revoke(db, display_id, actor_id=viewer.id, actor_name=viewer.username)
    except DisplayError as exc:
        return _panel(400, display_error=str(exc))
    return redirect(url_for("private.settings", panel="displays", saved="display-revoked"))
