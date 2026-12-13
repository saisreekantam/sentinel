import os
from dataclasses import dataclass, field


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _secret(name: str, default: str = "") -> str:
    """Value of NAME, or the contents of the file named by NAME_FILE.

    In Kubernetes the Vault Agent renders secrets to files under /vault/secrets,
    so credentials never appear in the pod spec or in a Kubernetes Secret.
    """
    path = os.environ.get(f"{name}_FILE")
    if path:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    service_name: str = field(default_factory=lambda: _env("SERVICE_NAME", "unknown"))
    # Injected by Jenkins at build time (Docker build-arg) and again as pod labels.
    git_sha: str = field(default_factory=lambda: _env("GIT_SHA", "dev"))
    build_number: str = field(default_factory=lambda: _env("BUILD_NUMBER", "0"))
    app_version: str = field(default_factory=lambda: _env("APP_VERSION", "1.0.0"))
    database_url: str = field(default_factory=lambda: _secret("DATABASE_URL", "sqlite://"))
    db_pool_size: int = field(default_factory=lambda: int(_env("DB_POOL_SIZE", "10")))
    db_pool_timeout: float = field(default_factory=lambda: float(_env("DB_POOL_TIMEOUT", "5")))
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", ""))
    http_timeout: float = field(default_factory=lambda: float(_env("HTTP_TIMEOUT", "3")))
    fault_file: str = field(default_factory=lambda: _env("FAULT_FILE", "/etc/faults/faults.json"))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))


settings = Settings()
