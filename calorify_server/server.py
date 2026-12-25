"""HTTP server: the food log (web page, JSON API, and MCP) and the restaurant catalogues behind it.

Environment:
    TIMEZONE                 decides when a day starts, such as America/Toronto (default UTC)
    DATA_DIR                 where the food log, catalogues, inputs, and status live (default ./data)
    PORT                     listen port (default 8080)
    UPLOAD_TOKEN             optional; allows menu uploads and refreshes without signing in
    READ_TOKEN               optional; when set, catalogue downloads need ?token=<READ_TOKEN>
    REFRESH_INTERVAL_HOURS   how often fetch sources are re-downloaded (default 168, weekly)
"""

from __future__ import annotations

import datetime as dt
import functools
import hmac
import json
import os
import signal
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .access import Access, Caller, session_value
from .chat import Chat
from .common import CatalogError
from .foods import FoodFinder
from .journal import Journal
from .mcp import MCPServer
from .nutrition import NUTRIENTS, LogError
from .sources import SOURCES
from .store import Store

WEB_DIR = Path(__file__).parent / "web"
WEB_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}
DATABASE = "calorify.db"
SESSION_COOKIE = "calorify_session"
SESSION_SECONDS = 60 * 60 * 24 * 365
MAX_JSON_BYTES = 1024 * 1024
MAX_CHAT_BYTES = 9 * 1024 * 1024  # a photo, as text
MAX_UPLOAD_BYTES = 60 * 1024 * 1024
RETRY_AFTER_FAILURE_SECONDS = 6 * 60 * 60


class Config:
    def __init__(self) -> None:
        self.data_dir = Path(os.environ.get("DATA_DIR", "data"))
        self.port = int(os.environ.get("PORT", "8080"))
        self.timezone = os.environ.get("TIMEZONE") or "UTC"
        self.upload_token = os.environ.get("UPLOAD_TOKEN") or None
        self.read_token = os.environ.get("READ_TOKEN") or None
        self.refresh_interval = float(os.environ.get("REFRESH_INTERVAL_HOURS", "168")) * 3600


def tokens_match(supplied: str | None, expected: str | None) -> bool:
    return bool(expected) and bool(supplied) and hmac.compare_digest(supplied.encode(), expected.encode())


def parse_time(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


class Scheduler(threading.Thread):
    """Re-downloads fetch sources when they're older than the refresh interval, and clears old chat photos."""

    def __init__(self, store: Store, config: Config, chat: Chat, stop: threading.Event | None = None):
        super().__init__(daemon=True, name="scheduler")
        self.store = store
        self.chat = chat
        self.config = config
        self.stop = stop or threading.Event()

    def due(self, status: dict) -> bool:
        now = time.time()
        last_success = parse_time(status.get("updatedAt"))
        last_attempt = parse_time(status.get("lastAttemptAt"))
        if status.get("lastError") and last_attempt and now - last_attempt < RETRY_AFTER_FAILURE_SECONDS:
            return False
        return last_success is None or now - last_success >= self.config.refresh_interval

    def run(self) -> None:
        while not self.stop.is_set():
            for source in SOURCES.values():
                if self.stop.is_set():
                    return
                if source.kind != "fetch":
                    continue
                if not self.store.read_catalog(source.catalog_id) or self.due(self.store.status().get(source.key, {})):
                    self.store.start_refresh(source)
            self.chat.tidy()
            self.stop.wait(60)


def make_handler(store: Store, config: Config, journal: Journal | None = None, access: Access | None = None,
                 chat: Chat | None = None):
    # Each person has their own log, food search, and MCP endpoint. The foods and menus behind them are shared.
    everyone = FoodFinder(store, journal) if journal else None
    chat = chat or (Chat(journal) if journal else None)

    @functools.lru_cache(maxsize=64)
    def log_of(person: str) -> tuple[Journal, FoodFinder]:
        own = journal.for_person(person)
        return own, everyone.for_person(own)

    @functools.lru_cache(maxsize=64)
    def mcp_of(person: str, name: str, shared: bool) -> MCPServer:
        return MCPServer(*log_of(person), name, shared)

    class Handler(BaseHTTPRequestHandler):
        server_version = "calorify-server"
        sys_version = ""

        def log_message(self, format, *args):  # noqa: A002 - signature from BaseHTTPRequestHandler
            # Never log query strings, which may carry the read token.
            print(f"[http] {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}", flush=True)

        # MARK: Responses

        def send_body(self, status: int, body: bytes, content_type: str, headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json(self, status: int, payload: object) -> None:
            self.send_body(status, json.dumps(payload).encode("utf-8"), "application/json", {"Cache-Control": "no-store"})

        def bearer_token(self) -> str | None:
            header = self.headers.get("Authorization", "")
            return header[7:].strip() if header.startswith("Bearer ") else None

        # MARK: Access

        def same_origin(self) -> bool:
            """Browsers name the page a request came from; other sites' pages are refused."""
            origin = self.headers.get("Origin")
            return origin is None or urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").lower()

        def signed_in(self) -> Caller | None:
            """Whose token or web session came with the request. A token wins over a cookie."""
            if token := self.bearer_token():
                return access.by_token(token) if access else None
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
            except CookieError:
                return None
            return access.by_session(cookie.value) if access and cookie else None

        def start(self, path: str) -> bool:
            """The requests that work before signing in. False when it isn't one of them."""
            match (self.command, path):
                case ("GET", "/api/setup"):
                    self.send_json(200, {"needed": access.needs_setup()})
                case ("POST", "/api/setup"):
                    body = self.read_json()
                    token = access.set_up(body.get("code"), body.get("name"))
                    self.send_session(session_value(token), SESSION_SECONDS, {"token": token})
                case ("POST", "/api/login"):
                    token = str(self.read_json().get("token") or "").strip()
                    if access.by_token(token):
                        self.send_session(session_value(token), SESSION_SECONDS)
                    else:
                        self.send_json(401, {"error": "That token isn't right."})
                case ("POST", "/api/logout"):
                    self.send_session("", 0)
                case _:
                    return False
            return True

        def send_session(self, value: str, max_age: int, reply: dict | None = None) -> None:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            self.send_body(200, json.dumps(reply or {}).encode(), "application/json", {
                "Set-Cookie": f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}",
                "Cache-Control": "no-store"})

        # MARK: Food log

        def read_json(self, maximum: int = MAX_JSON_BYTES) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= maximum:
                raise LogError(f"Send a JSON body of up to {maximum // 1024 // 1024} MB.")
            try:
                payload = json.loads(self.rfile.read(length))
            except ValueError:
                raise LogError("The body isn't valid JSON.") from None
            if not isinstance(payload, dict):
                raise LogError("The body must be a JSON object.")
            return payload

        def food_log(self, path: str, query: dict) -> None:
            """Checks access, runs one API request, and reports problems as JSON."""
            if not access:
                return self.send_json(503, {"error": "The food log is off."})
            if not self.same_origin():
                return self.send_json(403, {"error": "Requests from other sites aren't allowed."})
            try:
                if self.start(path):
                    return
                caller = self.signed_in()
                if not caller:
                    return self.send_json(401, {"error": "Sign in with a token from this server."})
                if path == "/mcp":
                    return self.serve_mcp(caller)
                parts = path.strip("/").split("/")[1:]
                if self.command in ("GET", "HEAD") and len(parts) == 3 and parts[0] == "chat" and parts[2] == "photo":
                    found = chat.photo(log_of(caller.person)[0], parts[1])
                    if not found:
                        return self.send_json(404, {"error": "Not found"})
                    return self.send_body(200, found[1], found[0], {"Cache-Control": "private, max-age=3600"})
                if parts[0] in ("people", "tokens"):
                    if not caller.manage:
                        return self.send_json(403, {"error": "This token can't manage people and devices."})
                    result = self.manage(parts)
                else:
                    result = self.food_log_result(caller, parts, {key: values[0] for key, values in query.items()})
            except LogError as error:
                return self.send_json(422, {"error": str(error)})
            except Exception as error:
                print(f"[api] {self.command} {path} failed: {type(error).__name__}: {error}", flush=True)
                return self.send_json(500, {"error": "Something went wrong. Nothing was changed."})
            if result is None:
                return self.send_json(404, {"error": "Not found"})
            self.send_json(200, result)

        def serve_mcp(self, caller: Caller) -> None:
            if self.command != "POST":
                return self.send_body(405, b"", "text/plain", {"Allow": "POST"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_JSON_BYTES:
                return self.send_json(413 if length else 400, {"error": "Send a JSON body of up to 1 MB."})
            mcp = mcp_of(caller.person, caller.name, len(access.people()) > 1)
            status, reply = mcp.handle(self.rfile.read(length), self.headers)
            if reply is None:
                return self.send_body(status, b"", "application/json")
            self.send_json(status, reply)

        def manage(self, parts: list[str]) -> object:
            match (self.command, *parts):
                case ("GET" | "HEAD", "people"):
                    return {"people": [{**person, "agent": chat.agent(person["id"])} for person in access.people()]}
                case ("POST", "people"):
                    return access.add_person(self.read_json().get("name"))
                case ("PATCH", "people", person):
                    return access.rename_person(person, self.read_json().get("name"))
                case ("POST", "people", person, "tokens"):
                    body = self.read_json()
                    return access.add_token(person, body.get("label"), body.get("manage"))
                case ("POST", "people", person, "agent", "models"):
                    return chat.models(person, self.read_json())
                case ("PUT", "people", person, "agent"):
                    return chat.connect(person, self.read_json())
                case ("DELETE", "people", person, "agent"):
                    return chat.disconnect(person)
                case ("DELETE", "tokens", token_id):
                    return access.revoke(token_id)
            return None

        def food_log_result(self, caller: Caller, parts: list[str], query: dict) -> object:
            journal, finder = log_of(caller.person)
            match (self.command, *parts):
                case ("GET" | "HEAD", "me"):
                    agent = chat.agent(caller.person)
                    sync_info = journal.last_sync()
                    return {
                        "name": caller.name,
                        "manage": caller.manage,
                        "tokenId": caller.token_id,
                        "chat": {"connected": agent is not None, "model": agent["model"] if agent else None},
                        "lastSyncedAt": sync_info["at"] if sync_info else None,
                        "lastSyncedBy": sync_info["by"] if sync_info else None,
                    }
                case ("GET" | "HEAD", "day"):
                    return {**journal.full_day(query.get("day")), "dashboard": journal.dashboard()}
                case ("GET" | "HEAD", "history"):
                    return journal.history(query.get("from"), query.get("to"))
                case ("GET" | "HEAD", "nutrients"):
                    return {key: {"label": label, "unit": unit} for key, (label, unit) in NUTRIENTS.items()}
                case ("GET" | "HEAD", "foods"):
                    return finder.search(query.get("q", ""), 20, {"1": True, "0": False}.get(query.get("online", "")))
                case ("GET" | "HEAD", "foods", "saved"):
                    return {"foods": journal.saved_foods()}
                case ("POST", "foods"):
                    return journal.save_food(self.read_json())
                case ("PATCH", "foods", food_id):
                    return journal.save_food(self.read_json(), f"my:{food_id}")
                case ("DELETE", "foods", food_id):
                    return journal.remove_food(f"my:{food_id}")
                case ("POST", "entries"):
                    body = self.read_json()
                    return journal.log(body.get("items"), finder=finder, day=body.get("day"), meal=body.get("meal"),
                                       time=body.get("time"))
                case ("PATCH", "entries", entry_id):
                    return journal.update_entry(entry_id, self.read_json())
                case ("DELETE", "entries", entry_id):
                    return journal.delete_entry(entry_id)
                case ("POST", "entries", entry_id, "restore"):
                    return journal.restore_entry(entry_id)
                case ("POST", "weights"):
                    body = self.read_json()
                    return journal.log_weight(body.get("weight"), body.get("unit", "kg"), body.get("day"), body.get("time"),
                                              body.get("source"))
                case ("DELETE", "weights", weight_id):
                    return journal.delete_weight(weight_id)
                case ("POST", "exercise"):
                    body = self.read_json()
                    return journal.log_exercise(body.get("calories"), body.get("note"), body.get("day"), body.get("time"))
                case ("DELETE", "exercise", entry_id):
                    return journal.delete_exercise(entry_id)
                case ("GET" | "HEAD", "sync"):
                    reply = journal.changes(query.get("since", 0), full="full" in query)
                    journal.record_sync(caller.label)
                    return reply
                case ("POST", "sync"):
                    reply = journal.sync(self.read_json())
                    journal.record_sync(caller.label)
                    return reply
                case ("GET" | "HEAD", "chat"):
                    return chat.recent(journal)
                case ("GET" | "HEAD", "chat", turn_id):
                    return chat.get(journal, turn_id, query.get("wait"))
                case ("POST", "chat"):
                    return chat.send(journal, caller.name, self.read_json(MAX_CHAT_BYTES))
                case ("PUT", "targets"):
                    return {"targets": journal.set_targets(self.read_json())}
                case ("PUT", "dashboard"):
                    body = self.read_json()
                    return journal.set_dashboard(body.get("metrics"), body.get("targets"))
                case ("PUT", "settings"):
                    return journal.set_settings(self.read_json())
            return None

        # MARK: Routes

        def do_HEAD(self):  # noqa: N802
            self.do_GET()

        def do_PUT(self):  # noqa: N802
            url = urlsplit(self.path)
            self.food_log(url.path, parse_qs(url.query))

        do_PATCH = do_DELETE = do_PUT  # noqa: N815

        def do_GET(self):  # noqa: N802
            url = urlsplit(self.path)
            if url.path == "/healthz":
                return self.send_body(200, b"ok\n", "text/plain")
            if url.path in WEB_FILES:
                name, content_type = WEB_FILES[url.path]
                return self.send_body(200, (WEB_DIR / name).read_bytes(), content_type,
                                      {"Cache-Control": "no-cache", "Content-Security-Policy": WEB_CSP,
                                       "Referrer-Policy": "no-referrer"})
            if url.path == "/menus":
                return self.send_body(302, b"", "text/plain", {"Location": "/#/menus"})
            if url.path.startswith("/catalogs/") and url.path.endswith(".catalog.json"):
                return self.serve_catalog(url.path[len("/catalogs/"):-len(".catalog.json")], parse_qs(url.query))
            if url.path == "/api/status":
                return self.send_json(200, self.status_payload())
            if url.path == "/mcp" or url.path.startswith("/api/"):
                return self.food_log(url.path, parse_qs(url.query))
            self.send_json(404, {"error": "Not found"})

        def do_POST(self):  # noqa: N802
            url = urlsplit(self.path)
            parts = url.path.strip("/").split("/")
            if parts == ["mcp"] or (parts[0] == "api" and parts[1:2] != ["sources"]):
                return self.food_log(url.path, parse_qs(url.query))
            if len(parts) != 4 or parts[:2] != ["api", "sources"] or parts[3] not in ("upload", "refresh"):
                return self.send_json(404, {"error": "Not found"})
            if not tokens_match(self.bearer_token(), config.upload_token) and not (self.same_origin() and self.signed_in()):
                return self.send_json(401, {"error": "Sign in, or enter the upload token."})
            source = SOURCES.get(parts[2])
            if not source:
                return self.send_json(404, {"error": f"Unknown source {parts[2]}."})

            try:
                if parts[3] == "refresh":
                    store.start_refresh(source)
                    return self.send_json(202, {"source": source.key, "refreshing": True})
                if source.kind != "upload":
                    return self.send_json(400, {"error": f"{source.name} updates automatically; use refresh."})
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_UPLOAD_BYTES:
                    return self.send_json(413 if length else 400, {"error": "Upload is empty or larger than 60 MB."})
                summary = store.upload(source, self.rfile.read(length))
            except CatalogError as error:
                return self.send_json(422, {"error": str(error)})
            except Exception as error:  # surface source failures (network, format changes) to the person
                return self.send_json(502, {"error": f"{type(error).__name__}: {error}"})
            self.send_json(200, {"source": source.key, **summary})

        def serve_catalog(self, catalog_id: str, query: dict) -> None:
            if config.read_token and not tokens_match((query.get("token") or [None])[0], config.read_token):
                return self.send_json(401, {"error": "Missing or wrong token."})
            found = store.read_catalog(catalog_id)
            if not found:
                return self.send_json(404, {"error": "Catalogue not built yet."})
            data, etag = found
            headers = {"ETag": etag, "Cache-Control": "no-cache"}
            if etag in [tag.strip() for tag in self.headers.get("If-None-Match", "").split(",")]:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                return
            self.send_body(200, data, "application/json; charset=utf-8", headers)

        def status_payload(self) -> list[dict]:
            status = store.status()
            return [{
                "source": source.key,
                "name": source.name,
                "kind": source.kind,
                "accept": source.accept,
                "howTo": source.how_to,
                "refreshing": source.key in store.refreshing,
                "catalogPath": f"/catalogs/{source.catalog_id}.catalog.json",
                "available": store.read_catalog(source.catalog_id) is not None,
                **{k: v for k, v in status.get(source.key, {}).items() if k != "notes"},
                "notes": status.get(source.key, {}).get("notes", []),
            } for source in SOURCES.values()]

    return Handler


WEB_CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def serve() -> None:
    config = Config()
    store = Store(config.data_dir)
    store.rebuild_uploaded()
    journal = Journal(config.data_dir / DATABASE, config.timezone)
    access, chat = Access(journal), Chat(journal)
    stop_event = threading.Event()
    Scheduler(store, config, chat, stop_event).start()
    server = ThreadingHTTPServer(("0.0.0.0", config.port), make_handler(store, config, journal, access, chat))

    def stop(signum: int, _frame: object) -> None:
        if not stop_event.is_set():
            stop_event.set()
            print(f"[serve] stopping on signal {signum}", flush=True)
            threading.Thread(target=server.shutdown, daemon=True, name="shutdown").start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    print(f"[serve] listening on :{config.port}, data in {config.data_dir}, days in {config.timezone}", flush=True)
    if access.needs_setup():
        print(f"[setup] Open the web page and enter this code to begin: {access.setup_code}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        journal.close()
