# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Serve the pairing page a wall display shows until it is paired.

``/display`` is the address to set as a kiosk browser's home page. An
unpaired browser sees a code to type into Settings → Wall displays; the
page asks ``/display/status`` every few seconds and, once paired, opens
Observations in wallboard view. A paired browser goes straight there, so
a restarted screen comes back on its own. A revoked or expired pairing
shows a new code. Nothing here needs a keyboard on the display.
"""

from flask import Blueprint, jsonify, redirect, render_template, session
from flask.typing import ResponseReturnValue

from labrat.auth.session import current_display, current_user, has_users, session_factory, start_display_session
from labrat.displays import CODE_TTL, LANDING, DisplayError, format_code, pairing_state, start_pairing

displays_bp = Blueprint("displays", __name__)

STATUS_SECONDS = 3
"""How often the pairing page asks whether it has been paired."""


@displays_bp.get("/display")
def pair() -> ResponseReturnValue:
    """Show this browser's pairing code, or open Observations when paired.

    A browser where someone is signed in is asked to sign out first. One
    whose code was approved since its last status check (it was reloaded
    in between) finishes pairing here rather than getting a new code.

    Returns:
        ResponseReturnValue: The pairing page, or a redirect to Observations.
    """
    if current_display() is not None:
        return redirect(LANDING)
    if not has_users():
        return redirect("/setup")
    if current_user() is not None:
        # Pairing replaces this browser's session; never sign someone out
        # by surprise.
        return render_template("public/display.html", signed_in=True)
    waiting = session.get("display_pairing")
    key = session.get("display_key")
    code = session.get("display_code")
    with session_factory().begin() as db:
        state = pairing_state(db, waiting, key)
        if state == "paired":
            start_display_session(waiting, key)
            return redirect(LANDING)
        if not (state == "pending" and isinstance(code, str)):
            try:
                display, code, key = start_pairing(db)
            except DisplayError as exc:
                return render_template("public/display.html", error=str(exc), refresh=STATUS_SECONDS * 20), 503
            session.clear()
            session["display_pairing"] = display.id
            session["display_key"] = key
            session["display_code"] = code
    return render_template("public/display.html", code=format_code(code), refresh=STATUS_SECONDS,
                           minutes=int(CODE_TTL.total_seconds() // 60))


@displays_bp.get("/display/status")
def status() -> ResponseReturnValue:
    """Tell the pairing page whether it has been paired yet.

    When it has, this request turns the browser into the paired display.

    Returns:
        ResponseReturnValue: ``{"state": "pending" | "expired"}``, or
            ``{"state": "paired", "next": ...}``.
    """
    waiting = session.get("display_pairing")
    if type(waiting) is not int:
        return jsonify(state="paired", next=LANDING) if current_display() else jsonify(state="expired")
    key = session.get("display_key")
    with session_factory()() as db:
        state = pairing_state(db, waiting, key)
    if state != "paired":
        return jsonify(state=state)
    start_display_session(waiting, key)
    return jsonify(state="paired", next=LANDING)
