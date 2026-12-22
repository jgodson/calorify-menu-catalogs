"""HTTP server: the food log (web page, JSON API, and MCP) and the restaurant catalogues behind it.

Environment:
    API_TOKEN                required to use the food log: agents send it, and the web page asks for it once
    TIMEZONE                 decides when a day starts, such as America/Toronto (default UTC)
    DATA_DIR                 where the food log, catalogues, inputs, and status live (default ./data)
    PORT                     listen port (default 8080)
    UPLOAD_TOKEN             optional; allows menu uploads and refreshes without the API token
    READ_TOKEN               optional; when set, catalogue downloads need ?token=<READ_TOKEN>
    REFRESH_INTERVAL_HOURS   how often fetch sources are re-downloaded (default 168, weekly)
    PUBLIC_BASE_URL          optional base URL shown on the index page (default: from the request)
"""

from __future__ import annotations

import datetime as dt
import hmac
import html
import json
import os
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}
SESSION_COOKIE = "calorify_session"
MAX_JSON_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 60 * 1024 * 1024
RETRY_AFTER_FAILURE_SECONDS = 6 * 60 * 60


class Config:
    def __init__(self) -> None:
        self.data_dir = Path(os.environ.get("DATA_DIR", "data"))
        self.port = int(os.environ.get("PORT", "8080"))
        self.api_token = os.environ.get("API_TOKEN") or None
        self.timezone = os.environ.get("TIMEZONE") or "UTC"
        self.upload_token = os.environ.get("UPLOAD_TOKEN") or None
        self.read_token = os.environ.get("READ_TOKEN") or None
        self.refresh_interval = float(os.environ.get("REFRESH_INTERVAL_HOURS", "168")) * 3600
        self.public_base_url = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/") or None


def tokens_match(supplied: str | None, expected: str | None) -> bool:
    return bool(expected) and bool(supplied) and hmac.compare_digest(supplied.encode(), expected.encode())


def session_value(api_token: str) -> str:
    """The web page's cookie: proves the token was entered without storing the token itself."""
    return hmac.new(api_token.encode(), b"calorify web session v1", "sha256").hexdigest()


def parse_time(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


class Scheduler(threading.Thread):
    """Re-downloads fetch sources when they're older than the refresh interval."""

    def __init__(self, store: Store, config: Config):
        super().__init__(daemon=True, name="scheduler")
        self.store = store
        self.config = config

    def due(self, status: dict) -> bool:
        now = time.time()
        last_success = parse_time(status.get("updatedAt"))
        last_attempt = parse_time(status.get("lastAttemptAt"))
        if status.get("lastError") and last_attempt and now - last_attempt < RETRY_AFTER_FAILURE_SECONDS:
            return False
        return last_success is None or now - last_success >= self.config.refresh_interval

    def run(self) -> None:
        while True:
            for source in SOURCES.values():
                if source.kind != "fetch":
                    continue
                if not self.store.read_catalog(source.catalog_id) or self.due(self.store.status().get(source.key, {})):
                    try:
                        summary = self.store.refresh(source)
                        print(f"[refresh] {source.key}: {summary['foodCount']} foods", flush=True)
                    except Exception as error:
                        print(f"[refresh] {source.key} failed: {error}", flush=True)
            time.sleep(60)


def make_handler(store: Store, config: Config, journal: Journal | None = None):
    finder = FoodFinder(store, journal) if journal else None
    mcp = MCPServer(journal, finder) if journal else None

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

        def signed_in(self) -> bool:
            if not config.api_token:
                return False
            if tokens_match(self.bearer_token(), config.api_token):
                return True
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
            except CookieError:
                return False
            return bool(cookie) and tokens_match(cookie.value, session_value(config.api_token))

        def sign_in(self) -> None:
            if not tokens_match(str(self.read_json().get("token") or "").strip(), config.api_token):
                return self.send_json(401, {"error": "That token isn't right."})
            self.send_session(session_value(config.api_token), 60 * 60 * 24 * 365)

        def send_session(self, value: str, max_age: int) -> None:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            self.send_body(200, b"{}", "application/json", {
                "Set-Cookie": f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}",
                "Cache-Control": "no-store"})

        # MARK: Food log

        def read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_JSON_BYTES:
                raise LogError("Send a JSON body of up to 1 MB.")
            try:
                payload = json.loads(self.rfile.read(length))
            except ValueError:
                raise LogError("The body isn't valid JSON.") from None
            if not isinstance(payload, dict):
                raise LogError("The body must be a JSON object.")
            return payload

        def food_log(self, path: str, query: dict) -> None:
            """Checks access, runs one API request, and reports problems as JSON."""
            if not journal or not config.api_token:
                return self.send_json(503, {"error": "The food log is off. Set API_TOKEN on the server."})
            if not self.same_origin():
                return self.send_json(403, {"error": "Requests from other sites aren't allowed."})
            try:
                if (self.command, path) == ("POST", "/api/login"):
                    return self.sign_in()
                if (self.command, path) == ("POST", "/api/logout"):
                    return self.send_session("", 0)
                if not self.signed_in():
                    return self.send_json(401, {"error": "Sign in with the server's API token."})
                if path == "/mcp":
                    return self.serve_mcp()
                first = {key: values[0] for key, values in query.items()}
                result = self.food_log_result(path.strip("/").split("/")[1:], first)
            except LogError as error:
                return self.send_json(422, {"error": str(error)})
            except Exception as error:
                print(f"[api] {self.command} {path} failed: {type(error).__name__}: {error}", flush=True)
                return self.send_json(500, {"error": "Something went wrong. Nothing was changed."})
            if result is None:
                return self.send_json(404, {"error": "Not found"})
            self.send_json(200, result)

        def serve_mcp(self) -> None:
            if self.command != "POST":
                return self.send_body(405, b"", "text/plain", {"Allow": "POST"})
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_JSON_BYTES:
                return self.send_json(413 if length else 400, {"error": "Send a JSON body of up to 1 MB."})
            status, reply = mcp.handle(self.rfile.read(length), self.headers)
            if reply is None:
                return self.send_body(status, b"", "application/json")
            self.send_json(status, reply)

        def food_log_result(self, parts: list[str], query: dict) -> object:
            match (self.command, *parts):
                case ("GET" | "HEAD", "day"):
                    return journal.full_day(query.get("day"))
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
                case ("PUT", "targets"):
                    return {"targets": journal.set_targets(self.read_json())}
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
                return self.send_body(200, self.index_page().encode("utf-8"), "text/html; charset=utf-8",
                                      {"Cache-Control": "no-store", "Content-Security-Policy": CSP})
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
            if not config.upload_token and not config.api_token:
                return self.send_json(403, {"error": "Uploads are disabled. Set API_TOKEN or UPLOAD_TOKEN on the server."})
            if not tokens_match(self.bearer_token(), config.upload_token) and not (self.same_origin() and self.signed_in()):
                return self.send_json(401, {"error": "Wrong upload token."})
            source = SOURCES.get(parts[2])
            if not source:
                return self.send_json(404, {"error": f"Unknown source {parts[2]}."})

            try:
                if parts[3] == "refresh":
                    summary = store.refresh(source)
                else:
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

        # MARK: Pages

        def status_payload(self) -> list[dict]:
            status = store.status()
            return [{
                "source": source.key,
                "name": source.name,
                "kind": source.kind,
                "catalogPath": f"/catalogs/{source.catalog_id}.catalog.json",
                "available": store.read_catalog(source.catalog_id) is not None,
                **{k: v for k, v in status.get(source.key, {}).items() if k != "notes"},
                "notes": status.get(source.key, {}).get("notes", []),
            } for source in SOURCES.values()]

        def base_url(self) -> str:
            if config.public_base_url:
                return config.public_base_url
            proto = self.headers.get("X-Forwarded-Proto", "http")
            return f"{proto}://{self.headers.get('Host', 'localhost')}"

        def index_page(self) -> str:
            rows = []
            for entry in self.status_payload():
                source = SOURCES[entry["source"]]
                url = self.base_url() + entry["catalogPath"] + ("?token=…" if config.read_token else "")
                updated = entry.get("updatedAt") or "never"
                state = (f'<p class="error">Last attempt failed: {html.escape(entry["lastError"])}</p>'
                         if entry.get("lastError") else "")
                notes = "".join(f"<li>{html.escape(note)}</li>" for note in entry["notes"][:5])
                action = (f'<input type="file" accept="{html.escape(source.accept)}" data-upload="{source.key}">'
                          if source.kind == "upload" else
                          f'<button data-refresh="{source.key}">Refresh now</button>')
                rows.append(f"""
                <section>
                  <h2>{html.escape(source.name)}</h2>
                  <p class="meta">{entry.get("foodCount", 0)} foods · updated {html.escape(updated)}</p>
                  {'<p class="url"><code>' + html.escape(url) + '</code></p>' if entry["available"] else '<p class="meta">Not built yet.</p>'}
                  {state}
                  {'<ul class="notes">' + notes + '</ul>' if notes else ''}
                  <p class="how">{html.escape(source.how_to)}</p>
                  <div class="actions">{action}<span class="result" id="result-{source.key}"></span></div>
                </section>""")
            uploads = ('<p class="token"><label>Upload token <input type="password" id="token" autocomplete="off"></label>'
                       ' <label><input type="checkbox" id="remember" checked> Remember in this browser</label></p>'
                       if not self.signed_in() and (config.upload_token or config.api_token) else
                       "" if self.signed_in() else
                       '<p class="error">Uploads are disabled until API_TOKEN or UPLOAD_TOKEN is set.</p>')
            return PAGE.replace("{{UPLOADS}}", uploads).replace("{{SECTIONS}}", "".join(rows))

    return Handler


WEB_CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self'; connect-src 'self'; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'"

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Menu catalogues</title>
<style>
  :root { color-scheme: light dark; --ink: #2c2c2a; --paper: #fbf8f0; --card: #fff; --accent: #1d9e75; --error: #b3261e; }
  @media (prefers-color-scheme: dark) { :root { --ink: #ececec; --paper: #1c1e21; --card: #2a2d31; } }
  body { margin: 0; font: 16px/1.5 ui-rounded, -apple-system, system-ui, sans-serif; color: var(--ink); background: var(--paper); }
  main { max-width: 720px; margin: 0 auto; padding: 24px 16px 48px; }
  h1 { margin: 0 0 4px; } h2 { margin: 0 0 4px; font-size: 20px; }
  section { background: var(--card); border: 2px solid var(--ink); border-radius: 14px; box-shadow: 3px 3px 0 var(--ink); padding: 16px; margin: 18px 0; }
  .meta, .how { opacity: .75; margin: 4px 0; } .error { color: var(--error); font-weight: 600; }
  code { word-break: break-all; font-size: 13px; } .url { margin: 6px 0; }
  .actions { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin-top: 8px; }
  button { font: inherit; font-weight: 600; padding: 6px 14px; border: 2px solid var(--ink); border-radius: 999px; background: #9fe1cb; color: #04342c; cursor: pointer; }
  input[type=password] { font: inherit; padding: 4px 8px; margin-left: 6px; }
  .token { display: flex; gap: 6px 16px; align-items: center; flex-wrap: wrap; }
  a { color: inherit; }
  .notes { margin: 4px 0; padding-left: 20px; font-size: 14px; opacity: .8; }
</style></head>
<body><main>
<p class="meta"><a href="/">← Food log</a></p>
<h1>Menu catalogues</h1>
<p class="meta">Add a catalogue in Calorify with Settings → Food Catalogues → Add from URL.</p>
{{UPLOADS}}
{{SECTIONS}}
</main>
<script>
  // The upload token can be kept in this browser's localStorage so uploads don't need it pasted each time.
  const KEY = "calorify-upload-token";
  const tokenField = document.getElementById("token");
  const remember = document.getElementById("remember");
  const storage = { get() { try { return localStorage.getItem(KEY) || ""; } catch { return ""; } },
                    set(value) { try { value ? localStorage.setItem(KEY, value) : localStorage.removeItem(KEY); } catch {} } };
  if (tokenField) {
    tokenField.value = storage.get();
    const save = () => storage.set(remember.checked ? tokenField.value : "");
    tokenField.addEventListener("input", save);
    remember.addEventListener("change", save);
  }
  const token = () => (tokenField || {}).value || "";
  async function send(source, action, body) {
    const result = document.getElementById("result-" + source);
    result.textContent = "Working…";
    try {
      const response = await fetch(`/api/sources/${source}/${action}`, {
        method: "POST", body, headers: { ...(token() ? { "Authorization": "Bearer " + token() } : {}) } });
      const payload = await response.json();
      if (!response.ok) {
        if (response.status === 401) storage.set("");
        result.textContent = payload.error || response.statusText; result.className = "result error"; return;
      }
      result.textContent = `Done: ${payload.foodCount} foods`; result.className = "result";
      setTimeout(() => location.reload(), 1200);
    } catch (error) { result.textContent = String(error); result.className = "result error"; }
  }
  document.querySelectorAll("[data-upload]").forEach(input => input.addEventListener("change", () => {
    if (input.files[0]) send(input.dataset.upload, "upload", input.files[0]);
  }));
  document.querySelectorAll("[data-refresh]").forEach(button => button.addEventListener("click", () => send(button.dataset.refresh, "refresh")));
</script>
</body></html>
"""


def serve() -> None:
    config = Config()
    store = Store(config.data_dir)
    store.rebuild_uploaded()
    Scheduler(store, config).start()
    journal = Journal(config.data_dir / "foodlog.db", config.timezone)
    server = ThreadingHTTPServer(("0.0.0.0", config.port), make_handler(store, config, journal))
    print(f"[serve] listening on :{config.port}, data in {config.data_dir}, food log "
          f"{'on' if config.api_token else 'off until API_TOKEN is set'}, days in {config.timezone}", flush=True)
    server.serve_forever()
