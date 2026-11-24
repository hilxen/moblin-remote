"""The WebSocket server Moblin's remote-control "streamer" dials into.

Only one phone is ever expected to connect. A new connection replaces
whatever was there before, same as Moblin's own RemoteControlAssistant.
"""

from __future__ import annotations

import asyncio
import collections
import hmac
import logging
import secrets
import time

from . import protocol

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 5

# How long a telemetry sample stays in the rolling buffer GET /telemetry serves
# from - srt-post-process's telemetry_logger.py interpolates between samples in
# this window to align a reading to a specific video frame's timestamp, so this
# needs to comfortably cover its polling interval plus normal jitter, not just
# hold the single latest sample.
TELEMETRY_BUFFER_WINDOW_S = 3.0


class AssistantServer:
    def __init__(self, password: str) -> None:
        self._password = password
        self._ws = None
        self._identified = False
        self._challenge = ""
        self._salt = ""
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[str]] = {}
        # The phone runs the real (round-trip-based) clock-offset estimate and
        # applies it before sending capturedAt - this assistant never adjusts
        # incoming timestamps itself. _approx_offset_s is a cruder, one-way-only
        # estimate (assistant has no way to measure its own RTT to the phone from
        # a ping alone) kept purely for GET /telemetry observability/debugging.
        self._approx_offset_s: float | None = None
        self._telemetry_buffer: collections.deque[dict] = collections.deque()

    def is_connected(self) -> bool:
        return self._ws is not None and self._identified

    def latest_telemetry(self) -> dict | None:
        self._drop_stale_telemetry()
        return self._telemetry_buffer[-1] if self._telemetry_buffer else None

    def telemetry_window(self) -> list[dict]:
        self._drop_stale_telemetry()
        return list(self._telemetry_buffer)

    def clock_sync_status(self) -> dict:
        return {"approxOffsetS": self._approx_offset_s}

    def _drop_stale_telemetry(self) -> None:
        cutoff = time.time() - TELEMETRY_BUFFER_WINDOW_S
        while self._telemetry_buffer and self._telemetry_buffer[0]["captured_at"] < cutoff:
            self._telemetry_buffer.popleft()

    async def handler(self, websocket) -> None:
        if self._ws is not None:
            logger.info("New streamer connection, closing the previous one")
            await self._ws.close()
        self._ws = websocket
        self._identified = False
        self._challenge = secrets.token_urlsafe(16)
        self._salt = secrets.token_urlsafe(16)
        await self._send(protocol.encode_hello(self._challenge, self._salt))
        try:
            async for raw in websocket:
                await self._handle_message(raw)
        finally:
            if self._ws is websocket:
                self._ws = None
                self._identified = False
            for future in self._pending.values():
                if not future.done():
                    future.set_result("error")
            self._pending.clear()
            logger.info("Streamer disconnected")

    async def _handle_message(self, raw: str) -> None:
        try:
            case, fields = protocol.decode_message(raw)
        except protocol.ProtocolError as e:
            logger.warning("Dropping unparseable message: %s", e)
            return

        if case == "identify":
            await self._handle_identify(fields)
        elif case == "ping":
            await self._handle_ping(fields)
        elif case == "response":
            self._handle_response(fields)
        elif case == "event":
            self._handle_event(fields)
        else:
            logger.debug("Ignoring unhandled message case: %s", case)

    async def _handle_ping(self, fields: dict) -> None:
        sent_at_unix = protocol.from_apple_epoch(fields["sentAt"])
        self._approx_offset_s = time.time() - sent_at_unix
        await self._send(protocol.encode_pong(echoed_sent_at_unix_s=sent_at_unix))

    def _handle_event(self, fields: dict) -> None:
        try:
            event_case, event_fields = protocol.decode_event(fields)
        except protocol.ProtocolError as e:
            logger.warning("Dropping unparseable event: %s", e)
            return
        if event_case == "telemetry":
            self._handle_telemetry(event_fields)
        # Other event cases (state/log/status/scoreboard/...) aren't needed here -
        # moblin-remote only exists to bridge toast/bitrate/telemetry, not the
        # full remote-control surface.

    def _handle_telemetry(self, event_fields: dict) -> None:
        try:
            sample = protocol.decode_telemetry(event_fields)
        except (KeyError, TypeError) as e:
            logger.warning("Dropping malformed telemetry sample: %r (%s)", event_fields, e)
            return
        self._telemetry_buffer.append(sample)

    async def _handle_identify(self, fields: dict) -> None:
        authentication = fields.get("authentication", "")
        expected = protocol.hash_password(self._challenge, self._salt, self._password)
        if hmac.compare_digest(authentication, expected):
            self._identified = True
            await self._send(protocol.encode_identified_ok())
            logger.info("Streamer identified")
        else:
            logger.warning("Streamer sent the wrong password")
            await self._send(protocol.encode_identified_wrong_password())
            await self._ws.close()

    def _handle_response(self, fields: dict) -> None:
        request_id = fields.get("id")
        future = self._pending.pop(request_id, None)
        if future is None or future.done():
            return
        future.set_result(protocol.decode_result(fields))

    async def _send(self, message: str) -> None:
        if self._ws is None:
            return
        await self._ws.send(message)

    async def _send_request_for_ack(self, build_message, label: str) -> bool:
        if not self.is_connected():
            logger.warning("%s dropped, phone not connected", label)
            return False
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        await self._send(build_message(request_id))
        try:
            result = await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_S)
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            logger.warning("%s timed out waiting for ack", label)
            return False
        ok = result == "ok"
        if ok:
            logger.info("%s sent", label)
        else:
            logger.warning("%s acked with result=%s", label, result)
        return ok

    async def show_toast(self, title: str, sub_title: str | None = None, toast_type: str = "info") -> bool:
        label = f"Toast {title!r} ({toast_type})" + (f" - {sub_title}" if sub_title else "")
        return await self._send_request_for_ack(
            lambda request_id: protocol.encode_show_toast_request(request_id, title, sub_title, toast_type),
            label,
        )

    async def set_server_bitrate(self, bits_per_second: int | None) -> bool:
        label = f"Server bitrate {bits_per_second}"
        return await self._send_request_for_ack(
            lambda request_id: protocol.encode_set_server_bitrate_request(request_id, bits_per_second),
            label,
        )
