"""Realtime (RT) transcription and translation over the stream websocket.

Same login, token and server as StreamSTT, but a stateful session: the server keeps one live
model session per channel (gen5, or the Sumit model), so results arrive continuously instead
of one reply per audio chunk. See samples/stream_rt.py.

Protocol (handled by StreamRT):
    client -> {"token", "type": "rt", "channels": [{id, engine, lang, translate, ...}]}
    server -> {"type": "rt_ready", "channels": [...]}  |  {"type": "rt_error", "error"}
  or, to get the server's options first (open() + configure(); also older servers):
    client -> {"token", "type": "rt"}
    server -> {"type": "rt_settings_request", "engines", "options", "defaults", "max_channels"}
    client -> {"token", "type": "rt_settings", "channels": [...]}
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
import queue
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
        voice_commands      "off" | "on": the operator edits the channel's text by voice -
                            "סאמיט" and then מחק מילה / מחק משפט / מחק שורה / בטל. The command is not
                            written; the edit comes as an rt_result with "replace" (the results it
                            changed). Offered only if the server lists it in options["voice_commands"], for the
                            engines in options["voice_commands_engines"] (missing: sumit only) -
                            not with the live-translate model
    What each engine accepts is in `server_options` after `open()` (a short connection, e.g. to
    build menus) - `connect()` starts the session in one message, without asking for them.

    Results (`on_result`) are the server's messages as is:
        {"type": "rt_result", "channel", "seq", "transcript": [{"segment": text}],
         "translation": {"text", "lang"} | None, "lang", "latency_ms", "replace": [seq, ...]?}
        {"type": "rt_formatted", "channel", "seq", "formatted": {"text", "format"}, "replace": [seq, ...]?}
    `rt_formatted` (format "proofread" only) - the proofread transcript of the rt_result with that
    seq, sent after it (the transcript never waits for it); none when proofreading failed. One
    for a result a later `replace` already dropped can be ignored. Another rt_formatted for a seq
    already proofread is a correction - it replaces that seq's text (e.g. a decision's title,
    "**החלטה**" -> "**פסק דין**", once the decision turns out to end the case).
    `replace` (rt_formatted) - a decision being dictated is proofread whole: this text (the decision
    so far, and the words said just before it) is shown instead of the proofread texts of the
    results with those seqs - clear theirs. It comes again, longer, with every new result of the
    decision, until it is over. Its text may hold new lines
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
    gets "connected" / "reconnecting" / "closed". A network that went silent (no error) is found
    by ping within ~50 s, or within ~10 s while audio is being sent (a send that does not go
    through); it keeps retrying until `close()`.

    `send_audio` never blocks: chunks are sent by a background thread. When the network can't
    keep up (~20 s of audio waiting) new chunks are dropped and `send_audio` returns False.
    """
    _HANDSHAKE_TIMEOUT = 15
    # close(): the longest wait for the server to emit the pending text (a Sumit segment
    # still being transcribed, gen5's last sentence)
    _END_TIMEOUT = 20
    _RECONNECT_DELAYS = (1, 2, 4, 8, 10)
    # a network that went silent (no error, no close - e.g. wifi lost) is found by ping: no pong
    # within _PING_TIMEOUT drops the connection, and auto_reconnect reopens it. Generous: a busy
    # server may answer late - a false drop loses audio and the server's session state
    _PING_INTERVAL = 30
    _PING_TIMEOUT = 20
    # audio waiting for the sender thread (~20 s of 0.5 s chunks) - beyond it chunks are dropped
    _SEND_QUEUE_CHUNKS = 40
    # a send that has not gone through in this long means the network stalled (the server stopped
    # reading, wifi lost): the connection is aborted - and auto_reconnect reopens it
    _SEND_STALL_TIMEOUT = 10
    # close(): the longest wait for the queued audio to go out before the session is ended
    _DRAIN_TIMEOUT = 5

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
        self._one_step = False  # the server answered the one-step handshake (so it has rt_end)
        self._closing = False
        self._msg_id = 0
        self._lock = threading.Lock()
        self._expect_types = ()
        self._reply = None
        self._reply_event = threading.Event()
        self._reconnect_thread = None
        self._reconnecting = False
        self._reconnecting_lock = threading.Lock()  # one reconnect loop at a time, no drop missed
        # audio is sent by _sender (send_audio never blocks on the network); _watchdog aborts a
        # connection whose send is stuck - _sending: thread id -> (ws, when its send started)
        self._send_queue = queue.Queue(maxsize=self._SEND_QUEUE_CHUNKS)
        self._sending = {}
        self._workers_lock = threading.Lock()
        self._sender_thread = None
        self._watchdog_thread = None
        self._dropping = False
        self._failed_ws = None  # the connection a send failed on (logged once)

    # --- session ------------------------------------------------------------------------
    def open(self, timeout: float = _HANDSHAKE_TIMEOUT) -> dict:
        """Connect and ask the server what it offers; returns its options (engines, options,
        defaults, max_channels). Then call `configure` - or `close`, to only read the options.
        To start a session with known settings, `connect` does it in one step."""
        self._closing = False
        return self._open(timeout)

    def _open(self, timeout):
        self._open_socket(timeout)
        reply = self._request({"type": "rt"}, ("rt_settings_request", "rt_error"), timeout)
        if reply.get("type") == "rt_error":
            raise RTError(reply.get("error"))
        self.server_options = reply
        self._one_step = False
        return reply

    def _open_socket(self, timeout):
        # also used by the reconnect thread - which must never undo a close() (_closing)
        ret = self.start(reconnect=True)
        if ret.get("status_code") != 0:
            raise RTError(f"failed to get a stream token: {ret}")
        self.listen(self.ignore_ssl, self._on_ws_error, self._on_ws_close, timeout=timeout,
                    ping_interval=self._PING_INTERVAL, ping_timeout=self._PING_TIMEOUT)
        if not (self.ws and self.ws.sock and self.ws.sock.connected):
            raise RTError(f"could not connect to {self.url}")
        self._start_workers()

    def configure(self, channels: List[dict], timeout: float = _HANDSHAKE_TIMEOUT) -> List[dict]:
        """Set (or change) the channels. Only channels whose settings changed are restarted.
        Returns the channels as the server accepted them; raises RTError on bad settings."""
        reply = self._request({"type": "rt_settings", "channels": channels}, ("rt_ready", "rt_error"), timeout)
        return self._accepted(channels, reply)

    def _accepted(self, channels, reply):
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
        """Connect and start the session with these channels, in one message:
        {"type": "rt", "channels"} -> rt_ready (returns the channels as the server accepted
        them) | rt_error (raises RTError). A server without the one-step handshake answers
        rt_settings_request instead - then the channels follow in rt_settings."""
        self._closing = False
        self._open_socket(timeout)
        try:
            return self._start_session(channels, timeout)
        except Exception:
            self.close()
            raise

    def _start_session(self, channels, timeout):
        reply = self._request({"type": "rt", "channels": channels},
                              ("rt_ready", "rt_error", "rt_settings_request"), timeout)
        if reply.get("type") == "rt_settings_request":  # an older server: the two-step handshake
            self.server_options = reply
            self._one_step = False
            return self.configure(channels, timeout)
        # a server with the one-step handshake (newer than rt_end - it has it)
        self._one_step = reply.get("type") == "rt_ready"
        return self._accepted(channels, reply)

    def close(self, timeout: float = _END_TIMEOUT) -> None:
        """End the session. The text still pending on the server (the last words) is
        delivered to on_result first - this waits for it, up to `timeout` seconds (only on
        servers that support it: "rt_end" in server_options["features"], or a server that
        took the one-step handshake)."""
        was_ready = self.connected
        self._closing = True
        self._ready = False
        if was_ready and not self._drain(self._DRAIN_TIMEOUT) and self._sending:
            # the last audio did not go out - the network stalled: no end handshake on it
            logging.warning("the stream connection stalled - closing it without the pending text")
            was_ready = False
        if was_ready and (self._one_step or "rt_end" in ((self.server_options or {}).get("features") or ())):
            try:
                self._request({"type": "rt_end"}, ("rt_ended",), timeout)
            except Exception as e:
                logging.warning(f"the server did not confirm the end of the session: {e}")
        for ws, _ in list(self._sending.values()):
            self._abort(ws)  # a send still stuck would hold the connection's close forever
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
        Returns False when the chunk is dropped: not connected (e.g. while reconnecting), or the
        network can't keep up. Never blocks - the chunk is sent by a background thread."""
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
            self._send_queue.put_nowait((self.ws, json.dumps(msg)))
        except queue.Full:
            if not self._dropping:
                logging.warning("the network can't keep up - audio is being dropped")
            self._dropping = True
            return False
        self._dropping = False
        return True

    # --- sending ------------------------------------------------------------------------
    def _start_workers(self):
        with self._workers_lock:
            if not (self._sender_thread and self._sender_thread.is_alive()):
                self._sender_thread = threading.Thread(target=self._sender, daemon=True, name="StreamRT-sender")
                self._sender_thread.start()
            if not (self._watchdog_thread and self._watchdog_thread.is_alive()):
                self._watchdog_thread = threading.Thread(target=self._watchdog, daemon=True, name="StreamRT-watchdog")
                self._watchdog_thread.start()

    def _send_text(self, ws, text):
        key = threading.get_ident()
        self._sending[key] = (ws, time.monotonic())
        try:
            ws.send(text)
        finally:
            self._sending.pop(key, None)

    def _sender(self):
        while True:
            try:
                ws, text = self._send_queue.get(timeout=1)
            except queue.Empty:
                if self._closing:
                    return  # (open() starts it again)
                continue
            try:
                # audio of a connection that was dropped or replaced is dropped with it
                if ws is self.ws and ws.sock and ws.sock.connected:
                    self._send_text(ws, text)
            except Exception as e:
                if ws is not self._failed_ws:
                    logging.warning(f"failed to send audio: {e}")
                self._failed_ws = ws
            finally:
                self._send_queue.task_done()

    def _watchdog(self):
        while True:
            time.sleep(1)
            now = time.monotonic()
            for ws, since in list(self._sending.values()):
                if now - since >= self._SEND_STALL_TIMEOUT:
                    logging.warning(f"the stream connection stalled (a send took over {self._SEND_STALL_TIMEOUT} s) - dropping it")
                    self._abort(ws)
            if self._closing and not self._sending and not (self._sender_thread and self._sender_thread.is_alive()):
                return  # (open() starts it again)

    @staticmethod
    def _abort(ws):
        """Shuts the connection's socket down: a send stuck in it fails at once, and the
        connection closes (-> _on_ws_close: auto_reconnect)."""
        sock = getattr(ws, "sock", None)
        if sock:
            try:
                sock.abort()
            except Exception:
                logging.debug("error aborting the stream connection", exc_info=True)

    def _drain(self, timeout):
        """Waits (up to `timeout` seconds) until the queued audio was sent; False if it wasn't."""
        q = self._send_queue
        with q.all_tasks_done:
            return q.all_tasks_done.wait_for(lambda: q.unfinished_tasks == 0, timeout)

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
        self._send_text(self.ws, json.dumps(dict(msg, token=self.session_token)))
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

    # the callbacks of a connection that is no longer self.ws (replaced by a reconnect, or one that
    # timed out opening and was left behind) are ignored - they must not wake the current one's waits
    def _on_open(self, ws):
        if ws is self.ws:
            super()._on_open(ws)

    def _on_ws_error(self, ws, error):
        if ws is not self.ws:
            return
        logging.warning(f"stream connection error: {error}")
        self._listen_event.set()  # never leave listen() waiting for a connection that failed

    def _on_ws_close(self, ws, code, reason):
        if ws is not self.ws:
            return
        self._listen_event.set()
        self._reply_event.set()  # an open handshake fails at once
        was_ready, self._ready = self._ready, False
        with self._reconnecting_lock:
            if self._closing or self._reconnecting:
                return  # closed by us, or a failed reconnect attempt (the loop retries)
            logging.warning(f"stream connection closed: {code} {reason}")
            if not (was_ready and self.auto_reconnect and self._settings):
                self._status("closed")
                return
            self._reconnecting = True
        self._status("reconnecting")
        self._reconnect_thread = threading.Thread(target=self._reconnect_loop, daemon=True)
        self._reconnect_thread.start()

    def _reconnect_loop(self):
        try:
            while True:
                self._reconnect_attempts()
                with self._reconnecting_lock:
                    # a drop right after the reconnect (while _reconnecting was still set) was
                    # ignored by _on_ws_close - so: still down and not closed -> keep trying
                    if self._closing or self.connected:
                        self._reconnecting = False
                        return
                logging.warning("stream connection lost again right after reconnecting")
        except Exception:
            logging.error("the reconnect loop failed", exc_info=True)
            with self._reconnecting_lock:
                self._reconnecting = False
            self._status("closed")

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
                self._open_socket(self._HANDSHAKE_TIMEOUT)
                self._start_session(self._settings, self._HANDSHAKE_TIMEOUT)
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
