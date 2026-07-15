import json
import os
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class AlpError(RuntimeError):
    """A connection or device error returned by Seestar ALP."""


class AlpClient:
    """Small, version-tolerant client for a separately running Seestar ALP."""

    def __init__(self, base=None, device=None, image_url=None, timeout=5):
        self.base = (base or os.getenv("SEESTAR_ALP_URL", "http://127.0.0.1:5555")).rstrip("/")
        self.device = int(device if device is not None else os.getenv("SEESTAR_ALP_DEVICE", "1"))
        self.image_url = image_url or os.getenv(
            "SEESTAR_ALP_IMAGE_URL", f"http://127.0.0.1:7556/{self.device}/vid"
        )
        self.timeout = timeout
        self._transaction = 0
        self._lock = threading.Lock()

    @property
    def action_url(self):
        return f"{self.base}/api/v1/telescope/{self.device}/action"

    def _next_transaction(self):
        with self._lock:
            self._transaction += 1
            return self._transaction

    def _request_json(self, request):
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read() or b"{}")
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise AlpError(f"Seestar ALPへ接続できません: {exc}") from exc

    def connected(self):
        query = urlencode({"ClientID": 1, "ClientTransactionID": self._next_transaction()})
        request = Request(
            f"{self.base}/api/v1/telescope/{self.device}/connected?{query}",
            method="GET",
        )
        envelope = self._request_json(request)
        self._check(envelope)
        return bool(envelope.get("Value"))

    def action(self, name, parameters=None):
        payload = {
            "Action": name,
            "Parameters": json.dumps(parameters or {}),
            "ClientID": "1",
            "ClientTransactionID": str(self._next_transaction()),
        }
        request = Request(
            self.action_url,
            data=urlencode(payload).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="PUT",
        )
        envelope = self._request_json(request)
        self._check(envelope)
        return envelope.get("Value")

    @staticmethod
    def _check(envelope):
        error_number = int(envelope.get("ErrorNumber", 0) or 0)
        if error_number:
            message = envelope.get("ErrorMessage") or f"ALP error {error_number}"
            raise AlpError(message)

    def goto(self, ra, dec, target):
        return self.action(
            "goto_target",
            {"ra": ra, "dec": dec, "target_name": target, "is_j2000": True},
        )

    def capture(self, exposure=10, frames=18):
        # ALP controls exposure cadence in the telescope's stack settings. S3 keeps
        # exposure/frames as mission metadata until per-frame control is available.
        return self.action("start_stack", {"restart": True})

    def status(self):
        try:
            connected = self.connected()
            return {
                "online": True,
                "connected": connected,
                "device": self.device,
                "message": "Seestar接続済み" if connected else "ALP稼働中・Seestar未接続",
            }
        except AlpError as exc:
            return {
                "online": False,
                "connected": False,
                "device": self.device,
                "message": str(exc),
            }
