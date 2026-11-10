"""Realtime (RT) tools on top of StreamRT: audio inputs, a live session, and the Sumit Live
console page.

    rt.audio     microphones, multi-input audio interfaces (split per input, bleed gate), files
    rt.session   LiveSession - a StreamRT session fed by audio inputs, with pause, as events
    rt.console   Console - the local web console (static/console.html) for live sessions

Needs the `rt` extra for audio input: pip install "sumit-sdk[rt]".
"""
from .audio import DeviceCapture, FileCapture, input_level, list_devices, parse_device
from .console import Console
from .session import (LiveSession, LocalStreamRT, local_stream_factory, server_options, server_settings,
                      stream_factory)

__all__ = ["Console", "LiveSession", "DeviceCapture", "FileCapture", "list_devices", "parse_device",
           "input_level", "stream_factory", "local_stream_factory", "LocalStreamRT", "server_options",
           "server_settings"]
