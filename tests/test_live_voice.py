import asyncio
import base64
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import aiohttp
import pytest

import database
from admin_modules.live_voice_cog import DISCORD_FRAME, LIVE_FRAME, LiveCall, LiveVoice, server_memory


def test_server_memory_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_FILE", str(tmp_path / "live.db"))
    server_memory(1, participants={22}, note="Jugamos Strinova")
    server_memory(2, participants={22}, note="Otro grupo")
    assert server_memory(1, participants={22}) == ({22: 2}, "Jugamos Strinova")
    assert server_memory(1, clear=True) == ({}, "")
    assert server_memory(2) == ({22: 1}, "Otro grupo")


@pytest.mark.asyncio
async def test_delayed_welcome_and_reconnect():
    member = SimpleNamespace(id=2, bot=False, display_name="Wizz")
    guild = SimpleNamespace(get_member=lambda uid: member, me=None)
    member.guild = guild
    channel = SimpleNamespace(guild=guild, voice_states={2: object()})
    inside, outside = SimpleNamespace(channel=channel), SimpleNamespace(channel=None)
    cog = LiveVoice()
    call = cog.call = LiveCall(channel, 1)
    await cog.on_voice_state_update(member, outside, inside)
    assert member.id in call.allowed
    assert call.welcome(call.arrivals[2] - 0.1) is None
    await cog.on_voice_state_update(member, inside, outside)
    assert member.id not in call.allowed
    assert not call.arrivals
    await cog.on_voice_state_update(member, outside, inside)
    assert "Wizz" in call.welcome(call.arrivals[2])
    call.opted_out.add(member.id)
    await cog.on_voice_state_update(member, inside, outside)
    await cog.on_voice_state_update(member, outside, inside)
    assert member.id not in call.allowed
    assert not call.arrivals


def test_quiet_speaker_and_immediate_handoff():
    call = LiveCall(None, 1)
    quiet = struct.pack("<h", 120) * (DISCORD_FRAME // 2)
    call.receive_frame(1, quiet)
    assert call.next_frame(1) == (1, quiet[:LIVE_FRAME])
    call.allow(2, True)
    call.receive_frame(2, quiet * 2)
    assert call.next_frame(1.02) == (2, quiet[:LIVE_FRAME])
    assert call.next_frame(1.04) == (2, quiet[:LIVE_FRAME])


def test_guest_is_audible_over_owner_and_can_revoke():
    call = LiveCall(None, 1)
    owner = struct.pack("<h", 100) * (DISCORD_FRAME // 2)
    guest = struct.pack("<h", 900) * (DISCORD_FRAME // 2)
    call.receive_frame(1, owner)
    call.next_frame(1)
    call.allow(2, True)
    call.receive_frame(1, owner)
    call.receive_frame(2, guest)
    _, mixed = call.next_frame(1.02)
    assert mixed == struct.pack("<h", 1000) * (LIVE_FRAME // 2)
    assert set(call.received_users) == {1, 2}
    call.receive_frame(2, guest)
    call.allow(2, False)
    assert call.next_frame(1.04) == (None, bytes(LIVE_FRAME))


@pytest.mark.asyncio
async def test_playback_silence_and_restart():
    call = LiveCall(None, 1)
    call.voice = Mock()
    pcm = struct.pack("<h", 1000) * (LIVE_FRAME // 2)

    async def events():
        noise = struct.pack("<h", -1) * (LIVE_FRAME // 2)
        for chunk in (bytes(LIVE_FRAME), noise, pcm, pcm):
            event = {"type": "session.output_audio.delta", "delta": base64.b64encode(chunk).decode()}
            yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, json=lambda event=event: event)
            if chunk != pcm:
                call.voice.play.assert_not_called()
                assert not call.heard_output
                continue
            assert call.prebuffer is not None
            await asyncio.sleep(0.19)
            assert call.playback.read() == struct.pack("<h", 600) * (DISCORD_FRAME // 2)
            for _ in range(6):
                assert call.playback.read() == bytes(DISCORD_FRAME)
            assert call.playback.read() == b""
            call.voice.play.call_args.kwargs["after"](None)
            await asyncio.sleep(0)
            assert not call.stop.is_set()
        yield SimpleNamespace(type=aiohttp.WSMsgType.TEXT, json=lambda: {"type": "session.closed"})

    await call.receive_audio(events())
    assert call.voice.play.call_count == 2
