"""JWE resource-payload encryption for the Emaldo UAC (OAuth) API (app 3.0.1).

Mirrors the app's ``vb4`` payload transformer (smali ``vb4$a``):

* request: compact JWE, ``alg=RSA-OAEP-256``, ``enc=A128CBC-HS256``, header
  ``kid`` = ``blackhole-app-body``; the random 32-byte content-encryption key
  (CEK) is wrapped with the app's embedded RSA public key. The plaintext JSON
  carries ``resp_key`` = base64url(CEK) so the server can encrypt its reply
  with the same CEK.
* response: the envelope's ``Result`` is a compact JWE (``alg=dir``,
  ``enc=A128CBC-HS256``) encrypted directly under that CEK.

Pure crypto: no Home Assistant or HTTP imports. PyCryptodome is imported
lazily so importing the client library (and its unit-test stubs) does not
require the full crypto package.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os

_JWE_ENCRYPTION = "A128CBC-HS256"
_JWE_REQUEST_ALGORITHM = "RSA-OAEP-256"


def b64url_encode(data: bytes) -> str:
    """Base64url without padding (nimbus ``Base64URL.encode``)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Decode base64url text, restoring optional padding."""
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _al(aad: bytes) -> bytes:
    """JWE Additional Authenticated Data length: 64-bit big-endian bit count."""
    return (len(aad) * 8).to_bytes(8, "big")


def _encrypt_a128cbc_hs256(
    cek: bytes, iv: bytes, plaintext: bytes, aad: bytes
) -> tuple[bytes, bytes]:
    """Encrypt with AES-128-CBC + truncated HMAC-SHA-256 (RFC 7518 5.2.3)."""
    from Crypto.Cipher import AES

    mac_key, enc_key = cek[:16], cek[16:32]
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len]) * pad_len
    ciphertext = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(padded)
    tag = hmac.new(mac_key, aad + iv + ciphertext + _al(aad), hashlib.sha256).digest()
    return ciphertext, tag[:16]


def _decrypt_a128cbc_hs256(
    cek: bytes, iv: bytes, ciphertext: bytes, tag: bytes, aad: bytes
) -> bytes:
    from Crypto.Cipher import AES

    mac_key, enc_key = cek[:16], cek[16:32]
    expected = hmac.new(
        mac_key, aad + iv + ciphertext + _al(aad), hashlib.sha256
    ).digest()[:16]
    if not hmac.compare_digest(expected, tag):
        raise ValueError("JWE authentication tag mismatch")
    padded = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(ciphertext)
    if not padded:
        raise ValueError("JWE plaintext is empty")
    pad_len = padded[-1]
    if pad_len < 1 or pad_len > 16 or padded[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("JWE plaintext has invalid padding")
    return padded[:-pad_len]


def response_key() -> bytes:
    """Return a fresh 32-byte content-encryption key for one request."""
    return os.urandom(32)


def encrypt_request(
    plaintext_json: str, *, kid: str, public_key_b64: str, resp_key: bytes
) -> str:
    """Return a compact JWE for *plaintext_json* using the app's RSA key.

    *public_key_b64* is the base64 DER SubjectPublicKeyInfo embedded in the
    app (not a PEM, not a secret). *resp_key* is the 32-byte CEK; its
    base64url form must already be present in the plaintext JSON as
    ``resp_key``.
    """
    from Crypto.Cipher import PKCS1_OAEP
    from Crypto.Hash import SHA256
    from Crypto.PublicKey import RSA

    if len(resp_key) != 32:
        raise ValueError("resp_key must be 32 bytes")
    header = {"alg": _JWE_REQUEST_ALGORITHM, "enc": _JWE_ENCRYPTION, "kid": kid}
    protected = b64url_encode(json.dumps(header, separators=(",", ":")).encode())
    iv = os.urandom(16)
    ciphertext, tag = _encrypt_a128cbc_hs256(
        resp_key, iv, plaintext_json.encode("utf-8"), protected.encode("ascii")
    )
    rsa_key = RSA.import_key(base64.b64decode(public_key_b64))
    # PyCryptodome's PKCS1_OAEP uses hashAlgo for both the OAEP hash and MGF1.
    oaep = PKCS1_OAEP.new(rsa_key, hashAlgo=SHA256)
    encrypted_key = oaep.encrypt(resp_key)
    return ".".join(
        [
            protected,
            b64url_encode(encrypted_key),
            b64url_encode(iv),
            b64url_encode(ciphertext),
            b64url_encode(tag),
        ]
    )


def decrypt_response(token: str, resp_key: bytes) -> str:
    """Decrypt a server response JWE (``dir`` / ``A128CBC-HS256``) -> JSON text."""
    parts = token.split(".")
    if len(parts) != 5:
        raise ValueError("not a compact JWE (expected 5 parts)")
    protected_b64, encrypted_key_b64, iv_b64, ct_b64, tag_b64 = parts
    try:
        header = json.loads(b64url_decode(protected_b64))
    except Exception as exc:  # noqa: BLE001
        raise ValueError("invalid JWE protected header") from exc
    if not isinstance(header, dict):
        raise ValueError("invalid JWE protected header")
    if header.get("enc") != _JWE_ENCRYPTION:
        raise ValueError(f"unsupported JWE enc: {header.get('enc')!r}")
    alg = header.get("alg")
    if alg not in ("dir", None):
        raise ValueError(f"unsupported JWE alg: {alg!r}")
    if encrypted_key_b64:
        raise ValueError("expected a direct-encryption JWE (empty encrypted key)")
    plaintext = _decrypt_a128cbc_hs256(
        resp_key,
        b64url_decode(iv_b64),
        b64url_decode(ct_b64),
        b64url_decode(tag_b64),
        protected_b64.encode("ascii"),
    )
    return plaintext.decode("utf-8")
