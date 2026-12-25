"""Chat tests, with a stand-in agent that logs through MCP the way a real one does. All foods are made up."""

from __future__ import annotations

import base64
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from calorify_server import chat as chat_module
from calorify_server.chat import Chat, agent_url
from calorify_server.nutrition import LogError
from tests import test_food_log

KEY = "agent-key"
PHOTO = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8 pretend photo").decode()


class StandInAgent:
    """An OpenAI-style chat API. `act` decides each reply from the request."""

    def __init__(self, test):
        self.requests, self.act = [], lambda body: "Hello"
        agent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, status, payload, headers=None):
                body = json.dumps(payload).encode()
                self.send_response(status)
                for name, value in {"Content-Length": str(len(body)), **(headers or {})}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                if self.path == "/moved/models":
                    return self.answer(302, {}, {"Location": "/v1/models"})
                if self.path == "/page/models":
                    return self.answer(200, ["not a chat API"])
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self.answer(401, {})
                self.answer(200, {"data": [{"id": "helper"}]})

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                agent.requests.append((self.path, self.headers.get("Authorization"), body))
                result = agent.act(body)
                if isinstance(result, int):
                    return self.answer(result, {"error": "private detail"})
                self.answer(200, {"choices": [{"message": {"role": "assistant", "content": result}}]})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        self.root = f"http://127.0.0.1:{server.server_port}"


class ChatTests(test_food_log.ServerTestCase):
    def setUp(self):
        super().setUp()
        self.agent = StandInAgent(self)
        self.sam = self.access.people()[0]["id"]
        status, saved, _ = self.connect()
        self.assertEqual((status, saved), (200, {"url": f"{self.agent.root}/v1", "model": "helper", "hasKey": True}))

    def connect(self, person=None, **details):
        return self.request("PUT", f"/api/people/{person or self.sam}/agent", {"url": f"{self.agent.root}/v1/", "key": KEY, **details})

    def say(self, text=None, token="", **more):
        status, turn, _ = self.request("POST", "/api/chat", {"text": text, **more}, token=token)
        self.assertEqual(status, 200, turn)
        return self.request("GET", f"/api/chat/{turn['id']}?wait=10", token=token)[1]

    def log_soup(self, body=None, token=""):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "log_food", "arguments": {"items": [{"name": "Soup", "calories": 300}]}}}
        self.assertEqual(self.request("POST", "/mcp", call, token=token)[0], 200)
        return "Logged soup, 300 calories."

    def test_a_message_reaches_the_agent_and_what_it_logs_comes_back(self):
        self.agent.act = self.log_soup
        turn = self.say("had some soup")
        self.assertEqual((turn["state"], turn["reply"], turn["error"]), ("done", "Logged soup, 300 calories.", None))
        self.assertEqual([entry["name"] for entry in turn["logged"]], ["Soup"])
        path, authorization, body = self.agent.requests[0]
        self.assertEqual((path, authorization, body["model"]), ("/v1/chat/completions", f"Bearer {KEY}", "helper"))
        self.assertIn("Sam", body["messages"][0]["content"])
        self.assertEqual(body["messages"][-1], {"role": "user", "content": "had some soup"})
        self.request("DELETE", f"/api/entries/{turn['logged'][0]['id']}")
        self.assertEqual(self.request("GET", "/api/chat")[1]["turns"][0]["logged"], [])

    def test_follow_ups_carry_the_conversation_and_the_photo(self):
        self.agent.act = lambda body: "How many did you have?"
        self.say(photo=PHOTO)
        self.agent.act = lambda body: "Logged two."
        self.say("two")
        messages = self.agent.requests[-1][2]["messages"]
        self.assertEqual([message["role"] for message in messages], ["system", "user", "assistant", "user"])
        self.assertEqual(messages[1]["content"][1], {"type": "image_url", "image_url": {"url": PHOTO}})
        chat = self.request("GET", "/api/chat")[1]
        self.assertEqual([(turn["photo"], turn["reply"]) for turn in chat["turns"]], [(True, "How many did you have?"), (False, "Logged two.")])
        self.assertNotIn("base64", json.dumps(chat))
        with mock.patch.object(chat_module, "MAX_PHOTO_BYTES", 20):  # room for only the newest
            self.say("and this", photo=PHOTO)
        sent = self.agent.requests[-1][2]["messages"]
        self.assertEqual((sent[1]["content"], len(sent[-1]["content"])), ("(a photo)", 2))

    def test_sending_twice_asks_once(self):
        for _ in range(2):
            self.say("toast", id="phone-message-1")
        self.assertEqual(len(self.agent.requests), 1)

    def test_people_have_their_own_agent_and_conversation(self):
        alex = self.request("POST", "/api/people", {"name": "Alex"})[1]["id"]
        phone = self.request("POST", f"/api/people/{alex}/tokens", {"label": "Phone"})[1]["token"]
        turn = self.say("my lunch")
        self.assertEqual(self.request("GET", "/api/chat", token=phone)[1], {"connected": False, "turns": []})
        self.assertEqual(self.request("GET", f"/api/chat/{turn['id']}", token=phone)[0], 404)
        self.assertEqual(self.request("POST", "/api/chat", {"text": "hi"}, token=phone)[0], 422)
        self.assertEqual(self.request("PUT", f"/api/people/{alex}/agent", {"url": self.agent.root}, token=phone)[0], 403)
        self.assertEqual(self.request("GET", "/api/chat", token=None)[0], 401)

    def test_problems_are_explained_without_private_details(self):
        for status, words in ((500, "had a problem"), (401, "no longer accepts its key"), (302, "had a problem")):
            with self.subTest(status=status):
                self.agent.act = lambda body, status=status: status
                turn = self.say("tea")
                self.assertEqual((turn["state"], turn["reply"]), ("failed", None))
                self.assertIn(words, turn["error"])
                self.assertNotIn("private", turn["error"])
        self.agent.act = lambda body: ""
        self.assertIn("empty answer", self.say("tea")["error"])
        with mock.patch.object(chat_module, "AGENT_SECONDS", 0.2):
            hold = threading.Event()
            self.addCleanup(hold.set)
            self.agent.act = lambda body: hold.wait(5) and "late"
            self.assertIn("may still log this", self.say("tea")["error"])
        self.request("DELETE", f"/api/people/{self.sam}/agent")
        self.assertEqual(self.request("POST", "/api/chat", {"text": "tea"})[0], 422)

    def test_food_logged_before_a_lost_reply_stays_in_the_conversation(self):
        self.agent.act = lambda body: self.log_soup() and 500
        turn = self.say("soup")
        self.assertEqual((turn["state"], len(turn["logged"])), ("failed", 1))
        self.agent.act = lambda body: "Fixed."
        self.say("make it two")
        self.assertEqual([message["content"] for message in self.agent.requests[-1][2]["messages"][1:]], ["soup", "Logged: Soup.", "make it two"])

    def test_connecting_checks_the_agent_and_guards_its_key(self):
        for details, words in (({"key": "wrong"}, "didn't accept"), ({"url": f"{self.agent.root}/page"}, "not like a chat API"),
                               ({"url": f"{self.agent.root}/moved"}, "error (302)"), ({"url": "http://127.0.0.1:1/v1"}, "Can't reach")):
            with self.subTest(words=words):
                status, reply, _ = self.connect(**details)
                self.assertEqual(status, 422)
                self.assertIn(words, reply["error"])
        self.assertEqual(self.connect(key="", model="other")[1]["model"], "other")  # same address keeps the key
        self.assertEqual(self.connect(key="", url=f"{self.agent.root}/v1/elsewhere")[0], 422)  # a new one never gets it
        self.assertNotIn(KEY, json.dumps(self.request("GET", "/api/people")[1]))
        for bad in ("", "ftp://x/v1", "https://user:pass@x/v1", "https://x/v1?key=1", "https://", "https://x:99999/v1"):
            with self.subTest(url=bad), self.assertRaises(LogError):
                agent_url(bad)

    def test_bad_messages_are_refused(self):
        for message in ({}, {"text": "  "}, {"text": 5}, {"text": "x" * 5000}, {"text": "x", "id": "a b"}, {"photo": "http://x/y.jpg"},
                        {"photo": "data:image/svg+xml;base64,AAAA"}, {"photo": "data:image/png;base64,!!"}):
            with self.subTest(message=str(message)[:40]):
                self.assertEqual(self.request("POST", "/api/chat", message)[0], 422)
        self.assertEqual(self.agent.requests, [])

    def test_a_restart_and_old_photos(self):
        self.say("pie", photo=PHOTO)
        with self.journal.write() as db:
            db.execute("INSERT INTO turns (person, id, text, state, created_at) VALUES (?, 'stuck-message', 'jam', 'waiting', ?)",
                       (self.sam, chat_module.utc_now()))
        chat = Chat(self.journal)
        self.assertIn("restarted", self.request("GET", "/api/chat/stuck-message")[1]["error"])
        chat.tidy()
        self.assertEqual(self.journal.rows("SELECT COUNT(*) FROM turns WHERE photo IS NOT NULL")[0][0], 1)
        with self.journal.write() as db:
            db.execute("UPDATE turns SET created_at = ? WHERE photo IS NOT NULL", (chat_module.ago(chat_module.KEEP_PHOTOS * 2),))
        chat.tidy()
        self.assertEqual(self.journal.rows("SELECT COUNT(*) FROM turns WHERE photo IS NOT NULL")[0][0], 0)
        self.assertEqual(self.journal.rows("SELECT COUNT(*) FROM turns")[0][0], 2)

    def test_chat_photo_is_served_only_to_its_owner_while_retained(self):
        turn = self.say("label", photo=PHOTO)
        url = f"{self.base}/api/chat/{turn['id']}/photo"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
            self.assertEqual(resp.read(), b"\xff\xd8 pretend photo")

        alex_id = self.access.add_person("Alex")["id"]
        alex_token = self.access.add_token(alex_id, "Phone", False)["token"]
        other_req = urllib.request.Request(url, headers={"Authorization": f"Bearer {alex_token}"})
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(other_req)
        self.assertEqual(err.exception.code, 404)

        with self.journal.write() as db:
            db.execute("UPDATE turns SET photo = NULL WHERE id = ?", (turn["id"],))
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req)
        self.assertEqual(err.exception.code, 404)

    def test_models_endpoint_lists_available_models_and_reuses_saved_key_for_same_url(self):
        status, reply, _ = self.request("POST", f"/api/people/{self.sam}/agent/models", {"url": f"{self.agent.root}/v1", "key": KEY})
        self.assertEqual((status, reply), (200, {"models": ["helper"]}))

        # Leaving the key empty reuses the stored key for the same URL, but not for a different URL.
        status, reply, _ = self.request("POST", f"/api/people/{self.sam}/agent/models", {"url": f"{self.agent.root}/v1/", "key": ""})
        self.assertEqual((status, reply), (200, {"models": ["helper"]}))
        status, reply, _ = self.request("POST", f"/api/people/{self.sam}/agent/models", {"url": f"{self.agent.root}/other", "key": ""})
        self.assertEqual(status, 422)
        self.assertIn("key", reply["error"])

        # Non-managing tokens cannot probe agent URLs.
        plain_token = self.access.add_token(self.sam, "Phone", False)["token"]
        self.assertEqual(self.request("POST", f"/api/people/{self.sam}/agent/models", {"url": f"{self.agent.root}/v1", "key": KEY}, token=plain_token)[0], 403)
