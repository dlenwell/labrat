# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Lock in how sessions end and how sign-in brings a viewer back.

A session ends after twelve idle hours or seven days, whichever comes
first; only page loads and writes count as activity, never the reads
pages poll. A signed-out page goes to sign-in with its own address, and
signing in returns there, but only to a path on this site. Each instance
names its session cookie after its secret, so two instances on one host
never sign each other out (planning/specs/settings-and-navigation.md,
"Sessions and sign-in").
"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from alembic import command
from alembic.config import Config

from labrat.auth import session as auth_session
from labrat.auth.session import IDLE_LIMIT, SESSION_CAP, safe_next, session_cookie_name

PASSWORD = "correct-horse-battery-staple-2026"


class SessionTests(unittest.TestCase):
    """Sign in on a fresh database and move the session's clock."""

    def setUp(self) -> None:
        """Create a migrated database, an administrator, and a signed-in client."""
        temporary = TemporaryDirectory(prefix="labrat-session-test-")
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        settings = directory / "local_config.toml"
        settings.write_text(
            "[database]\n"
            f"path = {json.dumps(str(directory / 'labrat.sqlite3'))}\n"
            "[auth]\n"
            f"secret_key = {json.dumps('test-' + 'c' * 64)}\n",
            encoding="utf-8",
        )
        environment = patch.dict(os.environ, {"LABRAT_CONFIG": str(settings)})
        environment.start()
        self.addCleanup(environment.stop)
        command.upgrade(Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), "head")
        from labrat.app import create_app

        self.app = create_app()
        self.addCleanup(self.app.extensions["labrat_engine"].dispose)
        self.client = self.app.test_client()
        self.clock = 1_900_000_000
        clock = patch.object(auth_session, "now_seconds", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.get("/setup")
        self.client.post("/setup", data={
            "_csrf_token": self.csrf(),
            "setup_code": self.app.extensions["labrat_setup_code_path"].read_text().strip(),
            "username": "admin", "password": PASSWORD, "confirm_password": PASSWORD,
        })

    def csrf(self, client=None) -> str:
        """Read the CSRF token from a test client's session.

        Args:
            client: The client; defaults to the main one.

        Returns:
            str: The token.
        """
        with (client or self.client).session_transaction() as state:
            return state["csrf_token"]

    def sign_out(self) -> None:
        """Sign the main client out."""
        self.client.post("/signout", data={"_csrf_token": self.csrf()})

    def sign_in(self, next_path: str | None = None):
        """Submit the sign-in form, optionally carrying ``next``.

        Args:
            next_path: The page to return to.

        Returns:
            object: The response.
        """
        self.client.get("/signin")
        form = {"_csrf_token": self.csrf(), "username": "admin", "password": PASSWORD}
        if next_path is not None:
            form["next"] = next_path
        return self.client.post("/signin", data=form)

    def test_a_signed_out_page_goes_to_sign_in_and_comes_back(self) -> None:
        """The redirect names the page; signing in lands on it, query included."""
        self.sign_out()
        response = self.client.get("/observations?room=3&wallboard=1")
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response.headers["Location"])
        self.assertEqual(location.path, "/signin")
        self.assertEqual(parse_qs(location.query)["next"], ["/observations?room=3&wallboard=1"])
        page = self.client.get(response.headers["Location"])
        self.assertIn(b'name="next" value="/observations?room=3&amp;wallboard=1"', page.data)
        self.assertIn(b"go back to the page you were on", page.data)
        landed = self.sign_in("/observations?room=3&wallboard=1")
        self.assertEqual(landed.headers["Location"], "/observations?room=3&wallboard=1")

    def test_sign_in_without_next_lands_on_home(self) -> None:
        """No ``next``, or an unsafe one, keeps the old landing page."""
        self.sign_out()
        self.assertEqual(self.sign_in().headers["Location"], "/home")
        for unsafe in ("//evil.example/x", "https://evil.example/", "/\\evil.example", "evil",
                       "/signin?next=/home", "/signout", "/ok\nSet-Cookie: x"):
            self.sign_out()
            self.assertEqual(self.sign_in(unsafe).headers["Location"], "/home", unsafe)

    def test_safe_next_accepts_only_paths_on_this_site(self) -> None:
        """The check itself, value by value."""
        self.assertEqual(safe_next("/racks/2?device=x#cables"), "/racks/2?device=x#cables")
        for value in (None, "", "//x", "/\\x", "http://x/", "x/y", "/" + "a" * 2001, "/setup", 7):
            self.assertIsNone(safe_next(value), value)

    def test_already_signed_in_follows_next(self) -> None:
        """Opening sign-in while signed in goes straight to ``next``."""
        response = self.client.get("/signin?next=/settings")
        self.assertEqual(response.headers["Location"], "/settings")

    def test_api_reply_names_the_sign_in_page(self) -> None:
        """A signed-out API read answers 401 with where to sign in."""
        self.sign_out()
        response = self.client.get("/api/v1/session")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"error": "authentication_required", "signin": "/signin"})

    def test_session_ends_after_twelve_idle_hours(self) -> None:
        """Without activity, the session lasts exactly the idle limit."""
        self.clock += IDLE_LIMIT
        self.assertEqual(self.client.get("/api/v1/session").status_code, 200)
        self.clock += 1
        self.assertEqual(self.client.get("/api/v1/session").status_code, 401)
        self.assertEqual(self.client.get("/home").status_code, 302)

    def test_polled_reads_never_keep_a_session_alive(self) -> None:
        """Background API reads, however frequent, do not count as activity."""
        for _ in range(12):
            self.clock += 3600
            self.assertEqual(self.client.get("/api/v1/session").status_code, 200)
            self.assertEqual(self.client.get("/api/v1/topology").status_code, 200)
        self.clock += 1
        self.assertEqual(self.client.get("/api/v1/session").status_code, 401)

    def test_page_loads_and_writes_keep_a_session_alive(self) -> None:
        """A page load, or any write, restarts the idle limit."""
        self.clock += IDLE_LIMIT - 60
        self.assertEqual(self.client.get("/home").status_code, 200)
        self.clock += IDLE_LIMIT - 60
        self.client.post("/api/v1/observation-ignores", json={}, headers={"X-CSRF-Token": self.csrf()})
        self.clock += IDLE_LIMIT - 60
        self.assertEqual(self.client.get("/api/v1/session").status_code, 200)

    def test_session_ends_seven_days_after_sign_in_however_busy(self) -> None:
        """The overall cap holds even for a session in constant use."""
        while self.clock + 3600 <= 1_900_000_000 + SESSION_CAP:
            self.clock += 3600
            self.assertEqual(self.client.get("/home").status_code, 200)
        self.clock = 1_900_000_000 + SESSION_CAP + 1
        self.assertEqual(self.client.get("/home").status_code, 302)

    def test_a_session_without_times_is_signed_out(self) -> None:
        """A cookie from before the limits existed is not honoured."""
        with self.client.session_transaction() as state:
            del state["signed_in_at"]
            del state["active_at"]
        self.assertEqual(self.client.get("/api/v1/session").status_code, 401)

    def test_each_instance_names_its_own_cookie(self) -> None:
        """The cookie name comes from the secret, so instances on one host differ."""
        name = self.app.config["SESSION_COOKIE_NAME"]
        self.assertEqual(name, session_cookie_name("test-" + "c" * 64))
        self.assertNotEqual(name, "session")
        self.assertNotEqual(name, session_cookie_name("test-" + "d" * 64))
        self.assertIsNotNone(self.client.get_cookie(name))
        self.assertNotIn("c" * 12, name)

    def test_signed_in_pages_carry_the_session_watch(self) -> None:
        """main.js checks the session only where the page says it is signed in."""
        self.assertIn(b'data-session="user"', self.client.get("/home").data)
        self.sign_out()
        self.assertNotIn(b"data-session=", self.client.get("/").data)


if __name__ == "__main__":
    unittest.main()
