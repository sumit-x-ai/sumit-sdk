"""
Realtime (RT) transcription / translation: open a session with channel settings, send audio in
chunks, get the results as they come.

Install: pip install "sumit-sdk[stream]"   (librosa - to read the audio file)
"""
import time

import librosa
import numpy as np

from sumit_sdk.api import APIClient  # API core client
from sumit_sdk.stream_rt import StreamRT


def on_result(msg):
    # every message from the server for this session:
    if msg["type"] == "rt_result":
        # the transcript of a fragment of speech, as soon as it is recognized
        text = msg["transcript"][0]["segment"] if msg.get("transcript") else ""
        translation = msg.get("translation") or {}  # {"text", "lang"} when translate is on, else None
        replaces = msg.get("replace")  # gen5: this fragment is a corrected version of these earlier seqs - show it instead of them
        print(f"[{msg['channel']} #{msg['seq']}] {text}"
              + (f"  ->  {translation.get('text')}" if translation else "")
              + (f"  (replaces {replaces})" if replaces else "")
              + f"  ({msg.get('latency_ms')} ms)")
    elif msg["type"] == "rt_formatted":
        # format "proofread" only: the proofread text of fragment `seq`, after it (may hold new lines; a line in ** is bold).
        # It may come again for the same seq - a correction: replace that seq's proofread text.
        # "replace": a decision proofread whole - show this text instead of those seqs' proofread texts
        print(f"[{msg['channel']} #{msg['seq']} proofread] {msg['formatted']['text']}"
              + (f"  (replaces {msg['replace']})" if msg.get('replace') else ""))


def on_error(msg):
    # a channel's error while running: {"type": "rt_error", "channel", "error"} - the server retries the channel by itself
    print("error:", msg)


# initialize API
api = APIClient("api-sa-prod.json", env='frankfurt')  # create client. env: 'frankfurt' | 'il' | 'prod'

rt = StreamRT(api, on_result,
              on_error=on_error,         # optional - without it, channel errors are logged
              on_status=print,           # optional - "connected" / "reconnecting" / "closed"
              auto_reconnect=True)       # reopen a dropped connection (same channels); audio sent meanwhile is dropped

# open the session: one or more channels - each its own audio, settings and results
rt.connect([{
    "id": "hall",                      # the channel's name - audio is sent to it, results carry it
    "engine": "gen5",                  # "gen5" | "sumit" (Sumit model: Hebrew only)
    "lang": "he-IL",                   # spoken language. gen5: None = detect. sumit: "he"
    "translate": "off",                # "off" | "uni" (lang -> target_lang) | "bi" (two-way between lang and target_lang, gen5 only)
    # "target_lang": "en-US",          # the translation language, when translate is on
    # "transcription_mode": "VERBATIM",  # gen5: "VERBATIM" (fast, word by word) | "SMART" (cleaner, a bit slower)
    # "uni_translation": "text",       # gen5, translate "uni": "text" (transcribe + text model) | "live" (live-translate model)
    # "min_segment_sec": 2,            # sumit: shortest speech segment sent to the model - 2 or 4 (longer: more accurate, a bit later)
    # "format": "proofread",           # "off" | "proofread" (הגהה, Hebrew): each fragment's proofread text follows in an rt_formatted message
}])
# the choices for each setting (engines, languages, models, format...):
# from sumit_sdk.stream_rt import RT_OPTIONS; print(RT_OPTIONS)

# send audio: 16 kHz mono int16 PCM (bytes, or a numpy array), ~0.5 s chunks, in real time - as from a microphone
audio, _ = librosa.load("/tmp/1.wav", sr=16000, mono=True)  # any audio file librosa reads
audio = (np.clip(audio, -1, 1) * 32767).astype(np.int16)  # librosa loads float - convert to int16
chunk = int(0.5 * 16000)  # 0.5 seconds
start = time.monotonic()
for i in range(0, len(audio), chunk):
    rt.send_audio(audio[i:i + chunk], channel="hall")  # returns False while not connected (the chunk is dropped)
    time.sleep(max(0.0, start + (i // chunk + 1) * 0.5 - time.monotonic()))  # pace it like live audio

# end the session: the server sends the last pending text first (close waits for it, up to 20 s)
rt.close()
