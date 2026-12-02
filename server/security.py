"""Password hashing, session tokens, API-key encryption and input validation."""

import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import socket
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken


# ---------- secrets ----------

def _fernet():
    key = os.environ.get("APP_SECRET")
    if not key:
        raise RuntimeError("APP_SECRET is not set. Generate one with: python manage.py gen-secret")
    return Fernet(key.encode())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise RuntimeError("Could not decrypt stored value; has APP_SECRET changed?")


def generate_secret() -> str:
    return Fernet.generate_key().decode()


# ---------- passwords ----------

_SCRYPT = dict(n=2**14, r=8, p=1, dklen=32)


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_b64, digest_b64 = stored.split("$", 1)
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
    except ValueError:
        return False
    actual = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return hmac.compare_digest(actual, expected)


def generate_password(length: int = 14) -> str:
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ---------- session tokens ----------

def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    # Tokens are high-entropy, so a plain SHA-256 is enough to keep a DB leak harmless.
    return hashlib.sha256(token.encode()).hexdigest()


# ---------- validation ----------

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,32}$")


def validate_username(name: str) -> str:
    name = (name or "").strip()
    if not USERNAME_RE.match(name):
        raise ValueError("Username must be 3-32 characters: letters, digits, _ . -")
    return name


def validate_password(password: str) -> str:
    if not password or len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    if len(password) > 200:
        raise ValueError("Password is too long")
    return password


def validate_subfolder(name: str) -> str:
    """The knowledge folder is a path inside the share; refuse anything that climbs out."""
    name = (name or "").strip().strip("/")
    if not name:
        raise ValueError("Knowledge folder name is required")
    if len(name) > 200 or any(c in name for c in "\\\x00?#"):
        raise ValueError("Knowledge folder name contains invalid characters")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError("Knowledge folder name is invalid")
    return name


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def validate_share_link(link: str) -> str:
    """
    Accept only https://<host>/s/<token> links to a public host.

    The server fetches this URL on the user's behalf, so internal addresses are
    refused to keep it from being used to probe the server's own network. Set
    ALLOWED_DMS_HOSTS (comma-separated) to restrict users to specific hosts.
    """
    link = (link or "").strip().rstrip("/")
    parsed = urlparse(link)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("DMS URL must be an https:// share link")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("DMS URL must not contain credentials, a query or a fragment")
    if not re.fullmatch(r"/s/[A-Za-z0-9]{6,64}", parsed.path):
        raise ValueError("DMS URL must look like https://host/s/<token>")

    allowed = [h.strip().lower() for h in os.environ.get("ALLOWED_DMS_HOSTS", "").split(",") if h.strip()]
    if allowed and parsed.hostname.lower() not in allowed:
        raise ValueError("That DMS host is not allowed on this server")
    if not _is_public_host(parsed.hostname):
        raise ValueError("DMS host could not be resolved to a public address")
    return link
