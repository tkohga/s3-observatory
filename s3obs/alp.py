import json
import os
from urllib.request import Request, urlopen

class AlpClient:
    """Version-tolerant HTTP boundary for a separately running Seestar ALP."""
    def __init__(self):
        self.base = os.getenv("SEESTAR_ALP_URL", "http://127.0.0.1:5555").rstrip("/")
        self.goto_path = os.getenv("SEESTAR_ALP_GOTO_PATH", "/api/v1/telescope/0/goto")
        self.capture_path = os.getenv("SEESTAR_ALP_CAPTURE_PATH", "/api/v1/telescope/0/capture")

    def _post(self, path, payload):
        request = Request(self.base + path, data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read() or b"{}")

    def goto(self, ra, dec, target):
        return self._post(self.goto_path, {"ra": ra, "dec": dec, "target": target})

    def capture(self, exposure=10, frames=18):
        return self._post(self.capture_path, {"exposure": exposure, "frames": frames, "save_fits": True})
