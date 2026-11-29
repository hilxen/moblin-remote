"""Wire format for Moblin's authenticated remote-control protocol, assistant side.

Moblin (the phone, "streamer") dials out to us ("assistant") over a WebSocket.
Messages are JSON objects with exactly one top-level key naming the case, whose
value is an object of that case's fields - this matches Swift's Codable
synthesis for an enum with labeled associated values, e.g.:

    {"hello": {"apiVersion": "0.1", "authentication": {"challenge": "..", "salt": ".."}}}
    {"identified": {"result": {"ok": {}}}}

A case with no associated values still encodes as an empty object, e.g.
{"ok": {}}, not the bare string "ok" - confirmed against the real Swift
implementation (Moblin/RemoteControl/RemoteControl.swift).
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any

API_VERSION = "0.1"

# Swift's default JSONEncoder/JSONDecoder Codable strategy for Date (.deferredToDate)
# is a Double in seconds since the Foundation/Cocoa reference date (2001-01-01T00:00:00Z)
# - NOT Unix epoch, despite looking like an ordinary timestamp. Moblin's toJson()/
# fromJson() use a bare JSONEncoder()/JSONDecoder() (confirmed against
# RemoteControl.swift), so every Date field on the wire (ping/pong/telemetry
# timestamps) needs this conversion, in both directions, or clock-offset math here
# would be silently off by exactly this many seconds.
_APPLE_EPOCH_OFFSET_S = 978307200  # 2001-01-01T00:00:00Z minus 1970-01-01T00:00:00Z


def to_apple_epoch(unix_epoch_s: float) -> float:
    return unix_epoch_s - _APPLE_EPOCH_OFFSET_S


def from_apple_epoch(apple_epoch_s: float) -> float:
    return apple_epoch_s + _APPLE_EPOCH_OFFSET_S


def hash_password(challenge: str, salt: str, password: str) -> str:
    """Reproduces Moblin's remoteControlHashPassword(challenge:salt:password:)."""
    first = hashlib.sha256((password + salt).encode()).digest()
    first_b64 = base64.b64encode(first).decode()
    second = hashlib.sha256((first_b64 + challenge).encode()).digest()
    return base64.b64encode(second).decode()


def encode_hello(challenge: str, salt: str) -> str:
    return json.dumps({
        "hello": {
            "apiVersion": API_VERSION,
            "authentication": {"challenge": challenge, "salt": salt},
        }
    })


def encode_identified_ok() -> str:
    return json.dumps({"identified": {"result": {"ok": {}}}})


def encode_identified_wrong_password() -> str:
    return json.dumps({"identified": {"result": {"wrongPassword": {}}}})


def encode_pong(echoed_sent_at_unix_s: float, replied_at_unix_s: float | None = None) -> str:
    """`echoed_sent_at_unix_s` must be the exact value decoded from the streamer's
    `ping`'s `sentAt` (round-tripped, not re-derived) so its RTT math lines up."""
    if replied_at_unix_s is None:
        replied_at_unix_s = time.time()
    return json.dumps({"pong": {
        "echoedSentAt": to_apple_epoch(echoed_sent_at_unix_s),
        "repliedAt": to_apple_epoch(replied_at_unix_s),
    }})


def encode_show_toast_request(request_id: int, title: str, sub_title: str | None, toast_type: str) -> str:
    data: dict[str, Any] = {"title": title, "type": {toast_type: {}}}
    if sub_title is not None:
        data["subTitle"] = sub_title
    return json.dumps({"request": {"id": request_id, "data": {"showToast": data}}})


def encode_set_server_bitrate_request(request_id: int, bits_per_second: int | None) -> str:
    data: dict[str, Any] = {}
    if bits_per_second is not None:
        data["bitsPerSecond"] = bits_per_second
    return json.dumps({"request": {"id": request_id, "data": {"setServerBitrate": data}}})


class ProtocolError(Exception):
    pass


def _unwrap_single_key(obj: Any, context: str) -> tuple[str, dict[str, Any]]:
    if not isinstance(obj, dict) or len(obj) != 1:
        raise ProtocolError(f"Expected a single-key object for {context}, got: {obj!r}")
    (case_name, fields), = obj.items()
    return case_name, fields or {}


def decode_message(raw: str) -> tuple[str, dict[str, Any]]:
    """Returns (case_name, fields) for a message sent by the streamer."""
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ProtocolError(f"Not valid JSON: {raw!r}") from e
    return _unwrap_single_key(obj, "top-level message")


def decode_event(fields: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Returns (event_case_name, event_fields) given the `fields` of an "event"
    top-level message, i.e. `{"data": {<eventCase>: {...}}}`."""
    return _unwrap_single_key(fields.get("data"), "event data")


def decode_telemetry(event_fields: dict[str, Any]) -> dict[str, Any]:
    """Returns the telemetry sample with capturedAt converted to Unix epoch seconds,
    given the fields of a `telemetry` event case (see decode_event()).

    `RemoteControlEvent.telemetry(data: RemoteControlTelemetry)` labels its
    associated value, so Swift's Codable synthesis nests the actual
    RemoteControlTelemetry fields one level deeper than an unlabeled case
    would - `{"data": {<fields>}}` - which decode_event() doesn't peel (it
    only unwraps the outer event envelope, not a case's own label)."""
    fields = event_fields.get("data", event_fields)
    location = fields.get("location") or {}
    return {
        "latitude": location.get("latitude"),
        "longitude": location.get("longitude"),
        "course": location.get("course"),
        "speed": location.get("speed"),
        "device_heading_degrees": fields.get("deviceHeadingDegrees"),
        "horizontal_accuracy": fields.get("horizontalAccuracy"),
        "captured_at": from_apple_epoch(fields["capturedAt"]),
    }


def decode_result(fields: dict[str, Any]) -> str:
    """Extracts the case name out of a RemoteControlResult field, e.g. {"ok": {}} -> "ok"."""
    result = fields.get("result")
    if not isinstance(result, dict) or not result:
        return "error"
    return next(iter(result))
