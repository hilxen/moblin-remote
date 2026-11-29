import json
import unittest

from moblin_remote import protocol


class HashPasswordTest(unittest.TestCase):
    def test_matches_moblins_swift_implementation(self):
        # Known-answer vector computed directly from Moblin's own
        # remoteControlHashPassword(challenge:salt:password:) (CryptoKit SHA256).
        # If this ever stops matching, the real app's hash algorithm changed
        # and the handshake will silently fail against a real phone.
        result = protocol.hash_password(challenge="abc123", salt="def456", password="mypassword")
        self.assertEqual(result, "YosFOKj3YNAO9b/M/yYf+8zcXjVzh/pb1vzgqxo2qiU=")


class MessageCodecTest(unittest.TestCase):
    def test_decode_message_shape(self):
        case, fields = protocol.decode_message('{"identify":{"authentication":"hash"}}')
        self.assertEqual(case, "identify")
        self.assertEqual(fields, {"authentication": "hash"})

    def test_decode_result_extracts_case_name(self):
        self.assertEqual(protocol.decode_result({"result": {"ok": {}}}), "ok")
        self.assertEqual(protocol.decode_result({"result": {"wrongPassword": {}}}), "wrongPassword")

    def test_encode_show_toast_omits_absent_subtitle(self):
        message = json.loads(protocol.encode_show_toast_request(1, "Low quality", None, "warning"))
        data = message["request"]["data"]["showToast"]
        self.assertNotIn("subTitle", data)
        self.assertEqual(data["type"], {"warning": {}})

    def test_encode_set_server_bitrate_with_value(self):
        message = json.loads(protocol.encode_set_server_bitrate_request(1, 5_000_000))
        self.assertEqual(message["request"]["data"]["setServerBitrate"], {"bitsPerSecond": 5_000_000})

    def test_encode_set_server_bitrate_nil_omits_field(self):
        message = json.loads(protocol.encode_set_server_bitrate_request(2, None))
        self.assertEqual(message["request"]["data"]["setServerBitrate"], {})

    def test_decode_event_unwraps_data(self):
        case, fields = protocol.decode_event({"data": {"telemetry": {"capturedAt": 0}}})
        self.assertEqual(case, "telemetry")
        self.assertEqual(fields, {"capturedAt": 0})


class AppleEpochTest(unittest.TestCase):
    def test_known_reference_date(self):
        # 2001-01-01T00:00:00Z is Apple's reference date (apple epoch 0) and is
        # exactly 978307200 Unix-epoch seconds - a widely-documented constant,
        # not something either side computes at runtime, so pin it directly.
        self.assertEqual(protocol.from_apple_epoch(0), 978307200)
        self.assertEqual(protocol.to_apple_epoch(978307200), 0)

    def test_round_trips(self):
        unix_s = 1_795_000_000.5
        self.assertAlmostEqual(protocol.from_apple_epoch(protocol.to_apple_epoch(unix_s)), unix_s)


class TelemetryCodecTest(unittest.TestCase):
    def test_decode_telemetry_converts_captured_at_and_field_names(self):
        # event_fields is what decode_event() hands us for a `telemetry` case -
        # RemoteControlEvent.telemetry(data: RemoteControlTelemetry) labels its
        # associated value, so the real fields are nested one level deeper
        # under "data", not flat. A flat fixture here would pass against a
        # broken implementation too and miss exactly this bug (it did, once).
        event_fields = {
            "data": {
                "location": {"latitude": 40.7, "longitude": -74.0, "course": 180.5, "speed": 12.3},
                "deviceHeadingDegrees": 181.2,
                "horizontalAccuracy": 5.0,
                "capturedAt": protocol.to_apple_epoch(1_795_000_000.0),
            }
        }
        sample = protocol.decode_telemetry(event_fields)
        self.assertEqual(sample["latitude"], 40.7)
        self.assertEqual(sample["longitude"], -74.0)
        self.assertEqual(sample["course"], 180.5)
        self.assertEqual(sample["speed"], 12.3)
        self.assertEqual(sample["device_heading_degrees"], 181.2)
        self.assertEqual(sample["horizontal_accuracy"], 5.0)
        self.assertAlmostEqual(sample["captured_at"], 1_795_000_000.0)

    def test_decode_telemetry_allows_null_device_heading(self):
        event_fields = {
            "data": {
                "location": {"latitude": 0, "longitude": 0, "course": 0, "speed": 0},
                "deviceHeadingDegrees": None,
                "horizontalAccuracy": 10.0,
                "capturedAt": 0,
            }
        }
        sample = protocol.decode_telemetry(event_fields)
        self.assertIsNone(sample["device_heading_degrees"])

    def test_full_message_round_trip_matches_real_swift_nesting(self):
        # The exact shape RemoteControlEvent.telemetry(data: RemoteControlTelemetry)
        # produces end to end: top-level "event" -> its own "data" label -> the
        # "telemetry" case -> ITS "data" label -> the actual fields. Caught a
        # real bug (KeyError on capturedAt) in production once; keep this as a
        # single assertion that the whole chain (decode_message -> decode_event
        # -> decode_telemetry) agrees on nesting, not just each piece alone.
        raw = json.dumps({
            "event": {
                "data": {
                    "telemetry": {
                        "data": {
                            "location": {
                                "latitude": 33.01,
                                "longitude": -117.11,
                                "course": -1,
                                "speed": 0,
                            },
                            "deviceHeadingDegrees": 143.9,
                            "horizontalAccuracy": 2.1,
                            "capturedAt": protocol.to_apple_epoch(1_795_000_000.0),
                        }
                    }
                }
            }
        })
        case, fields = protocol.decode_message(raw)
        self.assertEqual(case, "event")
        event_case, event_fields = protocol.decode_event(fields)
        self.assertEqual(event_case, "telemetry")
        sample = protocol.decode_telemetry(event_fields)
        self.assertEqual(sample["latitude"], 33.01)
        self.assertAlmostEqual(sample["captured_at"], 1_795_000_000.0)


class PongCodecTest(unittest.TestCase):
    def test_encode_pong_echoes_sent_at_and_converts_to_apple_epoch(self):
        sent_at_unix = 1_795_000_000.0
        message = json.loads(protocol.encode_pong(sent_at_unix, replied_at_unix_s=sent_at_unix + 0.05))
        pong = message["pong"]
        self.assertAlmostEqual(protocol.from_apple_epoch(pong["echoedSentAt"]), sent_at_unix)
        self.assertAlmostEqual(protocol.from_apple_epoch(pong["repliedAt"]), sent_at_unix + 0.05)


if __name__ == "__main__":
    unittest.main()
