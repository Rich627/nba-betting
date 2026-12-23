"""Minimal Kalshi Trade API v2 client (requests), checked against the OpenAPI spec v3.41.0
(https://docs.kalshi.com/openapi.yaml, fetched 2026-12-21).

Auth (docs: getting_started/api_keys, quick_start_authenticated_requests): every private
request carries KALSHI-ACCESS-KEY (key id), KALSHI-ACCESS-TIMESTAMP (ms) and
KALSHI-ACCESS-SIGNATURE = base64(sign(timestamp + METHOD + path)), where path is the full
URL path from the root (/trade-api/v2/...) WITHOUT the query string. RSA keys sign with
RSA-PSS / SHA-256 / MGF1-SHA-256 / salt = digest length; Ed25519 keys sign the message
directly. The key type is detected from the PEM.

Orders use the V2 endpoints (POST /portfolio/events/orders, DELETE
/portfolio/events/orders/{id}): the legacy /portfolio/orders write endpoints return 410.
V2 prices are fixed-point dollar strings ("0.5600", always the YES price), counts are
fixed-point strings, side is the YES book side ("bid" = buy YES).

Order creation is refused unless the client was built with allow_orders=True — the
auto-bet code only does that in live mode with KALSHI_LIVE_CONFIRM=yes.
"""
import base64
import binascii
import datetime
import os
import stat
import subprocess
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional
from urllib.parse import urlparse

KEYCHAIN_KEY_ID = "kalshi-api-key-id"
KEYCHAIN_PRIVATE_KEY = "kalshi-api-private-key"
# cron runs outside the GUI login session, where the login Keychain cannot be read.
SECRETS_DIR = os.path.expanduser("~/.config/agent-secrets")


class KalshiError(Exception):
    def __init__(self, status, code="", message="", body=None):
        super().__init__(f"Kalshi HTTP {status} {code}: {message}".strip())
        self.status, self.code, self.message, self.body = status, code, message, body


class OrdersDisabled(RuntimeError):
    """Raised when anything tries to create/cancel an order on a read-only client."""


class CredentialsMissing(RuntimeError):
    pass


# ----------------------------------------------------------------------------- keys
def load_private_key(pem: bytes):
    from cryptography.hazmat.primitives import serialization
    return serialization.load_pem_private_key(pem, password=None)


def key_type(private_key) -> str:
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
    if isinstance(private_key, ed25519.Ed25519PrivateKey):
        return "ed25519"
    if isinstance(private_key, rsa.RSAPrivateKey):
        return "rsa"
    raise ValueError(f"unsupported Kalshi key type: {type(private_key).__name__}")


def sign(private_key, timestamp_ms: str, method: str, path: str) -> str:
    """base64 signature of timestamp + METHOD + path (query string stripped)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    msg = f"{timestamp_ms}{method.upper()}{path.split('?')[0]}".encode("utf-8")
    if key_type(private_key) == "ed25519":
        sig = private_key.sign(msg)
    else:
        sig = private_key.sign(
            msg,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
    return base64.b64encode(sig).decode("ascii")


def decode_pem_secret(secret: str) -> bytes:
    """The Keychain item holds the full PEM text. `security find-generic-password -w` prints
    a value that contains newlines as HEX, so accept raw PEM, hex-encoded PEM, or a
    base64-encoded PEM file."""
    s = (secret or "").strip()
    if "-----BEGIN" in s:
        return (s.replace("\\n", "\n") + "\n").encode()
    try:
        raw = binascii.unhexlify(s)
        if b"-----BEGIN" in raw:
            return raw
    except (binascii.Error, ValueError):
        pass
    try:
        raw = base64.b64decode(s, validate=False)
        if b"-----BEGIN" in raw:
            return raw
    except (binascii.Error, ValueError):
        pass
    raise CredentialsMissing("Keychain item kalshi-api-private-key is not a PEM private key")


def keychain_get(service: str, runner=subprocess.run) -> Optional[str]:
    """`security find-generic-password -s <service> -w`; None when absent. Never logged."""
    try:
        r = runner(["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                   capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return (r.stdout or "").rstrip("\n") or None


def file_get(name: str, secrets_dir: Optional[str] = None) -> Optional[str]:
    """Contents of <secrets_dir>/<name>; None when absent. Refuses a file that other users
    can access. Never logged."""
    path = os.path.join(secrets_dir or SECRETS_DIR, name)
    try:
        with open(path, encoding="utf-8") as f:
            if stat.S_IMODE(os.fstat(f.fileno()).st_mode) & 0o077:
                raise CredentialsMissing(f"{path} must be chmod 600")
            return f.read().strip() or None
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as e:
        raise CredentialsMissing(f"cannot read {path}: {type(e).__name__}") from None


def load_credentials(runner=subprocess.run, secrets_dir: Optional[str] = None):
    """(key_id, private_key), both from the secret files or both from the macOS Keychain
    (never one of each), or CredentialsMissing."""
    key_id = file_get(KEYCHAIN_KEY_ID, secrets_dir)
    secret = file_get(KEYCHAIN_PRIVATE_KEY, secrets_dir)
    if not key_id or not secret:
        key_id = keychain_get(KEYCHAIN_KEY_ID, runner)
        secret = keychain_get(KEYCHAIN_PRIVATE_KEY, runner)
    if not key_id or not secret:
        raise CredentialsMissing("Kalshi credentials not in ~/.config/agent-secrets or Keychain "
                                 f"({KEYCHAIN_KEY_ID} / {KEYCHAIN_PRIVATE_KEY})")
    return key_id.strip(), load_private_key(decode_pem_secret(secret))


# ----------------------------------------------------------------------------- money
def dollars_to_cents(v) -> Optional[int]:
    """'0.5600' -> 56. None/'' -> None. Rounds half up to whole cents."""
    if v is None or v == "":
        return None
    return int((Decimal(str(v)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def dec(v) -> Decimal:
    return Decimal(str(v)) if v not in (None, "") else Decimal("0")


def cents_to_price(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f}"


# ----------------------------------------------------------------------------- client
class KalshiClient:
    def __init__(self, base_url, key_id=None, private_key=None, session=None, allow_orders=False,
                 timeout=15, clock=None):
        import requests
        self.base_url = base_url.rstrip("/")
        self.key_id, self.private_key = key_id, private_key
        self.session = session or requests.Session()
        self.allow_orders = bool(allow_orders)
        self.timeout = timeout
        self.clock = clock or (lambda: datetime.datetime.now(datetime.timezone.utc))

    # -- transport
    def headers(self, method, path):
        if not (self.key_id and self.private_key):
            raise CredentialsMissing("authenticated Kalshi call without credentials")
        ts = str(int(self.clock().timestamp() * 1000))
        sign_path = urlparse(self.base_url + path).path
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": sign(self.private_key, ts, method, sign_path)}

    def request(self, method, path, params=None, json=None, auth=False):
        headers = {"Accept": "application/json"}
        if auth:
            headers.update(self.headers(method, path))
        params = {k: v for k, v in (params or {}).items() if v is not None}
        r = self.session.request(method, self.base_url + path, params=params or None, json=json,
                                 headers=headers, timeout=self.timeout)
        if r.status_code >= 400:
            try:
                body = r.json()
            except ValueError:
                body = {"message": (r.text or "")[:300]}
            err = body.get("error", body) if isinstance(body, dict) else {}
            raise KalshiError(r.status_code, err.get("code", ""), err.get("message", ""), body)
        if r.status_code == 204 or not (r.content or b"").strip():
            return {}
        return r.json()

    def paginate(self, path, key, params=None, auth=True, limit=200, max_pages=200):
        params = dict(params or {})
        params["limit"] = limit
        cursor = None
        for _ in range(max_pages):
            if cursor:
                params["cursor"] = cursor
            data = self.request("GET", path, params=params, auth=auth)
            for row in data.get(key) or []:
                yield row
            cursor = data.get("cursor")
            if not cursor:
                return

    # -- public market data (no auth)
    def get_market(self, ticker):
        return self.request("GET", f"/markets/{ticker}").get("market") or {}

    def get_markets(self, event_ticker):
        return self.request("GET", "/markets", params={"event_ticker": event_ticker}).get("markets") or []

    def get_market_any(self, ticker):
        """Live market, falling back to the historical archive for old settled markets."""
        try:
            return self.get_market(ticker)
        except KalshiError as e:
            if e.status != 404:
                raise
        return self.request("GET", f"/historical/markets/{ticker}").get("market") or {}

    # -- portfolio (auth, read-only)
    def get_balance(self):
        return self.request("GET", "/portfolio/balance", auth=True)

    def get_orders(self, ticker=None, status=None):
        return list(self.paginate("/portfolio/orders", "orders", {"ticker": ticker, "status": status}))

    def find_order(self, ticker, client_order_id):
        for o in self.get_orders(ticker=ticker):
            if o.get("client_order_id") == client_order_id:
                return o
        return None

    def fills(self, min_ts=None):
        return list(self.paginate("/portfolio/fills", "fills", {"min_ts": min_ts}))

    def historical_fills(self, min_ts=None):
        return list(self.paginate("/historical/fills", "fills", {"min_ts": min_ts}))

    def settlements(self, min_ts=None):
        return list(self.paginate("/portfolio/settlements", "settlements", {"min_ts": min_ts}))

    def positions(self, settlement_status=None):
        return list(self.paginate("/portfolio/positions", "market_positions",
                                  {"settlement_status": settlement_status}))

    def historical_positions(self):
        return list(self.paginate("/historical/positions", "market_positions"))

    # -- orders (auth, write) — refused unless allow_orders
    def create_order(self, ticker, price_cents, count, client_order_id, expiration_ts):
        """Limit BUY YES: V2 side 'bid' at the YES price, resting until expiration_ts."""
        if not self.allow_orders:
            raise OrdersDisabled("order endpoint disabled on this client")
        body = {
            "ticker": ticker,
            "client_order_id": client_order_id,
            "side": "bid",
            "count": str(int(count)),
            "price": cents_to_price(price_cents),
            "time_in_force": "good_till_canceled",
            "expiration_time": int(expiration_ts),
            "self_trade_prevention_type": "taker_at_cross",
            "post_only": False,
            "cancel_order_on_pause": True,
        }
        return self.request("POST", "/portfolio/events/orders", json=body, auth=True)

    def cancel_order(self, order_id, ticker):
        if not self.allow_orders:
            raise OrdersDisabled("order endpoint disabled on this client")
        return self.request("DELETE", f"/portfolio/events/orders/{order_id}",
                            params={"market_ticker": ticker}, auth=True)
