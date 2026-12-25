"""Model Context Protocol endpoint: lets any AI agent use the food log.

Stateless Streamable HTTP with plain JSON replies and no sessions. It speaks the 2026-07-28 protocol,
where every request stands alone, and the earlier versions that begin with `initialize`.
"""

from __future__ import annotations

import json
from typing import Callable

from .foods import FoodFinder
from .journal import MEALS, SIZES, TARGETS, Journal
from .nutrition import MAX_CALORIES, NUTRIENTS, UNITS, LogError

CURRENT_VERSION = "2026-07-28"
HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26"]
SERVER_INFO = {"name": "calorify", "title": "Calorify food log", "version": "1.0.0"}

INSTRUCTIONS = """\
This is {whose} private food log. You work out what they ate; the server does the lookups' maths, scaling, and totals.

Logging food:
1. Call search_foods first, even for foods you know. It covers their saved foods, Canadian restaurant menus, common whole \
foods, and Open Food Facts. For "the usual", call it with an empty query.
2. Log the match with log_food using its ref. Put foods eaten together in one call.
3. If nothing matches, use a label photo if they sent one, then a web search for published nutrition. Log it with \
name, calories, and nutrients per serving, and set save to true so it's found next time. Include source_url for web results.
4. If you still don't know, ask them one short question. If they'd rather you guess, log it with estimate set to true.

Rules:
- Enter nutrition for ONE serving and use quantity for how much was eaten. Never multiply or add numbers yourself.
- Copy label values exactly. Leave out nutrients that aren't stated; don't write 0 for them.
- Set estimate to true whenever the food or the portion is a guess.
- Only set verified to true when a saved food's values came directly from a nutrition label photo or an official \
published restaurant or manufacturer nutrition page (never for estimates or general web summaries).
- Act on every warning in a result: fix it, or tell them.
- Sizes and variants matter (small or large, milk or cream). If several match equally well, ask which one.
- An entry with the source Apple Health is a whole day's total from their phone. It already counts towards the day, so \
if they log something it may include, ask before counting it twice.
- What's left already includes the day's exercise calories (Apple Health activity from their phone plus manual exercise \
entries). Never add them yourself. Use log_exercise when they ask to log exercise calories.
- Weights are stored in kg. When you mention one, use their unit, weightUnit in get_day.
- After logging, reply briefly: what was logged with its calories, and the calories left today from the result."""
SHARED_INSTRUCTIONS = """
- Saved foods are shared with the other people on this server, so changing or removing one changes it for them too."""

DAY = {"type": "string", "description": "today (default), yesterday, or YYYY-MM-DD"}
TIME = {"type": "string", "description": "24-hour local time eaten, HH:MM. Leave out for now."}
MEAL = {"type": "string", "enum": MEALS, "description": "Leave out to use the time of day. Needed for past days."}
NUTRIENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {key: {"type": "number", "minimum": 0, "description": f"{label}, {unit}"}
                   for key, (label, unit) in NUTRIENTS.items()},
}
FOOD_FIELDS = {
    "name": {"type": "string", "description": "Food name without the brand"},
    "brand": {"type": "string"},
    "calories": {"type": "number", "minimum": 0, "maximum": MAX_CALORIES, "description": "kcal in ONE serving"},
    "nutrients": {**NUTRIENT_SCHEMA, "description": "Amounts in ONE serving. Leave out anything not stated."},
    "serving_description": {"type": "string", "description": "One serving as printed, such as 1 bar (40 g)"},
    "serving_grams": {"type": "number", "exclusiveMinimum": 0, "description": "Weight of one serving, if known"},
    "serving_millilitres": {"type": "number", "exclusiveMinimum": 0, "description": "Volume of one serving, if known"},
    "barcode": {"type": "string"},
    "aliases": {"type": "array", "items": {"type": "string"}, "description": "Other names the person uses for it"},
    "source": {"type": "string", "description": "Where the numbers came from, such as Label photo or the site's name"},
    "source_url": {"type": "string"},
    "verified": {"type": "boolean", "description": "true only when numbers came directly from a nutrition label photo or an official published restaurant/manufacturer menu"},
}
ENTRY_ID = {"type": "string", "description": "Entry id from log_food or get_day"}


def schema(properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": properties, "required": required or [], "additionalProperties": False}


class Tool:
    def __init__(self, name: str, title: str, description: str, input_schema: dict, run: Callable[[dict], object],
                 *, read_only: bool = False, destructive: bool = False, idempotent: bool = False, open_world: bool = False):
        self.name = name
        self.run = run
        self.input_schema = input_schema
        self.definition = {
            "name": name, "title": title, "description": description, "inputSchema": input_schema,
            "annotations": {"title": title, "readOnlyHint": read_only, "destructiveHint": destructive,
                            "idempotentHint": idempotent or read_only, "openWorldHint": open_world},
        }


def compact(value: object) -> object:
    """Drops unset fields so results stay short for the model. Empty lists stay: "no matches" is an answer."""
    if isinstance(value, dict):
        return {key: compact(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value


def brief_food(food: dict) -> dict:
    """A search result without the aliases and minor details."""
    return {key: value for key, value in food.items() if key not in ("aliases", "nameFr", "sourceUrl")
            and not (key in ("estimate", "verified") and not value)}


def build_tools(journal: Journal, finder: FoodFinder) -> dict[str, Tool]:
    def search(args: dict) -> dict:
        result = finder.search(args.get("query", ""), args.get("limit", 8), args.get("online"))
        return {**result, "foods": [brief_food(food) for food in result["foods"]]}

    def log_food(args: dict) -> dict:
        return journal.log(args["items"], finder=finder, day=args.get("day"), meal=args.get("meal"), time=args.get("time"))

    def without(args: dict, key: str) -> dict:
        return {name: value for name, value in args.items() if name != key}

    tools = [
        Tool("search_foods", "Search foods",
             "Find foods to log. Searches saved foods, Canadian restaurant menus (Tim Hortons, A&W, McDonald's, "
             "Dairy Queen, Subway), and common whole foods, then Open Food Facts when nothing matches. Nutrition is per serving. "
             "An empty query lists the foods logged most often.",
             schema({"query": {"type": "string", "description": "A few plain words, such as medium double double"},
                     "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                     "online": {"type": "boolean", "description": "true to always include Open Food Facts, false to never"}}),
             search, read_only=True, open_world=True),
        Tool("lookup_barcode", "Look up a barcode", "Find a packaged food by the number under its barcode.",
             schema({"barcode": {"type": "string"}}, ["barcode"]),
             lambda args: brief_food(finder.barcode(args["barcode"])), read_only=True, open_world=True),
        Tool("log_food", "Log food",
             "Add one or more foods eaten together. Give each item a ref from search_foods, or its own name and calories. "
             "Returns the entries, any warnings, and the day's totals and remaining targets.",
             schema({"items": {"type": "array", "minItems": 1, "maxItems": 30, "items": schema({
                         "ref": {"type": "string", "description": "Food ref from a search. Leave out for a new food."},
                         "quantity": {"type": "number", "exclusiveMinimum": 0, "description": "How much was eaten, in unit. Default 1."},
                         "unit": {"type": "string", "enum": UNITS, "description": "Default serving. Weights and volumes "
                                  "need a food whose serving size is known in grams or millilitres."},
                         "estimate": {"type": "boolean", "description": "true when the food or portion is a guess"},
                         "note": {"type": "string"},
                         "save": {"type": "boolean", "description": "true to keep a new food for next time"},
                         **FOOD_FIELDS})},
                     "meal": MEAL, "day": DAY, "time": TIME}, ["items"]),
             log_food, open_world=True),
        Tool("get_day", "Show a day", "Everything logged on a day, with totals, targets, what's left, and the latest weight.",
             schema({"day": DAY}), lambda args: journal.full_day(args.get("day")), read_only=True),
        Tool("update_entry", "Correct an entry",
             "Change a logged entry. A new quantity or unit rescales its nutrition; calories and nutrients set the "
             "entry's own totals for the amount eaten.",
             schema({"entry_id": ENTRY_ID, "quantity": {"type": "number", "exclusiveMinimum": 0},
                     "unit": {"type": "string", "enum": UNITS}, "meal": {"type": "string", "enum": MEALS},
                     "day": DAY, "time": TIME, "name": {"type": "string"},
                     "calories": {"type": "number", "minimum": 0, "maximum": MAX_CALORIES},
                     "nutrients": NUTRIENT_SCHEMA, "estimate": {"type": "boolean"}, "note": {"type": "string"}}, ["entry_id"]),
             lambda args: journal.update_entry(args["entry_id"], without(args, "entry_id")), destructive=True, idempotent=True),
        Tool("delete_entry", "Delete an entry", "Remove a logged entry. restore_entry brings it back.",
             schema({"entry_id": ENTRY_ID}, ["entry_id"]), lambda args: journal.delete_entry(args["entry_id"]), destructive=True),
        Tool("restore_entry", "Restore an entry", "Bring back a deleted entry.",
             schema({"entry_id": ENTRY_ID}, ["entry_id"]), lambda args: journal.restore_entry(args["entry_id"])),
        Tool("save_food", "Save a food",
             "Keep a food for next time without logging it, or correct a saved food by giving its ref and only the "
             "fields to change. Days already logged keep their numbers.",
             schema({"ref": {"type": "string", "description": "A saved food's ref (my:...) to change it"},
                     **FOOD_FIELDS, "estimate": {"type": "boolean"}}),
             lambda args: journal.save_food(without(args, "ref"), args.get("ref")), destructive=True),
        Tool("remove_food", "Remove a saved food", "Stop a saved food from appearing in searches. Logged days don't change.",
             schema({"ref": {"type": "string"}}, ["ref"]), lambda args: {"removed": journal.remove_food(args["ref"])}, destructive=True),
        Tool("log_weight", "Log weight", "Record a body weight.",
             schema({"weight": {"type": "number", "exclusiveMinimum": 0}, "unit": {"type": "string", "enum": ["kg", "lb"]},
                     "day": DAY, "time": TIME}, ["weight", "unit"]),
             lambda args: journal.log_weight(args["weight"], args["unit"], args.get("day"), args.get("time"), "Agent")),
        Tool("delete_weight", "Delete a weight", "Permanently remove a recorded weight, using its id.",
             schema({"weight_id": {"type": "string"}}, ["weight_id"]),
             lambda args: journal.delete_weight(args["weight_id"]), destructive=True),
        Tool("log_exercise", "Log exercise",
             "Add manual exercise calories to a day's calorie budget. These sync to the iPhone app and web dashboard "
             "separately from Apple Health workouts.",
             schema({"calories": {"type": "number", "exclusiveMinimum": 0, "maximum": MAX_CALORIES,
                                  "description": "Calories burned"},
                     "note": {"type": "string", "description": "Short workout label, such as 30 min bike ride"},
                     "day": DAY, "time": TIME}, ["calories"]),
             lambda args: journal.log_exercise(args["calories"], args.get("note"), args.get("day"), args.get("time"))),
        Tool("delete_exercise", "Delete exercise",
             "Permanently remove a manual exercise entry, using its id from log_exercise or get_day.",
             schema({"entry_id": {"type": "string"}}, ["entry_id"]),
             lambda args: journal.delete_exercise(args["entry_id"]), destructive=True),
        Tool("get_history", "Show history", "Daily totals, average calories, and weights over a range of up to a year.",
             schema({"from": {"type": "string", "description": "First day, YYYY-MM-DD"}, "to": DAY}, ["from"]),
             lambda args: journal.history(args["from"], args.get("to")), read_only=True),
        Tool("set_targets", "Set daily targets",
             "Set daily targets from today on, such as calories or protein. Only change these when the person asks. "
             "Targets you leave out stay as they are; null removes one.",
             schema({key: {"type": ["number", "null"], "exclusiveMinimum": 0,
                           "description": "kcal" if key == "calories" else NUTRIENTS[key][1]} for key in TARGETS}),
             lambda args: {"targets": journal.set_targets(args)}, destructive=True, idempotent=True),
        Tool("get_dashboard", "Show the dashboard",
             "The metrics on the person's dashboard in the Calorify app and web page, in order, with each one's size, "
             "and today's targets.",
             schema({}), lambda args: {"dashboard": journal.dashboard(), "targets": journal.targets(journal.day())}, read_only=True),
        Tool("set_dashboard", "Change the dashboard",
             "Choose the metrics on the person's dashboard, in reading order. Only change it when the person asks. "
             "Send the whole list: call get_dashboard first and change only what they asked for. hero is the one big card "
             "at the top, featured is a large tile, and compact is a row in a list. Targets you include change from today on.",
             schema({"metrics": {"type": "array", "minItems": 1, "maxItems": len(TARGETS), "items": schema({
                         "nutrient": {"type": "string", "enum": TARGETS},
                         "size": {"type": "string", "enum": SIZES}}, ["nutrient", "size"])},
                     "targets": schema({key: {"type": ["number", "null"], "exclusiveMinimum": 0} for key in TARGETS})},
                    ["metrics"]),
             lambda args: journal.set_dashboard(args["metrics"], args.get("targets")), destructive=True, idempotent=True),
    ]
    return {tool.name: tool for tool in tools}


def check_arguments(value: object, rules: dict, path: str = "") -> None:
    """Checks tool arguments against the small part of JSON Schema the tools use."""
    where = path or "arguments"
    kinds = rules.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds] if kinds else []
    matches = {
        "object": isinstance(value, dict), "array": isinstance(value, list), "string": isinstance(value, str),
        "boolean": isinstance(value, bool), "null": value is None,
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
    }
    if kinds and not any(matches[kind] for kind in kinds):
        raise LogError(f"{where} must be {' or '.join(kinds)}.")
    if "enum" in rules and value not in rules["enum"]:
        raise LogError(f"{where} must be one of: {', '.join(rules['enum'])}.")
    if matches["number"]:
        if value < rules.get("minimum", value) or value > rules.get("maximum", value) \
                or ("exclusiveMinimum" in rules and value <= rules["exclusiveMinimum"]):
            raise LogError(f"{where} is out of range.")
    if isinstance(value, dict) and "properties" in rules:
        prefix = f"{path}." if path else ""
        if missing := [key for key in rules.get("required", []) if key not in value]:
            raise LogError(f"Missing {', '.join(prefix + key for key in missing)}.")
        for key, item in value.items():
            if key in rules["properties"]:
                check_arguments(item, rules["properties"][key], prefix + key)
            elif rules.get("additionalProperties") is False:
                raise LogError(f"Unknown field {prefix}{key}. Use: {', '.join(rules['properties'])}.")
    if isinstance(value, list):
        if not rules.get("minItems", 0) <= len(value) <= rules.get("maxItems", len(value)):
            raise LogError(f"{where} must have {rules.get('minItems', 0)} to {rules.get('maxItems')} items.")
        for index, item in enumerate(value):
            check_arguments(item, rules.get("items", {}), f"{path}[{index}]")


class ProtocolError(Exception):
    def __init__(self, status: int, code: int, message: str, data: object = None):
        super().__init__(message)
        self.status, self.code, self.data = status, code, data


class MCPServer:
    def __init__(self, journal: Journal, finder: FoodFinder, name: str, shared: bool = False):
        self.tools = build_tools(journal, finder)
        self.instructions = INSTRUCTIONS.replace("{whose}", f"{name}'s")
        if shared:
            self.instructions += SHARED_INSTRUCTIONS

    def handle(self, raw: bytes, headers) -> tuple[int, dict | None]:
        """Answers one POST body. Returns the HTTP status and the JSON reply, if there is one."""
        request_id = None
        try:
            try:
                message = json.loads(raw)
            except ValueError:
                raise ProtocolError(400, -32700, "The body isn't valid JSON.") from None
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
                raise ProtocolError(400, -32600, "Send one JSON-RPC 2.0 request.")
            if "id" not in message:
                return 202, None  # a notification, such as notifications/initialized
            request_id = message["id"]
            if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
                request_id = None
                raise ProtocolError(400, -32600, "The request id must be a string or number.")
            params = message.get("params") or {}
            if not isinstance(params, dict):
                raise ProtocolError(400, -32602, "params must be an object.")
            current = self.check_version(message["method"], params, headers)
            result = self.respond(message["method"], params, current)
            return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}
        except ProtocolError as error:
            details = {"code": error.code, "message": str(error)}
            if error.data is not None:
                details["data"] = error.data
            return error.status, {"jsonrpc": "2.0", "id": request_id, "error": details}

    def check_version(self, method: str, params: dict, headers) -> bool:
        """True when the request uses the current protocol, after checking the headers it requires."""
        header = headers.get("MCP-Protocol-Version")
        meta = params.get("_meta")
        stated = meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta, dict) else None
        supported = {"supported": [CURRENT_VERSION, *HANDSHAKE_VERSIONS]}
        if method == "initialize" or (stated is None and (header is None or header in HANDSHAKE_VERSIONS)):
            return False
        if header != stated:
            raise ProtocolError(400, -32020, "MCP-Protocol-Version doesn't match the request's _meta.")
        if stated != CURRENT_VERSION:
            raise ProtocolError(400, -32022, "Unsupported protocol version.", {**supported, "requested": stated})
        if headers.get("Mcp-Method") != method:
            raise ProtocolError(400, -32020, "Mcp-Method doesn't match the request's method.")
        if method == "tools/call" and headers.get("Mcp-Name") != params.get("name"):
            raise ProtocolError(400, -32020, "Mcp-Name doesn't match the tool's name.")
        return True

    def respond(self, method: str, params: dict, current: bool) -> dict:
        cacheable = {"ttlMs": 300_000, "cacheScope": "private"} if current else {}
        complete = {"resultType": "complete"} if current else {}
        if method == "initialize" and not current:
            asked = params.get("protocolVersion")
            return {"protocolVersion": asked if asked in HANDSHAKE_VERSIONS else HANDSHAKE_VERSIONS[0],
                    "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO, "instructions": self.instructions}
        if method == "server/discover" and current:
            return {**complete, "supportedVersions": [CURRENT_VERSION], "capabilities": {"tools": {}},
                    "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO}, "instructions": self.instructions, **cacheable}
        if method == "ping":
            return complete
        if method == "tools/list":
            return {**complete, "tools": [tool.definition for tool in self.tools.values()], **cacheable}
        if method == "tools/call":
            tool = self.tools.get(params.get("name") or "")
            if not tool:
                raise ProtocolError(200, -32602, f"Unknown tool: {params.get('name')}")
            return {**complete, **self.call(tool, params.get("arguments") or {})}
        raise ProtocolError(404 if current else 200, -32601, f"Method not found: {method}")

    def call(self, tool: Tool, arguments: object) -> dict:
        try:
            check_arguments(arguments, tool.input_schema)
            result, failed = json.dumps(compact(tool.run(arguments)), ensure_ascii=False, separators=(",", ":")), False
        except LogError as error:
            result, failed = str(error), True
        except Exception as error:  # the agent can't act on internals; the log can
            print(f"[mcp] {tool.name} failed: {type(error).__name__}: {error}", flush=True)
            result, failed = "The food log hit an unexpected error. Nothing was changed.", True
        return {"content": [{"type": "text", "text": result}], "isError": failed}
