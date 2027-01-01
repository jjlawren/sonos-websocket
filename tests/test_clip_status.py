"""Exercise tracked audio clips with simulated local WebSocket frames."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from aiohttp import WSMsgType
import pytest

from sonos_websocket import SonosWebsocket
from sonos_websocket.exception import SonosWebsocketError, SonosWSConnectionError

PLAYER = "RINCON_123"
URI = "http://example.com/announcement.mp3"


class Player:
    """Respond to each command with the cmdId supplied by the client."""

    def __init__(self) -> None:
        """Create an independent socket and session."""
        self.frames: asyncio.Queue = asyncio.Queue()
        self.socket = AsyncMock(closed=False)
        self.socket.receive.side_effect = self.frames.get
        self.socket.send_json.side_effect = self.respond
        self.session = MagicMock()
        self.session.ws_connect = AsyncMock(return_value=self.socket)
        self.client = SonosWebsocket(
            "192.0.2.1", player_id=PLAYER, session=self.session
        )
        self.commands: list[str] = []
        self.failure = ""
        self.early = False
        self.clip_id = "42"

    def send(self, header, data) -> None:
        """Deliver a text frame."""
        frame = MagicMock(type=WSMsgType.TEXT)
        frame.json.return_value = [header, data]
        self.frames.put_nowait(frame)

    def event(self, status, clip_id="42", player=PLAYER) -> None:
        """Publish an event on the specified speaker."""
        self.send(
            {"type": "audioClipStatus", "playerId": player},
            {"audioClips": [{"id": clip_id, "status": status}]},
        )

    def respond(self, payload) -> None:
        """Simulate the device, including status preceding a command reply."""
        command, options = payload
        assert command["namespace"] == "audioClip:1"
        assert command["playerId"] == PLAYER
        name = command["command"]
        self.commands.append(name)
        data = {}
        if name == "loadAudioClip":
            assert options["streamUrl"] == URI
            data = {"id": self.clip_id}
            if self.early:
                self.event("DONE")
        if self.failure == "disconnect" and name == "loadAudioClip":
            raise ConnectionResetError
        self.send({"cmdId": command["cmdId"], "success": name != self.failure}, data)


@pytest.mark.parametrize("status", ["DONE", "INTERRUPTED", "DISMISSED", "ERROR"])
async def test_specific_clip(status: str) -> None:
    """Ignore other clips, other players and non-terminal states."""
    player = Player()
    async with player.client.track_clip(URI, volume=28) as clip:
        assert clip.clip_id == "42"
        assert player.commands == ["subscribe", "loadAudioClip"]
        assert player.socket.send_json.call_args.args[0][1]["volume"] == 28
        player.event("ERROR", "7")
        player.event("DISMISSED", player="another")
        player.event("ACTIVE")
        player.event("FUTURE_STATUS")
        player.send({"type": "audioClipStatus", "playerId": PLAYER}, {})
        player.event(status)
        assert await clip.wait_for_end(timeout=1) == status
    player.socket.close.assert_awaited_once()
    player.session.close.assert_not_called()


async def test_event_before_reply() -> None:
    """A short clip may finish before the load reply reaches the consumer."""
    player = Player()
    player.early = True
    async with player.client.track_clip(URI) as clip:
        assert await clip.wait_for_end(1) == "DONE"


@pytest.mark.parametrize("failure", ["subscribe", "loadAudioClip", "disconnect"])
async def test_rejection(failure: str) -> None:
    """Never start after a refused subscription or retry uncertain playback."""
    player = Player()
    player.failure = failure
    with pytest.raises(SonosWebsocketError):
        async with player.client.track_clip(URI):
            pytest.fail("No clip should be returned")
    assert player.commands.count("loadAudioClip") == int(failure != "subscribe")
    player.socket.close.assert_awaited_once()


async def test_missing_id() -> None:
    """A successful response without an ID cannot be tracked."""
    player = Player()
    player.clip_id = ""
    with pytest.raises(SonosWebsocketError, match="Missing clip ID"):
        async with player.client.track_clip(URI):
            pytest.fail("No clip should be returned")
    player.socket.close.assert_awaited_once()


async def test_connection_lost() -> None:
    """Connection loss is not completion."""
    player = Player()
    with pytest.raises(SonosWSConnectionError):
        async with player.client.track_clip(URI) as clip:
            player.frames.put_nowait(MagicMock(type=WSMsgType.CLOSED))
            await clip.wait_for_end(1)
    player.socket.close.assert_awaited_once()


async def test_wait_timeout() -> None:
    """A missing event makes the outcome uncertain."""
    player = Player()
    with pytest.raises(TimeoutError):
        async with player.client.track_clip(URI) as clip:
            await clip.wait_for_end(0)
    player.socket.close.assert_awaited_once()


async def test_cancel_wait() -> None:
    """Cancelling the waiter leaves the normal command socket usable."""
    player = Player()
    original = player.client.ws = AsyncMock(closed=False)
    async with player.client.track_clip(URI) as clip:
        waiter = asyncio.create_task(clip.wait_for_end(10))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    player.socket.close.assert_awaited_once()
    original.close.assert_not_awaited()
    original.receive.assert_not_awaited()


async def test_multiple_clips_in_one_event() -> None:
    """Only take the requested ID when several clips finish together."""
    player = Player()
    async with player.client.track_clip(URI) as clip:
        player.send(
            {"type": "audioClipStatus", "playerId": PLAYER},
            {
                "audioClips": [
                    {"id": "5", "status": "DONE"},
                    {"id": "42", "status": "INTERRUPTED"},
                ]
            },
        )
        assert await clip.wait_for_end(1) == "INTERRUPTED"


async def test_lost_load_reply() -> None:
    """Do not replay after a timeout even when a different command replies."""
    player = Player()
    player.client = SonosWebsocket(
        "192.0.2.1", player_id=PLAYER, session=player.session, timeout=1
    )

    def wrong_id(payload) -> None:
        if payload[0]["command"] == "subscribe":
            player.respond(payload)
        else:
            player.send({"cmdId": "other", "success": True}, {"id": "other"})

    player.socket.send_json.side_effect = wrong_id
    with pytest.raises(SonosWSConnectionError, match="loadAudioClip unconfirmed"):
        async with player.client.track_clip(URI):
            pytest.fail("No clip should be returned")
    assert player.socket.send_json.await_count == 2
    player.socket.close.assert_awaited_once()


async def test_invalid_event() -> None:
    """Report malformed status data without assuming completion."""
    player = Player()
    with pytest.raises(SonosWebsocketError, match="Invalid audioClips"):
        async with player.client.track_clip(URI) as clip:
            player.send(
                {"type": "audioClipStatus", "playerId": PLAYER}, {"audioClips": 3}
            )
            await clip.wait_for_end(1)
    player.socket.close.assert_awaited_once()
