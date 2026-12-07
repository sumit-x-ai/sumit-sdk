"""Realtime (RT) transcription and translation over the stream websocket.

Same login, token and server as StreamSTT, but a stateful session: the server keeps one live
model session per channel (gen5, or the Sumit model), so results arrive continuously instead
of one reply per audio chunk. For audio inputs, a ready session and the console page, see
sumit_sdk.rt.

Protocol (handled by StreamRT):
    client -> {"token", "type": "rt"}
    server -> {"type": "rt_settings_request", "engines", "options", "defaults", "max_channels"}
    client -> {"token", "type": "rt_settings", "channels": [{id, engine, lang, translate, ...}]}
    server -> {"type": "rt_ready", "channels": [...]}  |  {"type": "rt_error", "error"}
    client -> {"token", "id", "data", "channel"}          # audio: 16 kHz mono int16 PCM, base64
    server -> {"type": "rt_result", ...} / {"type": "rt_error", "channel", "error"}
    server -> {"type": "rt_formatted", "channel", "seq", "formatted"}   # with format "proofread"
    client -> {"token", "type": "rt_end"}                 # on close, if "rt_end" is in features
    server -> {"type": "rt_result", ...} (the pending text), then {"type": "rt_ended"}

Example:
    api = APIClient(cred_path, env)
    rt = StreamRT(api, on_result=print)
    rt.connect([{"id": "hall", "engine": "gen5", "lang": "he-IL", "translate": "uni", "target_lang": "en"}])
    rt.send_audio(pcm_bytes, channel="hall")    # repeatedly, ~0.5 s chunks
    rt.close()
"""
import base64
import json
import logging
import threading
import time
from typing import Callable, List, Optional

import numpy as np

from sumit_sdk.stream_stt import StreamSTT


class RTError(Exception):
    """The server refused the realtime session or its settings."""


class StreamRT(StreamSTT):
    """A realtime session on the stream server.

    Channel settings (`connect` / `configure`), all optional except `id`:
        id                  the channel name - audio and results carry it
        engine              "gen5" | "sumit" (the server's `engines`; default: the first)
        lang                spoken language, e.g. "he-IL" (gen5: None = detect; sumit: Hebrew only)
        translate           "off" | "uni" (lang -> target_lang) | "bi" (two-way, gen5 only)
        target_lang         the translation language, when translate is on
        transcription_mode  gen5: "VERBATIM" (fast, word by word) | "SMART" (cleaner, a bit slower)
        uni_translation     gen5 one-way: "text" (transcribe + text model) | "live" (live-translate model)
        transcribe_model / live_translate_model / text_model   gen5 models, from the server's options
        min_segment_sec     sumit: shortest segment sent to the model, from options["sumit_min_segment_sec"]
                            (e.g. 2 or 4 - longer is more accurate, a bit later on screen)
        format              "off" | "proofread" (הגהה): every result's transcript, proofread to the
                            courts' writing style (digits, dates, ש"ח, exhibits ת/1, abbreviations),
                            follows it in an "rt_formatted" message. Hebrew only. Offered only if the
                            server lists it in options["format"] (a server that doesn't know it
                            ignores the setting)
    What each engine accepts is in `server_options` after `open()` / `connect()`.

    Results (`on_result`) are the server's messages as is:
        {"type": "rt_result", "channel", "seq", "transcript": [{"segment": text}],
         "translation": {"text", "lang"} | None, "lang", "latency_ms", "replace": [seq, ...]?}
        {"type": "rt_formatted", "channel", "seq", "formatted": {"text", "format"}}
    `rt_formatted` (format "proofread" only) - the proofread transcript of the rt_result with that
    seq, sent after it (the transcript never waits for it); none when proofreading failed. One
    for a result a later `replace` already dropped can be ignored. Its text may hold new lines
    ("\n", also at its start or end): a dictated new paragraph, a section ("3. ..."), a sentence
    of a decision the judge dictates. A line wrapped in ** is bold - always a whole line: a
    decision's title ("**החלטה**") and, when the decision is over, the court's closing line
    ("**ניתנה והודעה היום י"ט כסלו תשפ"ז, 29/11/2026 במעמד הנוכחים.**").
    `replace` (gen5) - this result is a corrected version of the earlier results with those
    seqs: show it instead of them. seq is unique per channel for the connection - it starts
    over after a reconnect.

    Errors of a running channel go to `on_error` ({"type": "rt_error", "channel", "error"});
    the server retries that channel by itself when audio keeps coming.

    With `auto_reconnect` a dropped connection is reopened (new token, same channels) in the
    background; audio sent meanwhile is dropped (`send_audio` returns False). `on_status`
    gets "connected" / "reconnecting" / "closed".
    """
    _HANDSHAKE_TIMEOUT = 15
    # close(): the longest wait for the server to emit the pending text (a Sumit segment
    # still being transcribed, gen5's last sentence)
    _END_TIMEOUT = 20
    _RECONNECT_DELAYS = (1, 2, 4, 8, 10)

    def __init__(self, api_instance, on_result: Callable[[dict], None],
                 on_error: Optional[Callable[[dict], None]] = None,
                 on_status: Optional[Callable[[str], None]] = None,
                 stream_url=None, auto_reconnect=True, ignore_ssl=False) -> None:
        # no stall monitor: realtime results do not answer audio chunks one by one (and the
        # Sumit engine sends nothing during silence)
        super().__init__(api_instance, self._dispatch, stream_url=stream_url, monitor_process=False)
        self.on_result = on_result
        self.on_error = on_error
        self.on_status = on_status
        self.auto_reconnect = auto_reconnect
        self.ignore_ssl = ignore_ssl
        self.server_options = None  # the server's rt_settings_request: engines, options, defaults
        self.channels = None  # the settings last accepted by the server (rt_ready)
        self._settings = None  # the settings last requested
        self._ready = False
        self._closing = False
        self._msg_id = 0
        self._lock = threading.Lock()
        self._expect_types = ()
        self._reply = None
        self._reply_event = threading.Event()
        self._reconnect_thread = None
        self._reconnecting = False

    # --- session ------------------------------------------------------------------------
    def open(self, timeout: float = _HANDSHAKE_TIMEOUT) -> dict:
        """Connect and start the realtime handshake; returns the server's options (engines,
        options, defaults, max_channels). Then call `configure`."""
        self._closing = False
        return self._open(timeout)

    def _open(self, timeout):
        # also used by the reconnect thread - which must never undo a close() (_closing)
        ret = self.start(reconnect=True)
        if ret.get("status_code") != 0:
            raise RTError(f"failed to get a stream token: {ret}")
        self.listen(self.ignore_ssl, self._on_ws_error, self._on_ws_close)
        if not (self.ws and self.ws.sock and self.ws.sock.connected):
            raise RTError(f"could not connect to {self.url}")
        reply = self._request({"type": "rt"}, ("rt_settings_request", "rt_error"), timeout)
        if reply.get("type") == "rt_error":
            raise RTError(reply.get("error"))
        self.server_options = reply
        return reply

    def configure(self, channels: List[dict], timeout: float = _HANDSHAKE_TIMEOUT) -> List[dict]:
        """Set (or change) the channels. Only channels whose settings changed are restarted.
        Returns the channels as the server accepted them; raises RTError on bad settings."""
        reply = self._request({"type": "rt_settings", "channels": channels}, ("rt_ready", "rt_error"), timeout)
        if reply.get("type") == "rt_error":
            raise RTError(reply.get("error"))
        if self._closing:
            raise RTError("the session was closed")  # close() while a reconnect was configuring
        self._settings = channels
        self.channels = reply.get("channels")
        self._ready = True
        self._status("connected")
        return self.channels

    def connect(self, channels: List[dict], timeout: float = _HANDSHAKE_TIMEOUT) -> List[dict]:
        """`open` + `configure`."""
        self.open(timeout)
        try:
            return self.configure(channels, timeout)
        except Exception:
            self.close()
            raise

    def close(self, timeout: float = _END_TIMEOUT) -> None:
        """End the session. The text still pending on the server (the last words) is
        delivered to on_result first - this waits for it, up to `timeout` seconds (only on
        servers that support it: "rt_end" in server_options["features"])."""
        was_ready = self.connected
        self._closing = True
        self._ready = False
        if was_ready and "rt_end" in ((self.server_options or {}).get("features") or ()):
            try:
                self._request({"type": "rt_end"}, ("rt_ended",), timeout)
            except Exception as e:
                logging.warning(f"the server did not confirm the end of the session: {e}")
        try:
            self.stop_listening()
        except Exception:
            logging.debug("error closing the stream connection", exc_info=True)
        self._status("closed")

    @property
    def connected(self) -> bool:
        return self._ready and bool(self.ws and self.ws.sock and self.ws.sock.connected)

    # --- audio --------------------------------------------------------------------------
    def send_audio(self, audio, channel: Optional[str] = None) -> bool:
        """Send a chunk of 16 kHz mono audio: int16 PCM bytes, or a numpy array (int16, or
        float in [-1, 1]). ~0.5 s chunks are a good size. `channel` defaults to the first one.
        Returns False when not connected (e.g. while reconnecting) - the chunk is dropped."""
        if not self.connected:
            return False
        if isinstance(audio, np.ndarray):
            if audio.dtype != np.int16:
                audio = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
            audio = audio.tobytes()
        with self._lock:
            self._msg_id += 1
            msg = {"token": self.session_token, "id": str(self._msg_id), "data": base64.b64encode(audio).decode()}
        if channel is not None:
            msg["channel"] = str(channel)
        try:
            self.ws.send(json.dumps(msg))
            return True
        except Exception as e:
            logging.warning(f"failed to send audio: {e}")
            return False

    def stream_file(self, audio_path: str, channel: Optional[str] = None, chunk_sec: float = 0.5,
                    realtime: bool = True) -> None:
        """Send an audio file (any format librosa reads) as a live stream, in chunks -
        `realtime` paces it like a microphone (the realtime engines expect that)."""
        audio = self._load_audio(audio_path)
        step = int(self._SR * chunk_sec)
        start = time.monotonic()
        for i, offset in enumerate(range(0, len(audio), step)):
            self.send_audio(audio[offset:offset + step], channel)
            if realtime:
                time.sleep(max(0.0, start + (i + 1) * chunk_sec - time.monotonic()))

    @classmethod
    def _load_audio(cls, audio_path):
        import librosa
        audio, _ = librosa.load(audio_path, sr=cls._SR, mono=True)
        return (np.clip(audio, -1, 1) * 32767).astype(np.int16)

    # --- incoming -----------------------------------------------------------------------
    def _request(self, msg, expect, timeout):
        self._reply, self._expect_types = None, expect
        self._reply_event.clear()
        self.ws.send(json.dumps(dict(msg, token=self.session_token)))
        if not self._reply_event.wait(timeout):
            raise RTError("no answer from the stream server (is realtime available there?)")
        if self._reply is None:  # _on_ws_close woke us up
            raise RTError("the stream server closed the connection")
        return self._reply

    def _dispatch(self, msg: dict) -> None:
        msg_type = msg.get("type")
        # handshake replies (a channel's rt_error is not one - it goes to on_error)
        if msg_type in self._expect_types and not (msg_type == "rt_error" and "channel" in msg):
            self._expect_types = ()
            self._reply = msg
            self._reply_event.set()
        elif msg_type in ("rt_result", "rt_formatted"):
            self._call(self.on_result, msg)
        elif msg_type == "rt_error":
            if self.on_error:
                self._call(self.on_error, msg)
            else:
                logging.warning(f"realtime error: {msg.get('channel')}: {msg.get('error')}")

    @staticmethod
    def _call(callback, arg):
        try:
            callback(arg)
        except Exception:
            logging.error("error in a StreamRT callback", exc_info=True)

    def _status(self, status):
        if self.on_status:
            self._call(self.on_status, status)

    def _on_ws_error(self, ws, error):
        logging.warning(f"stream connection error: {error}")
        self._listen_event.set()  # never leave listen() waiting for a connection that failed

    def _on_ws_close(self, ws, code, reason):
        self._listen_event.set()
        self._reply_event.set()  # an open handshake fails at once
        was_ready, self._ready = self._ready, False
        if self._closing or self._reconnecting or ws is not self.ws:
            return  # closed by us, or a failed reconnect attempt (the loop retries)
        logging.warning(f"stream connection closed: {code} {reason}")
        if was_ready and self.auto_reconnect and self._settings:
            self._status("reconnecting")
            self._reconnect_thread = threading.Thread(target=self._reconnect_loop, daemon=True)
            self._reconnect_thread.start()
        else:
            self._status("closed")

    def _reconnect_loop(self):
        self._reconnecting = True
        try:
            self._reconnect_attempts()
        finally:
            self._reconnecting = False

    def _reconnect_attempts(self):
        attempt = 0
        while not self._closing:
            delay = self._RECONNECT_DELAYS[min(attempt, len(self._RECONNECT_DELAYS) - 1)]
            time.sleep(delay)
            if self._closing:
                return
            attempt += 1
            try:
                old_ws, self.ws = self.ws, None
                if old_ws:
                    old_ws.close()
                self._open(self._HANDSHAKE_TIMEOUT)
                self.configure(self._settings)
                logging.info("stream connection restored")
                return
            except Exception as e:
                if self._closing:
                    # close() came while this attempt ran - it may have missed the new connection
                    try:
                        self.stop_listening()
                    except Exception:
                        pass
                    return
                logging.warning(f"reconnect attempt {attempt} failed: {e}")
