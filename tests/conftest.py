import os
import sys
from pathlib import Path

# Keep test runs out of Application Insights. load_dotenv() does not override a variable
# that is already set, so the empty value wins over the key in .env.
os.environ["APPLICATIONINSIGHTS_CONNECTION_STRING"] = ""
# Same trick for every external service: tests must never touch the real Cosmos DB,
# send real email or reach real sign-in providers.
for _name in ("COSMOS_ENDPOINT", "COSMOS_KEY", "ACS_CONNECTION_STRING", "EMAIL_SENDER",
              "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_ID",
              "MICROSOFT_CLIENT_SECRET", "PUBLIC_BASE_URL"):
    os.environ[_name] = ""

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Part H writes a SQLite log; keep test runs out of the real one.
import tempfile as _tempfile
os.environ["CONFIDENCE_DB_PATH"] = os.path.join(_tempfile.mkdtemp(), "confidence.db")

import pytest


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    from minutes_bot import security
    security.reset_limits()
    yield
    security.reset_limits()


@pytest.fixture
def signed_in():
    """Sign a test client up so it can call the protected endpoints."""
    def sign_in(client, email="tester@example.com"):
        response = client.post("/auth/signup", json={"name": "Tester", "email": email,
                                                     "password": "a-long-password"})
        assert response.status_code == 201, response.get_json()
        return client
    return sign_in


@pytest.fixture(autouse=True)
def _no_real_audio_cleanup(monkeypatch):
    """Tests fake the audio files, so skip the ffmpeg clean-up used by the Part H retry."""
    from minutes_bot import app as app_module
    monkeypatch.setattr(app_module, "enhance_audio", lambda path: path)


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch):
    """Meeting dates must be within the last 30 days, so pin "today" for stable tests."""
    from datetime import date
    from minutes_bot import app as app_module
    monkeypatch.setattr(app_module, "today", lambda: date(2026, 12, 3))
