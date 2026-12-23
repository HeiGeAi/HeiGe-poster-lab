"""Count billable POSTs received by a local fixture."""
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from scripts import edit, gen

APIS = ((gen, gen.generate_batch), (edit, edit.edit_batch))


class SubmissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source = root / "source.png"
        Image.new("RGB", (4, 4)).save(source)
        self.output = root / "result.png"
        self.output.write_bytes(b"original")
        self.task = dict(input=str(source), prompt="poster", output=str(self.output))

    def test_server_receives_one_complete_post_even_when_the_response_is_lost(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                received.append(data)
                if mode == "disconnect":
                    self.close_connection = True
                    return
                self.send_response(mode)
                self.send_header("X-Request-Id", "fixture-id")
                self.end_headers()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/v1"
                for module, batch in APIS:
                    for mode in ("disconnect", 500, 502, 504):
                        received.clear()
                        with (self.subTest(api=module.__name__, mode=mode),
                              patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
                              patch.object(module.time, "sleep")):
                            result, = batch([self.task], "fixture", url, "fixture")
                            self.assertEqual(len(received), 1)
                            self.assertIn(b"poster", received[0])
                            self.assertFalse(result["success"])
                            self.assertTrue(result["outcome_unknown"])
                            self.assertIn("结果待确认", result["error"])
                            if mode != "disconnect":
                                self.assertEqual(result["request_id"], "fixture-id")
                            self.assertEqual(self.output.read_bytes(), b"original")
            finally:
                server.shutdown()
                worker.join()

    def test_only_pre_send_errors_and_explicit_refusals_retry(self):
        for module, batch in APIS:
            for first, attempts in ((httpx.ReadTimeout("read"), 1), (httpx.WriteTimeout("write"), 1),
                                    (httpx.ConnectTimeout("connect"), 2), (httpx.PoolTimeout("pool"), 2),
                                    (httpx.Response(429), 2), (httpx.Response(503), 2)):
                with (self.subTest(api=module.__name__, first=first),
                      patch.object(module.time, "sleep"),
                      patch.object(module, "_request_once",
                                   side_effect=[first, httpx.Response(400)]) as request):
                    result, = batch([self.task], "fixture", "https://example.test", "fixture")
                    self.assertEqual(request.call_count, attempts)
                    self.assertFalse(result["success"])
                    self.assertEqual(bool(result.get("outcome_unknown")), attempts == 1)
