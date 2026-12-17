"""A cached GOP lets the relay and snapshot ffmpeg stop probing early."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.ezviz_hp7 import live_camera
from custom_components.ezviz_hp7.live_camera import Hp7LiveCamera, Hp7StreamRelay


@pytest.mark.parametrize(
    ("source", "gop", "expected"),
    [
        ("local", [b"gop"], True),
        ("cloud", [b"gop"], True),
        ("local_sdk", [], True),
        ("local", [], False),
    ],
)
def test_opens_on_keyframe(source, gop, expected):
    relay = Hp7StreamRelay(api=MagicMock(), serial="BW0000000-BW0000001")
    relay._stream_source = source
    assert relay._opens_on_keyframe(gop) is expected


@pytest.mark.parametrize(("gop", "probe"), [([b"gop"], "100000"), ([], "2000000")])
@pytest.mark.asyncio
async def test_snapshot_probe(monkeypatch, gop, probe):
    seen = []

    async def fake_exec(*args, **kwargs):
        seen.extend(args)
        return SimpleNamespace(
            returncode=0, communicate=lambda: asyncio.sleep(0, (b"jpg", b""))
        )

    monkeypatch.setattr(live_camera.asyncio, "create_subprocess_exec", fake_exec)
    camera = Hp7LiveCamera.__new__(Hp7LiveCamera)
    camera._relay = SimpleNamespace(
        port=1, stream_url="tcp://127.0.0.1:1", _snapshot_clients=0,
        _gop_snapshot=lambda: gop,
    )
    assert await camera.async_camera_image() == b"jpg"
    assert seen[seen.index("-analyzeduration") + 1] == probe
