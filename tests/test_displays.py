# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Lock in wall displays: pairing by code, read-only Observations, revoking.

A NOC screen pairs by showing a code an administrator enters in Settings;
then it shows Observations for as long as it keeps polling, with no one
signed in, and can never write or open another page. Revoking it sends
the screen back to a new code (planning/specs/observations.md, "Wall
displays").
"""

from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import select

from labrat import displays
from labrat.audit import AuditEvent
from labrat.displays import CODE_TTL, MAX_PENDING, Display

PASSWORD = "correct-horse-battery-staple-2026"


class DisplayTests(unittest.TestCase):
    """An administrator's browser pairs a separate display browser."""

    def setUp(self) -> None:
        """Create a migrated database, an administrator, and a display browser."""
        temporary = TemporaryDirectory(prefix="labrat-display-test-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        settings = directory / "local_config.toml"
        settings.write_text(
            "[database]\n"
            f"path = {json.dumps(str(directory / 'labrat.sqlite3'))}\n"
            "[auth]\n"
            f"secret_key = {json.dumps('test-' + 'e' * 64)}\n",
            encoding="utf-8",
        )
        environment = patch.dict(os.environ, {"LABRAT_CONFIG": str(settings)})
        environment.start()
        self.addCleanup(environment.stop)
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")
        from labrat.app import create_app

        self.app = create_app()
        self.addCleanup(self.app.extensions["labrat_engine"].dispose)
        self.sessions = self.app.extensions["labrat_session_factory"]
        self.admin = self.app.test_client()
        self.admin.get("/setup")
        self.admin.post("/setup", data={
            "_csrf_token": self.csrf(self.admin),
            "setup_code": self.app.extensions["labrat_setup_code_path"].read_text().strip(),
            "username": "admin", "password": PASSWORD, "confirm_password": PASSWORD,
        })
        self.screen = self.app.test_client()

    @staticmethod
    def csrf(client) -> str:
        """Read the CSRF token from a client's session.

        Args:
            client: A test client.

        Returns:
            str: The token.
        """
        with client.session_transaction() as state:
            return state["csrf_token"]

    def shown_code(self) -> str:
        """Open the pairing page on the screen and read its code.

        Returns:
            str: The code as displayed, ``XXXX-XXXX``.
        """
        page = self.screen.get("/display")
        self.assertEqual(page.status_code, 200)
        with self.screen.session_transaction() as state:
            code = state["display_code"]
        shown = f"{code[:4]}-{code[4:]}"
        self.assertIn(shown.encode(), page.data)
        return shown

    def enter(self, code: str, name: str = "NOC wall", client=None):
        """Submit Settings → Wall displays.

        Args:
            code: The code as typed.
            name: The display's name.
            client: Who submits; defaults to the administrator.

        Returns:
            object: The response.
        """
        client = client or self.admin
        return client.post("/settings/displays", data={"_csrf_token": self.csrf(client), "code": code, "name": name})

    def paired_screen(self) -> None:
        """Pair the screen and let it notice."""
        self.assertEqual(self.enter(self.shown_code()).status_code, 302)
        reply = self.screen.get("/display/status")
        self.assertEqual(reply.get_json(), {"state": "paired", "next": "/observations?wallboard=1"})

    def test_pairing_turns_the_screen_into_a_display(self) -> None:
        """Code on the screen, code in Settings, then Observations with no sign-in."""
        self.shown_code()
        self.assertEqual(self.screen.get("/display/status").get_json(), {"state": "pending"})
        self.paired_screen()
        cookie = self.screen.get_cookie(self.app.config["SESSION_COOKIE_NAME"])
        self.assertIsNotNone(cookie.expires, "a display's cookie survives the browser restarting")
        page = self.screen.get("/observations?wallboard=1")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Wall display \xc2\xb7 NOC wall", page.data)
        self.assertIn(b'data-session="display"', page.data)
        self.assertIn(b'data-admin="false"', page.data)
        self.assertNotIn(b"/signout", page.data)
        self.assertEqual(self.screen.get("/display").headers["Location"], "/observations?wallboard=1")
        self.assertEqual(self.screen.get("/api/v1/session").get_json(), {"kind": "display", "name": "NOC wall"})
        with self.sessions() as db:
            row = db.scalar(select(Display))
            self.assertIsNotNone(row.last_seen_at)
            self.assertIsNone(row.code_digest)
            self.assertEqual(db.scalars(select(AuditEvent.action).where(AuditEvent.subject_kind == "display")).all(),
                             ["display.paired"])

    def test_a_display_reads_only_what_observations_needs(self) -> None:
        """Observations' three reads are open; every other page, read, and write is not."""
        self.paired_screen()
        for path in ("/api/v1/topology", "/api/v1/wan", "/api/v1/observation-ignores"):
            self.assertEqual(self.screen.get(path).status_code, 200, path)
        for path in ("/api/v1/me", "/api/v1/locations", "/api/v1/sources", "/api/v1/cluster", "/api/v1/network"):
            response = self.screen.get(path)
            self.assertEqual(response.status_code, 401, path)
            self.assertEqual(response.get_json()["signin"], "/display", path)
        write = self.screen.post("/api/v1/observation-ignores", json={"condition": "port-down"},
                                 headers={"X-CSRF-Token": self.csrf(self.screen)})
        self.assertEqual(write.status_code, 401)
        for path in ("/home", "/settings", "/topology"):
            self.assertEqual(self.screen.get(path).headers["Location"], "/display", path)

    def test_only_observations_reads_are_open_to_displays(self) -> None:
        """No route other than Observations, its reads, and the session check lets a display in."""
        from labrat.auth import session as auth_session

        open_to_displays = set()
        for rule in self.app.url_map.iter_rules():
            view = self.app.view_functions[rule.endpoint]
            code = getattr(view, "__code__", None)
            if code is not None and code in (auth_session.viewer_required(lambda: None).__code__,
                                             auth_session.api_viewer_required(lambda: None).__code__):
                open_to_displays.add((rule.rule, tuple(sorted(rule.methods - {"HEAD", "OPTIONS"}))))
        self.assertEqual(open_to_displays, {
            ("/observations", ("GET",)), ("/api/v1/topology", ("GET",)), ("/api/v1/wan", ("GET",)),
            ("/api/v1/observation-ignores", ("GET",)), ("/api/v1/session", ("GET",)),
        })

    def test_signing_out_elsewhere_leaves_the_display_alone(self) -> None:
        """A display is not anyone's session, so sign-out and idle limits never touch it."""
        self.paired_screen()
        self.admin.post("/signout", data={"_csrf_token": self.csrf(self.admin)})
        self.assertEqual(self.screen.get("/api/v1/topology").status_code, 200)

    def test_revoking_sends_the_screen_back_to_a_new_code(self) -> None:
        """Revoked: its reads answer 401 naming /display, which shows a fresh code."""
        self.paired_screen()
        with self.sessions() as db:
            display_id = db.scalar(select(Display.id))
        listing = self.admin.get("/settings?panel=displays")
        self.assertIn(b"NOC wall", listing.data)
        revoked = self.admin.post(f"/settings/displays/{display_id}/revoke",
                                  data={"_csrf_token": self.csrf(self.admin)})
        self.assertEqual(revoked.status_code, 302)
        reply = self.screen.get("/api/v1/topology")
        self.assertEqual(reply.status_code, 401)
        self.assertEqual(reply.get_json()["signin"], "/display")
        self.assertEqual(self.screen.get("/observations").headers["Location"], "/display")
        self.shown_code()
        again = self.admin.post(f"/settings/displays/{display_id}/revoke", data={"_csrf_token": self.csrf(self.admin)})
        self.assertEqual(again.status_code, 400)

    def test_codes_are_forgiving_to_type_and_strict_to_match(self) -> None:
        """Case, spaces, and the dash do not matter; a wrong or old code pairs nothing."""
        shown = self.shown_code()
        self.assertEqual(self.enter("ZZZZ-ZZZZ").status_code, 400)
        self.assertIn(b"No display is showing that code", self.enter("2345").data)
        self.assertEqual(self.enter(" " + shown.lower().replace("-", " ") + " ").status_code, 302)
        self.assertEqual(self.screen.get("/display/status").get_json()["state"], "paired")

    def test_an_expired_code_shows_a_new_one(self) -> None:
        """After the code's lifetime it cannot be entered, and the screen gets another."""
        shown = self.shown_code()
        later = displays._now() + CODE_TTL + timedelta(seconds=1)
        with patch.object(displays, "_now", return_value=later):
            self.assertEqual(self.screen.get("/display/status").get_json(), {"state": "expired"})
            self.assertEqual(self.enter(shown).status_code, 400)
            self.assertNotEqual(self.shown_code(), shown)

    def test_names_and_permissions(self) -> None:
        """A name is required and unique among active displays; only administrators pair."""
        self.paired_screen()
        other = self.app.test_client()
        other.get("/display")
        with other.session_transaction() as state:
            code = state["display_code"]
        self.assertIn(b"already has that name", self.enter(code, "NOC wall").data)
        self.assertIn(b"Give the display a name", self.enter(code, "  ").data)
        with self.sessions.begin() as db:
            from labrat.models import User

            db.get(User, 1).is_admin = False
        self.assertEqual(self.enter(code, "Hall").status_code, 403)
        self.assertEqual(self.admin.get("/settings?panel=displays").status_code, 403)

    def test_waiting_codes_are_capped(self) -> None:
        """Strangers cannot fill the table: past the cap, the page asks to wait."""
        for _ in range(MAX_PENDING):
            self.assertEqual(self.app.test_client().get("/display").status_code, 200)
        refused = self.app.test_client().get("/display")
        self.assertEqual(refused.status_code, 503)
        self.assertIn(b"Too many displays are waiting", refused.data)
        self.assertIn(b'http-equiv="refresh"', refused.data)

    def test_a_signed_in_browser_is_not_signed_out_by_opening_the_page(self) -> None:
        """Someone signed in is asked to sign out first; no code is made."""
        page = self.admin.get("/display")
        self.assertIn(b"sign out first", page.data)
        self.assertEqual(self.admin.get("/api/v1/me").status_code, 200)
        with self.sessions() as db:
            self.assertIsNone(db.scalar(select(Display.id)))

    def test_reloading_after_approval_finishes_the_pairing(self) -> None:
        """Reopening /display between approval and the next poll still pairs this screen."""
        self.assertEqual(self.enter(self.shown_code()).status_code, 302)
        reopened = self.screen.get("/display")
        self.assertEqual(reopened.status_code, 302)
        self.assertEqual(reopened.headers["Location"], "/observations?wallboard=1")
        self.assertEqual(self.screen.get("/api/v1/session").get_json(), {"kind": "display", "name": "NOC wall"})
        with self.sessions() as db:
            self.assertEqual(len(db.scalars(select(Display.id)).all()), 1, "no second code was issued")

    def test_an_expired_browser_never_inherits_a_reused_row(self) -> None:
        """A row id freed by expiry and reused for another screen does not pair the old browser."""
        self.shown_code()
        with self.screen.session_transaction() as state:
            old_id = state["display_pairing"]
        later = displays._now() + CODE_TTL + timedelta(seconds=1)
        newcomer = self.app.test_client()
        with patch.object(displays, "_now", return_value=later):
            newcomer.get("/display")
            with newcomer.session_transaction() as state:
                new_id, code = state["display_pairing"], state["display_code"]
            self.assertEqual(new_id, old_id, "SQLite reused the expired row's id")
            self.assertEqual(self.enter(code, "Hall").status_code, 302)
            self.assertEqual(self.screen.get("/display/status").get_json(), {"state": "expired"})
            self.assertEqual(self.screen.get("/observations").headers["Location"], "/display")
            self.assertEqual(newcomer.get("/display/status").get_json()["state"], "paired")

    def test_a_display_session_needs_its_own_key(self) -> None:
        """A forged session naming a paired display's id, without its key, is refused."""
        self.paired_screen()
        with self.sessions() as db:
            display_id = db.scalar(select(Display.id))
        forged = self.app.test_client()
        with forged.session_transaction() as state:
            state["display_id"] = display_id
            state["display_key"] = "not-the-key"
        self.assertEqual(forged.get("/api/v1/topology").status_code, 401)

    def test_codes_outside_the_alphabet_are_refused_politely(self) -> None:
        """Full-width or other look-alike characters give the form error, not a server error."""
        shown = self.shown_code()
        wide = "".join(chr(ord(c) + 0xFEE0) if c != "-" else c for c in shown)
        response = self.enter(wide)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"No display is showing that code", response.data)
        self.assertEqual(self.enter("O0I1-ABCD").status_code, 400)


if __name__ == "__main__":
    unittest.main()
