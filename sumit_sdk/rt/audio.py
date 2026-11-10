"""Audio inputs for realtime (RT) sessions: microphones, multi-input audio interfaces, files.

A device is opened once, with all its inputs (raw ALSA hw: devices are exclusive, and reject
a smaller channel count), and split per input: each input feeds its own channels. Optionally
an input is gated ("bleed gate"): silenced while another input of the same interface is much
louder - so one speaker doesn't show on two channels.

Devices are referred to by name ("name", or "name#k" for input k of an interface) - their
PortAudio indexes change when devices are plugged in / out, names don't.

Needs the `rt` extra: pip install "sumit-sdk[rt]" (PyAudio, scipy, librosa).
"""
import importlib.util
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from math import gcd

import numpy as np

SR = 16000  # what the stream server takes: 16 kHz mono int16
CHUNK_SECONDS = 0.5
MAX_DEVICE_INPUTS = 32  # more than this is a virtual device, not an audio interface
VIRTUAL_DEVICES = {"default", "sysdefault", "pipewire", "pulse", "dmix", "dsnoop", "jack"}

# PortAudio must not be initialized / terminated from several threads at once - it aborts the
# whole process. Every PyAudio() / terminate() goes through this lock.
PA_LOCK = threading.Lock()

_last_known_devices = []


def microphones_available():
    """True when PyAudio is installed (microphone input is optional)."""
    return importlib.util.find_spec("pyaudio") is not None


def _device_inputs(name, max_inputs):
    """How many separate inputs to offer for a device: an audio interface's real inputs;
    sound-server / virtual devices report dozens of channels that are not separate mics."""
    if name.lower() in VIRTUAL_DEVICES or name.split(":")[0].lower() in VIRTUAL_DEVICES or max_inputs > MAX_DEVICE_INPUTS:
        return 1
    return max_inputs


def _print_devices():
    """Run in the enumeration subprocess (see list_devices): prints the devices as JSON."""
    import pyaudio
    p = pyaudio.PyAudio()
    try:
        devices = {}
        for i in range(p.get_device_count()):
            info = p.get_device_info_by_index(i)
            if info.get("maxInputChannels", 0) > 0 and info["name"] not in devices:
                devices[info["name"]] = _device_inputs(info["name"], int(info["maxInputChannels"]))
    finally:
        p.terminate()
    print(json.dumps([{"name": n, "inputs": k} for n, k in devices.items()]))


def list_devices():
    """[{"name", "inputs"}] of the input devices (inputs > 1: an audio interface - each input
    can be its own channel, "name#k"). Enumerated in a short-lived subprocess: PortAudio aborts
    the whole process (not a catchable exception) when devices were hot-plugged since it was
    initialized - then the last known list is returned. [] without PyAudio.

    A plain interpreter, not multiprocessing: a spawned process would re-run the caller's
    main script."""
    global _last_known_devices
    if not microphones_available():
        return []
    # the child imports this module from the same place as this process
    sdk_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [sdk_root, os.environ.get("PYTHONPATH")])))
    try:
        proc = subprocess.run([sys.executable, "-c", "from sumit_sdk.rt.audio import _print_devices; _print_devices()"],
                              capture_output=True, text=True, timeout=5, env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"exit code {proc.returncode}: {proc.stderr.strip()[-300:]}")
        # PortAudio / ALSA may print to stdout too - the list is the last line
        _last_known_devices = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception as e:
        logging.error(f"device enumeration failed ({e}) - using the last known list")
    return _last_known_devices


def parse_device(device):
    """A channel's device: "name" (the device's first input) or "name#k" (input k, 1-based,
    of a multi-input interface) -> (name, k)."""
    name, sep, k = (device or "").rpartition("#")
    if sep and k.isdigit() and int(k) > 0:
        return name, int(k)
    return device or "", 1


def input_level(pcm):
    """The level of int16 audio for a meter: -60 dBFS .. 0 dBFS -> 0 .. 1."""
    rms = float(np.sqrt(np.mean(np.square(pcm.astype(np.float32))))) if len(pcm) else 0.0
    db = 20 * np.log10(max(rms, 1.0) / 32768)
    return round(max(0.0, min(1.0, (db + 60) / 60)), 3)


def _find_device(pa, name):
    """(index, maxInputChannels, default sample rate) of the input device called `name`
    (empty: the system default)."""
    if not name:
        info = pa.get_default_input_device_info()
    else:
        info = next((pa.get_device_info_by_index(i) for i in range(pa.get_device_count())
                     if pa.get_device_info_by_index(i)["name"] == name
                     and pa.get_device_info_by_index(i).get("maxInputChannels", 0) > 0), None)
        if info is None:
            raise Exception(f"audio device not found: {name}")
    return int(info["index"]), int(info["maxInputChannels"]), int(info["defaultSampleRate"])


class DeviceCapture:
    """One capture stream for one device, split per input. `inputs`: {input number (1-based):
    gated?}. `on_audio(k, pcm16k)` is called from a reader thread with 0.5 s chunks of each
    used input, at 16 kHz int16."""

    # bleed gate tuning (RMS, calibrated on real hardware in mixer_recorder): an input is
    # silenced when another one is above the noise floor and this many times louder; it opens
    # at once when it is the clearly louder one itself, otherwise only after the other one
    # stopped dominating for a moment (speech has short dips between words - flipping the gate
    # there chops the words)
    GATE_NOISE_FLOOR = 150
    GATE_MARGIN = 1.5
    GATE_RELEASE_HOLD_SECONDS = 0.8
    MAX_QUEUED_CHUNKS = 10  # ~5 s per input; older audio is dropped if the reader falls behind

    def __init__(self, name, inputs, on_audio):
        self.name = name
        self.inputs = dict(inputs)
        self.on_audio = on_audio
        self.queues = {k: queue.Queue(maxsize=self.MAX_QUEUED_CHUNKS) for k in self.inputs}
        self._gated = {}  # input -> currently silenced
        self._release_since = {}
        self._stop = threading.Event()
        self._pa = self._stream = None
        self._thread = None
        self.rate = None
        self.channels = None

    def start(self):
        try:
            import pyaudio
        except ImportError:
            raise Exception('PyAudio is not installed: pip install "sumit-sdk[rt]"')
        with PA_LOCK:
            self._pa = pyaudio.PyAudio()
            try:
                index, max_inputs, self.rate = _find_device(self._pa, self.name)
                # all of an interface's inputs (raw hw devices reject fewer); one for anything else
                self.channels = _device_inputs(self.name, max_inputs) if self.name else 1
                missing = [k for k in self.inputs if k > self.channels]
                if missing:
                    raise Exception(f"{self.name or 'the default microphone'} has {self.channels} input(s) - "
                                    f"no input {', '.join(map(str, missing))}")
                self._stream = self._pa.open(format=pyaudio.paInt16, channels=self.channels, rate=self.rate,
                                             input=True, input_device_index=index,
                                             frames_per_buffer=int(self.rate * CHUNK_SECONDS),
                                             stream_callback=self._callback)
            except Exception:
                self._close()
                raise
        logging.info(f"audio device opened: {self.name or 'default'} ({self.channels} input(s) @ {self.rate} Hz)")
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        with PA_LOCK:
            self._close()

    def _close(self):
        for fn in (lambda: self._stream and self._stream.stop_stream(), lambda: self._stream and self._stream.close(),
                   lambda: self._pa and self._pa.terminate()):
            try:
                fn()
            except Exception:
                logging.warning("error closing an audio device", exc_info=True)
        self._stream = self._pa = None

    # --- the PortAudio thread: split, gate, queue (must stay quick and never raise) ---
    def _callback(self, in_data, frame_count, time_info, status):
        import pyaudio
        try:
            if status:
                logging.warning(f"audio device {self.name}: stream status {status}")
            d = np.frombuffer(in_data, dtype=np.int16)
            if d.size and d.size % self.channels == 0:
                rows = d.reshape(-1, self.channels).T  # (inputs, samples)
                gated = self._gate(rows)
                for k, q in self.queues.items():
                    pcm = np.zeros(rows.shape[1], np.int16) if k in gated else rows[k - 1].copy()
                    self._put(q, pcm)
        except Exception:
            logging.error("audio callback error", exc_info=True)
        return None, pyaudio.paContinue

    def _gate(self, rows):
        """The inputs to silence in this buffer."""
        want = [k for k, gate in self.inputs.items() if gate]
        if not want or len(self.inputs) < 2:
            return set()
        level = {k: float(np.sqrt(np.mean(rows[k - 1].astype(np.float64) ** 2))) for k in self.inputs}
        now, silenced = time.monotonic(), set()
        for k in want:
            others = max((v for j, v in level.items() if j != k), default=0.0)
            if others > self.GATE_NOISE_FLOOR and others > level[k] * self.GATE_MARGIN:
                self._release_since.pop(k, None)
                gated = True  # someone else is clearly louder - silence at once
            elif level[k] > self.GATE_NOISE_FLOOR and level[k] > others * self.GATE_MARGIN:
                self._release_since.pop(k, None)
                gated = False  # this input is now the clearly louder one - open at once
            elif self._gated.get(k):
                since = self._release_since.setdefault(k, now)
                gated = now - since < self.GATE_RELEASE_HOLD_SECONDS
                if not gated:
                    self._release_since.pop(k, None)
            else:
                gated = False
            self._gated[k] = gated
            if gated:
                silenced.add(k)
        return silenced

    @staticmethod
    def _put(q, item):
        try:
            q.put_nowait(item)
        except queue.Full:  # keep the newest audio
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(item)
            except queue.Full:
                pass

    # --- the reader thread: resample to 16 kHz, hand over ---
    def _reader(self):
        while not self._stop.is_set():
            got = False
            for k, q in self.queues.items():
                try:
                    pcm = q.get_nowait()
                except queue.Empty:
                    continue
                got = True
                try:
                    self.on_audio(k, resample(pcm, self.rate))
                except Exception:
                    logging.error("audio handler error", exc_info=True)
            if not got:
                self._stop.wait(0.05)


def resample(pcm, rate):
    """int16 at `rate` -> int16 at 16 kHz."""
    if rate == SR:
        return pcm
    from scipy.signal import resample_poly
    g = gcd(rate, SR)
    out = resample_poly(pcm.astype(np.float32), SR // g, rate // g)
    return np.clip(out, -32768, 32767).astype(np.int16)


class FileCapture:
    """An audio file played as a live input, at real-time pace (for testing without a
    microphone). `on_audio(1, pcm16k)` gets 0.5 s chunks; `on_end()` (optional) is called when
    the file is done."""

    def __init__(self, path, on_audio, on_end=None):
        self.path = path
        self.on_audio = on_audio
        self.on_end = on_end
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        import librosa
        audio, _ = librosa.load(self.path, sr=SR, mono=True)
        self.audio = (np.clip(audio, -1, 1) * 32767).astype(np.int16)
        self._thread = threading.Thread(target=self._play, daemon=True)
        self._thread.start()

    def _play(self):
        step, start = int(SR * CHUNK_SECONDS), time.monotonic()
        for n, i in enumerate(range(0, len(self.audio), step)):
            if self._stop.is_set():
                return
            try:
                self.on_audio(1, self.audio[i:i + step])
            except Exception:
                logging.error("audio handler error", exc_info=True)
            self._stop.wait(max(0.0, start + (n + 1) * CHUNK_SECONDS - time.monotonic()))
        if self.on_end and not self._stop.is_set():
            self.on_end()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
