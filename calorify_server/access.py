"""People and their tokens. Tokens are made here, shown once, and stored only as hashes.

Each device or agent gets its own, so one can be revoked without touching the rest. Only a token made
with `manage` can add people or make and revoke tokens, so one given to an agent can't make more.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets
import sqlite3
import uuid
from typing import NamedTuple

from .journal import Journal, text, utc_now
from .nutrition import LogError


class Caller(NamedTuple):
    person: str
    name: str
    manage: bool
    token_id: str
    label: str = ""


def digest(secret: str) -> str:
    # Tokens are long and random, so a plain hash can't be guessed back.
    return hashlib.sha256(secret.encode()).hexdigest()


def session_value(token: str) -> str:
    """The web page's cookie: proves the token was entered without storing the token itself."""
    return hmac.new(token.encode(), b"calorify web session v1", "sha256").hexdigest()


class Access:
    def __init__(self, journal: Journal):
        self.journal = journal
        self.setup_code = secrets.token_hex(8)

    # MARK: Signing in

    def _find(self, column: str, secret: str) -> Caller | None:
        rows = self.journal.rows(f"SELECT tokens.*, people.name FROM tokens JOIN people ON people.id = tokens.person "
                                 f"WHERE {column} = ?", digest(secret))
        if not rows:
            return None
        row, now = rows[0], dt.datetime.now(dt.timezone.utc)
        if not row["last_used_at"] or now - dt.datetime.fromisoformat(row["last_used_at"]) > dt.timedelta(hours=1):
            with self.journal.write() as db:
                db.execute("UPDATE tokens SET last_used_at = ? WHERE id = ?", (utc_now(), row["id"]))
        return Caller(row["person"], row["name"], bool(row["manage"]), row["id"], row["label"])

    def by_token(self, token: str) -> Caller | None:
        return self._find("token_hash", token)

    def by_session(self, session: str) -> Caller | None:
        return self._find("session_hash", session)

    # MARK: First run

    def needs_setup(self) -> bool:
        return not self.journal.rows("SELECT 1 FROM people LIMIT 1")

    def set_up(self, code: object, name: object) -> str:
        """Adds the first person, for whoever can read the server's log. Returns their token."""
        with self.journal.write() as db:
            if not self.needs_setup():
                raise LogError("This server is already set up. Sign in with a token.")
            if not hmac.compare_digest(str(code or "").strip().encode(), self.setup_code.encode()):
                raise LogError("That code isn't right. The newest one is in the server's log.")
            return self._add_token(db, self._add_person(db, name), "First sign-in", True)

    def recover(self, name: str) -> str:
        """A managing token for someone, from the server's command line. Adds them if they're new."""
        with self.journal.write() as db:
            found = db.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()
            return self._add_token(db, found["id"] if found else self._add_person(db, name), "Command line", True)

    # MARK: Managing

    @staticmethod
    def _add_person(db: sqlite3.Connection, name: object) -> str:
        person = uuid.uuid4().hex[:12]
        try:
            db.execute("INSERT INTO people (id, name, created_at) VALUES (?, ?, ?)",
                       (person, text(name, "name", 40, required=True), utc_now()))
        except sqlite3.IntegrityError:
            raise LogError("Someone already has that name.") from None
        return person

    @staticmethod
    def _add_token(db: sqlite3.Connection, person: str, label: object, manage: bool) -> str:
        token = f"calorify_{secrets.token_urlsafe(32)}"
        db.execute("INSERT INTO tokens (id, person, label, manage, token_hash, session_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (uuid.uuid4().hex[:12], person, text(label, "label", 60, required=True), int(manage),
                    digest(token), digest(session_value(token)), utc_now()))
        return token

    def _known(self, person: str) -> None:
        if not self.journal.rows("SELECT 1 FROM people WHERE id = ?", person):
            raise LogError("No person with that id.")

    def people(self) -> list[dict]:
        tokens = self.journal.rows("SELECT * FROM tokens ORDER BY created_at, rowid")
        return [{"id": person["id"], "name": person["name"], "tokens": [
            {"id": token["id"], "label": token["label"], "manage": bool(token["manage"]),
             "createdAt": token["created_at"], "lastUsedAt": token["last_used_at"]}
            for token in tokens if token["person"] == person["id"]]}
            for person in self.journal.rows("SELECT * FROM people ORDER BY created_at, rowid")]

    def add_person(self, name: object) -> dict:
        with self.journal.write() as db:
            person = self._add_person(db, name)
        return {"id": person}

    def rename_person(self, person: str, name: object) -> dict:
        self._known(person)
        try:
            with self.journal.write() as db:
                db.execute("UPDATE people SET name = ? WHERE id = ?", (text(name, "name", 40, required=True), person))
        except sqlite3.IntegrityError:
            raise LogError("Someone already has that name.") from None
        return {"id": person}

    def add_token(self, person: str, label: object, manage: object) -> dict:
        with self.journal.write() as db:
            self._known(person)
            return {"token": self._add_token(db, person, label, manage is True)}

    def revoke(self, token_id: str) -> dict:
        with self.journal.write() as db:
            token = db.execute("SELECT manage FROM tokens WHERE id = ?", (token_id,)).fetchone()
            if not token:
                raise LogError("No token with that id.")
            if token["manage"] and db.execute("SELECT COUNT(*) FROM tokens WHERE manage = 1").fetchone()[0] == 1:
                raise LogError("This is the only token that can manage people and devices. Add another one first.")
            db.execute("DELETE FROM tokens WHERE id = ?", (token_id,))
        return {"revoked": token_id}
