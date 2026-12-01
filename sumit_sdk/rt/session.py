"""A live session (Start..Stop): a StreamRT session on the stream server, fed by the channels'
audio inputs, with pause. Results, errors, status and input levels are reported as events
(dicts) to a `publish` callback - the console page's events, usable by any UI.

    session = LiveSession(stream_factory(api), channels, publish=print)
    session.start()
    ...
    session.set_paused(True)
    session.stop()
"""
import json
import logging
import threading
import urllib.request

from sumit_sdk.stream_rt import StreamRT

from .audio import DeviceCapture, FileCapture, input_level, parse_device

# what a channel may send to the server (a page channel's other fields are for the page)
SERVER_FIELDS = ("engine", "lang", "translate", "target_lang", "transcription_mode", "uni_translation",
                 "transcribe_model", "live_translate_model", "text_model", "min_segment_sec", "format")


def stream_factory(api, **stream_kwargs):
    """A factory for StreamRT sessions of an APIClient: factory(on_result, on_error,
    on_status) -> StreamRT."""
    def make(on_result, on_error, on_status):
        return StreamRT(api, on_result, on_error, on_status, **stream_kwargs)
    return make


class LocalStreamRT(StreamRT):
    """Development only - a local stream server stack: the token comes from its token
    endpoint, no login."""

    def __init__(self, token_url, *args, stream_url=None, **kwargs):
        self.token_url = token_url
        # StreamSTT always sets stream_url (to the prod server when none is given) - keep the
        # caller's own, so that without one the token endpoint's ws_url is used
        self.local_ws_url = stream_url
        super().__init__(*args, stream_url=stream_url, **kwargs)

    def start(self, reconnect=False):
        req = urllib.request.Request(self.token_url, method="POST")
        data = json.load(urllib.request.urlopen(req, timeout=10))
        self.session_token, self.url = data["token"], self.local_ws_url or data["ws_url"]
        return {"status_code": 0}


def local_stream_factory(token_url, ws_url=None):
    """Like stream_factory, for a local stream server stack (development only)."""
    from sumit_sdk.api import APIClient

    def make(on_result, on_error, on_status):
        api = APIClient.__new__(APIClient)  # no login - the local stack hands out tokens
        api._env = "prod"
        return LocalStreamRT(token_url, api, on_result, on_error, on_status, stream_url=ws_url)
    return make


def server_settings(ch):
    """A channel as the page / caller holds it -> the settings the server takes."""
    out = {"id": str(ch["id"])}
    for key in SERVER_FIELDS:
        if ch.get(key) not in (None, ""):
            out[key] = ch[key]
    if (out.get("translate") or "off") == "off":
        out.pop("target_lang", None)
    return out


def server_options(make_stream):
    """What the server offers per channel: {"engine": [...], "translate": [...], models...}
    (the first item of each list is the default). A short RT handshake - no model session is
    opened."""
    rt = make_stream(lambda msg: None, None, None)
    rt.auto_reconnect = False
    try:
        got = rt.open()
    finally:
        rt.close()
    return dict(got["options"], engine=got.get("engines") or [])


class LiveSession:
    """channels: [{id, source: "mic" | "file", device: "name" | "name#k", file, amp_filter,
    + the server settings (SERVER_FIELDS)}]. A "file" channel plays `file`, else `test_file`.

    Events sent to `publish`:
        {"type": "status", "text": "connecting..." | "live" | "reconnecting"}
        {"type": "result", "gen", "channel", "seq", "replace", "lang", "text", "translation",
         "translation_lang", "latency_ms"}     - gen: connection number (seq restarts with it)
        {"type": "formatted", "gen", "channel", "seq", "text"}
                                               - the proofread text of result `seq` (format
                                                 "proofread"), after that result
        {"type": "level", "value": 0..1}       - input level, for a meter
        {"type": "error" | "info", "text"}
    """

    def __init__(self, make_stream, channels, publish, test_file=None):
        if not channels:
            raise ValueError("add at least one channel")
        self.channels = channels
        self.publish = publish
        self.test_file = test_file
        self.captures = []
        self.gen = 0  # connection number - the server's seq numbers restart with every connection
        self.paused = False
        self.stopped = threading.Event()
        self.rt = make_stream(self._on_result, self._on_error, self._on_status)

    # --- lifecycle ----------------------------------------------------------------------
    def start(self):
        """Connects (raises with the server's reason) and starts the audio inputs."""
        self.publish({"type": "status", "text": "connecting..."})
        self.rt.connect([server_settings(ch) for ch in self.channels])
        try:
            self._start_audio()
        except Exception:
            self.stop()
            raise

    def set_paused(self, paused):
        """Paused: the inputs keep running, but no audio is sent (the session stays open)."""
        self.paused = bool(paused)

    def stop(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        for capture in self.captures:
            try:
                capture.stop()
            except Exception:
                logging.error("failed to stop an audio input", exc_info=True)
        self.rt.close()  # the server flushes pending text first

    # --- audio --------------------------------------------------------------------------
    def _start_audio(self):
        # one capture per device - several channels may share it, each on one of its inputs
        devices = {}
        for ch in self.channels:
            if ch.get("source") == "file":
                path = ch.get("file") or self.test_file
                if not path:
                    raise ValueError("no test file is configured")
                end = (lambda cid: lambda: self.publish({"type": "info", "text": f"[{cid}] end of file"}))(ch["id"])
                capture = FileCapture(path, self._audio_handler({1: [ch["id"]]}), on_end=end)
                capture.start()
                self.captures.append(capture)
            else:
                name, k = parse_device(ch.get("device"))
                inputs = devices.setdefault(name, {})
                gate, ids = inputs.get(k, (False, []))
                inputs[k] = (gate or bool(ch.get("amp_filter")), ids + [ch["id"]])
        for name, inputs in devices.items():
            capture = DeviceCapture(name, {k: gate for k, (gate, _) in inputs.items()},
                                    self._audio_handler({k: ids for k, (_, ids) in inputs.items()}))
            capture.start()
            self.captures.append(capture)

    def _audio_handler(self, route):
        """on_audio(k, pcm) for a capture: send input k to its channels, show the level."""
        def on_audio(k, pcm):
            if self.stopped.is_set() or self.paused:
                return
            for channel_id in route.get(k, ()):
                self.rt.send_audio(pcm, channel=channel_id)  # False while reconnecting - dropped
            self.publish({"type": "level", "value": input_level(pcm)})
        return on_audio

    # --- from the server ----------------------------------------------------------------
    def _on_status(self, status):
        if self.stopped.is_set():
            return
        if status == "connected":
            self.gen += 1
            self.publish({"type": "status", "text": "live"})
            if self.gen > 1:
                self.publish({"type": "info", "text": "reconnected"})
        elif status == "reconnecting":
            self.publish({"type": "status", "text": "reconnecting"})
            self.publish({"type": "error", "text": "החיבור לשרת נותק - מתחבר מחדש"})

    def _on_error(self, msg):
        channel = msg.get("channel")
        self.publish({"type": "error", "text": f"[{channel}] {msg.get('error')}" if channel else msg.get("error")})

    def _on_result(self, msg):
        if msg.get("type") == "rt_formatted":
            self.publish({"type": "formatted", "gen": self.gen, "channel": msg["channel"], "seq": msg["seq"],
                          "text": (msg.get("formatted") or {}).get("text")})
            return
        translation = msg.get("translation") or {}
        self.publish({"type": "result", "gen": self.gen, "channel": msg["channel"], "seq": msg["seq"],
                      "replace": msg.get("replace", []), "lang": msg.get("lang"),
                      "text": msg["transcript"][0]["segment"] if msg.get("transcript") else "",
                      "translation": translation.get("text"), "translation_lang": translation.get("lang"),
                      "latency_ms": msg.get("latency_ms")})
