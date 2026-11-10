# Sumit-sdk



## Getting started

## Description

Sumit SDK is a Python package that allows users to interact with Sumit-AI API. This document describes how to install the SDK from a zip file and how to use its main features.

## Installation

install from pip: `pip install sumit-sdk`  
or uv: `uv pip install sumit_sdk`  

### Step 1: Download the SDK

1. Navigate to the "Tags" section of the GitLab repository.
2. Find the desired version of the SDK and click on it.
3. Click on the "Download" button and select "ZIP" to download a zip file of the SDK.

### Step 2: Extract the ZIP File

Extract the downloaded zip file to a location of your choice. You can do this by right-clicking the zip file and selecting "Extract All..." (the exact option might vary depending on your operating system).

### Step 3: Install the SDK

Open a terminal and navigate to the directory where the zip file was extracted. The SDK can be installed using _pip_ by running the following command:

```sh
cd path/to/extracted/folder
pip install .
```

_depracted:   
using `setup.py` installation with: `python setup.py install` is depracted and not supported in new python versions_

#### Install on Windows  
installation of: PyAudio, pyalsaaudio may failed in Windows. In this case the installation of all required library will failed. So in this case please install the required packages via pip: 
```pip install -r requirements.txt```  

### Optional features

The base install covers the API clients. Streaming and microphones need extras:

| Extra | Install | For |
|---|---|---|
| `stream` | `pip install "sumit-sdk[stream]"` | `StreamSTT` and `StreamRT` (streaming transcription; adds librosa for audio files) |
| `audio` | `pip install "sumit-sdk[audio]"` | recording from microphones (`sumit_sdk.utils.audio_helper.Recorder`) |
| `rt` | `pip install "sumit-sdk[rt]"` | both: realtime transcription / translation from microphones - `sumit_sdk.rt` (audio inputs, `LiveSession`, the `Console` page); see `samples/stream_rt.py` |

From a git checkout, use the same extras: `pip install ".[rt]"`.

**Linux:** microphone recording needs these system packages before `pip install`, because PyAudio
and pyalsaaudio are built against them:

```sh
sudo apt install python3-dev build-essential portaudio19-dev libasound2-dev libsndfile1
```

On a desktop, Bluetooth and wireless headsets exist only in the sound server (PipeWire or
PulseAudio), not as hardware devices. To record from them, install the sound server's ALSA bridge:
`pipewire-alsa` for PipeWire (the default on recent Ubuntu) or `libasound2-plugins` for PulseAudio.
Then set the headset as the system's input and record from the `default` device (or `pipewire` /
`pulse`). A Bluetooth headset has a microphone only in its headset profile (HSP/HFP).

**Windows / macOS:** `pip install "sumit-sdk[rt]"` installs everything; pyalsaaudio is Linux only
and is skipped.
