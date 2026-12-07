import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env():
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


load_env()

ENDPOINT = os.environ.get("AWS_ENDPOINT_URL", "http://localhost:4566")
REGION = os.environ.get("AWS_DEFAULT_REGION", "ap-south-1")
ACCESS_KEY = os.environ.get("AWS_ACCESS_KEY_ID", "test")
SECRET_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "test")
UNIFIED_PRIMARY_URL = os.environ.get("UNIFIED_REDIS_PRIMARY_URL", "redis://127.0.0.1:6379")
UNIFIED_READER_URLS = [
    url.strip()
    for url in os.environ.get("UNIFIED_REDIS_READER_URL", "redis://127.0.0.1:6380,redis://127.0.0.1:6381").split(",")
    if url.strip()
]
GAME_CLUSTER_ENDPOINT = os.environ.get("GAME_REDIS_CLUSTER_CONFIG_ENDPOINT", "127.0.0.1:7101")
PAGE_SIZE = 500
CACHE_TTL_SECONDS = 5
SNAPSHOT_PAGES = 5
ID_PATTERN = r"^[A-Za-z0-9_-]+$"
