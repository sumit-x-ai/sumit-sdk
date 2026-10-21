"""
Sumit Live - realtime (RT) transcription / translation sample with a UI.

Edit the settings block below (dev / prod, credential file), then just run:

    python stream_rt.py

The Sumit Live console (stream_rt_ui.html, next to this file) opens in your browser: set up
channels (input, transcription / translation / two-way, languages, colors), press
"התחלת שידור" - the sample logs in, asks the stream server for an RT session with those
channels and streams the audio; subtitles show on the stage and on the projector / OBS
screen ("שליחה למסך"). Pause stops sending audio, "סיום" ends the session and offers the
transcript / SRT for download. Nothing is saved on the server - the settings are sent on
every start (the page remembers them in this browser only).

Install: pip install "sumit-sdk[rt]" (microphones + audio files). On Linux first:
    sudo apt install python3-dev build-essential portaudio19-dev libasound2-dev libsndfile1 pipewire-alsa
(pipewire-alsa - or libasound2-plugins with PulseAudio - lets the sample reach Bluetooth / wireless
headsets through the "default" / "pipewire" / "pulse" device; see the SDK README).

The RT protocol on the stream websocket (login / connection are the same as StreamSTT):
    client -> {"token": ..., "type": "rt"}
    server -> {"type": "rt_settings_request", "options": ..., "defaults": ...}
    client -> {"token": ..., "type": "rt_settings", "channels": [{id, engine, lang, translate, target_lang, transcription_mode}]}
    server -> {"type": "rt_ready"} | {"type": "rt_error", "error": ...}
    client -> {"token", "id", "data", "channel"}     # audio, 16 kHz mono int16, base64
    server -> {"type": "rt_result", "channel", "seq", "transcript", "translation", "replace"?}
"""
import base64
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

from sumit_sdk.api import APIClient  # API core client
from sumit_sdk.stream_stt import StreamSTT

# ------------------------------------------------------------------------------------------
# settings - edit here
# ------------------------------------------------------------------------------------------
ENV = "dev"  # "dev" or "prod"

ENVIRONMENTS = {
    "dev": {
        "api": "https://api.sumit-labs-dev.com",
        "credentials": "api-sa-kobi-dev.json",  # your Sumit API credential file for dev
    },
    "prod": {
        "api": "prod",
        "credentials": "api-sa-prod.json",  # your Sumit API credential file for prod
    },
}

UI_PORT = 8090  # the page: http://localhost:8090
OPEN_BROWSER = True

# optional: an audio file offered as an extra input ("קובץ בדיקה") - for testing without a mic
TEST_AUDIO_FILE = None  # e.g. "/path/to/recording.wav"

# every meeting is recorded: a WAV per input, an SRT per channel, a TXT. When it ends, the
# console offers each file for download - nothing is kept unless you download it (the files
# are deleted at the next meeting / when the sample exits). KEEP_RECORDINGS = True saves every
# meeting to RECORDINGS_DIR instead.
RECORD_MEETINGS = True
KEEP_RECORDINGS = False
RECORDINGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")

# development only - a local stream_ws stack (RT_UI docker compose) instead of dev / prod:
# stream tokens come from its token endpoint, no login
LOCAL_TOKEN_URL = os.environ.get("RT_LOCAL_TOKEN_URL")  # e.g. http://localhost:8080/api/token
LOCAL_WS_URL = os.environ.get("RT_LOCAL_WS_URL")  # e.g. ws://localhost:8765
# ------------------------------------------------------------------------------------------

try:
    import pyaudio
    from sumit_sdk.utils.audio_helper import Recorder
except ImportError:  # microphone input is optional
    pyaudio = None

SR = 16000
CHUNK_SECONDS = 0.5
UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stream_rt_ui.html")
# PortAudio (under PyAudio) must not be initialized / terminated from several threads at once -
# it aborts the whole process. Every PyAudio()/terminate() (also inside Recorder.start/stop)
# goes through this lock; the recording itself runs in parallel.
PA_LOCK = threading.Lock()
VIRTUAL_DEVICES = {"default", "sysdefault", "pipewire", "pulse", "dmix", "dsnoop", "jack"}
MAX_DEVICE_INPUTS = 32  # more than this is a virtual device, not an audio interface


def connect(on_message, on_close):
    """Logs in (like any SDK client) and opens the stream websocket. Returns the StreamSTT;
    raises if the connection can't be opened."""
    if LOCAL_TOKEN_URL:
        data = json.load(urllib.request.urlopen(urllib.request.Request(LOCAL_TOKEN_URL, method="POST")))
        api = APIClient.__new__(APIClient)  # local stack: no login, the token is given
        api._env = "prod"
        stt = StreamSTT(api, on_message, stream_url=LOCAL_WS_URL, monitor_process=False)
        stt.session_token, stt.url = data["token"], LOCAL_WS_URL or data["ws_url"]
    else:
        env = ENVIRONMENTS[ENV]
        cred = env["credentials"]
        if not os.path.isabs(cred) and not os.path.exists(cred):
            cred = os.path.join(os.path.dirname(os.path.abspath(__file__)), cred)
        # "api" is an environment name or an API URL (a URL needs onprem=True); StreamSTT
        # derives the stream URL from it
        api = APIClient(cred, env=env["api"], onprem=env["api"].startswith("http"))
        # the stall monitor reconnects when chunks get no reply for a while - RT replies come
        # per phrase, not per chunk, so it must be off
        stt = StreamSTT(api, on_message, monitor_process=False)
        response = stt.start()
        if response.get("status_code") != 0:
            raise Exception(f"failed to get a stream token: {response}")

    def closed(ws, code, reason):
        # StreamSTT.listen() waits for the connection to open - release it if it never does
        stt._listen_event.set()
        on_close(stt, code, reason)

    stt.listen(on_close_callback=closed)
    if not (stt.ws and stt.ws.sock and stt.ws.sock.connected):
        raise ConnectionError("could not connect to the stream server")
    return stt


def find_microphone(name):
    """(PyAudio device index, number of inputs) of the input device called `name` (None: the
    system default). Indexes change when devices are plugged in / out, names don't."""
    with PA_LOCK:
        p = pyaudio.PyAudio()
        try:
            if name:
                for i in range(p.get_device_count()):
                    info = p.get_device_info_by_index(i)
                    if info["name"] == name and info.get("maxInputChannels", 0) > 0:
                        return i, int(info["maxInputChannels"])
                raise Exception(f"microphone not found: {name}")
            info = p.get_default_input_device_info()
            return info["index"], int(info.get("maxInputChannels", 1))
        finally:
            p.terminate()


def parse_device(device):
    """A channel's device: "name" (the device's first input) or "name#k" (input k, 1-based,
    of a multi-input audio interface) -> (name, k)."""
    name, sep, k = (device or "").rpartition("#")
    if sep and k.isdigit() and int(k) > 0:
        return name, int(k)
    return device or "", 1


class BleedGate:
    """On a multi-input audio interface: silences a gated input while another input of the same
    interface is much louder, so one speaker doesn't show on two channels (ported from
    mixer_recorder - tuned on real hardware). RMS, not peak: peaks react to clicks."""

    NOISE_FLOOR = 150  # below this RMS nobody is talking - never gate
    MARGIN = 1.5  # another input must be this many times louder
    # silence at once when another input dominates; open at once when this input dominates;
    # otherwise open only after the other stopped dominating for a moment - speech dips
    # between words would otherwise chop the words
    RELEASE_HOLD_SECONDS = 0.8

    def __init__(self, gated_inputs):
        self.gated_inputs = set(gated_inputs)
        self.gated = {}
        self.release_since = {}

    def silenced(self, levels):
        """`levels`: {input: RMS} of this chunk, for the inputs in use -> the inputs to silence."""
        now, out = time.monotonic(), set()
        for k in self.gated_inputs:
            if len(levels) < 2 or k not in levels:
                continue
            others = max(v for j, v in levels.items() if j != k)
            if others > self.NOISE_FLOOR and others > levels[k] * self.MARGIN:
                self.release_since.pop(k, None)
                gated = True
            elif levels[k] > self.NOISE_FLOOR and levels[k] > others * self.MARGIN:
                self.release_since.pop(k, None)
                gated = False  # this input is now the clearly louder one - open at once
            elif self.gated.get(k):
                since = self.release_since.setdefault(k, now)
                gated = now - since < self.RELEASE_HOLD_SECONDS
                if not gated:
                    self.release_since.pop(k, None)
            else:
                gated = False
            self.gated[k] = gated
            if gated:
                out.add(k)
        return out


class MeetingRecording:
    """Saves a meeting to its own folder: a WAV per input, an SRT per channel and a TXT with
    every channel. Times are meeting time - paused time is left out of the WAV and of the
    timestamps alike, so the subtitles stay in sync with the recording."""

    MAX_LINE = 90  # characters per subtitle line (fragments merge up to this, like the console)

    def __init__(self, meeting, channels):
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        name = re.sub(r'[\\/:*?"<>|]+', "", (meeting or "").strip())[:60].strip()
        folder_name = f"{stamp}_{name}" if name else stamp
        if KEEP_RECORDINGS:
            self.folder = os.path.join(RECORDINGS_DIR, folder_name)
            os.makedirs(self.folder, exist_ok=True)
        else:  # temporary - see discard_recording()
            self.folder = tempfile.mkdtemp(prefix=f"sumit_live_{stamp}_")
        self.meeting = meeting or ""
        self.channels = {ch["id"]: ch for ch in channels}
        self.fragments = {ch["id"]: [] for ch in channels}  # [{key, text, start, end}]
        self.wavs = {}
        self.wav_files = []
        self.lock = threading.Lock()
        self.t0 = time.monotonic()
        self.paused_at = None
        self.paused_total = 0.0

    def clock(self):
        """Meeting time in seconds, pauses excluded."""
        now = self.paused_at or time.monotonic()
        return now - self.t0 - self.paused_total

    def pause(self):
        with self.lock:
            if self.paused_at is None:
                self.paused_at = time.monotonic()

    def resume(self):
        with self.lock:
            if self.paused_at is not None:
                self.paused_total += time.monotonic() - self.paused_at
                self.paused_at = None

    def write_audio(self, input_name, pcm):
        if self.paused_at is not None:
            return
        with self.lock:  # two inputs may start writing at the same moment
            wav = self.wavs.get(input_name)
            if wav is None:
                safe = re.sub(r"[^\w-]+", "_", input_name).strip("_") or "input"
                wav = wave.open(os.path.join(self.folder, f"{safe}.wav"), "wb")
                self.wav_files.append(f"{safe}.wav")
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(SR)
                self.wavs[input_name] = wav
        wav.writeframes(pcm.astype(np.int16).tobytes())

    def add_result(self, channel_id, key, text, replace_keys, latency_ms):
        with self.lock:
            fragments = self.fragments.get(channel_id)
            if fragments is None:
                return
            if replace_keys:
                fragments[:] = [f for f in fragments if f["key"] not in replace_keys]
            text = (text or "").strip().lstrip(".,?!;: ")
            if not text:
                return
            end = self.clock()
            start = max(0.0, end - (latency_ms or 0) / 1000.0)
            if fragments:
                start = max(start, fragments[-1]["start"])
            fragments.append({"key": key, "text": text, "start": start, "end": end})

    def _lines(self, channel_id):
        """The channel's fragments merged into subtitle lines (until a sentence ends)."""
        lines = []
        for f in self.fragments[channel_id]:
            last = lines[-1] if lines else None
            if last and not re.search(r"[.!?]$", last["text"]) and len(last["text"]) + len(f["text"]) < self.MAX_LINE:
                last["text"] += " " + f["text"]
                last["end"] = f["end"]
            else:
                lines.append(dict(f))
        for i, line in enumerate(lines):  # show each line until the next one starts
            nxt = lines[i + 1]["start"] if i + 1 < len(lines) else line["end"] + 3
            line["end"] = max(line["start"] + 1.0, min(nxt, line["end"] + 3))
        return lines

    @staticmethod
    def _ts(seconds, srt=True):
        ms = int(round(seconds * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}" if srt else f"{h:02}:{m:02}:{s:02}"

    def finish(self):
        """Closes the WAVs and writes the SRT / TXT files. Returns the saved file names."""
        with self.lock:
            for wav in self.wavs.values():
                wav.close()
            files = list(self.wav_files)
            all_lines = []
            for channel_id, ch in self.channels.items():
                lines = self._lines(channel_id)
                if not lines:
                    continue
                label = ch.get("name") or f"channel {channel_id}"
                lang = (ch.get("target_lang") if ch.get("translate") != "off" else ch.get("lang")) or ""
                srt_name = re.sub(r"[^\w.-]+", "_", f"{label}_{lang}").strip("_") + ".srt"
                with open(os.path.join(self.folder, srt_name), "w", encoding="utf-8") as fd:
                    for i, line in enumerate(lines, 1):
                        fd.write(f"{i}\n{self._ts(line['start'])} --> {self._ts(line['end'])}\n{line['text']}\n\n")
                files.append(srt_name)
                all_lines += [(line["start"], label, lang, line["text"]) for line in lines]
            with open(os.path.join(self.folder, "transcript.txt"), "w", encoding="utf-8") as fd:
                fd.write(f"{self.meeting}\n{time.strftime('%Y-%m-%d %H:%M')}\n\n")
                for start, label, lang, text in sorted(all_lines, key=lambda x: x[0]):
                    fd.write(f"[{self._ts(start, srt=False)}] ({label} · {lang}) {text}\n")
            files.append("transcript.txt")
        return files


class RTSession:
    """One Start..Stop: connection + RT handshake + audio streaming for every channel.
    If the connection drops, it reconnects (new token, same settings) while the audio keeps
    being captured."""

    RECONNECT_DELAYS = [1, 2, 4, 8, 10]  # seconds, the last one repeats

    def __init__(self, channels, publish, meeting=""):
        self.channels = channels  # [{id, name, source, device, file, lang, translate, target_lang, ...}]
        self.recording = MeetingRecording(meeting, channels) if RECORD_MEETINGS else None
        self.publish = publish  # sends an event to the page
        self.stt = None
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.error = None
        self.counter = 0
        self.paused = False  # paused: audio is not sent (the session stays open)
        self.connected = False
        self.gen = 0  # connection number - seq numbers restart with every server session
        self.reconnecting = threading.Lock()

    def start(self):
        self.publish({"type": "status", "text": "connecting..."})
        self.open_connection()
        self.start_audio()

    def open_connection(self):
        """Connects and does the RT handshake; raises on failure."""
        self.ready.clear()
        self.error = None
        self.stt = connect(self.on_message, self.on_close)
        self.stt.ws.send(json.dumps({"token": self.stt.session_token, "type": "rt"}))  # the RT code
        if not self.ready.wait(timeout=30) or self.error:
            error = self.error or "no answer from the stream server (is realtime deployed there?)"
            self.close_connection()
            raise Exception(error)
        self.gen += 1
        self.connected = True

    def close_connection(self):
        self.connected = False
        if self.stt:
            try:
                self.stt.stop_listening()
            except Exception:
                pass

    @staticmethod
    def channel_settings(ch):
        translate = ch.get("translate") or "off"
        settings = {"id": ch["id"], "lang": ch.get("lang") or None, "translate": translate,
                    "target_lang": (ch.get("target_lang") or None) if translate != "off" else None,
                    "transcription_mode": ch.get("transcription_mode") or "VERBATIM"}
        # engine (gemini | sumit) and models - empty means the server's default
        for key in ("engine", "transcribe_model", "uni_translation", "live_translate_model", "text_model",
                    "min_segment_sec"):
            if ch.get(key):
                settings[key] = ch[key]
        return settings

    def on_message(self, data):
        msg_type = data.get("type")
        if msg_type == "rt_settings_request":
            # the server asks which settings we want - send what was set on the page
            self.stt.ws.send(json.dumps({"token": self.stt.session_token, "type": "rt_settings",
                                         "channels": [self.channel_settings(ch) for ch in self.channels]}))
        elif msg_type == "rt_ready":
            self.publish({"type": "status", "text": "live"})
            self.ready.set()
        elif msg_type == "rt_error":
            if not self.ready.is_set():
                self.error = data["error"]
                self.ready.set()
            channel = data.get("channel")
            self.publish({"type": "error", "text": f"[{channel}] {data['error']}" if channel else data["error"]})
        elif msg_type == "rt_result":
            translation = data.get("translation") or {}
            if self.recording:
                ch = next((c for c in self.channels if c["id"] == data["channel"]), {})
                text = translation.get("text") if (ch.get("translate") or "off") != "off" else \
                    (data["transcript"][0]["segment"] if data["transcript"] else "")
                self.recording.add_result(data["channel"], f"{self.gen}:{data['seq']}", text,
                                          [f"{self.gen}:{s}" for s in data.get("replace", [])],
                                          data.get("latency_ms"))
            self.publish({"type": "result", "gen": self.gen, "channel": data["channel"], "seq": data["seq"],
                          "replace": data.get("replace", []), "lang": data.get("lang"),
                          "text": data["transcript"][0]["segment"] if data["transcript"] else "",
                          "translation": translation.get("text"), "translation_lang": translation.get("lang"),
                          "latency_ms": data.get("latency_ms")})

    def on_close(self, stt, code, reason):
        if stt is not self.stt or self.stop_event.is_set() or not self.connected:
            return  # an old connection, a deliberate stop, or still connecting
        self.connected = False
        threading.Thread(target=self.reconnect, args=(code,), daemon=True).start()

    def reconnect(self, code):
        if not self.reconnecting.acquire(blocking=False):
            return
        try:
            self.publish({"type": "status", "text": "reconnecting"})
            self.publish({"type": "error", "text": f"החיבור לשרת נותק ({code}) - מתחבר מחדש"})
            for attempt in range(1000):
                if self.stop_event.wait(self.RECONNECT_DELAYS[min(attempt, len(self.RECONNECT_DELAYS) - 1)]):
                    return
                try:
                    self.open_connection()  # a new token; the same channel settings
                    self.publish({"type": "info", "text": "reconnected"})
                    return
                except Exception as e:
                    print(f"reconnect attempt {attempt + 1} failed: {e}")
        finally:
            self.reconnecting.release()

    def send(self, channel_id, pcm):
        """Like StreamSTT.send_audio, plus the "channel" field."""
        if self.stop_event.is_set() or self.paused or not self.connected:
            return
        self.counter += 1
        try:
            self.stt.ws.send(json.dumps({
                "token": self.stt.session_token,
                "id": f"{channel_id}-{self.counter}",
                "data": base64.b64encode(pcm.astype(np.int16).tobytes()).decode(),
                "channel": channel_id,
            }))
        except Exception as e:
            if self.connected and not self.stop_event.is_set():
                print(f"send failed: {e}")  # the close callback starts the reconnect

    def start_audio(self):
        # one reader per device - several channels may share it, each on one of its inputs
        # (a multi-input audio interface) - and one per file
        by_device = {}
        gated = {}  # device -> inputs with the bleed gate on (any of their channels asked)
        for ch in self.channels:
            if ch.get("source") == "file":
                threading.Thread(target=self.guard, args=(self.stream_file, ch["id"], ch.get("file") or TEST_AUDIO_FILE),
                                 daemon=True).start()
            else:
                name, k = parse_device(ch.get("device"))
                by_device.setdefault(name, {}).setdefault(k, []).append(ch["id"])
                if ch.get("amp_filter"):
                    gated.setdefault(name, set()).add(k)
        for device, inputs in by_device.items():
            threading.Thread(target=self.guard, args=(self.stream_microphone, device, inputs, gated.get(device, ())),
                             daemon=True).start()

    def record(self, input_name, pcm):
        if self.recording and not self.paused:
            try:
                self.recording.write_audio(input_name, pcm)
            except Exception as e:
                print(f"recording failed: {e}")

    def set_paused(self, paused):
        self.paused = paused
        if self.recording:
            (self.recording.pause if paused else self.recording.resume)()

    def publish_level(self, pcm):
        """Input level for the page's meter: -60 dBFS .. 0 dBFS -> 0 .. 1."""
        if self.paused:
            return
        rms = float(np.sqrt(np.mean(np.square(pcm.astype(np.float32))))) if len(pcm) else 0.0
        db = 20 * np.log10(max(rms, 1.0) / 32768)
        self.publish({"type": "level", "value": round(max(0.0, min(1.0, (db + 60) / 60)), 3)})

    def guard(self, fn, *fn_args):
        try:
            fn(*fn_args)
        except Exception as e:
            self.publish({"type": "error", "text": f"audio: {e}"})

    def stream_file(self, channel_id, path):
        import librosa
        audio, _ = librosa.load(path, sr=SR, mono=True)
        audio = (audio * ((2 ** 15) - 1)).astype(np.int16)
        chunk, start = int(SR * CHUNK_SECONDS), time.time()
        for n, i in enumerate(range(0, len(audio), chunk)):
            if self.stop_event.is_set():
                return
            self.send(channel_id, audio[i:i + chunk])
            # a file is read per channel - one WAV per channel (mics are shared, one WAV per mic)
            self.record(f"{os.path.splitext(os.path.basename(path))[0]}_ch{channel_id}", audio[i:i + chunk])
            self.publish_level(audio[i:i + chunk])
            # real-time pace, like a microphone
            time.sleep(max(0, start + (n + 1) * CHUNK_SECONDS - time.time()))
        self.publish({"type": "info", "text": f"[{channel_id}] end of file"})

    def stream_microphone(self, device_name, inputs, gated_inputs=()):
        """`inputs`: {input number (1-based): [channel ids]} - each input of the device goes to
        its own channels (and its own WAV). `gated_inputs`: inputs with the bleed gate on."""
        if pyaudio is None:
            raise Exception("PyAudio is not installed (pip install PyAudio)")
        index, available = find_microphone(device_name)
        missing = [k for k in inputs if k > available]
        if missing:
            raise Exception(f"{device_name or 'the default microphone'} has {available} input(s) - "
                            f"no input {', '.join(map(str, missing))}")
        # open all its inputs (raw hardware devices reject a smaller channel count) at the
        # device's own sample rate (hardware mics reject 16 kHz), converted to 16 kHz by the
        # Recorder; norm=False: no per-chunk normalization (it would blow up background noise)
        n_inputs = available if available <= MAX_DEVICE_INPUTS else max(inputs)
        recorder = Recorder(buffer_sec=CHUNK_SECONDS, sr=None, out_sr=SR, norm=False, channels=n_inputs)
        with PA_LOCK:
            recorder.start(index)
        base = device_name or "default_microphone"
        gate = BleedGate(gated_inputs)
        try:
            while not self.stop_event.is_set():
                pcm = recorder.safe_get()
                if pcm is None:
                    time.sleep(0.05)
                    continue
                rows = pcm.reshape(1, -1) if pcm.ndim == 1 else pcm  # (inputs, samples)
                levels = {k: float(np.sqrt(np.mean(rows[k - 1].astype(np.float64) ** 2))) for k in inputs}
                silenced = gate.silenced(levels)
                for k, channel_ids in inputs.items():
                    audio = np.zeros(rows.shape[1], np.int16) if k in silenced else np.ascontiguousarray(rows[k - 1])
                    for channel_id in channel_ids:
                        self.send(channel_id, audio)
                    self.record(base if n_inputs == 1 else f"{base}_in{k}", audio)
                self.publish_level(np.concatenate([rows[k - 1] for k in inputs]))
        finally:
            with PA_LOCK:
                recorder.stop()

    def stop(self):
        """Ends the session; returns the saved recording ({"folder", "files"}) or None."""
        self.stop_event.set()
        self.close_connection()
        if not self.recording:
            return None
        time.sleep(CHUNK_SECONDS + 0.2)  # let the audio threads write their last chunk
        files = self.recording.finish()
        last_recording["folder"] = self.recording.folder
        return {"folder": self.recording.folder if KEEP_RECORDINGS else None, "files": files}


# --- which models the server allows: asked once with a short RT handshake (no Gemini
# session is opened - the settings are never sent)
_server_options = {"value": None, "lock": threading.Lock()}


def server_options():
    with _server_options["lock"]:
        if _server_options["value"] is None:
            got, done = {}, threading.Event()

            def on_message(data):
                if data.get("type") in ("rt_settings_request", "rt_error"):
                    got.update(data)
                    done.set()

            stt = connect(on_message, lambda *a: done.set())  # (stt, code, reason)
            try:
                stt.ws.send(json.dumps({"token": stt.session_token, "type": "rt"}))
                done.wait(timeout=15)
            finally:
                stt.stop_listening()
            if got.get("type") != "rt_settings_request":
                raise Exception(got.get("error") or "no answer from the stream server (is realtime deployed there?)")
            # the engines the server offers are a per-channel choice too
            _server_options["value"] = dict(got["options"], engine=got.get("engines") or [])
        return _server_options["value"]


# --- microphones: listed fresh for every page load - devices can be plugged in / out while the
# sample runs; channels refer to them by name
def list_microphones():
    if pyaudio is None:
        return []
    with PA_LOCK:
        p = pyaudio.PyAudio()
        try:
            mics = {}
            for i in range(p.get_device_count()):
                info = p.get_device_info_by_index(i)
                if info.get("maxInputChannels", 0) > 0 and info["name"] not in mics:
                    k = int(info["maxInputChannels"])
                    # sound-server / virtual devices report dozens of "inputs" - not separate mics
                    mics[info["name"]] = 1 if info["name"].lower() in VIRTUAL_DEVICES or k > MAX_DEVICE_INPUTS else k
            # inputs > 1: an audio interface - each input can be its own channel ("name#k")
            return [{"name": n, "inputs": k} for n, k in mics.items()]
        finally:
            p.terminate()


# --- the local UI: one page + a few endpoints; results reach the page as server-sent events
listeners = []  # one queue per open page
listeners_lock = threading.Lock()
current = {"session": None}
last_recording = {"folder": None}  # the files of the last ended meeting can be downloaded


def discard_recording():
    """Deletes the last meeting's temporary files (kept recordings are left alone)."""
    folder = last_recording["folder"]
    last_recording["folder"] = None
    if folder and not KEEP_RECORDINGS:
        shutil.rmtree(folder, ignore_errors=True)


def publish(event):
    with listeners_lock:
        for q in listeners:
            q.put(event)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body, content_type="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] == "/":
            with open(UI_FILE, "rb") as fd:
                page = fd.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif self.path == "/devices":
            self.reply(200, {"microphones": list_microphones(), "env": "local" if LOCAL_TOKEN_URL else ENV,
                             "test_file": os.path.basename(TEST_AUDIO_FILE) if TEST_AUDIO_FILE else None,
                             # what this sample adds to the page: the bleed gate on interface inputs
                             "features": {"amp_filter": True}})
        elif self.path.startswith("/recording/"):
            # a file of the last saved meeting (names only - no paths)
            name = os.path.basename(urllib.parse.unquote(self.path[len("/recording/"):]))
            path = os.path.join(last_recording["folder"] or "", name)
            if not last_recording["folder"] or not os.path.isfile(path):
                return self.reply(404, {"error": "not found"})
            with open(path, "rb") as fd:
                data = fd.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav" if name.endswith(".wav") else "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(name)}")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/options":
            try:
                self.reply(200, {"options": server_options()})
            except Exception as e:
                self.reply(502, {"error": f"could not get the server's options: {e}"})
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = queue.Queue()
            with listeners_lock:
                listeners.append(q)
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
                with listeners_lock:
                    listeners.remove(q)
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}")
        if self.path == "/start":
            if current["session"]:
                current["session"].stop()
                current["session"] = None
            discard_recording()
            channels = body.get("channels") or []
            if not channels:
                return self.reply(400, {"error": "add at least one channel"})
            session = RTSession(channels, publish, body.get("meeting", ""))
            try:
                session.start()
            except Exception as e:
                publish({"type": "status", "text": "stopped"})
                return self.reply(400, {"error": str(e)})
            current["session"] = session
            self.reply(200, {"ok": True})
        elif self.path == "/discard":
            discard_recording()
            self.reply(200, {"ok": True})
        elif self.path in ("/pause", "/resume"):
            if current["session"]:
                current["session"].set_paused(self.path == "/pause")
            self.reply(200, {"ok": True})
        elif self.path == "/stop":
            recording = None
            if current["session"]:
                recording = current["session"].stop()
                current["session"] = None
            publish({"type": "status", "text": "stopped"})
            self.reply(200, {"ok": True, "recording": recording})
        else:
            self.reply(404, {"error": "not found"})


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", UI_PORT), Handler)
    url = f"http://localhost:{UI_PORT}"
    print(f"RT sample ({'local stack' if LOCAL_TOKEN_URL else ENV}) - UI: {url}  (Ctrl+C to quit)")
    if OPEN_BROWSER:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if current["session"]:
            current["session"].stop()
        discard_recording()
