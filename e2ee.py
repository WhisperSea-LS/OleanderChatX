"""
e2ee.py —— 端到端加密 (X25519 + HKDF-SHA256 + ChaCha20-Poly1305)

- 每个账号一对长期 X25519 密钥：公钥存云端，私钥只存本机。
- 每条消息：用「我的私钥 × 对方公钥」得到共享密钥，再用随机 salt 经 HKDF 派生一次性消息密钥，
  随机 nonce 做 AEAD。AAD 绑定 发送方公钥‖接收方公钥，服务器无法在不被发现的情况下改写/移花接木。
- 注意：这是静态密钥方案，没有前向保密（私钥泄露 = 历史密文可被解密）。
"""
import base64
import hashlib
import os

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "E2:"  # 加密消息的 data 以此开头
_INFO = b"ocx-e2ee-v1"


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _b64d(s: str) -> bytes:
    return base64.b64decode(s, validate=True)


def gen_keypair() -> tuple[str, str]:
    """返回 (私钥 b64, 公钥 b64)，各 32 字节。"""
    sk = X25519PrivateKey.generate()
    sk_raw = sk.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    pk_raw = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64e(sk_raw), _b64e(pk_raw)


def pk_from_sk(sk_b64: str) -> str:
    raw = _b64d(sk_b64)
    if len(raw) != 32:
        raise ValueError("bad key length")
    pk = X25519PrivateKey.from_private_bytes(raw).public_key()
    return _b64e(pk.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def _group(hex_str: str) -> str:
    return " ".join(hex_str[i : i + 5] for i in range(0, len(hex_str), 5))


def fingerprint(pk_b64: str) -> str:
    h = hashlib.sha256(b"ocx-fp-v1" + _b64d(pk_b64)).digest()[:15]
    return _group(h.hex().upper())


def safety_number(pk_a: str, pk_b: str) -> str:
    """两人看到的结果相同（与顺序无关），用于当面/电话核对。"""
    a, b = sorted((_b64d(pk_a), _b64d(pk_b)))
    h = hashlib.sha256(b"ocx-safety-v1" + a + b).digest()[:15]
    return _group(h.hex().upper())


def _msg_key(sk_b64: str, their_pk_b64: str, my_pk_b64: str, salt: bytes) -> bytes:
    sk = X25519PrivateKey.from_private_bytes(_b64d(sk_b64))
    shared = sk.exchange(X25519PublicKey.from_public_bytes(_b64d(their_pk_b64)))
    a, b = sorted((_b64d(my_pk_b64), _b64d(their_pk_b64)))
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_INFO + a + b).derive(shared)


def encrypt(my_sk: str, my_pk: str, their_pk: str, text: str) -> str:
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _msg_key(my_sk, their_pk, my_pk, salt)
    aad = _b64d(my_pk) + _b64d(their_pk)  # 发送方‖接收方
    ct = ChaCha20Poly1305(key).encrypt(nonce, text.encode("utf-8"), aad)
    return PREFIX + _b64e(salt + nonce + ct)


def decrypt(my_sk: str, my_pk: str, their_pk: str, data: str) -> str:
    raw = _b64d(data[len(PREFIX):])
    if len(raw) < 16 + 12 + 16:
        raise ValueError("too short")
    salt, nonce, ct = raw[:16], raw[16:28], raw[28:]
    key = _msg_key(my_sk, their_pk, my_pk, salt)
    aad = _b64d(their_pk) + _b64d(my_pk)  # 发送方(对方)‖接收方(我)
    return ChaCha20Poly1305(key).decrypt(nonce, ct, aad).decode("utf-8")