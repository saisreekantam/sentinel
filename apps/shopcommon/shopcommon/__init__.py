"""Shared plumbing for the shop microservices.

Every service gets the same structured JSON logging, Prometheus metrics,
request-id propagation, health endpoints and fault hooks, so that Sentinel
sees uniform telemetry regardless of which service misbehaves.
"""

from .app import create_app
from .config import settings
from .faults import faults
from .http import ServiceClient
from .logging import get_logger

__all__ = ["create_app", "settings", "faults", "ServiceClient", "get_logger"]
