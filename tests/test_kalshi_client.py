import base64
import binascii
import datetime
import os
import tempfile
import unittest
from unittest import mock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from kalshi import client as K
from tests.kalshi_fakes import FakeSession

FIXED = datetime.datetime(2026, 12, 21, 12, tzinfo=datetime.timezone.utc)
TS = str(int(FIXED.timestamp() * 1000))


def pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


class SigningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.ed = ed25519.Ed25519PrivateKey.generate()

    def test_rsa_pss_signature_verifies_over_ts_method_path_without_query(self):
        sig = K.sign(self.rsa, TS, "get", "/trade-api/v2/portfolio/orders?limit=5")
        self.rsa.public_key().verify(
            base64.b64decode(sig), f"{TS}GET/trade-api/v2/portfolio/orders".encode(),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256())
        self.assertEqual(K.key_type(self.rsa), "rsa")

    def test_ed25519_signature_verifies(self):
        sig = K.sign(self.ed, TS, "POST", "/trade-api/v2/portfolio/events/orders")
        self.ed.public_key().verify(base64.b64decode(sig), f"{TS}POST/trade-api/v2/portfolio/events/orders".encode())
        self.assertEqual(K.key_type(self.ed), "ed25519")

    def test_key_type_detected_from_pem(self):
        for key, kind in ((self.rsa, "rsa"), (self.ed, "ed25519")):
            self.assertEqual(K.key_type(K.load_private_key(pem(key))), kind)

    def test_headers_sign_full_path_from_root(self):
        s = FakeSession({("GET", "/portfolio/balance"): {"balance": 1234, "balance_dollars": "12.34"}})
        c = K.KalshiClient("https://external-api.kalshi.com/trade-api/v2", key_id="kid",
                           private_key=self.ed, session=s, clock=lambda: FIXED)
        c.get_balance()
        h = s.calls[0]["headers"]
        self.assertEqual(h["KALSHI-ACCESS-KEY"], "kid")
        self.assertEqual(h["KALSHI-ACCESS-TIMESTAMP"], TS)
        self.ed.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]),
                                    f"{TS}GET/trade-api/v2/portfolio/balance".encode())

    def test_public_calls_are_unsigned(self):
        s = FakeSession({("GET", "/markets/X"): {"market": {"ticker": "X"}}})
        K.KalshiClient("https://h/trade-api/v2", session=s).get_market("X")
        self.assertNotIn("KALSHI-ACCESS-SIGNATURE", s.calls[0]["headers"])


class KeychainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ed = ed25519.Ed25519PrivateKey.generate()
        cls.pem = pem(cls.ed)

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        p = mock.patch.object(K, "SECRETS_DIR", self.dir)
        p.start()
        self.addCleanup(p.stop)

    def write(self, name, data, mode=0o600):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, mode)

    @staticmethod
    def no_keychain(cmd, **kw):
        class R:
            returncode, stdout = 44, ""
        return R()

    def test_files_are_used_without_touching_the_keychain(self):
        self.write("kalshi-api-key-id", b"file-id\n")
        self.write("kalshi-api-private-key", self.pem)

        def runner(cmd, **kw):
            self.fail("Keychain read although both files exist")
        key_id, key = K.load_credentials(runner)
        self.assertEqual(key_id, "file-id")
        self.assertEqual(pem(key), self.pem)

    def test_one_file_alone_is_not_enough(self):
        self.write("kalshi-api-private-key", self.pem)
        with self.assertRaises(K.CredentialsMissing):
            K.load_credentials(self.no_keychain)

    def test_file_readable_by_others_is_refused(self):
        self.write("kalshi-api-key-id", b"file-id")
        self.write("kalshi-api-private-key", self.pem, 0o644)
        with self.assertRaisesRegex(K.CredentialsMissing, "chmod 600"):
            K.load_credentials(self.no_keychain)

    def test_pem_secret_raw_hex_and_base64(self):
        for secret in (self.pem.decode(), binascii.hexlify(self.pem).decode(), base64.b64encode(self.pem).decode()):
            self.assertIn(b"-----BEGIN", K.decode_pem_secret(secret))
        with self.assertRaises(K.CredentialsMissing):
            K.decode_pem_secret("not a key")

    def test_load_credentials_uses_exact_service_names(self):
        seen = []

        class R:
            def __init__(self, code, out):
                self.returncode, self.stdout = code, out

        def runner(cmd, **kw):
            seen.append(cmd)
            svc = cmd[cmd.index("-s") + 1]
            # `security -w` prints multi-line secrets as hex
            return R(0, {"kalshi-api-key-id": "abc-123\n",
                         "kalshi-api-private-key": binascii.hexlify(self.pem).decode() + "\n"}[svc])
        key_id, key = K.load_credentials(runner)
        self.assertEqual(key_id, "abc-123")
        self.assertEqual(K.key_type(key), "ed25519")
        self.assertEqual([c[c.index("-s") + 1] for c in seen], ["kalshi-api-key-id", "kalshi-api-private-key"])

    def test_missing_keychain_item(self):
        class R:
            returncode, stdout = 44, ""
        with self.assertRaises(K.CredentialsMissing):
            K.load_credentials(lambda cmd, **kw: R())


class OrderEndpointTests(unittest.TestCase):
    def test_read_only_client_refuses_orders(self):
        s = FakeSession()
        c = K.KalshiClient("https://h/trade-api/v2", session=s)
        with self.assertRaises(K.OrdersDisabled):
            c.create_order("T", 50, 10, "cid", 1)
        with self.assertRaises(K.OrdersDisabled):
            c.cancel_order("oid", "T")
        self.assertEqual(s.calls, [])

    def test_create_order_v2_body(self):
        s = FakeSession({("POST", "/portfolio/events/orders"): (201, {"order_id": "o1", "fill_count": "0.00",
                                                                       "remaining_count": "21.00", "ts_ms": 1})})
        c = K.KalshiClient("https://h/trade-api/v2", key_id="k", private_key=ed25519.Ed25519PrivateKey.generate(),
                           session=s, allow_orders=True)
        c.create_order("KXNBAGAME-26DEC21PHIPHX-PHX", 47, 42, "nba-auto-20261221-PHI-PHX", 1766368800)
        body = s.calls[0]["json"]
        self.assertEqual(body, {"ticker": "KXNBAGAME-26DEC21PHIPHX-PHX", "client_order_id": "nba-auto-20261221-PHI-PHX",
                                "side": "bid", "count": "42", "price": "0.47", "time_in_force": "good_till_canceled",
                                "expiration_time": 1766368800, "self_trade_prevention_type": "taker_at_cross",
                                "post_only": False, "cancel_order_on_pause": True})

    def test_error_body_parsed(self):
        s = FakeSession({("GET", "/markets/X"): (409, {"error": {"code": "order_already_exists", "message": "dup"}})})
        with self.assertRaises(K.KalshiError) as cm:
            K.KalshiClient("https://h/trade-api/v2", session=s).get_market("X")
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "order_already_exists"))

    def test_cents(self):
        self.assertEqual(K.dollars_to_cents("0.5600"), 56)
        self.assertEqual(K.dollars_to_cents("0.565"), 57)
        self.assertIsNone(K.dollars_to_cents(None))
        self.assertEqual(K.cents_to_price(5), "0.05")


if __name__ == "__main__":
    unittest.main()
