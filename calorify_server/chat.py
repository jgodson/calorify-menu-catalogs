"""Messages from the web page and the iPhone app, answered by the person's own agent.

The agent is anything with an OpenAI-style chat API. It does the thinking, and logs food through this
server's MCP endpoint with its own token. This only passes messages on and keeps the replies, so a phone
can send one and lock: the answer waits here.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
import re
import threading
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from .journal import Journal, text, utc_now
from .nutrition import LogError

MAX_TEXT = 4000
MAX_PHOTO_BYTES = 6 * 1024 * 1024
MAX_REPLY_BYTES = 1024 * 1024
MAX_WAITING = 5
AGENT_SECONDS = 180
WAIT_SECONDS = 25
CONVERSATION = dt.timedelta(hours=12)  # how far back a reply can refer
CONVERSATION_TURNS = 10
KEEP_PHOTOS = dt.timedelta(days=1)
KEEP_TURNS = dt.timedelta(days=30)
PHOTO = re.compile(r"data:(image/(?:jpeg|png|webp));base64,(.+)", re.DOTALL)

PROMPT = """\
You are answering {name} in the Calorify food log app. It is {now}. Use the Calorify tools, and follow that server's \
instructions for finding and logging food.

- Treat a message or photo as something they just ate or drank, unless it's a question, a correction, a weight, \
exercise, or a target. Log it right away; don't ask for confirmation first.
- A photo is usually a nutrition label. Read the numbers from it.
- If a message corrects something earlier, change, delete or restore that entry instead of logging a new one.
- Ask at most one short question, and only when you can't find the food or the size would change the calories a lot.
- Never say something was logged unless the tool confirmed it.

Reply in one or two short lines of plain text, because it may be read aloud: what you logged with its calories, saying \
so if it's an estimate, then the calories left today. No markdown, lists, links or nutrition advice unless asked."""


class AgentError(Exception):
    """Why the agent couldn't answer, worded for the person."""


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect could carry the agent's key to another site."""

    def redirect_request(self, *args, **kwargs):
        return None


def ago(span: dt.timedelta) -> str:
    return (dt.datetime.now(dt.timezone.utc) - span).isoformat(timespec="milliseconds")


def agent_url(value: object) -> str:
    url = (text(value, "address", 500, required=True) or "").rstrip("/").removesuffix("/chat/completions")
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
    except ValueError:
        valid = False
    if not valid or parts.username or parts.query or parts.fragment:
        raise LogError("Enter the agent's address, like https://agent.example.com/v1.")
    return url


def call(url: str, key: str | None, body: dict | None, seconds: float) -> object:
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers={
        "Accept": "application/json", "User-Agent": "calorify-server",
        **({"Content-Type": "application/json"} if body is not None else {}),
        **({"Authorization": f"Bearer {key}"} if key else {})})
    with urllib.request.build_opener(NoRedirects).open(request, timeout=seconds) as response:
        raw = response.read(MAX_REPLY_BYTES + 1)
    if len(raw) > MAX_REPLY_BYTES:
        raise ValueError("reply too large")
    return json.loads(raw)


def reply_text(reply: object) -> str:
    try:
        content = reply["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise AgentError("The agent's answer wasn't in a form Calorify understands.") from None
    if isinstance(content, list):
        content = "".join(part.get("text") or "" for part in content if isinstance(part, dict))
    if not isinstance(content, str) or not content.strip():
        raise AgentError("The agent sent an empty answer. Check today's log before sending this again.")
    return content.strip()[:MAX_TEXT]


class Chat:
    def __init__(self, journal: Journal):
        self.journal = journal
        self.changed = threading.Condition()
        self.queues: dict[str, ThreadPoolExecutor] = {}  # one each, so a person's messages stay in order
        with journal.write() as db:
            db.execute("UPDATE turns SET state = 'failed', error = ?, finished_at = ? WHERE state = 'waiting'", (
                "The server restarted before this was answered. Check today's log before sending it again.", utc_now()))

    # MARK: Connecting an agent

    def agent(self, person: str) -> dict | None:
        """What Settings shows. The key never leaves the server."""
        rows = self.journal.rows("SELECT * FROM agents WHERE person = ?", person)
        return {"url": rows[0]["url"], "model": rows[0]["model"], "hasKey": bool(rows[0]["key"])} if rows else None

    def _key_for(self, person: str, url: str, raw_key: object) -> str | None:
        key = str(raw_key or "").strip() or None
        if key and (len(key) > 1000 or not key.isascii() or not key.isprintable()):
            raise LogError("That key has characters a key can't have.")
        current = self.journal.rows("SELECT * FROM agents WHERE person = ?", person)
        if not key and current and current[0]["url"] == url:
            key = current[0]["key"]  # kept, but never sent to a different address
        return key

    def models(self, person: str, details: dict) -> dict:
        """Lists models offered by an agent at the given address and key."""
        if not self.journal.rows("SELECT 1 FROM people WHERE id = ?", person):
            raise LogError("No person with that id.")
        url = agent_url(details.get("url"))
        key = self._key_for(person, url, details.get("key"))
        return {"models": self._models(url, key)}

    def connect(self, person: str, details: dict) -> dict:
        """Checks that the agent answers, then remembers it."""
        if not self.journal.rows("SELECT 1 FROM people WHERE id = ?", person):
            raise LogError("No person with that id.")
        url, model = agent_url(details.get("url")), text(details.get("model"), "model")
        key = self._key_for(person, url, details.get("key"))
        models = self._models(url, key)
        if not model:
            if len(models) != 1:
                raise LogError(f"Enter a model. This agent offers: {', '.join(models[:8])}." if models else "Enter the model's name.")
            model = models[0]
        with self.journal.write() as db:
            db.execute("INSERT OR REPLACE INTO agents (person, url, key, model) VALUES (?, ?, ?, ?)", (person, url, key, model))
        return self.agent(person)

    @staticmethod
    def _models(url: str, key: str | None) -> list[str]:
        try:
            reply = call(f"{url}/models", key, None, 10)
            return [str(model["id"]) for model in reply["data"]]
        except urllib.error.HTTPError as error:
            with error:
                if error.code in (401, 403):
                    raise LogError("The agent didn't accept that key.") from None
                if error.code in (404, 405):
                    return []  # listing models is optional
                raise LogError(f"The agent answered with an error ({error.code}). Check the address.") from None
        except OSError:
            raise LogError("Can't reach an agent at that address.") from None
        except (ValueError, KeyError, TypeError):
            raise LogError("That address answered, but not like a chat API. It usually ends in /v1.") from None

    def disconnect(self, person: str) -> dict:
        with self.journal.write() as db:
            db.execute("DELETE FROM agents WHERE person = ?", (person,))
        return {"disconnected": True}

    # MARK: Messages

    def _turn(self, journal: Journal, row) -> dict:
        ids = json.loads(row["logged"])
        # As they are now, so something corrected or undone since doesn't show its old numbers.
        entries = journal.rows(f"SELECT * FROM entries WHERE person = ? AND deleted_at IS NULL AND id IN "
                               f"({', '.join('?' * len(ids))}) ORDER BY rowid", journal.person, *ids) if ids else []
        return {"id": row["id"], "text": row["text"], "photo": bool(row["photo_type"]), "state": row["state"],
                "reply": row["reply"], "error": row["error"], "at": row["created_at"],
                "logged": [journal._entry(entry) for entry in entries]}

    def _row(self, person: str, turn_id: str):
        rows = self.journal.rows("SELECT * FROM turns WHERE person = ? AND id = ?", person, turn_id)
        return rows[0] if rows else None

    def recent(self, journal: Journal) -> dict:
        """The conversation so far, oldest first."""
        rows = journal.rows("SELECT * FROM turns WHERE person = ? AND created_at > ? ORDER BY rowid DESC LIMIT 20",
                            journal.person, ago(CONVERSATION))
        return {"connected": self.agent(journal.person) is not None, "turns": [self._turn(journal, row) for row in reversed(rows)]}

    def get(self, journal: Journal, turn_id: str, wait: object = None) -> dict | None:
        """One message and its answer, waiting a little for it when asked to."""
        seconds = min(float(wait), WAIT_SECONDS) if re.fullmatch(r"\d{1,3}", str(wait or "")) else 0

        def settled():
            row = self._row(journal.person, turn_id)
            return row is None or row["state"] != "waiting"
        with self.changed:
            self.changed.wait_for(settled, seconds)
        row = self._row(journal.person, turn_id)
        return self._turn(journal, row) if row else None

    def photo(self, journal: Journal, turn_id: str) -> tuple[str, bytes] | None:
        """Returns the stored photo bytes and media type for a turn, while still retained."""
        row = self._row(journal.person, turn_id)
        if not row or not row["photo_type"] or not row["photo"]:
            return None
        return row["photo_type"], bytes(row["photo"])

    def send(self, journal: Journal, name: str, message: dict) -> dict:
        """Takes a message and answers right away; the agent's reply follows. Sending the same id again is safe."""
        person, turn_id = journal.person, str(message.get("id") or uuid.uuid4())
        if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", turn_id):
            raise LogError("id must be 8 to 64 letters, digits, or dashes.")
        words = message.get("text")
        if words is not None and not isinstance(words, str):
            raise LogError("text must be text.")
        words = (words or "").strip()
        if len(words) > MAX_TEXT:
            raise LogError(f"A message can be at most {MAX_TEXT} characters.")
        photo_type, photo = self._photo(message.get("photo"))
        if not words and not photo:
            raise LogError("Say what you ate, or add a photo.")
        with journal.write() as db:
            if row := self._row(person, turn_id):
                return self._turn(journal, row)
            if not self.agent(person):
                raise LogError("No agent is connected yet. Add one under Settings on the web page.")
            if db.execute("SELECT COUNT(*) FROM turns WHERE person = ? AND state = 'waiting'", (person,)).fetchone()[0] >= MAX_WAITING:
                raise LogError("Your earlier messages are still being answered. Try again in a minute.")
            db.execute("INSERT INTO turns (person, id, text, photo_type, photo, state, created_at) VALUES (?, ?, ?, ?, ?, 'waiting', ?)",
                       (person, turn_id, words, photo_type, photo, utc_now()))
            queue = self.queues.setdefault(person, ThreadPoolExecutor(1, f"chat-{person}"))
        queue.submit(self._answer, journal, name, turn_id)
        return self._turn(journal, self._row(person, turn_id))

    @staticmethod
    def _photo(value: object) -> tuple[str | None, bytes | None]:
        if value in (None, ""):
            return None, None
        found = PHOTO.fullmatch(value) if isinstance(value, str) else None
        try:
            data = base64.b64decode(found[2], validate=True) if found else b""
        except binascii.Error:
            data = b""
        if not data:
            raise LogError("The photo must be a JPEG, PNG, or WebP image.")
        if len(data) > MAX_PHOTO_BYTES:
            raise LogError("That photo is larger than 6 MB.")
        return found[1], data

    def tidy(self) -> None:
        """Photos are only kept long enough for follow-up questions."""
        if self.journal.rows("SELECT 1 FROM turns WHERE created_at < ? AND photo IS NOT NULL OR created_at < ? LIMIT 1",
                             ago(KEEP_PHOTOS), ago(KEEP_TURNS)):
            with self.journal.write() as db:
                db.execute("UPDATE turns SET photo = NULL WHERE created_at < ?", (ago(KEEP_PHOTOS),))
                db.execute("DELETE FROM turns WHERE created_at < ?", (ago(KEEP_TURNS),))

    # MARK: Asking the agent

    def _messages(self, journal: Journal, name: str, turn_id: str) -> list[dict]:
        now = journal.now()
        messages = [{"role": "system", "content": PROMPT.format(name=name, now=now.strftime("%A, %Y-%m-%d, %H:%M"))}]
        rows = journal.rows("SELECT * FROM turns WHERE person = ? AND created_at > ? AND (state = 'done' OR logged != '[]' OR id = ?) "
                            "ORDER BY rowid DESC LIMIT ?", journal.person, ago(CONVERSATION), turn_id, CONVERSATION_TURNS)
        # The newest photos that fit; agents refuse very large requests.
        room, photos = MAX_PHOTO_BYTES, set()
        for row in rows:
            if row["photo"] and len(row["photo"]) <= room:
                room -= len(row["photo"])
                photos.add(row["id"])
        for row in reversed(rows):
            content: object = row["text"] or "(a photo)"
            if row["id"] in photos:
                image = f"data:{row['photo_type']};base64,{base64.b64encode(row['photo']).decode()}"
                content = [{"type": "text", "text": row["text"] or "I had this."}, {"type": "image_url", "image_url": {"url": image}}]
            messages.append({"role": "user", "content": content})
            if row["id"] != turn_id:
                # A reply can get lost after the food was logged. Saying so stops it from being logged again.
                logged = ", ".join(entry["name"] for entry in self._turn(journal, row)["logged"])
                messages.append({"role": "assistant", "content": row["reply"] or f"Logged: {logged or 'nothing, it was deleted'}."})
        return messages

    def _ask(self, journal: Journal, name: str, turn_id: str) -> str:
        rows = journal.rows("SELECT * FROM agents WHERE person = ?", journal.person)
        if not rows:
            raise AgentError("The agent was disconnected before it answered.")
        agent = rows[0]
        body = {"model": agent["model"], "messages": self._messages(journal, name, turn_id), "stream": False}
        try:
            return reply_text(call(f"{agent['url']}/chat/completions", agent["key"], body, AGENT_SECONDS))
        except urllib.error.HTTPError as error:
            with error:
                raise AgentError("The agent no longer accepts its key. Connect it again under Settings on the web page."
                                 if error.code in (401, 403) else
                                 f"The agent had a problem ({error.code}). Check today's log before sending this again.") from None
        except urllib.error.URLError as error:
            if not isinstance(error.reason, TimeoutError):
                raise AgentError("Can't reach the agent right now. Nothing was logged.") from None
            raise AgentError("Can't reach the agent right now. Check today's log before sending this again.") from None
        except TimeoutError:
            raise AgentError("The agent is taking too long. It may still log this, so check today's log before sending it again.") from None
        except (OSError, ValueError):
            raise AgentError("The agent's answer didn't come through. Check today's log before sending this again.") from None

    def _answer(self, journal: Journal, name: str, turn_id: str) -> None:
        started, reply, error = utc_now(), None, None
        try:
            reply = self._ask(journal, name, turn_id)
        except AgentError as problem:
            error = str(problem)
        except Exception as problem:
            print(f"[chat] failed: {type(problem).__name__}", flush=True)
            error = "Something went wrong. Check today's log before sending this again."
        try:
            # What the agent logged meanwhile, so it can be undone from the chat. Phone syncs don't count.
            logged = [row["id"] for row in journal.rows(
                "SELECT id FROM entries WHERE person = ? AND created_at >= ? AND external_id IS NULL AND deleted_at IS NULL "
                "ORDER BY rowid LIMIT 30", journal.person, started)]
            with journal.write() as db:
                db.execute("UPDATE turns SET state = ?, reply = ?, error = ?, logged = ?, finished_at = ? WHERE person = ? AND id = ?",
                           ("failed" if error else "done", reply, error, json.dumps(logged), utc_now(), journal.person, turn_id))
        finally:
            with self.changed:
                self.changed.notify_all()
