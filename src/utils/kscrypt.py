"""KeySteamTool（.ks）参数加解密工具

KeySteamTool 的 ``config/stplug-in/<appid>.ks`` 中，``addappid`` 的密钥参数和
``addtoken`` 的令牌参数不是明文，而是 ``shiki~<base64url>`` / ``shikii~<base64url>``
形式（12 字节 nonce || 密文 || 16 字节 tag）。算法来自开源项目 FlSteamLua
(``assets/manifest_sources/keysteam.js``) 的逆向结果：

* ``shiki~``  **KSL6-KS**（当前一代）：key = HMAC-SHA256(ROOT_GCM, AAD)，
  AES-256-GCM；AAD = ``KSL6-KS|<KIND>|<id>``
* ``shikii~`` **KSL4-KS2**：key = HMAC-SHA256(ROOT_V2, AAD)，
  ChaCha20-Poly1305；AAD = ``KSL4-KS2|<KIND>|<id>``
* ``shiki~``  **KSL4-KS**（最早一代）：key 固定，ChaCha20-Poly1305；
  AAD = ``KSL4-KS|<KIND>``（不带 id）

<KIND> 为 ``APPID``（addappid 的密钥）或 ``TOKEN``（addtoken 的令牌）；
<id> 为对应的数字 ID（去掉前导零）。

加密是对称的，因此这里同时提供 encrypt / decrypt。decrypt 按“AES-GCM →
KSL4-KS2 → KSL4-KS”顺序依次尝试，与内核的鉴权分发方式一致。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
from typing import Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305

# ---- 根密钥（FlSteamLua v0.1.45 / keysteam.js） --------------------------------
KS_LUA_KEY = "655038a0a78d796f3f5e15e9cbe045e8031cc78dd70f5476ebd618c6212c2b90"
KS_LUA_ROOT_V2 = "83bcab49465e439e16d4cc507d46e8ee267a51871a628ba2db14ad20f3b8e765"
KS_LUA_ROOT_GCM = "fb28bfdbacc2e035e790af10e29ce2c438f8d7bc8bb55bda373a591489be2464"

AAD_PREFIX_GCM = "KSL6-KS|"
AAD_PREFIX_V2 = "KSL4-KS2|"
AAD_PREFIX_LEGACY = "KSL4-KS|"

KIND_APPID = "APPID"
KIND_TOKEN = "TOKEN"

# 方案名 -> (前缀, AAD 模板, 根密钥(None 表示固定密钥), 是否 AES-GCM, 是否带 id)
SCHEMES = {
    "gcm": ("shiki~", AAD_PREFIX_GCM + "{kind}|{id}", KS_LUA_ROOT_GCM, True, True),
    "shikii": ("shikii~", AAD_PREFIX_V2 + "{kind}|{id}", KS_LUA_ROOT_V2, False, True),
    "legacy": ("shiki~", AAD_PREFIX_LEGACY + "{kind}", None, False, False),
}

_PREFIX_RE = re.compile(r"^(shiki[^~]*)~")


def _normalize_id(entry_id: str) -> str:
    """去掉前导零，并校验 uint32 范围（与 KeySteam 的绑定规则一致）"""
    numeric = str(entry_id).strip().lstrip("0") or "0"
    if not numeric.isdigit():
        raise ValueError(f"无效的 KeySteam 条目 ID: {entry_id!r}")
    if len(numeric) > 10 or (len(numeric) == 10 and numeric > "4294967295"):
        raise ValueError(f"KeySteam 条目 ID 超出 uint32 范围: {entry_id!r}")
    return numeric


def _derive(scheme: str, kind: str, entry_id: str):
    prefix, aad_tmpl, root, is_gcm, with_id = SCHEMES[scheme]
    kind = kind.upper()
    if kind not in (KIND_APPID, KIND_TOKEN):
        raise ValueError(f"无效的 KeySteam 参数类型: {kind!r}")
    aad = aad_tmpl.format(kind=kind, id=_normalize_id(entry_id) if with_id else "")
    if root is None:
        key = bytes.fromhex(KS_LUA_KEY)
    else:
        key = hmac.new(bytes.fromhex(root), aad.encode("utf-8"), hashlib.sha256).digest()
    return prefix, aad, key, is_gcm


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_ks_encrypted_value(value: str) -> bool:
    return bool(value) and bool(re.match(r"^shiki[^~]*~", value))


def encrypt_lua_value(
    plaintext: str, kind: str, entry_id: str, scheme: str = "gcm"
) -> str:
    """把明文密钥/令牌加密成 .ks 中的 shiki~ / shikii~ 值"""
    if scheme not in SCHEMES:
        raise ValueError(f"未知的 KeySteam 加密方案: {scheme!r}")
    prefix, aad, key, is_gcm = _derive(scheme, kind, entry_id)
    nonce = os.urandom(12)
    aad_bytes = aad.encode("utf-8")
    plain_bytes = str(plaintext).encode("utf-8")
    if is_gcm:
        ct = AESGCM(key).encrypt(nonce, plain_bytes, aad_bytes)
    else:
        ct = ChaCha20Poly1305(key).encrypt(nonce, plain_bytes, aad_bytes)
    return prefix + b64url_encode(nonce + ct)


def decrypt_lua_value(value: str, kind: str, entry_id: str) -> Optional[str]:
    """按内核的鉴权分发顺序尝试解密 .ks 中的值，失败返回 None"""
    if not is_ks_encrypted_value(value):
        return None
    m = _PREFIX_RE.match(value)
    head = m.group(1)
    try:
        packed = b64url_decode(value[len(head) + 1 :])
    except Exception:
        return None
    if len(packed) <= 28:
        return None
    nonce, ct = packed[:12], packed[12:]

    order = ["shikii", "gcm", "legacy"] if head.startswith("shikii") else ["gcm", "legacy"]
    for scheme in order:
        prefix, aad, key, is_gcm = _derive(scheme, kind, entry_id)
        if prefix != head + "~":
            continue
        try:
            aad_bytes = aad.encode("utf-8")
            if is_gcm:
                plain = AESGCM(key).decrypt(nonce, ct, aad_bytes)
            else:
                plain = ChaCha20Poly1305(key).decrypt(nonce, ct, aad_bytes)
            return plain.decode("utf-8")
        except Exception:
            continue
    return None