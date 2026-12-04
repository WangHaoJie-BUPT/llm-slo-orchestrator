import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from bench_streaming import send_request, summarize


class StreamingHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/limited":
            self.send_response(429)
            self.send_header("X-LLM-Decision-Reason", "predicted-slo-violation")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-LLM-Endpoint", "gpu-1")
        self.send_header("X-LLM-Retry-Count", "1" if self.path == "/retried" else "0")
        self.end_headers()
        self.wfile.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
        self.wfile.write(b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
        if self.path == "/retried":
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"b"},"finish_reason":"stop"}]}\n\n')
            self.wfile.write(b'data: {"usage":{"completion_tokens":2}}\n\ndata: [DONE]\n\n')


class StreamingBenchTests(unittest.TestCase):
    def test_http_ok_with_missing_terminator_is_not_a_completion(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), StreamingHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                now = time.monotonic()
                row = {"priority": "batch-low", "at_s": 0, "prompt_tokens": 128, "max_tokens": 2, "messages": []}
                results = [send_request(urlsplit(f"http://127.0.0.1:{server.server_port}/{path}"), "model", False,
                                        2, row, path, now, now) for path in ("incomplete", "limited", "retried")]
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual([(result["status"], result["outcome"]) for result in results],
                         [(200, "incomplete_stream"), (429, "http_429"), (200, "complete")])
        summary = summarize(results, 10, 2000, 2000)
        self.assertEqual(summary["on_slo"], 1)
        self.assertEqual(summary["slo_attainment"], 1 / 3)
        self.assertEqual(summary["goodput_rps"], 0.1)
        self.assertEqual(summary["retry_successes"], 1)
        self.assertEqual(summary["admission_reasons"], {"predicted-slo-violation": 1})
