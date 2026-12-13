"""Fault hooks used by the Sentinel benchmark.

Faults come from a JSON file (mounted from a Kubernetes ConfigMap), so they
can be switched on and off without restarting pods. Environment variables
give the defaults. Example file:

    {"latency_ms": 800, "error_rate": 0.3, "cpu_burn_ms": 0, "leak_kb_per_request": 0}

With no file and no env vars, every fault is off.
"""

import json
import os
import random
import threading
import time
from dataclasses import dataclass

from .config import settings
from .logging import get_logger

log = get_logger("shop.faults")


@dataclass
class FaultState:
    latency_ms: int = 0
    error_rate: float = 0.0
    cpu_burn_ms: int = 0
    leak_kb_per_request: int = 0

    @classmethod
    def from_env(cls) -> "FaultState":
        return cls(
            latency_ms=int(os.environ.get("FAULT_LATENCY_MS", "0")),
            error_rate=float(os.environ.get("FAULT_ERROR_RATE", "0")),
            cpu_burn_ms=int(os.environ.get("FAULT_CPU_BURN_MS", "0")),
            leak_kb_per_request=int(os.environ.get("FAULT_LEAK_KB_PER_REQUEST", "0")),
        )

    def active(self) -> bool:
        return any((self.latency_ms, self.error_rate, self.cpu_burn_ms, self.leak_kb_per_request))


class InjectedFault(Exception):
    """Raised when the error-rate fault fires; the app turns it into HTTP 500."""


class FaultInjector:
    _RELOAD_EVERY_S = 2.0

    def __init__(self, path: str):
        self._path = path
        self._lock = threading.Lock()
        self._state = FaultState.from_env()
        self._mtime: float | None = None
        self._checked_at = 0.0
        self._leak: list[bytes] = []

    def state(self) -> FaultState:
        now = time.monotonic()
        if now - self._checked_at >= self._RELOAD_EVERY_S:
            with self._lock:
                self._checked_at = now
                self._reload()
        return self._state

    def _reload(self) -> None:
        try:
            mtime = os.stat(self._path).st_mtime
        except OSError:
            return
        if mtime == self._mtime:
            return
        self._mtime = mtime
        try:
            with open(self._path) as fh:
                data = json.load(fh) or {}
            base = FaultState.from_env()
            new = FaultState(**{**base.__dict__, **{k: v for k, v in data.items() if k in base.__dict__}})
        except (OSError, ValueError, TypeError) as exc:
            log.warning("could not parse fault file", extra={"fault_file": self._path, "error": str(exc)})
            return
        if new != self._state:
            log.warning("fault configuration changed", extra={"faults": new.__dict__})
        self._state = new

    def apply(self) -> None:
        """Run before each request handler. May sleep, burn CPU, leak or raise."""
        s = self.state()
        if not s.active():
            return
        if s.latency_ms:
            time.sleep(s.latency_ms / 1000)
        if s.cpu_burn_ms:
            end = time.perf_counter() + s.cpu_burn_ms / 1000
            while time.perf_counter() < end:
                pass
        if s.leak_kb_per_request:
            self._leak.append(b"x" * (s.leak_kb_per_request * 1024))
        if s.error_rate and random.random() < s.error_rate:
            raise InjectedFault("injected fault")

    def set(self, **values) -> None:
        """For tests: override the current state directly."""
        with self._lock:
            self._state = FaultState(**{**self._state.__dict__, **values})
            self._checked_at = time.monotonic() + 3600  # don't reload over the override

    def reset(self) -> None:
        with self._lock:
            self._state = FaultState()
            self._leak.clear()
            self._checked_at = time.monotonic() + 3600


faults = FaultInjector(settings.fault_file)
