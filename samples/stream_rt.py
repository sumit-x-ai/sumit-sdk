"""
Sumit Live - realtime (RT) transcription / translation sample with a UI.

Edit the settings below (dev / prod, credential file), then run:

    python stream_rt.py

The Sumit Live console opens in your browser: set up channels (input, transcription /
translation / two-way, languages, colors) and start - the console logs in, opens an RT session
on the stream server with those channels and streams the audio; subtitles show on the stage
and on the projector / OBS screen ("שליחה למסך"). Nothing is saved - the settings are sent on
every start (the page remembers them in this browser only).

Everything is in the SDK (sumit_sdk.rt): the console (sumit_sdk.rt.Console), the session
(LiveSession, on top of sumit_sdk.stream_rt.StreamRT) and the audio inputs. To build your own
UI, use LiveSession directly - see sumit_sdk/rt/session.py.

Install: pip install "sumit-sdk[rt]" (microphones + audio files). On Linux first:
    sudo apt install python3-dev build-essential portaudio19-dev libasound2-dev libsndfile1 pipewire-alsa
(pipewire-alsa - or libasound2-plugins with PulseAudio - lets the sample reach Bluetooth / wireless
headsets through the "default" / "pipewire" / "pulse" device; see the SDK README).
"""
import os

from sumit_sdk.api import APIClient
from sumit_sdk.rt import Console, local_stream_factory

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

# development only - a local stream server stack instead of dev / prod: stream tokens come
# from its token endpoint, no login
LOCAL_TOKEN_URL = os.environ.get("RT_LOCAL_TOKEN_URL")  # e.g. http://localhost:8080/api/token
LOCAL_WS_URL = os.environ.get("RT_LOCAL_WS_URL")  # e.g. ws://localhost:8765
# ------------------------------------------------------------------------------------------


def main():
    if LOCAL_TOKEN_URL:
        console = Console(make_stream=local_stream_factory(LOCAL_TOKEN_URL, LOCAL_WS_URL), port=UI_PORT,
                          test_file=TEST_AUDIO_FILE, env="local")
    else:
        env = ENVIRONMENTS[ENV]
        cred = env["credentials"]
        if not os.path.isabs(cred) and not os.path.exists(cred):
            cred = os.path.join(os.path.dirname(os.path.abspath(__file__)), cred)
        # "api" is an environment name or an API URL (a URL needs onprem=True)
        api = APIClient(cred, env=env["api"], onprem=env["api"].startswith("http"))
        console = Console(api, port=UI_PORT, test_file=TEST_AUDIO_FILE, env=ENV)
    console.run(open_browser=OPEN_BROWSER)


if __name__ == "__main__":
    main()
