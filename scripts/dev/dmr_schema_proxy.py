"""Schema-sanitizing proxy in front of Docker Model Runner (llama.cpp backend).

    python3 dmr_schema_proxy.py [LISTEN_PORT] [UPSTREAM_PORT]      (defaults 12436 -> 12434)

Why: llama.cpp builds a grammar from every tool's JSON schema and answers HTTP 400
("Pattern must start with '^' and end with '$'") when a schema carries a regex
`pattern` that is not anchored. n8n's Assistant sends such tools on every request, so
even "hello" fails. This proxy forwards everything unchanged except POST .../chat/completions,
where it deletes from tools[*].function.parameters and response_format.json_schema.schema:
  - `pattern` values that are not anchored (^...$)
  - minLength/maxLength/minItems/maxItems/minProperties/maxProperties above 1000 (llama.cpp turns
    them into regex repetitions and refuses more than 2000: "number of repetitions exceeds sane defaults",
    "Failed to initialize samplers: failed to parse grammar"; n8n's agent-builder tools use 65536)
Anchored patterns, small bounds and every other field are left alone.

The Anthropic API (POST .../v1/messages and .../v1/messages/count_tokens, used by claude-local) gets the same
cleaning on tools[*].input_schema and the same memory guard, with errors in Anthropic's shape. Nothing else in
those requests is changed: no max_tokens or chat_template_kwargs is added.

It also adds `max_tokens` (DEFAULT_MAX_TOKENS) to a chat request that sets neither max_tokens nor
max_completion_tokens: n8n's Assistant sets no cap, and on 2026-11-04 the 35B looped on "</parameter>" for
~23,000 tokens (about six minutes) until stopped by hand.

It also sets chat_template_kwargs.enable_thinking=false on requests that carry no chat_template_kwargs
(DISABLE_THINKING). Replaying a captured Assistant request against the 35B 8 times each: thinking ON gave no
tool call and no text in 3/8 (the model wrote its tool call inside the reasoning block, so llama.cpp returned
nothing and n8n reported "did not generate a final response"); thinking OFF gave a proper tool call 8/8, about
2x faster. Set DISABLE_THINKING = False to restore the model's default.

Capture mode (off by default): if the file ~/.local/share/dmr-schema-proxy.capture exists, every chat
request is saved in full, INCLUDING messages, to ~/Library/Logs/dmr-schema-proxy-capture/ (mode 600, newest
20 kept) so a failing request can be replayed. Delete the flag file and that folder when done.

Logs one JSON line per rewritten request to ~/Library/Logs/dmr-schema-proxy.log: time, path, model,
and which tool/schema path lost which key/value. Message content is never logged.
Also keeps the last chat request WITHOUT its messages or system prompt (tools, params as received, before rewriting) in
~/Library/Logs/dmr-schema-proxy-last-request.json so a failing tool set can be replayed.
Memory guard (2026-11-04): before a completions or messages request for a model that is NOT loaded yet, it asks
Odysseus's admission check (src/dmr_admission.py, installed under ~/.local/share/dmr-guard; same rules and
reserve as Odysseus's own guard): the model must fit in free memory (counting what unloading the others gives back), other models are
unloaded first so only one big model is resident, and a model that is mid-reply is waited for (up to 60 s),
never cut off. A request that cannot fit is answered with HTTP 503 and the reason instead of being forwarded,
so n8n's Assistant can no longer load the 35B next to the 8B and push the Mac into swap. A model that is
already loaded is forwarded untouched. If the guard is not installed or the check itself fails, requests are
forwarded as before. Switch it off by creating ~/.local/share/dmr-guard.off (delete the file to turn it on).
Decisions are logged as {"guard": ...} lines in the log below.
Binds 127.0.0.1 only.
"""
import http.client
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = int(sys.argv[1]) if len(sys.argv) > 1 else 12436
UP = int(sys.argv[2]) if len(sys.argv) > 2 else 12434
# A copy of three stdlib-only Odysseus modules (src/dmr_admission.py, ram_math.py, memory_guard.py),
# installed by Odysseus/scripts/dev/install_dmr_guard.sh. It is NOT read from ~/Documents: macOS blocks a
# launchd job from that folder until someone approves a privacy prompt, and this process froze on it.
GUARD_LIB = os.environ.get("DMR_GUARD_LIB", os.path.expanduser("~/.local/share/dmr-guard"))
GUARD_OFF_FLAG = os.path.expanduser("~/.local/share/dmr-guard.off")
MESSAGES_PATHS = ("/v1/messages", "/v1/messages/count_tokens")  # the Anthropic API
GUARDED_PATHS = ("/chat/completions", "/completions") + MESSAGES_PATHS
CONTENT_KEYS = ("messages", "system")  # conversation text: never written to the last-request file
try:
    sys.path.append(GUARD_LIB)  # appended, not inserted: nothing in there may shadow anything else
    from src import dmr_admission
except Exception:  # not installed, or it changed: run as a plain proxy
    dmr_admission = None
LOG = os.path.expanduser("~/Library/Logs/dmr-schema-proxy.log")
LAST = os.path.expanduser("~/Library/Logs/dmr-schema-proxy-last-request.json")
BOUND_KEYS = ("minLength", "maxLength", "minItems", "maxItems", "minProperties", "maxProperties")
MAX_BOUND = 1000
DEFAULT_MAX_TOKENS = 12288
DISABLE_THINKING = True
CAPTURE_FLAG = os.path.expanduser("~/.local/share/dmr-schema-proxy.capture")
CAPTURE_DIR = os.path.expanduser("~/Library/Logs/dmr-schema-proxy-capture")
CAPTURE_KEEP = 20
HOP = {"connection", "keep-alive", "transfer-encoding", "host", "upgrade", "proxy-connection"}


def log(entry):
    entry["t"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")


def anchored(p):
    return p.startswith("^") and p.endswith("$")


def strip_unsupported(node, where, removed):
    """Recursively delete what llama.cpp's grammar builder rejects. A *property named* "pattern" holds a dict, so it is kept."""
    if isinstance(node, dict):
        p = node.get("pattern")
        if isinstance(p, str) and not anchored(p):
            removed.append({"at": where, "key": "pattern", "value": p[:120]})
            del node["pattern"]
        for k in BOUND_KEYS:
            v = node.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v > MAX_BOUND:
                removed.append({"at": where, "key": k, "value": v})
                del node[k]
        for k, v in list(node.items()):
            strip_unsupported(v, f"{where}.{k}", removed)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            strip_unsupported(v, f"{where}[{i}]", removed)


def capture(j):
    """Opt-in: save the full request (with messages) for replay. Newest CAPTURE_KEEP files are kept."""
    if not os.path.exists(CAPTURE_FLAG):
        return
    try:
        os.makedirs(CAPTURE_DIR, mode=0o700, exist_ok=True)
        path = os.path.join(CAPTURE_DIR, time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}.json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(j, f)
        for old in sorted(os.listdir(CAPTURE_DIR))[:-CAPTURE_KEEP]:
            os.remove(os.path.join(CAPTURE_DIR, old))
    except Exception:
        pass


def sanitize(body, anthropic=False):
    """Return (body_bytes, notes). notes = {"model", "removed": [...], "max_tokens": injected or None, "thinking_off": bool}.
    The body is returned untouched when nothing was changed."""
    try:
        j = json.loads(body)
    except Exception:
        return body, {"model": None, "removed": [], "max_tokens": None, "thinking_off": False}
    capture(j)
    try:
        with open(LAST, "w") as f:
            json.dump({k: v for k, v in j.items() if k not in CONTENT_KEYS}, f)
    except Exception:
        pass
    removed = []
    for i, t in enumerate(j.get("tools") or []):
        tool = t if isinstance(t, dict) else {}
        fn, key = (tool, "input_schema") if anthropic else (tool.get("function") or {}, "parameters")
        strip_unsupported(fn.get(key), f"tool:{fn.get('name', i)}", removed)
    rf = j.get("response_format")
    if isinstance(rf, dict):
        strip_unsupported((rf.get("json_schema") or {}).get("schema"), "response_format", removed)
    injected = None
    if not anthropic and j.get("max_tokens") is None and j.get("max_completion_tokens") is None:
        j["max_tokens"] = injected = DEFAULT_MAX_TOKENS
    thinking_off = False
    if not anthropic and DISABLE_THINKING and "chat_template_kwargs" not in j:
        j["chat_template_kwargs"] = {"enable_thinking": False}
        thinking_off = True
    notes = {"model": j.get("model"), "removed": removed, "max_tokens": injected, "thinking_off": thinking_off}
    if not removed and injected is None and not thinking_off:
        return body, notes
    return json.dumps(j).encode(), notes


def guard_message(body):
    """Why this request must not be forwarded (its model cannot be loaded safely right now), else None."""
    if dmr_admission is None or os.path.exists(GUARD_OFF_FLAG):
        return None
    try:
        model = json.loads(body).get("model")
    except Exception:
        return None
    if not isinstance(model, str) or not model:
        return None
    message = dmr_admission.gate(model, f"http://127.0.0.1:{UP}")
    if message:
        log({"guard": "refused", "model": model, "reason": message[:300]})
    return message


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _read_body(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():  # trailers
                        pass
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _refuse(self, message, anthropic=False):
        error = {"message": message, "type": "insufficient_memory", "code": "insufficient_memory"}
        answer = {"type": "error", "error": {"type": "api_error", "message": message}} if anthropic else {"error": error}
        payload = json.dumps(answer).encode()
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Retry-After", "30")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def _go(self):
        body = self._read_body()
        route = self.path.split("?")[0]
        anthropic = route.endswith(MESSAGES_PATHS)
        if self.command == "POST" and (anthropic or route.endswith("/chat/completions")) and body:
            body, notes = sanitize(body, anthropic)
            if notes["removed"] or notes["max_tokens"] or notes["thinking_off"]:
                log({"path": self.path, **notes})
        if self.command == "POST" and route.endswith(GUARDED_PATHS) and body:
            reason = guard_message(body)
            if reason:
                self._refuse(reason, anthropic)
                return
        for attempt in range(2):
            try:
                conn = http.client.HTTPConnection("127.0.0.1", UP, timeout=900)
                hdrs = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != "content-length"}
                if body or self.command in ("POST", "PUT", "PATCH"):
                    hdrs["Content-Length"] = str(len(body))
                conn.request(self.command, self.path, body=body or None, headers=hdrs)
                r = conn.getresponse()
                if r.status == 500 and attempt == 0:
                    err_body = r.read()
                    if b"ggml_metal_library_init_from_source" in err_body or b"unable to load runner" in err_body:
                        log({"path": self.path, "retry": "runner_init_glitch", "error": err_body[:160].decode("utf-8", errors="replace")})
                        conn.close()
                        time.sleep(1.5)
                        continue
                    self.send_response(r.status)
                    for k, v in r.getheaders():
                        if k.lower() not in HOP:
                            self.send_header(k, v)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err_body)
                    self.wfile.flush()
                    return
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                return
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as e:
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                log({"path": self.path, "error": repr(e)})
                try:
                    self.send_error(502, str(e))
                except Exception:
                    pass
                return
            finally:
                self.close_connection = True

    do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = do_HEAD = _go

    def do_OPTIONS(self):
        self._go()


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")  # the guard's unloads go to the .out file
    print(f"memory guard: {'on' if dmr_admission else 'OFF (not installed in ' + GUARD_LIB + ')'}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", LISTEN), H).serve_forever()
