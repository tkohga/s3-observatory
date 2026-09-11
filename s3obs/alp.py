import json
import os
import threading
from urllib.error import HTTPError, URLError
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class AlpError(RuntimeError):
    """A connection or device error returned by Seestar ALP."""


class AlpClient:
    """Small, version-tolerant client for a separately running Seestar ALP."""

    def __init__(self, base=None, device=None, image_url=None, timeout=5):
        self.base = (base or os.getenv("SEESTAR_ALP_URL", "http://127.0.0.1:5555")).rstrip("/")
        configured = device if device is not None else os.getenv("SEESTAR_ALP_DEVICE", "auto")
        self.auto_device = str(configured).lower() == "auto"
        self.device = 1 if self.auto_device else int(configured)
        self._image_url = image_url or os.getenv("SEESTAR_ALP_IMAGE_URL")
        self.image_base = os.getenv("SEESTAR_ALP_IMAGE_BASE", "http://127.0.0.1:7556").rstrip("/")
        self.device_base = os.getenv("SEESTAR_DEVICE_URL", "").rstrip("/")
        self.timeout = timeout
        self._transaction = 0
        self._lock = threading.Lock()

    @property
    def action_url(self):
        return f"{self.base}/api/v1/telescope/{self.device}/action"

    @property
    def image_url(self):
        return self._image_url or f"{self.image_base}/{self.device}/vid"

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

    def connected(self, device=None):
        device = self.device if device is None else int(device)
        query = urlencode({"ClientID": 1, "ClientTransactionID": self._next_transaction()})
        request = Request(
            f"{self.base}/api/v1/telescope/{device}/connected?{query}",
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

    def stop_capture(self):
        return self.action(
            "method_sync",
            {"method": "iscope_stop_view", "params": {"stage": "Stack"}},
        )

    def event_state(self):
        value = self.action("get_event_state")
        if isinstance(value, dict):
            return value.get("result", value)
        return {}

    @staticmethod
    def summarize_events(events):
        stack = events.get("Stack", {})
        exposure = events.get("Exposure", {})
        view = events.get("View", {})
        plate_solve = events.get("PlateSolve", {})
        scheduler = events.get("scheduler", {})
        save_image = events.get("SaveImage", {})
        output = stack.get("output_file", {})
        files = output.get("files", []) if isinstance(output, dict) else []
        output_path = output.get("path", "") if isinstance(output, dict) else ""
        latest = files[0].get("name") if files else (
            save_image.get("filename") or stack.get("jpg_name"))
        remote_path = save_image.get("fullname")
        if not remote_path and output_path and latest:
            remote_path = f"{output_path.rstrip('/')}/{latest}"
        inferred_target = output_path.rstrip("/").rsplit("/", 1)[-1] if output_path else None
        solved = plate_solve.get("result", {}).get("ra_dec") or plate_solve.get("ra_dec") or [None, None]
        exposure_seconds = (
            (exposure.get("exp_ms") or 0) / 1000
            if exposure.get("exp_ms") is not None
            else (exposure.get("exp_us") or 0) / 1_000_000
        )
        return {
            "target": view.get("target_name") or inferred_target,
            "tracking": events.get("ScopeTrack", {}).get("tracking"),
            "stack_state": stack.get("state", "idle"),
            "is_stacking": bool(scheduler.get("is_stacking")) and stack.get("state") != "cancel",
            "stacked_frames": stack.get("stacked_frame", 0),
            "dropped_frames": stack.get("dropped_frame", 0),
            "exposure_seconds": exposure_seconds,
            "last_image": latest,
            "last_image_path": remote_path,
            "solved_ra_hours": solved[0],
            "solved_dec_deg": solved[1],
            "error": stack.get("error") if stack.get("error") not in (None, "no error") else None,
        }

    def download_file(self, remote_path, destination, max_bytes=512 * 1024 * 1024):
        if not self.device_base: raise AlpError("SEESTAR_DEVICE_URLが設定されていません")
        clean = str(remote_path or "").strip().lstrip("/")
        if not clean or ".." in Path(clean).parts: raise AlpError("画像パスが不正です")
        request = Request(f"{self.device_base}/{quote(clean, safe='/')}", method="GET")
        destination, written = Path(destination), 0
        temporary = destination.with_suffix(destination.suffix + ".part")
        try:
            with urlopen(request, timeout=max(30, self.timeout)) as response:
                length = int(response.headers.get("Content-Length", 0) or 0)
                if length > max_bytes: raise AlpError("画像ファイルが大きすぎます")
                destination.parent.mkdir(parents=True, exist_ok=True)
                with temporary.open("wb") as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk: break
                        written += len(chunk)
                        if written > max_bytes: raise AlpError("画像ファイルが大きすぎます")
                        output.write(chunk)
            temporary.replace(destination)
            return written
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def status(self):
        try:
            connected = False
            candidates = range(1, 5) if self.auto_device else (self.device,)
            for candidate in candidates:
                try:
                    if self.connected(candidate):
                        self.device, connected = candidate, True
                        break
                except AlpError:
                    continue
            telemetry = self.summarize_events(self.event_state()) if connected else {}
            return {
                "online": True,
                "connected": connected,
                "device": self.device,
                "message": "Seestar接続済み" if connected else "ALP稼働中・Seestar未接続",
                "telemetry": telemetry,
            }
        except AlpError as exc:
            return {
                "online": False,
                "connected": False,
                "device": self.device,
                "message": str(exc),
                "telemetry": {},
            }
