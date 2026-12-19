import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
LINES = {
    (x["language"], x["id"]): x for x in json.loads((ROOT / "lines.json").read_text())
}
IDS = sorted({x[1] for x in LINES})
BUILTINS = {
    "GEMINI_API_KEY": "https://generativelanguage.googleapis.com/v1beta",
    "OPENAI_API_KEY": "https://api.openai.com/v1",
    "ELEVENLABS_API_KEY": "https://api.elevenlabs.io/v1",
}


def valid_url(url):
    u = urlsplit(url)
    return (
        u.scheme == "https"
        and u.hostname
        and not u.username
        and not u.password
        and not u.query
        and not u.fragment
        and re.fullmatch(r"https://[a-zA-Z0-9.:-]+(?:/[a-zA-Z0-9_./-]+)?", url)
        and ".." not in url
        and not url.endswith("/")
    )


def database_url():
    url = os.getenv("DATABASE_URL", "sqlite:///./alivora.db")
    return re.sub("^postgres(ql)?://", "postgresql+psycopg://", url)


class Settings:
    def __init__(self):
        self.url = os.getenv("PUBLIC_URL", "").rstrip("/")
        self.secure = self.url.startswith("https://")
        if not (
            valid_url(self.url)
            and not urlsplit(self.url).path
            or re.fullmatch(r"http://(localhost|127\.0\.0\.1)(:\d+)?", self.url)
        ):
            raise RuntimeError(
                "Set PUBLIC_URL to the external HTTPS origin or loopback development origin"
            )
        self.password = os.environ.get("ADMIN_PASSWORD", "")
        if len(self.password) < 16:
            raise RuntimeError("Set ADMIN_PASSWORD with at least 16 characters")
        self.urls = BUILTINS.copy()
        extra = json.loads(os.getenv("EXTRA_PROVIDER_URLS", "{}"))
        for key, url in extra.items():
            if (
                key in self.urls
                or not re.fullmatch("[A-Z][A-Z0-9_]*_API_KEY", key)
                or not valid_url(url)
            ):
                raise RuntimeError("Invalid extra provider mapping")
            self.urls[key] = url

        def numeric(name, default, low, high, cast=int):
            n = cast(os.getenv(name, str(default)))
            if not low <= n <= high:
                raise RuntimeError("Invalid setting " + name)
            return n

        self.cache_bytes = numeric("RECORDING_CACHE_MAX_BYTES", 104857600, 1, 2**40)
        self.reg = numeric("REGISTRATIONS_PER_HOUR", 5, 1, 10000)
        self.login = numeric("LOGIN_ATTEMPTS_PER_MINUTE", 5, 1, 100)
        self.ttl = numeric("SESSION_HOURS", 8, 1, 48) * 3600
        self.timeout = numeric("PROVIDER_TIMEOUT_SECONDS", 12, 1, 45, float)
        self.retries = numeric("PROVIDER_RETRIES", 1, 0, 3)
        self.failures = numeric("BREAKER_FAILURES", 3, 1, 100)
        self.cooldown = numeric("BREAKER_SECONDS", 60, 1, 3600)
        self.prices = [
            numeric(k, 0, 0, 1000000, float)
            for k in (
                "CHAT_INPUT_USD_PER_MILLION",
                "CHAT_OUTPUT_USD_PER_MILLION",
                "TTS_USD_PER_THOUSAND",
            )
        ]
        self.banned = {
            v.strip().casefold()
            for v in os.getenv("NAME_BLOCKLIST", "").split(",")
            if v.strip()
        }

    def key(self, provider):
        if self.urls.get(provider.key_env_name) != provider.base_url:
            return ""
        return os.getenv(provider.key_env_name, "").strip()


def private_logs():
    # Never format request paths, exception strings, HTTP bodies, SQL parameters or credentials.
    for name in (
        "httpx",
        "httpcore",
        "uvicorn.access",
        "uvicorn.error",
        "sqlalchemy.engine",
        "multipart",
        "python_multipart",
        "fastapi",
        "starlette",
    ):
        logger = logging.getLogger(name)
        logger.handlers = [logging.NullHandler()]
        logger.propagate = False
        logger.setLevel(logging.CRITICAL + 1)
