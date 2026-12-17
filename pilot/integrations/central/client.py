from __future__ import annotations

import contextlib
import json
import urllib.error
import urllib.request
from typing import Any

from pilot.config.monitor import get_central_request_log
from pilot.exceptions import BenchError
from pilot.internal.jsonl_log import utc_now


class CentralClientError(BenchError):
    """A Central call failed. `status_code` is Central's status when it answered
    and rejected; None when Central was unreachable. Callers need the two apart."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _error_detail(body: bytes) -> str:
    """The reason out of a Frappe error response, so a rejection is not a bare status."""
    try:
        payload = json.loads(body.decode())
    except (ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(payload, dict):
        return ""

    raw = payload.get("_server_messages")
    if raw:
        try:
            messages = [json.loads(item).get("message", "") for item in json.loads(raw)]
            if joined := ". ".join(m for m in messages if m):
                return joined
        except (ValueError, AttributeError, TypeError):
            pass

    # Frappe prefixes the exception class; the reason follows the colon.
    exception = payload.get("exception") or ""
    return exception.split(":", 1)[-1].strip() if ":" in exception else exception.strip()


def _status_message(status_code: int, body: bytes) -> str:
    """The status, plus the body when it is short plain text. A proxy in front of Central,
    such as Cloudflare, answers with plain text that names the block."""
    text = " ".join(body.decode(errors="replace").split())
    if not text or text.startswith("<") or len(text) > 200:
        return f"Frappe Cloud returned HTTP {status_code}."
    return f"Frappe Cloud returned HTTP {status_code}: {text}"


class CentralClient:
    """Central transport using this host's pilot token."""

    TOKEN_HEADER = "X-Pilot-Token"
    BILLING_API = "central.billing.api.billing_api"
    # Central turns AI on for the team and mints the key at its AI gateway inside the one call.
    AI_KEY_TIMEOUT_SECONDS = 60

    def datum_token(self) -> dict[str, Any]:
        """The JWT to present to Datum, for metrics and logs alike, plus its TTL, resource
        id and this region's endpoint. Datum tells the two apart by route, not by token."""
        return self.forward("central.api.pilot.datum_token", "GET")

    def storage_regions(self) -> dict[str, str]:
        """Each region Frappe object storage serves now, mapped to its S3 endpoint."""
        return self.forward("central.api.pilot.storage_regions", "GET")

    def notify_central(
        self,
        event: str,
        message: str,
        context: dict | None = None,
        reference_name: str | None = None,
        reference_doctype: str | None = None,
    ) -> Any:
        """Report a bench event to Central. Central deduplicates repeats per ``reference_name``."""
        body = {
            "event_type": event,
            "message": message,
            "context": context or {},
            "reference_name": reference_name,
        }
        if reference_doctype:
            body["reference_doctype"] = reference_doctype
        return self.forward("central.notification.api.report_pilot_event", "POST", body)

    def is_server_access_locked(self) -> bool:
        """Whether Central locks access to this server past its sites, as for an open free trial."""
        return bool(self.forward("central.api.pilot.get_server_access", "GET")["is_locked"])

    def get_github_status(self) -> dict[str, Any]:
        """The GitHub connection status."""
        return self.forward("central.api.integrations.github.status", "GET")

    def start_github_connection(self, return_url: str) -> str:
        """Start a GitHub connection and return its URL."""
        return self.forward(
            "central.api.integrations.github.start_connection", "POST", {"return_url": return_url}
        )["url"]

    def get_github_repositories(self) -> list[dict[str, Any]]:
        """The connected GitHub repositories."""
        return self.forward("central.api.integrations.github.repositories", "GET")

    def get_github_repository_token(self, repository: str) -> dict[str, str]:
        """A token for one GitHub repository."""
        return self.forward(
            "central.api.integrations.github.repository_token", "POST", {"repository": repository}
        )

    def disconnect_github(self) -> None:
        """Disconnect GitHub."""
        self.forward("central.api.integrations.github.disconnect", "POST", {})

    def get_bundled_ai_credits(self) -> int:
        """The whole US dollars of AI usage a month that come with this server's plan, 0 for none."""
        return self.forward(f"{self.BILLING_API}.get_bundled_ai_credits", "GET")["credits"]

    def create_ai_key(self, cap: int) -> dict[str, Any]:
        """Mint this server's AI key under its team, with a monthly cap in whole US dollars. The
        answer holds the secret, which Central shows once."""
        return self.forward(
            f"{self.BILLING_API}.create_ai_key", "POST", {"cap": cap}, timeout=self.AI_KEY_TIMEOUT_SECONDS
        )

    def set_ai_credit_cap(self, cap: int) -> dict[str, Any]:
        """Set the monthly cap of this server's AI key, in whole US dollars."""
        return self.forward(f"{self.BILLING_API}.set_ai_credit_cap", "POST", {"cap": cap})

    def forward(
        self, method_path: str, http_method: str, data: dict[str, Any] | None = None, timeout: float = 10
    ) -> Any:
        """Call a Central pilot-API method, returning its result with the
        ``{"message": ...}`` envelope unwrapped. The caller decides what's reachable."""
        endpoint, token = self._credentials()

        # Cloudflare's Browser Integrity Check blocks urllib's default User-Agent with HTTP 403.
        headers = {self.TOKEN_HEADER: token, "User-Agent": "pilot"}
        body = None
        if data is not None:
            # Frappe dispatches a body-level cmd before the method in the URL.
            data = data.copy()
            data.pop("cmd", None)
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode()

        url = f"{endpoint}/api/method/{method_path}"
        request = urllib.request.Request(url, data=body, method=http_method, headers=headers)
        try:
            payload = self._send(request, endpoint, timeout)
        except CentralClientError:
            self._record(method_path, "failed")
            raise
        self._record(method_path, "ok")

        if isinstance(payload, dict) and "message" in payload:
            return payload["message"]
        return payload

    @staticmethod
    def _send(request: urllib.request.Request, endpoint: str, timeout: float = 10) -> Any:
        """One request. Raises CentralClientError when Central rejects it or cannot be reached."""
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            body = exc.read()
            raise CentralClientError(
                _error_detail(body) or _status_message(exc.code, body), status_code=exc.code
            ) from exc
        except urllib.error.URLError as exc:
            raise CentralClientError(f"Cannot reach Frappe Cloud at {endpoint}: {exc.reason}") from exc
        # A response that stalls after the connection opens times out outside URLError.
        except TimeoutError as exc:
            raise CentralClientError("Frappe Cloud did not answer in time. Try again in a minute.") from exc
        except ValueError as exc:
            raise CentralClientError(
                "Frappe Cloud sent a response that could not be read. Try again in a minute."
            ) from exc
        return payload

    @staticmethod
    def _record(method_path: str, result: str) -> None:
        """Write the result of the call locally. The monitor sends the counts to Datum."""
        with contextlib.suppress(OSError):
            get_central_request_log().append(
                {"time": utc_now(), "method": method_path.rsplit(".", 1)[-1], "result": result}
            )

    def _credentials(self) -> tuple[str, str]:
        """From instance metadata, which owns them. Nothing is persisted."""
        from pilot.integrations.central.metadata import InstanceMetadata

        credentials = InstanceMetadata().get_credentials()
        if credentials is None:
            raise CentralClientError("This host has no Frappe Cloud credential in its instance metadata.")

        return credentials["central_endpoint"].rstrip("/"), credentials["central_auth_token"]
