from prometheus_client import Counter, Gauge, Histogram

REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled", ["service", "method", "route", "status"]
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["service", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
IN_FLIGHT = Gauge("http_requests_in_flight", "Requests being handled", ["service"])
DOWNSTREAM_REQUESTS = Counter(
    "downstream_requests_total", "Calls to other services", ["service", "target", "outcome"]
)
DOWNSTREAM_LATENCY = Histogram(
    "downstream_request_duration_seconds",
    "Latency of calls to other services",
    ["service", "target"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
BUILD_INFO = Gauge("app_build_info", "Build metadata", ["service", "git_sha", "build_number", "version"])
FAULT_ACTIVE = Gauge("app_fault_active", "1 if any fault hook is active", ["service"])
