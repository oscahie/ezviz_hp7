"""Offline regression tests for the HPD7 secondary LAN relay."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ezviz_hp7 import live_camera as lc

pytestmark = pytest.mark.usefixtures("socket_enabled")


def relay(model="HPD7", source="local_sdk", quality="sub"):
    return lc.Hp7StreamRelay(api=MagicMock(), serial="test", model=model,
                             stream_source=source, stream_quality=quality)


def test_scope_and_defaults():
    assert relay()._fast_sub
    assert not relay(quality="main")._fast_sub
    assert not relay(source="cloud")._fast_sub
    assert not relay(source="local")._fast_sub
    assert not relay(model="HP7")._fast_sub
    assert not relay(model="CP7")._fast_sub
    assert lc.HPD7_SUB_FIRST_OUTPUT_TIMEOUT == 15
    assert lc.FIRST_OUTPUT_TIMEOUT == 90
    assert lc.OUTPUT_STALL_TIMEOUT == 30
    assert lc.INPUT_ACCEPT_TIMEOUT == 20


async def test_generation_guard():
    r = relay()
    old = lc._SubSession()
    current = r._sub_session = lc._SubSession()
    vtm = r._shared_vtm = MagicMock()
    await r._shutdown_shared(failed_start=old)
    assert r._shared_vtm is vtm
    await asyncio.gather(*(r._shutdown_shared(failed_start=current) for _ in range(3)))
    vtm.close.assert_called_once()
    assert r._shared_vtm is None


async def test_hung_start(monkeypatch, caplog):
    r = relay()
    sessions = [MagicMock(spec=lc.NetSdkLanSource) for _ in range(2)]
    r._open_source = AsyncMock(side_effect=sessions)
    monkeypatch.setattr(lc.Hp7StreamRelay, "_broadcast_reader", lambda self: None)
    monkeypatch.setattr(lc, "_sender_thread", lambda *args: None)
    monkeypatch.setattr(lc, "HPD7_SUB_FIRST_OUTPUT_TIMEOUT", 0.05)
    proc = MagicMock(stderr=None, stdout=asyncio.StreamReader(), wait=AsyncMock())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
    writer = MagicMock(wait_closed=AsyncMock(), drain=AsyncMock())
    try:
        await asyncio.wait_for(r._serve_client(asyncio.StreamReader(), writer), 2)
        assert "HPD7 sub: no FFmpeg output" in caplog.text
        assert "mpeg_bytes=0" in caplog.text
        proc.kill.assert_called_once()
        assert r._shared_vtm is None
        await r.prewarm()
        assert r._shared_vtm is sessions[1]
        assert r._active_clients == 0
    finally:
        await r._shutdown_shared()


async def test_healthy_viewer(monkeypatch):
    r = relay()
    r._active_lan = True
    vtm = r._shared_vtm = MagicMock()
    sub = r._sub_session = lc._SubSession()
    monkeypatch.setattr(lc, "_sender_thread", lambda *args: None)
    monkeypatch.setattr(lc, "HPD7_SUB_FIRST_OUTPUT_TIMEOUT", 0.05)
    good = asyncio.StreamReader()
    good.feed_data(b"first packet")
    processes = [MagicMock(stderr=None, stdout=s, wait=AsyncMock())
                 for s in (good, asyncio.StreamReader())]
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=processes))
    ready = asyncio.Event()
    writer = MagicMock(wait_closed=AsyncMock(), drain=AsyncMock(side_effect=ready.set))
    playing = asyncio.create_task(r._serve_client(asyncio.StreamReader(), writer))
    try:
        await asyncio.wait_for(ready.wait(), 2)
        assert sub.playing == 1
        await asyncio.wait_for(r._serve_client(asyncio.StreamReader(), writer), 2)
        await asyncio.sleep(0)
        assert r._shared_vtm is vtm
        assert not playing.done()
        vtm.close.assert_not_called()
    finally:
        good.feed_eof()
        await playing
        await r._shutdown_shared()
    assert sub.playing == 0


async def test_real_ffmpeg_silent_source(monkeypatch, caplog):
    """Start the actual FFmpeg process with no camera data, using loopback only."""
    import shutil
    if not shutil.which("ffmpeg"):
        pytest.skip("needs local FFmpeg")
    r = relay()
    session = MagicMock(spec=lc.NetSdkLanSource)
    r._open_source = AsyncMock(return_value=session)
    monkeypatch.setattr(lc.Hp7StreamRelay, "_broadcast_reader", lambda self: None)
    writer = MagicMock(wait_closed=AsyncMock(), drain=AsyncMock())
    start = asyncio.get_running_loop().time()
    try:
        await asyncio.wait_for(r._serve_client(asyncio.StreamReader(), writer), 25)
        elapsed = asyncio.get_running_loop().time() - start
        assert 14.9 <= elapsed < 21
        assert "no FFmpeg output in 15.0s" in caplog.text
        assert "mpeg_bytes=0" in caplog.text
        session.close.assert_called_once()
        assert r._shared_vtm is None
        assert r._active_clients == 0
        assert not r._sub_raw_qs and not r._sub_a_qs
    finally:
        await r._shutdown_shared()


def test_input_accounting():
    sub = lc._SubSession()
    packets = [b"abc", b"de"]
    assert list(sub.count_input(iter(packets))) == packets
    assert sub.source_bytes == 5
    assert sub.mpeg_bytes == 0
