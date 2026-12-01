"""
Sumit Live - realtime (RT) transcription / translation sample with a UI.

Edit the settings below (servers, credential files), then run:

    python stream_rt.py

The Sumit Live console opens in your browser: set up channels (input, transcription /
translation / two-way, languages, colors), pick the server (prod IL / prod Frankfurt, in the
server row of "מצב מערכת") and start - the console logs in, opens an RT session on the stream
server with those channels and streams the audio; subtitles show on the stage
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
# the servers to choose from on the page (the server row of "מצב מערכת"); each logs in on first
# use. "api" is an environment name ("prod", "il", ...) or an API URL (https://...).
# Only the servers whose credential file exists (here, or next to this file) are offered.
SERVERS = {
    "Prod IL": {
        "api": "il",  # api.il.sumit-labs.com / stream.il.sumit-labs.com
        "credentials": "api-sa-prod-il.json",  # your Sumit API credential file for prod IL
    },
    "Prod Frankfurt": {
        "api": "frankfurt",  # api.frankfurt.sumit-labs.com / stream.frankfurt.sumit-labs.com
        "credentials": "api-sa-prod-frankfurt.json",  # your Sumit API credential file for prod Frankfurt
    },
    "Prod": {
        "api": "prod",  # api.sumit-labs.com / stream.sumit-labs.com (europe-west1)
        "credentials": "api-sa-prod.json",  # your Sumit API credential file for prod
    },
    "Dev": {
        "api": "https://api.sumit-labs-dev.com",
        "credentials": "api-sa-dev.json",  # your Sumit API credential file for dev
    },
}
SERVER = "Prod IL"  # the one the page starts with (if its credential file is missing: the first found)

UI_PORT = 8090  # the page: http://localhost:8090
OPEN_BROWSER = True

# optional: an audio file offered as an extra input ("קובץ בדיקה") - for testing without a mic
TEST_AUDIO_FILE = None  # e.g. "/path/to/recording.wav"

# preview: offer proofreading (הגהה, channel setting format="proofread") on the page even before
# the server lists it - a server that doesn't support it yet ignores it (no formatted text comes back)
FORMAT_PREVIEW = bool(os.environ.get("RT_FORMAT_PREVIEW"))
PREVIEW_OPTIONS = {"format": ["off", "proofread"]} if FORMAT_PREVIEW else None

# development only - a local stream server stack instead of dev / prod: stream tokens come
# from its token endpoint, no login
LOCAL_TOKEN_URL = os.environ.get("RT_LOCAL_TOKEN_URL")  # e.g. http://localhost:8080/api/token
LOCAL_WS_URL = os.environ.get("RT_LOCAL_WS_URL")  # e.g. ws://localhost:8765
# ------------------------------------------------------------------------------------------


def credentials(server):
    """The server's credential file: as given (e.g. in the current folder), else next to this file."""
    cred = server["credentials"]
    if not os.path.isabs(cred) and not os.path.exists(cred):
        cred = os.path.join(os.path.dirname(os.path.abspath(__file__)), cred)
    return cred


def login(server):
    """A login function for a server of SERVERS - the console calls it on the server's first use."""
    cred = credentials(server)
    # an API URL needs onprem=True
    return lambda: APIClient(cred, env=server["api"], onprem=server["api"].startswith("http"))


def main():
    if LOCAL_TOKEN_URL:
        console = Console(make_stream=local_stream_factory(LOCAL_TOKEN_URL, LOCAL_WS_URL), port=UI_PORT,
                          test_file=TEST_AUDIO_FILE, env="local", preview_options=PREVIEW_OPTIONS)
    else:
        servers = {name: login(server) for name, server in SERVERS.items() if os.path.exists(credentials(server))}
        if not servers:
            files = ", ".join(server["credentials"] for server in SERVERS.values())
            raise SystemExit(f"no credential file found - put one of these next to stream_rt.py: {files}")
        console = Console(servers=servers, server=SERVER if SERVER in servers else next(iter(servers)),
                          port=UI_PORT, test_file=TEST_AUDIO_FILE, preview_options=PREVIEW_OPTIONS)
    console.run(open_browser=OPEN_BROWSER)


if __name__ == "__main__":
    main()
