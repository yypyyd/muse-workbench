"""Port fiel do handshake Noise XX do Muse (background.js: jn/kn/On/Dn/En).

Noise_XX_25519_AESGCM_SHA256 com as particularidades da implementacao:
- initialize(): h = pad32(nome); h = SHA256(h || b"")
- mixKey() recria o CipherState (nonce reseta)
- nonce AESGCM = 4 bytes zero + contador 64-bit big-endian
- encrypt/decrypt com chave ausente = plaintext sem tag
"""

from __future__ import annotations

import hashlib
import hmac

from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey, X25519PublicKey)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PROTOCOL_NAME = b"Noise_XX_25519_AESGCM_SHA256"
KEY_LEN = 32
TAG_LEN = 16
MIN_MSG2 = 96


def _sha(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _hmac(key: bytes, msg: bytes) -> bytes:
    return hmac.new(key, msg, hashlib.sha256).digest()


def _hkdf2(ck: bytes, ikm: bytes) -> tuple[bytes, bytes]:
    temp = _hmac(ck, ikm)
    o1 = _hmac(temp, b"\x01")
    o2 = _hmac(temp, o1 + b"\x02")
    return o1, o2


def _concat(*parts: bytes) -> bytes:
    return b"".join(parts)


def _nonce(n: int) -> bytes:
    return b"\x00\x00\x00\x00" + n.to_bytes(8, "big")


def dh(priv: X25519PrivateKey, pub: bytes) -> bytes:
    return priv.exchange(X25519PublicKey.from_public_bytes(pub))


class CipherState:
    """On — AES-GCM com contador; sem chave = passthrough."""

    def __init__(self) -> None:
        self._aes: AESGCM | None = None
        self._n = 0

    def initialize_key(self, key: bytes) -> None:
        self._aes = AESGCM(key)
        self._n = 0

    def has_key(self) -> bool:
        return self._aes is not None

    def encrypt_with_ad(self, ad: bytes, plaintext: bytes) -> bytes:
        if self._aes is None:
            return plaintext
        ct = self._aes.encrypt(_nonce(self._n), plaintext, ad)
        self._n += 1
        return ct

    def decrypt_with_ad(self, ad: bytes, ciphertext: bytes) -> bytes:
        if self._aes is None:
            return ciphertext
        pt = self._aes.decrypt(_nonce(self._n), ciphertext, ad)
        self._n += 1
        return pt


class SymmetricState:
    """kn — h, ck e CipherState."""

    def __init__(self) -> None:
        self.h = b""
        self.ck = b""
        self.cipher = CipherState()

    def initialize(self) -> None:
        name = PROTOCOL_NAME[:32].ljust(32, b"\x00")
        self.h = name
        self.ck = name
        self.mix_hash(b"")

    def mix_hash(self, data: bytes) -> None:
        self.h = _sha(_concat(self.h, data))

    def mix_key(self, ikm: bytes) -> None:
        self.ck, k = _hkdf2(self.ck, ikm)
        self.cipher = CipherState()
        self.cipher.initialize_key(k)

    def encrypt_and_hash(self, plaintext: bytes) -> bytes:
        ct = self.cipher.encrypt_with_ad(self.h, plaintext)
        self.mix_hash(ct)
        return ct

    def decrypt_and_hash(self, ciphertext: bytes) -> bytes:
        pt = self.cipher.decrypt_with_ad(self.h, ciphertext)
        self.mix_hash(ciphertext)
        return pt

    def split(self) -> tuple[CipherState, CipherState]:
        k1, k2 = _hkdf2(self.ck, b"")
        self.ck = b"\x00" * 32
        self.h = b"\x00" * 32
        c1, c2 = CipherState(), CipherState()
        c1.initialize_key(k1)
        c2.initialize_key(k2)
        return c1, c2


class NoiseXX:
    """jn — handshake Noise XX do Muse."""

    def __init__(self) -> None:
        self._sym = SymmetricState()
        self._e: X25519PrivateKey | None = None
        self._e_pub = b""
        self._s: X25519PrivateKey | None = None
        self._s_pub = b""
        self._re_pub = b""    # efemero remoto
        self._rs_pub = b""    # estatico remoto

    def initialize(self) -> None:
        self._sym.initialize()

    def write_message1(self, payload: bytes = b"",
                       ephemeral_priv: X25519PrivateKey | None = None) -> bytes:
        self._e = ephemeral_priv or X25519PrivateKey.generate()
        self._e_pub = self._e.public_key().public_bytes_raw()
        self._sym.mix_hash(self._e_pub)
        ct = self._sym.encrypt_and_hash(payload)
        return self._e_pub + ct

    def read_message2(self, message: bytes) -> bytes:
        if len(message) < MIN_MSG2:
            raise ValueError(f"msg2 curta: {len(message)} < {MIN_MSG2}")
        self._re_pub = message[:32]
        self._sym.mix_hash(self._re_pub)
        self._sym.mix_key(dh(self._e, self._re_pub))
        self._rs_pub = self._sym.decrypt_and_hash(message[32:80])
        self._sym.mix_key(dh(self._e, self._rs_pub))
        return self._sym.decrypt_and_hash(message[80:])

    def write_message3(self, payload: bytes = b"") -> bytes:
        self._s = X25519PrivateKey.generate()
        self._s_pub = self._s.public_key().public_bytes_raw()
        ct_s = self._sym.encrypt_and_hash(self._s_pub)
        self._sym.mix_key(dh(self._s, self._re_pub))
        ct_p = self._sym.encrypt_and_hash(payload)
        return ct_s + ct_p

    def split(self) -> tuple[CipherState, CipherState]:
        return self._sym.split()

    def remote_static_public_key(self) -> bytes:
        return self._rs_pub

    def handshake_hash(self) -> bytes:
        return self._sym.h
