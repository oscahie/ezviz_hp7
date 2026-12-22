"""LAN clients read the audio from the container, on the video's clock."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from custom_components.ezviz_hp7 import live_camera
from custom_components.ezviz_hp7._pes import PsMapTracker
from custom_components.ezviz_hp7.live_camera import Hp7StreamRelay

# The relay opens loopback listeners for its ffmpeg.
pytestmark = pytest.mark.usefixtures("socket_enabled")

# Video 0x24 (HEVC) on 0xE0, audio 0x0F (ADTS AAC) or 0x04 (MPEG) on 0xC0.
_HEAD = b"\x00\x00\x01\xbc\x00\x12\xe0\xff\x00\x00\x00\x08\x24\xe0\x00\x00"
AAC_MAP = _HEAD + b"\x0f\xc0\x00\x00" + b"\x00" * 4
MPEG_MAP = _HEAD + b"\x04\xc0\x00\x00" + b"\x00" * 4


@pytest.mark.parametrize("size", [1, 2, 5, 7, 64])
def test_map_is_found_whatever_the_chunks(size):
    data = b"\x00\x00\x01\xba" + b"\x11" * 9 + AAC_MAP + b"\x00\x00\x01\xe0tail"
    tracker = PsMapTracker()
    for i in range(0, len(data), size):
        tracker.feed(data[i:i + size])
    assert tracker.psm == AAC_MAP


def test_map_without_aac_is_ignored():
    tracker = PsMapTracker()
    tracker.feed(MPEG_MAP)
    assert tracker.psm == b""


@pytest.mark.parametrize(
    ("ps_map", "irap_only", "key", "audio"),
    [
        (AAC_MAP, None, None, "0:a:0"),
        (b"", None, None, "1:a:0"),
        (AAC_MAP, True, "key", "1:a:0"),  # HP7 Pro: audio is encrypted too
    ],
    ids=["map", "no-map", "encrypted-audio"],
)
@pytest.mark.asyncio
async def test_audio_input(monkeypatch, ps_map, irap_only, key, audio):
    seen: list[str] = []

    async def fake_exec(*args, **kwargs):
        seen.extend(args)
        raise OSError("stop here")

    monkeypatch.setattr(live_camera.asyncio, "create_subprocess_exec", fake_exec)
    relay = Hp7StreamRelay(
        api=MagicMock(), serial="BW0000000-BW0000001", stream_source="local"
    )
    relay._shared_vtm = object()
    relay._active_lan = True
    relay._ps_map.psm = ps_map
    relay._irap_only_crypt = irap_only
    relay._decrypt_key = key
    monkeypatch.setattr(relay, "_gop_snapshot", lambda: [b"gop"])
    monkeypatch.setattr(relay, "_arm_idle_timer", lambda: None)
    writer = MagicMock()
    writer.wait_closed = lambda: asyncio.sleep(0)

    await asyncio.wait_for(relay._serve_client(asyncio.StreamReader(), writer), 10)

    assert seen[seen.index("-map") + 3] == audio
    assert seen.count("-i") == (1 if audio == "0:a:0" else 2)
