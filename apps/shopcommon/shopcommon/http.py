"""HTTP client for calls between services.

Propagates the request id so one user request can be followed across services
in Kibana, and logs every downstream failure with the target service name.
Those logs become dependency evidence for Sentinel.
"""

import time

import httpx

from .config import settings
from .logging import get_logger, request_id_var
from .metrics import DOWNSTREAM_LATENCY, DOWNSTREAM_REQUESTS

log = get_logger("shop.http")


class DownstreamError(Exception):
    def __init__(self, target: str, status: int | None, detail: str):
        super().__init__(f"{target}: {detail}")
        self.target = target
        self.status = status
        self.detail = detail


class ServiceClient:
    def __init__(self, target: str, base_url: str, transport: httpx.BaseTransport | None = None):
        self.target = target
        self._client = httpx.Client(base_url=base_url, timeout=settings.http_timeout, transport=transport)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = kwargs.pop("headers", {}) or {}
        headers["X-Request-ID"] = request_id_var.get()
        start = time.perf_counter()
        outcome = "error"
        try:
            resp = self._client.request(method, path, headers=headers, **kwargs)
            outcome = str(resp.status_code)
            if resp.status_code >= 500:
                log.error(
                    "downstream returned server error",
                    extra={"target_service": self.target, "path": path, "status": resp.status_code},
                )
                raise DownstreamError(self.target, resp.status_code, f"HTTP {resp.status_code}")
            return resp
        except httpx.TimeoutException as exc:
            outcome = "timeout"
            log.error("downstream timeout", extra={"target_service": self.target, "path": path})
            raise DownstreamError(self.target, None, "timeout") from exc
        except httpx.TransportError as exc:
            log.error(
                "downstream unreachable",
                extra={"target_service": self.target, "path": path, "error": str(exc)},
            )
            raise DownstreamError(self.target, None, "unreachable") from exc
        finally:
            DOWNSTREAM_REQUESTS.labels(settings.service_name, self.target, outcome).inc()
            DOWNSTREAM_LATENCY.labels(settings.service_name, self.target).observe(time.perf_counter() - start)

    def get(self, path: str, **kw) -> httpx.Response:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw) -> httpx.Response:
        return self.request("POST", path, **kw)

    def close(self) -> None:
        self._client.close()
