"""A model server that answers a task's turns from a fixed script: no model, no key."""
import json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 2.2 s is a normal answer time; the box on the page changes every 0.4 s, so the click is stale by then.
TURNS = [[2.2, "click 512 300"], ['type "Prices look fine"', "wait 400"], ['done "Typed the note."']]
turn = 0


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        b = json.dumps({"object": "list", "data": [{"id": "scripted", "object": "model"}]}).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        global turn
        self.rfile.read(int(self.headers["content-length"]))
        lines = TURNS[min(turn, len(TURNS) - 1)]; turn += 1
        print(turn, lines, flush=True)
        self.send_response(200); self.send_header("content-type", "text/event-stream"); self.end_headers()
        for ln in lines:
            if not isinstance(ln, str): time.sleep(ln); continue
            self.wfile.write(("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "model": "scripted", "choices": [{"index": 0, "delta": {"role": "assistant", "content": ln + "\n"}, "finish_reason": None}]}) + "\n\n").encode())
        self.wfile.write(("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}) + "\n\ndata: [DONE]\n\n").encode())


ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
