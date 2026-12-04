"""Accounts: email + password, Google and Microsoft sign-in, password reset, and sessions.

Sessions are signed cookies (FLASK_SECRET_KEY) that carry the user id and a session
version. Every request re-checks the version against the stored user, so a password
change, a reset or "sign out everywhere" ends every other session at once. Sessions also
end after IDLE_SECONDS without activity and ABSOLUTE_SECONDS after sign-in. This is the
cookie-session equivalent of short-lived access tokens plus revocable refresh tokens.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import ssl
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import certifi
import jwt
import requests
from flask import Blueprint, g, jsonify, redirect, request, session
from werkzeug.security import check_password_hash, generate_password_hash

from . import mailer, security
from .errors import PipelineError
from .events import log_event, user_ref
from .storage import get_store

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128
EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
# Checked for unknown emails so both sign-in failures take a similar amount of time.
UNUSED_PASSWORD_HASH = generate_password_hash("unused-password")

IDLE_SECONDS = 2 * 60 * 60
ABSOLUTE_SECONDS = 7 * 24 * 60 * 60
TOUCH_SECONDS = 5 * 60
RESET_MINUTES = 30
MSA_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"  # personal Microsoft accounts

auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


# ---------------------------------------------------------------- helpers

def _now() -> int:
    return int(time.time())


def _user_id(email: str) -> str:
    return hashlib.sha256(email.encode("utf-8")).hexdigest()


def _text(body: dict, field: str) -> str:
    value = body.get(field)
    return value if isinstance(value, str) else ""


def _email(body: dict) -> str:
    email = _text(body, "email").strip().lower()
    if len(email) > 254 or not EMAIL_PATTERN.fullmatch(email):
        raise PipelineError("Enter a valid email address.", 400)
    return email


def _check_password(password: str, email: str = "") -> None:
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise PipelineError(
            f"Passwords must be {MIN_PASSWORD_LENGTH} to {MAX_PASSWORD_LENGTH} characters long.", 400)
    if email and password.lower() == email.lower():
        raise PipelineError("Your password can't be your email address.", 400)


def _public_user(user: dict) -> dict:
    return {
        "name": user["name"],
        "email": user["email"],
        "sign_in_methods": (["password"] if user.get("password_hash") else [])
        + sorted((user.get("providers") or {}).keys()),
        "created_at": user.get("created_at"),
        "reminders": user.get("reminders", True),
        "has_password": bool(user.get("password_hash")),
    }


def _start_session(user: dict, method: str):
    session.clear()
    now = _now()
    session.update(user_id=user["id"], sv=user.get("session_version", 0),
                   login_at=now, seen_at=now, method=method)
    session.permanent = True
    g.user = user
    return jsonify({"user": _public_user(user)})


def _end_all_sessions(user: dict) -> dict:
    user["session_version"] = user.get("session_version", 0) + 1
    return user


def current_user() -> dict | None:
    return getattr(g, "user", None)


def current_user_id() -> str | None:
    user = current_user()
    return user["id"] if user else None


def require_user() -> dict:
    user = current_user()
    if user is None:
        raise PipelineError("Sign in to continue.", 401)
    return user


def load_session_user() -> None:
    """Run before every request: validate the cookie session and refresh its idle timer."""
    g.user = None
    user_id = session.get("user_id")
    if not user_id:
        return
    now = _now()
    expired = (now - session.get("seen_at", 0) > IDLE_SECONDS
               or now - session.get("login_at", 0) > ABSOLUTE_SECONDS)
    user = None if expired else get_store().get_user(user_id)
    if user is None or session.get("sv") != user.get("session_version", 0):
        log_event("auth.session_ended", reason="expired" if expired else "revoked",
                  user=user_ref(user_id))
        session.clear()
        return
    g.user = user
    if now - session.get("seen_at", 0) > TOUCH_SECONDS:
        session["seen_at"] = now  # rolling idle timeout


# ---------------------------------------------------------------- password accounts

@auth_bp.post("/signup")
def signup():
    security.check_and_hit("signup_ip", security.client_ip())
    body = request.get_json(silent=True) or {}
    name = _text(body, "name").strip()
    email = _email(body)
    password = _text(body, "password")
    if not 1 <= len(name) <= 80:
        raise PipelineError("Enter your name.", 400)
    _check_password(password, email)

    user = {
        "id": _user_id(email),
        "name": name,
        "email": email,
        "password_hash": generate_password_hash(password),
        "providers": {},
        "session_version": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if not get_store().create_user(user):
        log_event("auth.signup_rejected", logging.WARNING, reason="exists", user=user_ref(user["id"]))
        raise PipelineError("An account with this email already exists. Sign in instead.", 409)
    log_event("auth.signup", method="password", user=user_ref(user["id"]))
    response = _start_session(user, "password")
    response.status_code = 201
    return response


@auth_bp.post("/signin")
def signin():
    ip = security.client_ip()
    security.check_and_hit("signin_ip", ip)
    body = request.get_json(silent=True) or {}
    email = _text(body, "email").strip().lower()
    password = _text(body, "password")[:MAX_PASSWORD_LENGTH + 1]
    account = _user_id(email)
    if security.is_limited("signin_account", account):
        log_event("auth.signin_blocked", logging.WARNING, user=user_ref(account))
        raise PipelineError("Too many failed attempts for this account. Try again in 15 minutes "
                            "or reset your password.", 429)

    user = get_store().get_user(account)
    password_hash = (user or {}).get("password_hash") or UNUSED_PASSWORD_HASH
    if user is None or not check_password_hash(password_hash, password) or not user.get("password_hash"):
        security.hit("signin_account", account)
        log_event("auth.signin_failed", logging.WARNING, method="password",
                  user=user_ref(account), known_user=user is not None)
        if user is not None and not user.get("password_hash"):
            raise PipelineError("This account uses Google or Microsoft sign-in. Use that button, "
                                "or choose 'Forgot password' to add a password.", 401)
        raise PipelineError("The email or password is incorrect.", 401)
    security.clear("signin_account", account)
    log_event("auth.signin", method="password", user=user_ref(user["id"]))
    return _start_session(user, "password")


@auth_bp.post("/signout")
def signout():
    log_event("auth.signout", user=user_ref(current_user_id()))
    session.clear()
    return jsonify({"signed_out": True})


@auth_bp.post("/signout-all")
def signout_all():
    user = require_user()
    get_store().save_user(_end_all_sessions(user))
    log_event("auth.signout_all", user=user_ref(user["id"]))
    session.clear()
    return jsonify({"signed_out": True})


@auth_bp.post("/password")
def change_password():
    """Change (or, for Google/Microsoft-only accounts, add) a password."""
    user = require_user()
    body = request.get_json(silent=True) or {}
    new_password = _text(body, "new_password")
    if user.get("password_hash"):
        security.check_and_hit("signin_account", user["id"])
        if not check_password_hash(user["password_hash"], _text(body, "current_password")):
            raise PipelineError("Your current password is incorrect.", 401)
    _check_password(new_password, user["email"])
    user["password_hash"] = generate_password_hash(new_password)
    _end_all_sessions(user)
    get_store().save_user(user)
    log_event("auth.password_changed", user=user_ref(user["id"]))
    return _start_session(user, session.get("method", "password"))  # keep this device signed in


@auth_bp.get("/me")
def me():
    user = current_user()
    return jsonify({
        "user": _public_user(user) if user else None,
        "providers": {name: bool(provider_config(name)) for name in PROVIDERS},
        "password_reset": mailer.email_configured(),
        "live_captions": bool(os.environ.get("AZURE_SPEECH_KEY") and os.environ.get("AZURE_SPEECH_REGION")),
    })


# ---------------------------------------------------------------- forgot / reset password

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _base_url() -> str:
    return (os.environ.get("PUBLIC_BASE_URL") or request.host_url).rstrip("/")


@auth_bp.post("/forgot")
def forgot_password():
    """Always answers the same way so it can't be used to find out who has an account."""
    security.check_and_hit("forgot_ip", security.client_ip())
    body = request.get_json(silent=True) or {}
    email = _email(body)
    user = get_store().get_user(_user_id(email))
    if user is not None and not security.is_limited("forgot_account", user["id"]):
        security.hit("forgot_account", user["id"])
        token = secrets.token_urlsafe(32)
        user["reset_token_hash"] = _hash_token(token)
        user["reset_expires_at"] = _now() + RESET_MINUTES * 60
        get_store().save_user(user)
        link = f"{_base_url()}/?reset={user['id']}.{token}"
        sent = mailer.send_password_reset(user["email"], user["name"], link, RESET_MINUTES)
        log_event("auth.reset_requested", user=user_ref(user["id"]), email_sent=sent)
    else:
        log_event("auth.reset_requested", user=user_ref(_user_id(email)), email_sent=False,
                  known_user=user is not None)
    return jsonify({"sent": True, "message": "If an account uses that email, we've sent a reset "
                                              f"link. It works once, for {RESET_MINUTES} minutes."})


def _reset_user(raw_token: str) -> dict | None:
    """Return the user a reset link belongs to, or None if it is invalid, used or expired."""
    user_id, _, token = raw_token.partition(".")
    user = get_store().get_user(user_id) if user_id and token else None
    stored = (user or {}).get("reset_token_hash") or ""
    if (user is None or not stored or _now() > user.get("reset_expires_at", 0)
            or not hmac.compare_digest(stored, _hash_token(token))):
        return None
    return user


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}{'•' * max(len(name) - 1, 2)}@{domain}"


@auth_bp.post("/reset/check")
def check_reset_link():
    """Lets the reset page say "this link has expired" before the user types a password."""
    security.check_and_hit("reset_ip", security.client_ip())
    user = _reset_user(_text(request.get_json(silent=True) or {}, "token"))
    if user is None:
        return jsonify({"valid": False})
    return jsonify({"valid": True, "email": _mask_email(user["email"]),
                    "minutes_left": max(1, (user["reset_expires_at"] - _now()) // 60)})


@auth_bp.post("/reset")
def reset_password():
    security.check_and_hit("reset_ip", security.client_ip())
    body = request.get_json(silent=True) or {}
    raw_token = _text(body, "token")
    user = _reset_user(raw_token)
    if user is None:
        log_event("auth.reset_failed", logging.WARNING, user=user_ref(raw_token.partition(".")[0] or None))
        raise PipelineError("This reset link is invalid or has expired. Ask for a new one.", 400)
    password = _text(body, "password")
    _check_password(password, user["email"])
    user["password_hash"] = generate_password_hash(password)
    user.pop("reset_token_hash", None)
    user.pop("reset_expires_at", None)
    _end_all_sessions(user)  # a reset signs out every other device
    get_store().save_user(user)
    security.clear("signin_account", user["id"])
    log_event("auth.password_reset", user=user_ref(user["id"]))
    return _start_session(user, "password")


# ---------------------------------------------------------------- Google and Microsoft

PROVIDERS = {
    "google": {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "issuers": {"https://accounts.google.com", "accounts.google.com"},
        "jwks": "https://www.googleapis.com/oauth2/v3/certs",
        "env": "GOOGLE",
        "label": "Google",
    },
    "microsoft": {
        "authorize": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "issuers": None,  # https://login.microsoftonline.com/{tid}/v2.0, checked against tid
        "jwks": "https://login.microsoftonline.com/common/discovery/v2.0/keys",
        "env": "MICROSOFT",
        "label": "Microsoft",
    },
}


def provider_config(name: str) -> dict | None:
    base = PROVIDERS.get(name)
    if not base:
        return None
    client_id = os.environ.get(f"{base['env']}_CLIENT_ID")
    client_secret = os.environ.get(f"{base['env']}_CLIENT_SECRET")
    if not client_id or not client_secret:
        return None
    return {**base, "client_id": client_id, "client_secret": client_secret}


def _redirect_uri(name: str) -> str:
    return f"{_base_url()}/auth/{name}/callback"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


_jwks_clients: dict[str, jwt.PyJWKClient] = {}


def _signing_key(config: dict, token: str):
    """The provider's public key for this token (key sets are cached for an hour)."""
    client = _jwks_clients.get(config["jwks"])
    if client is None:
        # certifi's CA bundle: urllib's default trust store is empty on some Python builds.
        context = ssl.create_default_context(cafile=certifi.where())
        client = _jwks_clients[config["jwks"]] = jwt.PyJWKClient(
            config["jwks"], cache_keys=True, lifespan=3600, timeout=10, ssl_context=context)
    return client.get_signing_key_from_jwt(token).key


def _jwt_claims(token: str, config: dict) -> dict:
    """Verify the ID token's RS256 signature against the provider's published keys.

    Issuer, audience, expiry and nonce are checked in _validate_claims (Microsoft's
    issuer depends on the tenant, so PyJWT's fixed-issuer check can't be used).
    """
    try:
        return jwt.decode(token, _signing_key(config, token), algorithms=["RS256"],
                          options={"verify_aud": False, "verify_iss": False, "verify_exp": False})
    except (jwt.PyJWTError, jwt.PyJWKClientError) as error:
        log_event("auth.token_rejected", logging.WARNING, reason=type(error).__name__)
        raise PipelineError("The sign-in response could not be verified.", 400) from error


def _oauth_error(message: str):
    return redirect("/?" + urlencode({"auth_error": message}))


@auth_bp.get("/<provider>/start")
def oauth_start(provider: str):
    config = provider_config(provider)
    if config is None:
        return _oauth_error("That sign-in option isn't set up yet.")
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    session["oauth"] = {"provider": provider, "state": state, "nonce": nonce,
                        "verifier": verifier, "started": _now()}
    params = {
        "client_id": config["client_id"],
        "response_type": "code",
        "redirect_uri": _redirect_uri(provider),
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return redirect(f"{config['authorize']}?{urlencode(params)}")


def _exchange_code(config: dict, provider: str, code: str, verifier: str) -> dict:
    response = requests.post(config["token"], timeout=15, data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": _redirect_uri(provider),
        "client_id": config["client_id"],
        "client_secret": config["client_secret"],
        "code_verifier": verifier,
    })
    if response.status_code != 200 or "id_token" not in response.json():
        raise PipelineError("The sign-in provider rejected the request.", 400)
    return _jwt_claims(response.json()["id_token"], config)


def _validate_claims(config: dict, claims: dict, nonce: str) -> None:
    issuer = claims.get("iss", "")
    if config["issuers"] is not None:
        valid_issuer = issuer in config["issuers"]
    else:
        valid_issuer = issuer == f"https://login.microsoftonline.com/{claims.get('tid')}/v2.0"
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if (not valid_issuer or config["client_id"] not in audiences
            or claims.get("exp", 0) < _now() - 60 or claims.get("nonce") != nonce):
        raise PipelineError("The sign-in response could not be verified.", 400)


def _identity(provider: str, claims: dict) -> tuple[str, str, str, str]:
    """Return (user_id, email, name, provider_subject).

    Accounts are linked by email only when the provider guarantees the email: Google with
    email_verified, and personal Microsoft accounts. Work or school Microsoft accounts can
    carry any email in their claims, so they get their own account keyed by tenant + object
    id instead (this avoids the "nOAuth" account-takeover pattern).
    """
    name = (claims.get("name") or "").strip()[:80]
    if provider == "google":
        email = (claims.get("email") or "").lower()
        if not email or claims.get("email_verified") not in (True, "true"):
            raise PipelineError("Your Google account has no verified email address.", 400)
        return _user_id(email), email, name or email.split("@")[0], claims["sub"]

    tenant, object_id = claims.get("tid", ""), claims.get("oid") or claims.get("sub", "")
    subject = f"{tenant}:{object_id}"
    email = (claims.get("email") or claims.get("preferred_username") or "").lower()
    if tenant == MSA_TENANT and EMAIL_PATTERN.fullmatch(email or ""):
        return _user_id(email), email, name or email.split("@")[0], subject
    if not email:
        raise PipelineError("Your Microsoft account didn't share an email address.", 400)
    return _user_id(f"microsoft:{subject}"), email, name or email.split("@")[0], subject


@auth_bp.get("/<provider>/callback")
def oauth_callback(provider: str):
    config = provider_config(provider)
    pending = session.pop("oauth", None)
    if request.args.get("error"):
        log_event("auth.oauth_cancelled", provider=provider)
        return _oauth_error("Sign-in was cancelled.")
    if (config is None or not pending or pending.get("provider") != provider
            or _now() - pending.get("started", 0) > 600
            or not hmac.compare_digest(pending.get("state", ""), request.args.get("state", ""))):
        log_event("auth.oauth_failed", logging.WARNING, provider=provider, reason="state")
        return _oauth_error("That sign-in link expired. Please try again.")
    try:
        claims = _exchange_code(config, provider, request.args.get("code", ""), pending["verifier"])
        _validate_claims(config, claims, pending["nonce"])
        user_id, email, name, subject = _identity(provider, claims)
    except (PipelineError, requests.RequestException) as error:
        message = error.message if isinstance(error, PipelineError) else "Couldn't reach the sign-in provider."
        log_event("auth.oauth_failed", logging.WARNING, provider=provider, reason=message)
        return _oauth_error(message)

    store = get_store()
    user = store.get_user(user_id)
    if user is None:
        user = {"id": user_id, "name": name, "email": email, "providers": {provider: subject},
                "session_version": 0, "created_at": datetime.now(timezone.utc).isoformat()}
        store.create_user(user)
        log_event("auth.signup", method=provider, user=user_ref(user_id))
    else:
        linked = (user.get("providers") or {}).get(provider)
        if linked and linked != subject:
            log_event("auth.oauth_failed", logging.WARNING, provider=provider, reason="subject_mismatch",
                      user=user_ref(user_id))
            return _oauth_error(f"This email is linked to a different {config['label']} account.")
        if not linked:
            user.setdefault("providers", {})[provider] = subject
            store.save_user(user)
            log_event("auth.provider_linked", provider=provider, user=user_ref(user_id))
    log_event("auth.signin", method=provider, user=user_ref(user_id))
    _start_session(user, provider)
    return redirect("/")
