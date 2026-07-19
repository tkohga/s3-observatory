import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from s3obs.alp import AlpClient, AlpError


class Response:
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self): return json.dumps(self.value).encode()


class AlpClientTests(unittest.TestCase):
    @patch("s3obs.alp.urlopen")
    def test_connected_uses_alpaca_endpoint(self, opened):
        opened.return_value = Response({"Value": True, "ErrorNumber": 0})
        client = AlpClient(base="http://alp:5555", device=2)
        self.assertTrue(client.connected())
        request = opened.call_args.args[0]
        self.assertIn("/api/v1/telescope/2/connected?", request.full_url)
        self.assertEqual(request.method, "GET")

    @patch("s3obs.alp.urlopen")
    def test_goto_uses_action_contract_and_j2000(self, opened):
        opened.return_value = Response({"Value": True, "ErrorNumber": 0})
        client = AlpClient(base="http://alp:5555", device=1)
        self.assertTrue(client.goto(210.8, 54.3, "M101"))
        request = opened.call_args.args[0]
        form = parse_qs(request.data.decode())
        self.assertEqual(request.method, "PUT")
        self.assertEqual(form["Action"], ["goto_target"])
        parameters = json.loads(form["Parameters"][0])
        self.assertEqual(parameters["target_name"], "M101")
        self.assertTrue(parameters["is_j2000"])

    @patch("s3obs.alp.urlopen")
    def test_capture_starts_stack(self, opened):
        opened.return_value = Response({"Value": True, "ErrorNumber": 0})
        client = AlpClient(base="http://alp:5555")
        client.capture(10, 18)
        form = parse_qs(opened.call_args.args[0].data.decode())
        self.assertEqual(form["Action"], ["start_stack"])
        self.assertEqual(json.loads(form["Parameters"][0]), {"restart": True})

    @patch("s3obs.alp.urlopen")
    def test_auto_discovers_connected_device_and_telemetry(self, opened):
        opened.side_effect = [
            Response({"Value": False, "ErrorNumber": 0}),
            Response({"Value": True, "ErrorNumber": 0}),
            Response({"Value": {"result": {
                "View": {"target_name": "10P"},
                "Stack": {"state": "working", "stacked_frame": 4, "dropped_frame": 1},
                "Exposure": {"exp_ms": 60000},
            }}, "ErrorNumber": 0}),
        ]
        status = AlpClient(base="http://alp:5555").status()
        self.assertTrue(status["connected"])
        self.assertEqual(status["device"], 2)
        self.assertEqual(status["telemetry"]["target"], "10P")
        self.assertEqual(status["telemetry"]["exposure_seconds"], 60)
        self.assertEqual(status["telemetry"]["stacked_frames"], 4)
        self.assertEqual(AlpClient(base="http://alp:5555", device=2).image_url,
                         "http://127.0.0.1:7556/2/vid")

    @patch("s3obs.alp.urlopen")
    def test_stop_capture_uses_stop_stack_action(self, opened):
        opened.return_value = Response({"Value": True, "ErrorNumber": 0})
        client = AlpClient(base="http://alp:5555", device=2)
        client.stop_capture()
        form = parse_qs(opened.call_args.args[0].data.decode())
        self.assertEqual(form["Action"], ["stop_stack"])

    @patch("s3obs.alp.urlopen")
    def test_device_error_is_raised(self, opened):
        opened.return_value = Response({"Value": None, "ErrorNumber": 7, "ErrorMessage": "offline"})
        with self.assertRaisesRegex(AlpError, "offline"):
            AlpClient(base="http://alp:5555").connected()


if __name__ == "__main__": unittest.main()
