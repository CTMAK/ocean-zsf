import hashlib
import hmac
import json
import os
from uuid import uuid4

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row

AUTHORITY_LOCK = 571997410021


class Problem(Exception):
    def __init__(self, code, status=409):
        self.code = code
        self.status = status
        super().__init__(code)


def canonical_json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


class Secrets:
    def __init__(self, key):
        if len(key) != 32:
            raise ValueError("OCEAN_SECRET_KEY_FILE must contain 32 raw bytes")
        self.cipher = AESGCM(key)
        self.fingerprint_key = hmac.digest(key, b"ocean-idempotency-v1", "sha256")

    def encrypt(self, label, value):
        nonce = os.urandom(12)
        return nonce + self.cipher.encrypt(nonce, canonical_json(value), str(label).encode())

    def decrypt(self, label, value):
        return json.loads(self.cipher.decrypt(value[:12], value[12:], str(label).encode()))

    def fingerprint(self, value):
        return hmac.digest(self.fingerprint_key, canonical_json(value), "sha256")


def connect(dsn):
    return psycopg.connect(dsn, autocommit=True, row_factory=dict_row, connect_timeout=5)


def path_parts(path, *, root=False):
    if path == "" and root:
        return ()
    parts = tuple(path.split("/"))
    if (len(path) > 4096 or any(p in {"", ".", "..", ".zfs", ".agents"}
                               or p.startswith(".ocean-tmp-") for p in parts)
            or any(c in path for c in "\0\\:") or any(0xD800 <= ord(c) <= 0xDFFF for c in path)):
        raise Problem("InvalidPath", 422)
    return parts


def overlaps(first, second):
    left, right = first.split("/") if first else [], second.split("/") if second else []
    length = min(len(left), len(right))
    return left[:length] == right[:length]


def identity(db, issuer, subject, *, admin=False):
    db.execute("""INSERT INTO users (id, issuer, subject, admin) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (issuer, subject) DO NOTHING""", (uuid4(), issuer, subject, admin))
    if admin:
        db.execute("UPDATE users SET admin=true WHERE issuer=%s AND subject=%s", (issuer, subject))
    return db.execute("SELECT id, admin FROM users WHERE issuer=%s AND subject=%s",
                      (issuer, subject)).fetchone()


def checksum(value):
    return hashlib.sha256(value).hexdigest()
