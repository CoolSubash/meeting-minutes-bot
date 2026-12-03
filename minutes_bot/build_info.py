"""Which build is running. The deploy workflow writes build.json next to this file."""

import json
from functools import lru_cache
from pathlib import Path

BUILD_FILE = Path(__file__).with_name("build.json")


@lru_cache(maxsize=1)
def build_info() -> dict:
    try:
        data = json.loads(BUILD_FILE.read_text())
    except (OSError, ValueError):
        return {"commit": "local", "deployed_at": None, "source": "manual"}
    return {
        "commit": str(data.get("commit", "unknown"))[:7],
        "deployed_at": data.get("deployed_at"),
        "source": data.get("source", "github-actions"),
        "run_url": data.get("run_url"),
    }
