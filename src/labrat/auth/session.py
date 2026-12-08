# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Manage signed Flask sessions and route-level authentication checks.

LabRat stores only a local user ID, the account's session version, when
the session started and was last used, and a random CSRF token in Flask's
signed, HTTP-only session cookie. It never stores passwords, hashes, or
adapter secrets in browser sessions. API routes return JSON 401 naming the
sign-in page; HTML routes redirect to sign-in with the page to return to.

A session ends after :data:`IDLE_LIMIT` without activity, or
:data:`SESSION_CAP` after sign-in however busy it is. Activity is a page
load or a write (:func:`note_activity`); the background reads that pages
poll with do not count, so a page left open still signs out when its
viewer walks away.

A paired wall display (``labrat.displays``) has a session of its own
that names the display instead of a user. It lasts while the display
keeps polling, and opens only routes marked :func:`viewer_required` or
:func:`api_viewer_required`: Observations and the reads it makes.

Used by: api.clients, api.cluster, api.common, api.locations, api.network,
api.observation_actions, api.rack_devices, api.routes, api.topology, app,
pages.displays, pages.private, pages.public, pages.settings_backup,
pages.settings_discovery, pages.settings_displays,
pages.settings_integrations, pages.settings_tokens, startup.
"""

import hashlib
import hmac
import secrets
import time
from functools import wraps
from typing import Any, Callable, TypeVar

from flask import abort, current_app, jsonify, redirect, request, session, url_for
from flask.typing import ResponseReturnValue
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from labrat.displays import active_display
from labrat.models import User

RouteFunction = TypeVar("RouteFunction", bound=Callable[..., ResponseReturnValue])

IDLE_LIMIT = 12 * 3600
"""Seconds without a page load or write before a session ends."""

SESSION_CAP = 7 * 24 * 3600
"""Seconds after sign-in when a session ends, however active."""

ACTIVITY_GRANULARITY = 60
"""Seconds between rewrites of a session's last activity time."""

NEXT_MAX = 2000
"""Longest page address kept to return to after sign-in."""


def session_cookie_name(secret: str) -> str:
    """Name this instance's session cookie after its secret.

    Browsers keep cookies per host, not per port, so two LabRat instances
    on one host would otherwise overwrite each other's sign-in. The name
    carries a short digest of the secret, which reveals nothing about it.

    Args:
        secret: The instance's ``[auth] secret_key``.

    Returns:
        str: For example ``labrat_session_1a2b3c4d5e6f``.
    """
    return "labrat_session_" + hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


def now_seconds() -> int:
    """Return the current Unix time in whole seconds (a seam for tests).

    Returns:
        int: Seconds since the epoch.
    """
    return int(time.time())


def session_live(state: Any, now: int | None = None) -> bool:
    """Say whether a session's times are still inside both limits.

    A session without the times (one started before they existed, or
    forged without them) is not live.

    Args:
        state: The Flask session, or any mapping holding its values.
        now: The time to judge by; defaults to now.

    Returns:
        bool: ``True`` while neither :data:`IDLE_LIMIT` nor
            :data:`SESSION_CAP` has passed.
    """
    now = now_seconds() if now is None else now
    started = state.get("signed_in_at")
    active = state.get("active_at")
    if type(started) is not int or type(active) is not int:
        return False
    return now - active <= IDLE_LIMIT and now - started <= SESSION_CAP


def note_activity() -> None:
    """Record a page load or write as activity for a live user session.

    Called after every request. Reads under ``/api/`` with ``GET`` or
    ``HEAD`` are what pages poll in the background, so they never extend
    a session; neither do static files. The time is rewritten at most once
    a minute, so most requests leave the cookie alone.
    """
    if type(session.get("user_id")) is not int or not session_live(session):
        return
    if request.method in ("GET", "HEAD") and (
        request.path.startswith("/api/") or request.path.startswith("/static/")
    ):
        return
    now = now_seconds()
    if now - session["active_at"] >= ACTIVITY_GRANULARITY:
        session["active_at"] = now


def safe_next(value: Any) -> str | None:
    """Accept a page address to return to after sign-in, or refuse it.

    Only a path on this site is accepted, so the parameter can never send
    someone to another site: it must start with one ``/``, not ``//`` or
    ``/\\``, and carry no scheme, control characters, or backslashes.
    The sign-in and sign-out pages themselves are refused.

    Args:
        value: The submitted ``next`` value.

    Returns:
        str | None: The path, or ``None`` when it is not acceptable.
    """
    if not isinstance(value, str) or not value or len(value) > NEXT_MAX:
        return None
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    path = value.split("?", 1)[0].split("#", 1)[0]
    if path in ("/signin", "/signout", "/setup"):
        return None
    return value


def return_path() -> str:
    """Return this request's page address, to come back to after sign-in.

    Returns:
        str: The path with its query string, if it has one.
    """
    query = request.query_string.decode("latin-1")
    return f"{request.path}?{query}" if query else request.path


def signin_url(next_path: str | None = None) -> str:
    """Return where a signed-out viewer goes to sign in.

    A browser that is, or was becoming, a wall display goes to the pairing
    page instead, which shows a code: nobody is there to type a password.

    Args:
        next_path: A page to return to afterwards; ignored when unsafe.

    Returns:
        str: The sign-in page's address, with ``next`` when given, or the
            display pairing page.
    """
    if "display_id" in session or "display_pairing" in session:
        return url_for("displays.pair")
    safe = safe_next(next_path)
    return url_for("public.signin", next=safe) if safe else url_for("public.signin")


def session_factory() -> sessionmaker:
    """Return this application's configured SQLAlchemy session factory.

    Returns:
        sessionmaker: Factory for short-lived SQLite-backed sessions.
    """
    return current_app.extensions["labrat_session_factory"]


def has_users() -> bool:
    """Report whether initial account setup has already been completed.

    Returns:
        bool: ``True`` when at least one user account exists.
    """
    with session_factory()() as db:
        return db.scalar(select(User.id).limit(1)) is not None


def current_user() -> User | None:
    """Resolve the active LabRat user referenced by the signed session.

    Deactivated and deleted accounts lose access on their next request, and
    so does a session started before the account's sessions were ended, or
    one past its idle or overall limit (:func:`session_live`).

    Returns:
        User | None: An active account, or ``None`` for anonymous requests.
    """
    user_id = session.get("user_id")
    if type(user_id) is not int:
        return None
    if not session_live(session):
        session.clear()
        return None

    with session_factory()() as db:
        user = db.get(User, user_id)
        if user is None or not user.is_active or session.get("session_version") != user.session_version:
            session.clear()
            return None
        return user


def current_display() -> dict[str, Any] | None:
    """Resolve the paired wall display this browser's session names.

    Notes that the display was seen (to the minute). A revoked display's
    session keeps its ``display_id`` so :func:`signin_url` sends the
    screen back to pairing.

    Returns:
        dict[str, Any] | None: ``id`` and ``name`` of an active display, or
            ``None``.
    """
    display_id = session.get("display_id")
    if display_id is None:
        return None
    with session_factory().begin() as db:
        display = active_display(db, display_id, session.get("display_key"))
        return None if display is None else {"id": display.id, "name": display.name}


def start_display_session(display_id: int, key: str) -> None:
    """Make this browser a paired display, replacing any session it had.

    The cookie is permanent (it survives the screen restarting) and Flask
    renews it on every request, so it lasts while the display polls.

    Args:
        display_id: The newly paired display.
        key: The pairing key this browser was given with its code.
    """
    session.clear()
    session["display_id"] = display_id
    session["display_key"] = key
    session["csrf_token"] = secrets.token_urlsafe(32)
    session.permanent = True


def csrf_token() -> str:
    """Get or create the unpredictable token used by HTML POST forms.

    Returns:
        str: Per-session CSRF token to include in a hidden form field.
    """
    token = session.get("csrf_token")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def require_csrf() -> None:
    """Reject a submitted HTML form with a missing or invalid CSRF token.

    Raises:
        werkzeug.exceptions.BadRequest: The token is missing or incorrect.
    """
    expected = session.get("csrf_token", "")
    received = request.form.get("_csrf_token", "")
    if not (
        isinstance(expected, str)
        and expected
        and isinstance(received, str)
        and hmac.compare_digest(expected, received)
    ):
        abort(400, description="Invalid or expired form token. Reload the page and try again.")


def require_admin_form(max_bytes: int | None = None) -> User:
    """Require a signed-in administrator and a valid form CSRF token.

    For the administrator-only HTML forms in Settings.

    Args:
        max_bytes: A tighter request size limit to apply before the form is
            read, for small configuration forms.

    Returns:
        User: The signed-in administrator.

    Raises:
        werkzeug.exceptions.Forbidden: The viewer is not an administrator.
        werkzeug.exceptions.BadRequest: The CSRF token is missing or wrong.
    """
    if max_bytes is not None:
        request.max_content_length = max_bytes
    viewer = current_user()
    if viewer is None or not viewer.is_admin:
        abort(403)
    require_csrf()
    return viewer


def sign_in(user_id: int) -> None:
    """Rotate the session and store a newly authenticated user's ID.

    The session also records the account's session version, so ending the
    account's sessions later invalidates this one too, and when it started,
    for :data:`IDLE_LIMIT` and :data:`SESSION_CAP`.

    Args:
        user_id: Primary key of the successfully authenticated user.
    """
    with session_factory()() as db:
        version = db.scalar(select(User.session_version).where(User.id == user_id))
    session.clear()
    now = now_seconds()
    session["user_id"] = user_id
    session["session_version"] = version
    session["signed_in_at"] = now
    session["active_at"] = now
    session["csrf_token"] = secrets.token_urlsafe(32)


def end_all_sessions(user_id: int) -> None:
    """End every session of an account, on every browser, and this one.

    Sessions are signed cookies the server cannot delete, so this bumps the
    account's session version; a session carrying an older one is refused.

    Args:
        user_id: The account whose sessions end.
    """
    with session_factory().begin() as db:
        user = db.get(User, user_id)
        if user is not None:
            user.session_version += 1
    session.clear()


def login_required(view: RouteFunction) -> RouteFunction:
    """Redirect unauthenticated HTML requests to the sign-in page.

    The redirect names the requested page as ``next``, so signing in comes
    back to it.

    Args:
        view: HTML route handler requiring an active account.

    Returns:
        RouteFunction: Wrapped route enforcing an authenticated session.
    """

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> ResponseReturnValue:
        """Check the current session before invoking the HTML handler."""
        if current_user() is None:
            return redirect(signin_url(return_path()))
        return view(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


def api_login_required(view: RouteFunction) -> RouteFunction:
    """Return HTTP 401 JSON for unauthenticated protected API requests.

    The reply's ``signin`` names the sign-in page; ``labratJson`` in
    ``main.js`` sends the browser there with the page to return to.

    Args:
        view: JSON API route handler requiring an active account.

    Returns:
        RouteFunction: Wrapped route enforcing an authenticated session.
    """

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> ResponseReturnValue:
        """Check the current session before invoking the JSON API handler."""
        if current_user() is None:
            return signed_out_reply()
        return view(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


def viewer_required(view: RouteFunction) -> RouteFunction:
    """Open an HTML page to a signed-in user or a paired wall display.

    Only Observations uses this. Everyone else is redirected as by
    :func:`login_required`.

    Args:
        view: HTML route handler a display may also load.

    Returns:
        RouteFunction: Wrapped route.
    """

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> ResponseReturnValue:
        """Check for a user or a display before invoking the handler."""
        if current_user() is None and current_display() is None:
            return redirect(signin_url(return_path()))
        return view(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


def api_viewer_required(view: RouteFunction) -> RouteFunction:
    """Open a read-only API route to a signed-in user or a paired display.

    Only the reads Observations makes use this; every write and every
    other read stays :func:`api_login_required`, so a display can never
    change anything.

    Args:
        view: JSON API route handler a display may also call.

    Returns:
        RouteFunction: Wrapped route.
    """

    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any) -> ResponseReturnValue:
        """Check for a user or a display before invoking the handler."""
        if current_user() is None and current_display() is None:
            return signed_out_reply()
        return view(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


def signed_out_reply() -> ResponseReturnValue:
    """Answer an API request whose session is gone.

    Returns:
        ResponseReturnValue: HTTP 401 with ``error`` and ``signin``, the page
            to send the browser to (sign-in, or a display's pairing page).
    """
    return jsonify(error="authentication_required", signin=signin_url()), 401
