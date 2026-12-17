"""The 🔄 Ollama models list: a small fake Ollama server, no real models."""
import ast
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import unittest
import urllib.error
import urllib.request


source = Path(__file__).resolve().parents[1] / "llm_providers.py"
tree = ast.parse(source.read_text(encoding="utf-8"))
wanted = {"_ollama_chat_url", "_ollama_api_url", "_ollama_get_json", "ollama_models"}
functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
scope = {"json": json, "urllib": urllib}
exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"), scope)
ollama_models = scope["ollama_models"]
ollama_api_url = scope["_ollama_api_url"]

TAGS = {"models": [
    {"name": "qwen4-abliterated:8b", "model": "qwen4-abliterated:8b", "size": 5_200_000_000},
    {"name": "Qwen4:8b", "model": "Qwen4:8b", "size": 5_100_000_000},
    {"name": "llama3.2:3b", "model": "llama3.2:3b", "size": 2_000_000_000},
]}
CAPS = {"Qwen4:8b": ["completion", "vision"], "qwen4-abliterated:8b": ["completion", "vision", "thinking"],
        "llama3.2:3b": ["completion", "tools"]}


class FakeOllama(BaseHTTPRequestHandler):
    capabilities = True  # False: an older server whose /api/show says nothing about them
    seen_auth = []

    def log_message(self, *args):
        pass

    def _send(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        FakeOllama.seen_auth.append(self.headers.get("Authorization"))
        self._send(TAGS) if self.path == "/api/tags" else self._send({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        model = json.loads(self.rfile.read(length) or b"{}").get("model")
        if self.path != "/api/show":
            return self._send({"error": "not found"}, 404)
        info = {"details": {"family": "x"}}
        if FakeOllama.capabilities:
            info["capabilities"] = CAPS.get(model, [])
        self._send(info)


class OllamaModelsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeOllama.capabilities = True
        FakeOllama.seen_auth.clear()

    def test_lists_installed_models_sorted_with_vision(self):
        models = ollama_models(self.url)
        self.assertEqual([m["name"] for m in models], ["llama3.2:3b", "qwen4-abliterated:8b", "Qwen4:8b"])
        vision = {m["name"]: m["vision"] for m in models}
        self.assertEqual(vision, {"llama3.2:3b": False, "Qwen4:8b": True, "qwen4-abliterated:8b": True})
        self.assertEqual(models[2]["size"], 5_100_000_000)

    def test_every_server_url_form_the_node_accepts(self):
        for url in (self.url, self.url + "/", self.url + "/api", self.url + "/api/chat"):
            with self.subTest(url=url):
                self.assertEqual(len(ollama_models(url)), 3)
        self.assertEqual(ollama_api_url("http://host:11434/api/chat", "tags"), "http://host:11434/api/tags")

    def test_older_server_without_capabilities_still_lists(self):
        FakeOllama.capabilities = False
        models = ollama_models(self.url)
        self.assertEqual(len(models), 3)
        self.assertTrue(all(m["vision"] is None for m in models))  # unknown, not "no"

    def test_api_key_goes_as_bearer_and_only_when_set(self):
        ollama_models(self.url, api_key="  secret  ")
        self.assertEqual(FakeOllama.seen_auth[-1], "Bearer secret")
        ollama_models(self.url)
        self.assertIsNone(FakeOllama.seen_auth[-1])

    def test_unreachable_server_gives_a_short_reason(self):
        with self.assertRaises(RuntimeError) as caught:
            ollama_models("http://127.0.0.1:9", timeout=2)
        self.assertIn("not reachable", str(caught.exception))
        for bad in ("", "file:///etc/passwd", "ftp://host"):
            with self.subTest(bad=bad), self.assertRaises((RuntimeError, ValueError)):
                ollama_models(bad)


if __name__ == "__main__":
    unittest.main()
