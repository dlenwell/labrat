# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Pair wall displays that show Observations without anyone signed in.

A NOC screen should stay on Observations for weeks with no keyboard or
mouse. A person's session is the wrong tool: it has their full rights, and
it ends when they go idle or sign out anywhere. A display is its own,
read-only identity instead.

Pairing works like a TV app's: the display opens ``/display``, which shows
a short code (:func:`start_pairing`); an administrator types that code and
a name into Settings → Wall displays on their own computer (:func:`pair`).
The display, polling, then becomes a paired display: its browser holds a
long-lived session naming the display, renewed on every request, so it
survives the screen restarting. It may load only Observations and the
reads that page makes. Revoking it in Settings sends the screen back to
the pairing page, which shows a new code.

Codes are 8 characters from a 32-letter alphabet without look-alikes
(40 bits), last :data:`CODE_TTL`, and are stored only as a SHA-256 digest.
At most :data:`MAX_PENDING` codes wait at once; starting and approving a
pairing each take SQLite's write lock first, so neither the limit nor an
approval can race. Pairing and revoking are audited; showing a code is not.

Each pairing also has a random key, kept by the browser in its signed
session and stored here only as a digest. Both the waiting and the paired
browser must present it, so a row id reused after an expired code was
deleted never matches an older browser.

Used by: app, auth.session, pages.displays, pages.settings_displays.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets

from sqlalchemy import DateTime, ForeignKey, Integer, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from labrat.audit import record_audit_event
from labrat.database import Base, as_utc

CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
"""Letters a pairing code uses: no 0/O or 1/I to misread across a room."""

CODE_LENGTH = 8
"""Characters in a pairing code, shown as two groups of four."""

CODE_TTL = timedelta(minutes=10)
"""How long a code waits to be entered before the display shows a new one."""

MAX_PENDING = 20
"""Most codes waiting at once; more are refused until some expire."""

NAME_MAX = 80
"""Longest display name."""

DISPLAY_LIFETIME = timedelta(days=30)
"""How long a paired display's browser session lasts without any request.

Every request renews it, so a display that keeps polling never expires.
"""

LAST_SEEN_GRANULARITY = timedelta(minutes=1)
"""How stale ``last_seen_at`` may get before a request rewrites it."""

LANDING = "/observations?wallboard=1"
"""Where a paired display goes."""


class Display(Base):
    """One wall display, waiting to be paired or paired.

    A waiting row has ``code_digest`` and ``code_expires_at`` and no
    ``paired_at``; pairing clears the code. ``key_digest`` binds the row to
    the one browser that showed its code, for the row's whole life. Revoked rows are kept so the
    audit log's subject still resolves.
    """

    __tablename__ = "displays"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(NAME_MAX))
    code_digest: Mapped[str | None] = mapped_column(String(64), unique=True)
    key_digest: Mapped[str] = mapped_column(String(64))
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paired_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.current_timestamp())
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DisplayError(ValueError):
    """A pairing or revoke request was refused; the message says why."""


@dataclass(frozen=True)
class DisplayView:
    """A paired display as Settings lists it.

    Attributes:
        id: Row id.
        name: The administrator's name for it.
        paired_at: When it was paired.
        last_seen_at: Its latest request, to the minute.
        revoked_at: When it was revoked, if it was.
        status: ``active`` or ``revoked``.
    """

    id: int
    name: str
    paired_at: datetime | None
    last_seen_at: datetime | None
    revoked_at: datetime | None
    status: str


def _now() -> datetime:
    """Return the current UTC time (a seam for tests).

    Returns:
        datetime: Now, timezone-aware.
    """
    return datetime.now(timezone.utc)


def normalize_code(text: str | None) -> str | None:
    """Reduce a typed code to its letters, or refuse it.

    Case, spaces, and dashes do not matter; anything else outside
    :data:`CODE_ALPHABET` (full-width letters, 0, O, 1, I) makes the code
    invalid.

    Args:
        text: What the administrator typed.

    Returns:
        str | None: The bare code, or ``None`` when it cannot be one.
    """
    bare = "".join(character for character in (text or "").upper() if character not in " -\t")
    if len(bare) != CODE_LENGTH or any(character not in CODE_ALPHABET for character in bare):
        return None
    return bare


def format_code(code: str) -> str:
    """Show a bare code in two groups of four.

    Args:
        code: A bare code.

    Returns:
        str: For example ``K7QM-2XPA``.
    """
    return f"{code[:4]}-{code[4:]}"


def _digest(value: str) -> str:
    """Digest a bare code or a pairing key for storage and lookup.

    Args:
        value: A bare code or a key (ASCII).

    Returns:
        str: Hex SHA-256.
    """
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _bound(display: Display | None, key: object) -> bool:
    """Say whether a browser's key belongs to this display row.

    Args:
        display: The row its session names, if it exists.
        key: The key from its session.

    Returns:
        bool: ``True`` when the key matches the row's digest.
    """
    if display is None or not isinstance(key, str) or not key.isascii():
        return False
    return hmac.compare_digest(display.key_digest, _digest(key))


def start_pairing(db: Session) -> tuple[Display, str, str]:
    """Create a waiting display, the code it shows, and its browser's key.

    Takes the write lock first, so concurrent requests cannot both pass
    the :data:`MAX_PENDING` check; then removes expired waiting rows.

    Args:
        db: The caller's session, with no write made yet; the caller commits.

    Returns:
        tuple[Display, str, str]: The waiting row, its bare code, and the
            key the browser keeps in its session.

    Raises:
        DisplayError: :data:`MAX_PENDING` codes are already waiting.
    """
    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    now = _now()
    for stale in db.scalars(select(Display).where(Display.paired_at.is_(None), Display.code_expires_at <= now)):
        db.delete(stale)
    db.flush()
    waiting = db.scalars(select(Display.id).where(Display.paired_at.is_(None))).all()
    if len(waiting) >= MAX_PENDING:
        raise DisplayError("Too many displays are waiting to be paired. Try again in a few minutes.")
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if db.scalar(select(Display.id).where(Display.code_digest == _digest(code))) is None:
            break
    key = secrets.token_urlsafe(32)
    display = Display(code_digest=_digest(code), code_expires_at=now + CODE_TTL, key_digest=_digest(key))
    db.add(display)
    db.flush()
    return display, code, key


def pairing_state(db: Session, display_id: object, key: object) -> str:
    """Say where a display that showed a code stands.

    Args:
        db: A session.
        display_id: The row its browser was given.
        key: The key its browser was given.

    Returns:
        str: ``paired``, ``pending``, or ``expired`` (also for a revoked or
            missing row, or one this browser's key does not match).
    """
    display = db.get(Display, display_id) if type(display_id) is int else None
    if not _bound(display, key) or display.revoked_at is not None:
        return "expired"
    if display.paired_at is not None:
        return "paired"
    expires = as_utc(display.code_expires_at)
    return "pending" if expires is not None and expires > _now() else "expired"


def pair(db: Session, *, code: str, name: str, actor_id: int, actor_name: str) -> Display:
    """Pair the display showing ``code``, and audit it.

    Takes the write lock first, so two administrators entering the same
    code at once approve and audit it once; the second sees no such code.

    Args:
        db: The caller's session, with no write made yet; the caller commits.
        code: The code as typed.
        name: The administrator's name for the display.
        actor_id: The administrator's user id.
        actor_name: The administrator's username, for the audit log.

    Returns:
        Display: The paired row.

    Raises:
        DisplayError: The name is missing, too long, or taken, or no
            display is showing that code.
    """
    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    name = (name or "").strip()
    if not 0 < len(name) <= NAME_MAX:
        raise DisplayError(f"Give the display a name of 1 to {NAME_MAX} characters.")
    if db.scalar(select(Display.id).where(Display.name == name, Display.paired_at.is_not(None),
                                          Display.revoked_at.is_(None))) is not None:
        raise DisplayError("A paired display already has that name.")
    bare = normalize_code(code)
    display = None
    if bare is not None:
        display = db.scalar(select(Display).where(Display.code_digest == _digest(bare), Display.paired_at.is_(None)))
    expires = as_utc(display.code_expires_at) if display is not None else None
    if display is None or expires is None or expires <= _now():
        raise DisplayError("No display is showing that code. Check it, or wait for the display to show a new one.")
    display.name = name
    display.paired_at = _now()
    display.paired_by = actor_id
    display.code_digest = None
    display.code_expires_at = None
    record_audit_event(
        db, actor_kind="user", actor_id=actor_id, actor_name=actor_name,
        action="display.paired", subject_kind="display", subject_id=display.id, details={"name": name},
    )
    return display


def revoke(db: Session, display_id: int, *, actor_id: int, actor_name: str) -> Display:
    """Revoke a paired display; its screen returns to the pairing page.

    Args:
        db: The caller's session; the caller commits.
        display_id: The display's row id.
        actor_id: The administrator's user id.
        actor_name: The administrator's username.

    Returns:
        Display: The revoked row.

    Raises:
        DisplayError: No such paired display, or it is already revoked.
    """
    display = db.get(Display, display_id)
    if display is None or display.paired_at is None:
        raise DisplayError("That display no longer exists.")
    if display.revoked_at is not None:
        raise DisplayError("That display is already revoked.")
    display.revoked_at = _now()
    record_audit_event(
        db, actor_kind="user", actor_id=actor_id, actor_name=actor_name,
        action="display.revoked", subject_kind="display", subject_id=display.id, details={"name": display.name},
    )
    return display


def active_display(db: Session, display_id: object, key: object) -> Display | None:
    """Return a paired, unrevoked display, noting that it was seen.

    Args:
        db: The caller's session; the caller commits.
        display_id: The id from the browser's session.
        key: The pairing key from the browser's session.

    Returns:
        Display | None: The display, or ``None`` when it is not active or
            the key is not this display's.
    """
    if type(display_id) is not int:
        return None
    display = db.get(Display, display_id)
    if not _bound(display, key) or display.paired_at is None or display.revoked_at is not None:
        return None
    now = _now()
    seen = as_utc(display.last_seen_at)
    if seen is None or now - seen >= LAST_SEEN_GRANULARITY:
        display.last_seen_at = now
    return display


def list_displays(db: Session) -> list[DisplayView]:
    """List paired displays, active first, then by name.

    Args:
        db: A session.

    Returns:
        list[DisplayView]: Every paired display, revoked ones included.
    """
    rows = db.scalars(select(Display).where(Display.paired_at.is_not(None))).all()
    views = [
        DisplayView(
            id=row.id, name=row.name or "", paired_at=as_utc(row.paired_at),
            last_seen_at=as_utc(row.last_seen_at), revoked_at=as_utc(row.revoked_at),
            status="revoked" if row.revoked_at is not None else "active",
        )
        for row in rows
    ]
    return sorted(views, key=lambda view: (view.status != "active", view.name.lower(), view.id))
