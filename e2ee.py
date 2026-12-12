"""OleanderChatX cryptography primitives.

Identity uses X25519 for E2EE and Ed25519 for server challenge proofs.
The private bundle is encrypted locally with Argon2id + ChaCha20-Poly1305.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = "E2:"          # 旧信封：无计数器，仍可解密
PREFIX3 = "E3:"         # v3 信封：设备 ID / 计数器 / 时间戳进 AAD
CARD_VERSION = 3
VAULT_VERSION = 2
ARGON2_PARAMS = {"time_cost": 3, "memory_cost": 65536, "parallelism": 1, "hash_len": 32}
_INFO = b"ocx-e2ee-v2"


def _b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _b64d(s: str) -> bytes:
    return base64.b64decode(s, validate=True)


def _raw_private(key) -> bytes:
    return key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())


def _raw_public(key) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _check_kdf(p: dict) -> dict:
    """KDF 参数来自服务器下发的保险库：不能照单全收，否则恶意服务器给个超大 memory_cost 就能耗光客户端内存。
    只接受不低于当前默认值（防降级）、且不超过上限的参数。"""
    try:
        t, m, par, hl = (int(p["time_cost"]), int(p["memory_cost"]),
                         int(p["parallelism"]), int(p.get("hash_len", 32)))
    except (KeyError, TypeError, ValueError) as ex:
        raise ValueError("保险库 KDF 参数无效") from ex
    d = ARGON2_PARAMS
    if not (d["time_cost"] <= t <= 10 and d["memory_cost"] <= m <= 262144
            and 1 <= par <= 4 and hl == 32):
        raise ValueError("保险库 KDF 参数超出允许范围，已拒绝")
    return {"time_cost": t, "memory_cost": m, "parallelism": par, "hash_len": hl}


def _derive(pin: str, salt: bytes, params: dict | None = None) -> bytes:
    if not isinstance(pin, str) or not pin:
        raise ValueError("口令不能为空")
    p = _check_kdf(params or ARGON2_PARAMS)
    return hash_secret_raw(pin.encode("utf-8"), salt, time_cost=int(p["time_cost"]),
                           memory_cost=int(p["memory_cost"]), parallelism=int(p["parallelism"]),
                           hash_len=int(p.get("hash_len", 32)), type=Type.ID)


def create_identity(pin: str) -> dict:
    """Generate identity keys and a server-storable PIN-encrypted private vault."""
    xsk, esk = X25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    xpk, epk = xsk.public_key(), esk.public_key()
    bundle = {"x_sk": _b64e(_raw_private(xsk)), "ed_sk": _b64e(_raw_private(esk))}
    salt, nonce = os.urandom(16), os.urandom(12)
    params = dict(ARGON2_PARAMS)
    key = _derive(pin, salt, params)
    aad = f"lsocean-vault:{VAULT_VERSION}".encode()
    ciphertext = ChaCha20Poly1305(key).encrypt(nonce, json.dumps(bundle, separators=(",", ":")).encode(), aad)
    return {
        "version": VAULT_VERSION, "salt": _b64e(salt), "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext), "kdf": params,
        "_keys": {"x_sk": bundle["x_sk"], "ed_sk": bundle["ed_sk"],
                  "x_pk": _b64e(_raw_public(xpk)), "ed_pk": _b64e(_raw_public(epk))},
    }


def rekey_identity(pin: str, identity: dict) -> dict:
    """Encrypt an existing identity bundle under a new non-empty password."""
    if not isinstance(pin, str) or not pin:
        raise ValueError("口令不能为空")
    salt, nonce = os.urandom(16), os.urandom(12)
    params = dict(ARGON2_PARAMS)
    key = _derive(pin, salt, params)
    bundle = {"x_sk": identity["x_sk"], "ed_sk": identity["ed_sk"]}
    aad = f"lsocean-vault:{VAULT_VERSION}".encode()
    ciphertext = ChaCha20Poly1305(key).encrypt(nonce, json.dumps(bundle, separators=(",", ":")).encode(), aad)
    return {"version": VAULT_VERSION, "salt": _b64e(salt), "nonce": _b64e(nonce),
            "ciphertext": _b64e(ciphertext), "kdf": params}


def unlock_identity(pin: str, vault: dict, expected_edpk: str | None = None) -> dict:
    if int(vault.get("version", 0)) != VAULT_VERSION:
        raise ValueError("不支持的私钥保险库版本")
    params = vault.get("kdf") or ARGON2_PARAMS
    key = _derive(pin, _b64d(vault["salt"]), params)
    aad = f"lsocean-vault:{VAULT_VERSION}".encode()
    try:
        raw = ChaCha20Poly1305(key).decrypt(_b64d(vault["nonce"]), _b64d(vault["ciphertext"]), aad)
    except InvalidTag as ex:
        raise ValueError("账号不存在或口令错误（也可能是保险库已损坏）") from ex
    bundle = json.loads(raw)
    xsk = X25519PrivateKey.from_private_bytes(_b64d(bundle["x_sk"]))
    esk = Ed25519PrivateKey.from_private_bytes(_b64d(bundle["ed_sk"]))
    xpk = _b64e(_raw_public(xsk.public_key()))
    edpk = _b64e(_raw_public(esk.public_key()))
    if expected_edpk and edpk != expected_edpk:
        raise ValueError("服务器身份公钥与本地保险库不匹配")
    return {**bundle, "x_pk": xpk, "ed_pk": edpk}


def sign_challenge(ed_sk_b64: str, nonce_b64: str, acc: str | None = None) -> str:
    # 带账号的域分隔：签的是 "ocx-auth-v1|账号|nonce"，这个签名不能被挪去证明别的东西。
    # 不传 acc 时退回旧格式（裸 nonce），仅为兼容旧服务端。
    msg = f"ocx-auth-v1|{acc}|{nonce_b64}".encode() if acc else _b64d(nonce_b64)
    return _b64e(Ed25519PrivateKey.from_private_bytes(_b64d(ed_sk_b64)).sign(msg))


_ACC_RE = re.compile(r"^[a-z0-9_.-]{3,64}$")


def _card_signing_bytes(card: dict) -> bytes:
    body = {k: v for k, v in card.items() if k != "sig" and not k.startswith("_")}
    return b"ocx-card-v3|" + json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def make_card(uid: str, acc: str, nick: str, bio: str, x_pk: str, ed_pk: str, ed_sk: str) -> str:
    """生成 v3 名片：用自己的 Ed25519 私钥对全部字段签名，传输途中改动任何一个字段（比如替换 x25519 公钥）都会被发现。"""
    card = {"type": "oleander-contact", "version": CARD_VERSION, "uid": uid, "account": acc,
            "nickname": nick, "bio": bio, "x25519": x_pk, "ed25519": ed_pk}
    sig = Ed25519PrivateKey.from_private_bytes(_b64d(ed_sk)).sign(_card_signing_bytes(card))
    card["sig"] = _b64e(sig)
    return json.dumps(card, ensure_ascii=False, separators=(",", ":"))


def parse_card(value: str) -> dict:
    """解析并校验名片。v3 必须签名有效；v2 没有签名，仍可导入但会带 _unsigned 标记，界面应提示。"""
    try:
        card = json.loads(value)
    except ValueError as ex:
        raise ValueError("不是有效的名片（不是 JSON）") from ex
    if not isinstance(card, dict) or card.get("type") != "oleander-contact" or card.get("version") not in (2, 3):
        raise ValueError("不是有效的 OleanderChatX 名片")
    try:
        for k, size in (("x25519", 32), ("ed25519", 32)):
            if len(_b64d(card[k])) != size:
                raise ValueError("名片公钥格式错误")
    except (KeyError, TypeError, ValueError) as ex:
        raise ValueError("名片公钥格式错误") from ex
    if not card.get("uid") or not card.get("account"):
        raise ValueError("名片缺少 UID 或账号")
    if card["version"] >= 3:
        # 已签名的名片：字段必须原样合法，不能为了"规整"去改它们，否则本地存起来再读出来时签名就对不上了
        acc, nick, bio = card["account"], card.get("nickname", ""), card.get("bio", "")
        if (not isinstance(acc, str) or not _ACC_RE.fullmatch(acc) or not isinstance(card["uid"], str)
                or len(card["uid"]) > 64 or not isinstance(nick, str) or len(nick) > 32
                or not isinstance(bio, str) or len(bio) > 200):
            raise ValueError("名片账号、UID 或资料格式错误")
        try:
            Ed25519PublicKey.from_public_bytes(_b64d(card["ed25519"])).verify(
                _b64d(card.get("sig", "")), _card_signing_bytes(card))
        except (InvalidSignature, ValueError, TypeError) as ex:
            raise ValueError("名片签名无效：内容可能被篡改，请让对方重新分享") from ex
    else:
        card["account"] = str(card["account"]).strip().lower()
        if not _ACC_RE.fullmatch(card["account"]) or not isinstance(card["uid"], str) or len(card["uid"]) > 64:
            raise ValueError("名片账号或 UID 格式错误")
        card["nickname"] = str(card.get("nickname") or "")[:32]
        card["bio"] = str(card.get("bio") or "")[:200]
        card["_unsigned"] = True
    return card


def card_keys(card: dict) -> tuple[str, str]:
    return card["x25519"], card["ed25519"]


def _group(hex_str: str) -> str:
    return " ".join(hex_str[i:i + 5] for i in range(0, len(hex_str), 5))


def fingerprint(pk_b64: str) -> str:
    return _group(hashlib.sha256(b"ocx-fp-v2" + _b64d(pk_b64)).digest()[:15].hex().upper())


def safety_number(pk_a: str, pk_b: str) -> str:
    a, b = sorted((_b64d(pk_a), _b64d(pk_b)))
    return _group(hashlib.sha256(b"ocx-safety-v2" + a + b).digest()[:15].hex().upper())


def _msg_key(sk_b64: str, their_pk_b64: str, my_pk_b64: str, salt: bytes) -> bytes:
    sk = X25519PrivateKey.from_private_bytes(_b64d(sk_b64))
    shared = sk.exchange(X25519PublicKey.from_public_bytes(_b64d(their_pk_b64)))
    a, b = sorted((_b64d(my_pk_b64), _b64d(their_pk_b64)))
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_INFO + a + b).derive(shared)


def encrypt_bytes(my_sk: str, my_pk: str, their_pk: str, raw: bytes, aad_extra: str = "") -> str:
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _msg_key(my_sk, their_pk, my_pk, salt)
    aad = _b64d(my_pk) + _b64d(their_pk) + aad_extra.encode("utf-8")
    return PREFIX + _b64e(salt + nonce + ChaCha20Poly1305(key).encrypt(nonce, raw, aad))


def decrypt_bytes(my_sk: str, my_pk: str, their_pk: str, data: str, aad_extra: str = "") -> bytes:
    if not data.startswith(PREFIX):
        raise ValueError("bad envelope")
    raw = _b64d(data[len(PREFIX):])
    if len(raw) < 44:
        raise ValueError("too short")
    salt, nonce, ct = raw[:16], raw[16:28], raw[28:]
    key = _msg_key(my_sk, their_pk, my_pk, salt)
    aad = _b64d(their_pk) + _b64d(my_pk) + aad_extra.encode("utf-8")
    return ChaCha20Poly1305(key).decrypt(nonce, ct, aad)


def encrypt(my_sk: str, my_pk: str, their_pk: str, text: str) -> str:
    return encrypt_bytes(my_sk, my_pk, their_pk, text.encode("utf-8"))


def decrypt(my_sk: str, my_pk: str, their_pk: str, data: str) -> str:
    return decrypt_bytes(my_sk, my_pk, their_pk, data).decode("utf-8")


# ---------------- v3 文本信封 ----------------
# 格式：E3:<设备ID(16 hex)>.<计数器>.<发送时间 ms>:<base64 密文>
# 设备 ID、计数器、时间戳都作为 AAD 参与认证：服务器改动或拼接它们，解密就会失败。
# 同一设备的计数器单调递增，接收端据此丢弃重放的消息。
_DEV_RE = re.compile(r"^[0-9a-f]{16}$")


def encrypt_v3(my_sk: str, my_pk: str, their_pk: str, text: str, dev: str, ctr: int, ts: int) -> str:
    if not _DEV_RE.fullmatch(dev) or ctr < 0 or ts < 0:
        raise ValueError("bad v3 header")
    body = encrypt_bytes(my_sk, my_pk, their_pk, text.encode("utf-8"), aad_extra=f"v3|{dev}|{ctr}|{ts}")
    return f"{PREFIX3}{dev}.{ctr}.{ts}:{body[len(PREFIX):]}"


def parse_v3(data: str) -> tuple[str, int, int, str]:
    if not data.startswith(PREFIX3):
        raise ValueError("not v3")
    head, _, body = data[len(PREFIX3):].partition(":")
    parts = head.split(".")
    if len(parts) != 3 or not _DEV_RE.fullmatch(parts[0]) or not parts[1].isdigit() or not parts[2].isdigit():
        raise ValueError("bad v3 header")
    return parts[0], int(parts[1]), int(parts[2]), body


def decrypt_v3(my_sk: str, my_pk: str, their_pk: str, data: str) -> tuple[str, str, int, int]:
    dev, ctr, ts, body = parse_v3(data)
    raw = decrypt_bytes(my_sk, my_pk, their_pk, PREFIX + body, aad_extra=f"v3|{dev}|{ctr}|{ts}")
    return raw.decode("utf-8"), dev, ctr, ts
