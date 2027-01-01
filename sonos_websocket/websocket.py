"""Handler for Sonos websockets."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import sys
from typing import Any, cast
from uuid import uuid4

import aiohttp
from aiohttp import WSMsgType

from .const import API_KEY, CLIP_ID_KEY, MAX_ATTEMPTS
from .exception import (
    SonosWebsocketError,
    SonosWSConnectionError,
    Unauthorized,
    Unsupported,
)

if sys.version_info[:2] < (3, 11):
    from async_timeout import timeout as asyncio_timeout
else:
    from asyncio import timeout as asyncio_timeout


_LOGGER = logging.getLogger(__name__)


class SonosWebsocket:
    """Sonos websocket handler."""

    def __init__(
        self,
        ip_addr: str,
        player_id: str | None = None,
        household_id: str | None = None,
        session: aiohttp.ClientSession | None = None,
        timeout: int = 6,
    ) -> None:
        """Initialize the websocket instance."""
        self._ip_addr = ip_addr
        self.uri = f"wss://{ip_addr}:1443/websocket/api"
        self._own_session = not session
        self.session = session or aiohttp.ClientSession()
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self._household_id = household_id
        self._player_id = player_id
        self._connect_lock = asyncio.Lock()
        self._timeout = timeout

    async def connect(self) -> None:
        """Open a persistent websocket connection and act on events."""
        async with self._connect_lock:
            if self.ws and not self.ws.closed:
                _LOGGER.warning("Websocket is already connected")
                return

        _LOGGER.debug("Opening websocket to %s", self.uri)
        headers = {
            "X-Sonos-Api-Key": API_KEY,
            "Sec-WebSocket-Protocol": "v1.api.smartspeaker.audio",
        }
        try:
            async with asyncio_timeout(self._timeout):
                self.ws = await self.session.ws_connect(
                    self.uri, headers=headers, verify_ssl=False
                )
        except aiohttp.ClientResponseError as exc:
            if exc.code == 401:
                _LOGGER.error("Credentials rejected: %s", exc)
                raise Unauthorized("Credentials rejected") from exc
            raise SonosWSConnectionError(
                f"Unexpected response received: {exc}"
            ) from exc
        except aiohttp.ClientConnectionError as exc:
            raise SonosWSConnectionError(f"Connection error: {exc}") from exc
        except asyncio.TimeoutError as exc:
            raise SonosWSConnectionError("Connection timed out") from exc
        except Exception as exc:  # pylint: disable=broad-except
            raise SonosWSConnectionError(f"Unknown error: {exc}") from exc
        _LOGGER.debug("Successfully connected to %s", self.uri)

    async def close(self):
        """Close the websocket connection."""
        if self.ws and not self.ws.closed:
            await self.ws.close()
        if self._own_session and self.session and not self.session.closed:
            await self.session.close()

    async def send_command(
        self, command: dict[str, Any], options: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Send commands over the websocket and handle their responses."""
        attempt = 1
        while attempt <= MAX_ATTEMPTS:
            if not self.ws or self.ws.closed:
                await self.connect()
                assert self.ws

            payload = [command, options or {}]
            _LOGGER.debug("Sending command: %s", payload)
            try:
                async with asyncio_timeout(self._timeout):
                    await self.ws.send_json(payload)
                    msg = await self.ws.receive()
            except asyncio.TimeoutError:
                _LOGGER.error("Command timed out")
            except ConnectionResetError:
                # Websocket closing
                self.ws = None
                _LOGGER.debug("Websocket connection reset, will try again")
            else:
                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
                    _LOGGER.debug("Websocket closed, will try again")
                elif msg.type != WSMsgType.TEXT:
                    _LOGGER.error("Received non-text message: %s", msg.type.name)
                else:
                    return msg.json()
            attempt += 1

        command_name = command.get("command", "Empty")
        raise SonosWebsocketError(
            f"{command_name} command failed after {MAX_ATTEMPTS} attempts"
        )

    async def play_clip(
        self, uri: str, volume: int | None = None
    ) -> list[dict[str, Any]]:
        """Play an audio clip."""
        command = {
            "namespace": "audioClip:1",
            "command": "loadAudioClip",
            "playerId": await self.get_player_id(),
        }
        return await self.send_command(command, self._clip_options(uri, volume))

    @staticmethod
    def _clip_options(uri: str, volume: int | None) -> dict[str, Any]:
        options: dict[str, Any] = {
            "name": "Sonos Websocket",
            "appId": "com.jjlawren.sonos_websocket",
            "streamUrl": uri,
        }
        if volume:
            options["volume"] = volume
        return options

    @asynccontextmanager
    async def track_clip(
        self, uri: str, volume: int | None = None
    ) -> AsyncIterator["AudioClip"]:
        """Play once and track the clip on a dedicated, short-lived subscription.

        Exiting the context closes the subscription without stopping playback.
        """
        player_id = await self.get_player_id()
        listener = SonosWebsocket(
            self._ip_addr,
            player_id=player_id,
            session=self.session,
            timeout=self._timeout,
        )
        await listener.connect()
        assert listener.ws is not None
        try:
            clip = AudioClip(listener.ws, player_id, self._timeout)
            await clip.start(self._clip_options(uri, volume))
            yield clip
        finally:
            await listener.close()

    async def cancel_clip(self, clip_id: str) -> list[dict[str, Any]]:
        """Cancel an active audio clip by its ID."""
        command = {
            "namespace": "audioClip:1",
            "command": "cancelAudioClip",
            "playerId": await self.get_player_id(),
        }
        options: dict[str, Any] = {CLIP_ID_KEY: clip_id}
        return await self.send_command(command, options)

    async def get_household_id(self) -> str:
        """Get the household ID of this device.

        Note: This is an invalid command but returns the household ID anyway.
        """
        if self._household_id:
            return self._household_id
        response, _ = await self.send_command({})
        if household_id := response.get("householdId"):
            self._household_id = household_id
            return household_id
        raise SonosWebsocketError("Could not determine household ID")

    async def get_groups(self) -> list[dict[str, Any]]:
        """Return the current group and player configuration."""
        command = {
            "namespace": "groups:1",
            "command": "getGroups",
            "householdId": await self.get_household_id(),
        }
        return await self.send_command(command)

    async def get_player_id(self) -> str:
        """Retrieve the player identifier for this speaker."""
        if self._player_id:
            return self._player_id
        response, data = await self.get_groups()
        if not response["success"]:
            raise SonosWebsocketError(f"Retrieving group data failed: {data}")
        if player := next(
            (p for p in data["players"] if p["websocketUrl"] == self.uri), None
        ):
            if "AUDIO_CLIP" not in player["capabilities"]:
                raise Unsupported("Device does not support AUDIO_CLIP")
            self._player_id = cast(str, player["id"])
            return self._player_id
        raise SonosWebsocketError("No matching player found in group data")


class AudioClip:
    """A single announcement on its own player event stream."""

    def __init__(
        self, ws: aiohttp.ClientWebSocketResponse, player_id: str, timeout: int
    ) -> None:
        """Initialize the subscription used by SonosWebsocket.track_clip."""
        self._ws = ws
        self._player_id = player_id
        self._timeout = timeout
        self._finished: dict[str, str] = {}
        self.clip_id: str

    async def _receive(self) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            msg = await self._ws.receive()
            if msg.type != WSMsgType.TEXT:
                raise SonosWSConnectionError("Clip status connection closed")
            header, data = msg.json()
        except (ValueError, TypeError, aiohttp.ClientError, ConnectionError) as err:
            raise SonosWSConnectionError("Cannot read clip status") from err
        if not isinstance(header, dict) or not isinstance(data, dict):
            raise SonosWebsocketError("Invalid clip status message")
        if (
            header.get("type") == "audioClipStatus"
            and header.get("playerId") == self._player_id
        ):
            clips = data.get("audioClips", [])
            if not isinstance(clips, list):
                raise SonosWebsocketError("Invalid audioClips payload")
            for clip in clips:
                if not isinstance(clip, dict):
                    continue
                clip_id = clip.get(CLIP_ID_KEY)
                status = clip.get("status")
                if isinstance(clip_id, str) and status in (
                    "DONE",
                    "DISMISSED",
                    "INTERRUPTED",
                    "ERROR",
                ):
                    self._finished[clip_id] = status
        return header, data

    async def _request(self, command: str, options: dict[str, Any]) -> dict[str, Any]:
        cmd_id = uuid4().hex
        header = {
            "namespace": "audioClip:1",
            "command": command,
            "playerId": self._player_id,
            "cmdId": cmd_id,
        }
        # A lost reply does not mean the player failed to start the clip.
        try:
            async with asyncio_timeout(self._timeout):
                await self._ws.send_json([header, options])
                while True:
                    reply, data = await self._receive()
                    if reply.get("cmdId") == cmd_id:
                        if not reply.get("success"):
                            raise SonosWebsocketError(f"{command} rejected")
                        return data
        except (TimeoutError, aiohttp.ClientError, ConnectionError) as err:
            raise SonosWSConnectionError(f"{command} unconfirmed") from err

    async def start(self, options: dict[str, Any]) -> None:
        """Subscribe before submitting playback, retaining events racing the reply."""
        await self._request("subscribe", {})
        self._finished.clear()
        data = await self._request("loadAudioClip", options)
        clip_id = data.get(CLIP_ID_KEY)
        if not isinstance(clip_id, str) or not clip_id:
            raise SonosWebsocketError("Missing clip ID")
        self.clip_id = clip_id

    async def wait_for_end(self, timeout: float) -> str:
        """Return the matching terminal status or raise TimeoutError if unknown."""
        async with asyncio_timeout(timeout):
            while self.clip_id not in self._finished:
                await self._receive()
        return self._finished[self.clip_id]
