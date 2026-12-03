"""Password reset, session revocation, rate limits, security headers, Google/Microsoft sign-in."""
import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest

from minutes_bot import app as app_module
from minutes_bot import auth, mailer, storage

ACCOUNT = {"name": "Maya Lee", "email": "maya@example.com", "password": "correct-horse"}


@pytest.fixture
def client():
    storage.reset_store()
    return app_module.app.test_client()


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send_password_reset",
                        lambda to, name, link, minutes: sent.append({"to": to, "link": link}) or True)
    return sent


def reset_token(link: str) -> str:
    return parse_qs(urlparse(link).query)["reset"][0]


# ---------------------------------------------------------------- forgot / reset

def test_forgot_password_answers_the_same_for_unknown_emails(client, outbox):
    client.post("/auth/signup", json=ACCOUNT)
    known = client.post("/auth/forgot", json={"email": "maya@example.com"}).get_json()
    unknown = client.post("/auth/forgot", json={"email": "nobody@example.com"}).get_json()
    assert known == unknown
    assert [m["to"] for m in outbox] == ["maya@example.com"]


def test_reset_link_sets_a_new_password_once_and_signs_out_other_devices(client, outbox):
    laptop = client
    laptop.post("/auth/signup", json=ACCOUNT)
    phone = app_module.app.test_client()
    phone.post("/auth/signin", json=ACCOUNT)
    assert phone.get("/auth/me").get_json()["user"] is not None

    anonymous = app_module.app.test_client()
    anonymous.post("/auth/forgot", json={"email": "maya@example.com"})
    token = reset_token(outbox[-1]["link"])

    saved = storage.get_store().get_user(auth._user_id("maya@example.com"))
    assert token.split(".", 1)[1] not in json.dumps(saved)  # only a hash is stored

    response = anonymous.post("/auth/reset", json={"token": token, "password": "brand-new-pass"})
    assert response.status_code == 200
    assert anonymous.get("/auth/me").get_json()["user"]["email"] == "maya@example.com"

    assert phone.get("/auth/me").get_json()["user"] is None      # revoked
    assert laptop.get("/auth/me").get_json()["user"] is None     # revoked
    assert anonymous.post("/auth/reset", json={"token": token, "password": "another-pass"}).status_code == 400
    assert client.post("/auth/signin", json={**ACCOUNT, "password": "brand-new-pass"}).status_code == 200
    assert client.post("/auth/signin", json=ACCOUNT).status_code == 401


def test_reset_link_expires(client, outbox, monkeypatch):
    client.post("/auth/signup", json=ACCOUNT)
    client.post("/auth/forgot", json={"email": "maya@example.com"})
    token = reset_token(outbox[-1]["link"])
    later = time.time() + auth.RESET_MINUTES * 60 + 1
    monkeypatch.setattr(auth, "_now", lambda: int(later))
    assert client.post("/auth/reset", json={"token": token, "password": "brand-new-pass"}).status_code == 400


@pytest.mark.parametrize("token", ["", "garbage", "abc.def", "." * 5])
def test_bad_reset_tokens_are_rejected(client, token):
    assert client.post("/auth/reset", json={"token": token, "password": "brand-new-pass"}).status_code == 400


# ---------------------------------------------------------------- sessions

def test_sign_out_everywhere_ends_every_session(client):
    client.post("/auth/signup", json=ACCOUNT)
    other = app_module.app.test_client()
    other.post("/auth/signin", json=ACCOUNT)
    assert client.post("/auth/signout-all").status_code == 200
    assert other.get("/auth/me").get_json()["user"] is None
    assert other.get("/meetings").status_code == 401


def test_change_password_needs_the_current_one_and_keeps_this_device(client):
    client.post("/auth/signup", json=ACCOUNT)
    other = app_module.app.test_client()
    other.post("/auth/signin", json=ACCOUNT)
    bad = client.post("/auth/password", json={"current_password": "nope", "new_password": "brand-new-pass"})
    assert bad.status_code == 401
    ok = client.post("/auth/password", json={"current_password": ACCOUNT["password"],
                                             "new_password": "brand-new-pass"})
    assert ok.status_code == 200
    assert client.get("/auth/me").get_json()["user"] is not None
    assert other.get("/auth/me").get_json()["user"] is None


def test_idle_sessions_expire(client, monkeypatch):
    client.post("/auth/signup", json=ACCOUNT)
    later = time.time() + auth.IDLE_SECONDS + 5
    monkeypatch.setattr(auth, "_now", lambda: int(later))
    assert client.get("/auth/me").get_json()["user"] is None


def test_password_equal_to_email_is_rejected(client):
    response = client.post("/auth/signup", json={**ACCOUNT, "password": "maya@example.com"})
    assert response.status_code == 400


# ---------------------------------------------------------------- abuse protection and headers

def test_repeated_wrong_passwords_lock_the_account_for_a_while(client):
    client.post("/auth/signup", json=ACCOUNT)
    attacker = app_module.app.test_client()
    for _ in range(6):
        assert attacker.post("/auth/signin", json={**ACCOUNT, "password": "wrong-pass"}).status_code == 401
    assert attacker.post("/auth/signin", json=ACCOUNT).status_code == 429


def test_cross_site_writes_are_blocked(client):
    response = client.post("/auth/signin", json=ACCOUNT, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    same = client.post("/auth/signin", json=ACCOUNT, headers={"Origin": "http://localhost"})
    assert same.status_code == 401  # reached the handler (wrong user), not blocked


def test_security_headers_are_set(client):
    headers = client.get("/").headers
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert client.get("/auth/me").headers["Cache-Control"] == "no-store"


# ---------------------------------------------------------------- Google and Microsoft

from cryptography.hazmat.primitives.asymmetric import rsa

import jwt as pyjwt

PROVIDER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # plays Google/Microsoft
ATTACKER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def id_token(claims: dict, key=PROVIDER_KEY) -> str:
    return pyjwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})


@pytest.fixture
def providers(monkeypatch):
    # The provider's published key set, without a network call.
    monkeypatch.setattr(auth, "_signing_key", lambda config, token: PROVIDER_KEY.public_key())
    for name in ("GOOGLE", "MICROSOFT"):
        monkeypatch.setenv(f"{name}_CLIENT_ID", f"{name.lower()}-client")
        monkeypatch.setenv(f"{name}_CLIENT_SECRET", "secret")


def oauth_login(client, monkeypatch, provider, claims, tamper=None, key=PROVIDER_KEY):
    start = client.get(f"/auth/{provider}/start")
    assert start.status_code == 302
    query = parse_qs(urlparse(start.headers["Location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    full = {"aud": f"{provider}-client", "exp": int(time.time()) + 600, "nonce": query["nonce"][0], **claims}
    if tamper:
        full.update(tamper)

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"id_token": id_token(full, key)}

    posted = {}
    monkeypatch.setattr(auth.requests, "post", lambda url, timeout, data: posted.update(data) or Response())
    response = client.get(f"/auth/{provider}/callback?code=abc&state={query['state'][0]}")
    if posted:
        verifier = posted["code_verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert challenge == query["code_challenge"][0]
    return response


GOOGLE = {"iss": "https://accounts.google.com", "sub": "g-123", "email": "Maya@Example.com",
          "email_verified": True, "name": "Maya Lee"}


def test_google_sign_in_creates_an_account(client, providers, monkeypatch):
    response = oauth_login(client, monkeypatch, "google", GOOGLE)
    assert response.status_code == 302 and response.headers["Location"] == "/"
    user = client.get("/auth/me").get_json()["user"]
    assert user["email"] == "maya@example.com" and user["sign_in_methods"] == ["google"]


def test_google_links_to_an_existing_password_account(client, providers, monkeypatch):
    client.post("/auth/signup", json=ACCOUNT)
    client.post("/auth/signout")
    oauth_login(client, monkeypatch, "google", GOOGLE)
    assert client.get("/auth/me").get_json()["user"]["sign_in_methods"] == ["password", "google"]


def test_unverified_google_email_is_refused(client, providers, monkeypatch):
    response = oauth_login(client, monkeypatch, "google", {**GOOGLE, "email_verified": False})
    assert "auth_error" in response.headers["Location"]
    assert client.get("/auth/me").get_json()["user"] is None


@pytest.mark.parametrize("tamper", [{"aud": "someone-else"}, {"nonce": "replayed"},
                                    {"iss": "https://evil.example"}, {"exp": 1}])
def test_bad_id_tokens_are_refused(client, providers, monkeypatch, tamper):
    response = oauth_login(client, monkeypatch, "google", GOOGLE, tamper=tamper)
    assert "auth_error" in response.headers["Location"]
    assert client.get("/auth/me").get_json()["user"] is None


def test_wrong_state_is_refused(client, providers):
    client.get("/auth/google/start")
    response = client.get("/auth/google/callback?code=abc&state=forged")
    assert "auth_error" in response.headers["Location"]


def test_personal_microsoft_account_links_by_email(client, providers, monkeypatch):
    client.post("/auth/signup", json=ACCOUNT)
    client.post("/auth/signout")
    claims = {"iss": f"https://login.microsoftonline.com/{auth.MSA_TENANT}/v2.0", "tid": auth.MSA_TENANT,
              "oid": "o-1", "sub": "s-1", "email": "maya@example.com", "name": "Maya Lee"}
    oauth_login(client, monkeypatch, "microsoft", claims)
    assert client.get("/auth/me").get_json()["user"]["sign_in_methods"] == ["password", "microsoft"]


def test_work_microsoft_account_never_takes_over_an_email_account(client, providers, monkeypatch):
    client.post("/auth/signup", json=ACCOUNT)
    client.post("/auth/signout")
    tenant = "11111111-2222-3333-4444-555555555555"
    claims = {"iss": f"https://login.microsoftonline.com/{tenant}/v2.0", "tid": tenant, "oid": "o-9",
              "sub": "s-9", "email": "maya@example.com", "name": "Not Maya"}
    oauth_login(client, monkeypatch, "microsoft", claims)
    user = client.get("/auth/me").get_json()["user"]
    assert user["sign_in_methods"] == ["microsoft"]          # a separate account
    owner = storage.get_store().get_user(auth._user_id("maya@example.com"))
    assert "microsoft" not in owner.get("providers", {})     # the real account is untouched


def test_unconfigured_provider_explains_itself(client):
    response = client.get("/auth/google/start")
    assert "auth_error" in response.headers["Location"]
    assert client.get("/auth/me").get_json()["providers"] == {"google": False, "microsoft": False}


def test_reset_link_can_be_checked_before_use(client, outbox):
    client.post("/auth/signup", json=ACCOUNT)
    client.post("/auth/forgot", json={"email": "maya@example.com"})
    token = reset_token(outbox[-1]["link"])
    check = client.post("/auth/reset/check", json={"token": token}).get_json()
    assert check["valid"] is True and check["email"].endswith("@example.com")
    assert "maya" not in check["email"] and 1 <= check["minutes_left"] <= auth.RESET_MINUTES
    assert client.post("/auth/reset/check", json={"token": token + "x"}).get_json() == {"valid": False}
    client.post("/auth/reset", json={"token": token, "password": "brand-new-pass"})
    assert client.post("/auth/reset/check", json={"token": token}).get_json() == {"valid": False}  # used


def test_id_token_signed_by_someone_else_is_refused(client, providers, monkeypatch):
    response = oauth_login(client, monkeypatch, "google", GOOGLE, key=ATTACKER_KEY)
    assert "auth_error" in response.headers["Location"]
    assert client.get("/auth/me").get_json()["user"] is None


def test_unsigned_id_token_is_refused(client, providers, monkeypatch):
    start = client.get("/auth/google/start")
    query = parse_qs(urlparse(start.headers["Location"]).query)
    unsigned = pyjwt.encode({**GOOGLE, "aud": "google-client", "exp": int(time.time()) + 600,
                             "nonce": query["nonce"][0]}, None, algorithm="none")

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"id_token": unsigned}

    monkeypatch.setattr(auth.requests, "post", lambda url, timeout, data: Response())
    response = client.get(f"/auth/google/callback?code=abc&state={query['state'][0]}")
    assert "auth_error" in response.headers["Location"]
