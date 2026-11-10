"""The Sumit Live console: a local web page for realtime (RT) sessions.

Set up channels on the page (input, transcription / translation / two-way, languages,
colors), press start: the console opens a LiveSession with those channels and streams the
audio; subtitles show on the stage and on the projector / OBS screen. Nothing is saved - the
page remembers its settings in the browser only.

    from sumit_sdk.api import APIClient
    from sumit_sdk.rt import Console
    Console(APIClient("api-sa.json", env="prod")).run()

Endpoints (used by the page, static/console.html):
    GET  /            the page
    GET  /devices     input devices, the test file, what this console offers (features)
    GET  /options     what the server offers per channel (engines, models)
    GET  /events      server-sent events: the session's events (see LiveSession)
    POST /start {channels}, /pause, /resume, /stop, /discard
"""
import json
import logging
import os
import queue
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .audio import list_devices
from .session import LiveSession, server_options, stream_factory

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "console.html")


class Console:
    """`api`: a logged-in APIClient - or pass `make_stream` (see session.stream_factory /
    local_stream_factory) instead. `test_file`: an audio file offered as an extra input, for
    testing without a microphone. `env`: a label shown on the page."""

    def __init__(self, api=None, port=8090, host="127.0.0.1", test_file=None, make_stream=None, env=None):
        if make_stream is None:
            if api is None:
                raise ValueError("pass an APIClient (api) or make_stream")
            make_stream = stream_factory(api)
        self.make_stream = make_stream
        self.host, self.port = host, port
        self.test_file = test_file
        self.env = env or getattr(api, "_env", None) or "local"
        self.session = None
        self.lock = threading.Lock()
        self.listeners = []  # one queue per open page
        self.listeners_lock = threading.Lock()
        self._options = None
        self._server = None

    @property
    def url(self):
        return f"http://localhost:{self.port}"

    # --- events to the pages ------------------------------------------------------------
    def publish(self, event):
        with self.listeners_lock:
            for q in self.listeners:
                q.put(event)

    # --- what the page asks for ---------------------------------------------------------
    def devices(self):
        return {"microphones": list_devices(), "env": self.env,
                "test_file": os.path.basename(self.test_file) if self.test_file else None,
                # what this console adds to the page: the bleed gate on interface inputs
                "features": {"amp_filter": True}}

    def options(self):
        """The server's per-channel choices - asked once, then cached."""
        with self.lock:
            if self._options is None:
                self._options = server_options(self.make_stream)
            return self._options

    def start(self, channels):
        with self.lock:
            self._stop_session()
            session = LiveSession(self.make_stream, channels, self.publish, test_file=self.test_file)
            try:
                session.start()
            except Exception:
                self.publish({"type": "status", "text": "stopped"})
                raise
            self.session = session

    def set_paused(self, paused):
        with self.lock:
            if self.session:
                self.session.set_paused(paused)

    def stop(self):
        with self.lock:
            self._stop_session()
        self.publish({"type": "status", "text": "stopped"})

    def _stop_session(self):
        session, self.session = self.session, None
        if session:
            session.stop()

    # --- the web server -----------------------------------------------------------------
    def run(self, open_browser=True):
        """Serves the console until Ctrl+C; opens the page in the browser."""
        self._server = ThreadingHTTPServer((self.host, self.port), _handler(self))
        print(f"Sumit Live console ({self.env}): {self.url}  (Ctrl+C to quit)")
        if open_browser:
            threading.Timer(0.5, webbrowser.open, (self.url,)).start()
        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
            self._server.server_close()


def _handler(console):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body, content_type="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                with open(PAGE, "rb") as fd:
                    self.reply(200, fd.read(), "text/html; charset=utf-8")
            elif path == "/devices":
                self.reply(200, console.devices())
            elif path == "/options":
                try:
                    self.reply(200, {"options": console.options()})
                except Exception as e:
                    self.reply(502, {"error": f"could not get the server's options: {e}"})
            elif path == "/events":
                self.events()
            else:
                self.reply(404, {"error": "not found"})

        def events(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = queue.Queue()
            with console.listeners_lock:
                console.listeners.append(q)
            try:
                while True:
                    try:
                        event = q.get(timeout=15)
                        self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with console.listeners_lock:
                    console.listeners.remove(q)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0) or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self.reply(400, {"error": "invalid JSON"})
            if self.path == "/start":
                try:
                    console.start(body.get("channels") or [])
                except Exception as e:
                    logging.warning(f"start failed: {e}")
                    return self.reply(400, {"error": str(e)})
                self.reply(200, {"ok": True})
            elif self.path in ("/pause", "/resume"):
                console.set_paused(self.path == "/pause")
                self.reply(200, {"ok": True})
            elif self.path == "/stop":
                console.stop()
                self.reply(200, {"ok": True, "recording": None})  # this console doesn't record
            elif self.path == "/discard":
                self.reply(200, {"ok": True})  # nothing is kept, nothing to discard
            else:
                self.reply(404, {"error": "not found"})

    return Handler
