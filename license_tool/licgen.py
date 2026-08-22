# -*- coding: utf-8 -*-
"""知识大脑 License 生成/验证核心库（Ed25519 非对称签名）

- 生成器（本方）持有 master_key.pem 私钥，负责签发；
- 客户端（用户侧）只内嵌 64 位十六进制公钥，只能验证无法签发。
- 授权文件为纯文本 .lic；序列号为分组 base32 编码（KB2-XXXXX-...）。

数据结构（payload，JSON）：
  {"customer": str, "features": [str], "expires": "YYYY-MM-DD"|null,
   "issued": "YYYY-MM-DD", "nonce": hex}

依赖：cryptography（Ed25519）。pip install cryptography
"""
import base64
import datetime
import json
import os
import secrets
import sys

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

LIC_BEGIN = "-----BEGIN KNOWLEDGE BRAIN LICENSE-----"
LIC_END = "-----END KNOWLEDGE BRAIN LICENSE-----"
SERIAL_PREFIX = "KB2-"
_SIG_B32_LEN = 103  # 64 字节 Ed25519 签名去掉填充后的 base32 长度（固定）


# ---------------------------------------------------------------- 密钥
def _key_dir() -> str:
    # 打包后的 exe：主私钥存 exe 所在目录（持久，与 LicenseGenerator.exe 同处保管）；
    # 源码运行：存 license_tool/ 目录
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def default_key_path() -> str:
    return os.path.join(_key_dir(), "master_key.pem")


def generate_master_key(path: str = None) -> str:
    """生成新的主私钥（首次使用时调用），返回 pem 文件路径。私钥务必妥善保管。"""
    path = path or default_key_path()
    if os.path.isfile(path):
        raise FileExistsError(f"主私钥已存在：{path}（如确需重新生成，请先备份并删除旧文件）")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(pem)
    return path


def load_private_key(path: str = None):
    path = path or default_key_path()
    if not os.path.isfile(path):
        raise FileNotFoundError(
            f"主私钥不存在：{path}\n请先调用 generate_master_key() 生成（首次使用自动创建）")
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def public_key_hex(path: str = None) -> str:
    """从主私钥导出公钥（64 位十六进制字符串），供客户端内嵌。"""
    return load_private_key(path).public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()


def _pub_from_hex(hex_str: str) -> Ed25519PublicKey:
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(hex_str.strip()))


# ---------------------------------------------------------------- 签发
def build_payload(customer: str, features: list = None, expires: str = None,
                  issued: str = None) -> dict:
    customer = (customer or "").strip()
    if not customer:
        raise ValueError("客户名称不能为空")
    if expires:
        try:
            datetime.date.fromisoformat(expires)
        except ValueError:
            raise ValueError(f"到期日期格式错误（应为 YYYY-MM-DD）：{expires}")
    payload = {
        "customer": customer,
        "features": sorted(set(features or [])),
        "expires": expires or None,
        "issued": issued or datetime.date.today().isoformat(),
        "nonce": secrets.token_hex(8),
    }
    return payload


def _payload_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def sign_payload(payload: dict, private_key=None) -> bytes:
    key = private_key or load_private_key()
    return key.sign(_payload_bytes(payload))


def make_lic_content(payload: dict, signature: bytes) -> str:
    body = base64.b64encode(_payload_bytes(payload)).decode("ascii")
    sig = base64.b64encode(signature).decode("ascii")
    return f"{LIC_BEGIN}\n{body}\nSIG: {sig}\n{LIC_END}\n"


def make_serial(payload: dict, signature: bytes) -> str:
    p = base64.b32encode(_payload_bytes(payload)).decode("ascii").rstrip("=")
    s = base64.b32encode(signature).decode("ascii").rstrip("=")
    token = p + s
    groups = [token[i:i + 5] for i in range(0, len(token), 5)]
    return SERIAL_PREFIX + "-".join(groups)


def generate_license(customer: str, features: list = None, expires: str = None,
                     issued: str = None, key_path: str = None) -> dict:
    """签发一份授权。返回 {payload, content, serial}。"""
    private_key = load_private_key(key_path) if key_path else None
    payload = build_payload(customer, features, expires, issued)
    signature = sign_payload(payload, private_key)
    return {
        "payload": payload,
        "content": make_lic_content(payload, signature),
        "serial": make_serial(payload, signature),
    }


# ---------------------------------------------------------------- 验证
def parse_lic_content(content: str) -> tuple:
    """解析 .lic 文本，返回 (payload_json_bytes, signature_bytes)。"""
    text = (content or "").strip()
    if not text.startswith(LIC_BEGIN):
        raise ValueError("不是合法的授权文件（缺少 BEGIN 标记）")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 3 or not lines[-1].startswith(LIC_END):
        raise ValueError("授权文件格式不完整")
    try:
        payload = base64.b64decode(lines[1])
    except Exception:
        raise ValueError("授权文件主体解码失败")
    sig_line = lines[2] if lines[2].startswith("SIG:") else lines[-2]
    try:
        signature = base64.b64decode(sig_line.split(":", 1)[1].strip())
    except Exception:
        raise ValueError("授权文件签名解码失败")
    return payload, signature


def parse_serial(serial: str) -> tuple:
    """解析序列号，返回 (payload_json_bytes, signature_bytes)。"""
    token = (serial or "").replace("-", "").replace(" ", "").upper()
    if token.startswith(SERIAL_PREFIX.replace("-", "")):
        token = token[len(SERIAL_PREFIX.replace("-", "")):]
    if len(token) <= _SIG_B32_LEN:
        raise ValueError("序列号格式错误或长度不足")
    sig_b32 = token[-_SIG_B32_LEN:]
    payload_b32 = token[:-_SIG_B32_LEN]
    try:
        payload = base64.b32decode(payload_b32 + "=" * (-len(payload_b32) % 8))
        signature = base64.b32decode(sig_b32 + "=" * (-len(sig_b32) % 8))
    except Exception:
        raise ValueError("序列号解码失败")
    return payload, signature


def verify_license(source: str, public_key_hex_str: str) -> dict:
    """验证授权（自动识别 .lic 文本或序列号）。

    返回 {"ok": bool, "payload": dict|None, "error": str, "expired": bool,
          "days_left": int|None}
    """
    try:
        if source.strip().startswith(LIC_BEGIN):
            payload_b, signature = parse_lic_content(source)
        else:
            payload_b, signature = parse_serial(source)
        pub = _pub_from_hex(public_key_hex_str)
        try:
            pub.verify(signature, payload_b)
        except InvalidSignature:
            return {"ok": False, "payload": None,
                    "error": "签名校验失败（授权被篡改或伪造）",
                    "expired": False, "days_left": None}
        payload = json.loads(payload_b.decode("utf-8"))
        expires = payload.get("expires")
        expired = False
        days_left = None
        if expires:
            try:
                delta = (datetime.date.fromisoformat(expires)
                         - datetime.date.today()).days
                days_left = delta
                expired = delta < 0
            except ValueError:
                return {"ok": False, "payload": None,
                        "error": f"授权文件中的到期日期无效：{expires}",
                        "expired": False, "days_left": None}
        return {"ok": True, "payload": payload, "error": "",
                "expired": expired, "days_left": days_left}
    except ValueError as e:
        return {"ok": False, "payload": None, "error": str(e),
                "expired": False, "days_left": None}


def license_summary(result: dict) -> str:
    """把验证结果转成可读的中文摘要。"""
    if not result.get("ok"):
        return f"授权无效：{result.get('error', '未知错误')}"
    p = result["payload"]
    if result.get("expired"):
        return f"授权已过期：{p['customer']}（到期 {p['expires']}）"
    feat = "；功能：" + "、".join(p["features"]) if p.get("features") else ""
    if p.get("expires"):
        return (f"授权有效：{p['customer']}（至 {p['expires']}，"
                f"剩余 {result['days_left']} 天{feat}）")
    return f"授权有效：{p['customer']}（永久授权{feat}）"
