"""企微消息加解密 - AES-256-CBC + PKCS#7，算法来自企微官方文档。"""
import base64
import hashlib
import socket
import struct
import time
import xml.etree.ElementTree as ET

try:
    from Crypto.Cipher import AES
except ImportError:  # pragma: no cover
    AES = None


class WeComCryptoError(Exception):
    """企微加解密失败。"""


def _pkcs7_pad(data: bytes, block_size: int = 32) -> bytes:
    pad = block_size - len(data) % block_size
    return data + bytes([pad] * pad)


def _pkcs7_unpad(data: bytes) -> bytes:
    pad = data[-1]
    if pad < 1 or pad > 32:
        raise WeComCryptoError("invalid pkcs7 padding")
    if data[-pad:] != bytes([pad] * pad):
        raise WeComCryptoError("pkcs7 padding mismatch")
    return data[:-pad]


def verify_signature(token: str, timestamp: str, nonce: str, content: str, signature: str) -> bool:
    """企微回调验签：SHA1(token + timestamp + nonce + content)，内容按字典序拼接。"""
    sort_str = "".join(sorted([token, timestamp, nonce, content]))
    calc = hashlib.sha1(sort_str.encode()).hexdigest()
    return calc == signature


class WeComDecryptor:
    """企微消息解密器。"""

    def __init__(self, token: str, aes_key: str, corpid: str):
        self.token = token
        self.aes_key_b64 = aes_key + "="
        self.corpid = corpid.encode()
        if AES is None:
            raise WeComCryptoError("pycryptodome 未安装，请 pip install pycryptodome")
        try:
            self.aes_key = base64.b64decode(self.aes_key_b64)
        except Exception as e:  # noqa: BLE001
            raise WeComCryptoError(f"AESKey base64 解析失败: {e}") from e
        if len(self.aes_key) != 32:
            raise WeComCryptoError(f"AESKey 解码后长度应为 32，实际 {len(self.aes_key)}")

    def decrypt(self, encrypted: str) -> str:
        """解密企微推送的消息体（echostr 或 Encrypt 字段），返回明文 XML 或 echostr。"""
        try:
            raw = base64.b64decode(encrypted)
        except Exception as e:  # noqa: BLE001
            raise WeComCryptoError(f"密文 base64 解析失败: {e}") from e

        iv = self.aes_key[:16]
        cipher = AES.new(self.aes_key, AES.MODE_CBC, iv)
        decrypted = _pkcs7_unpad(cipher.decrypt(raw))

        # 前 16 字节是随机串，然后 4 字节网络序消息长度，然后消息体，最后 corpid
        if len(decrypted) < 20:
            raise WeComCryptoError("解密后数据过短")
        msg_len = struct.unpack("!I", decrypted[16:20])[0]
        if len(decrypted) < 20 + msg_len:
            raise WeComCryptoError("解密后消息长度不足")
        msg = decrypted[20 : 20 + msg_len]
        from_corpid = decrypted[20 + msg_len :].rstrip(b"\x00")
        if from_corpid != self.corpid:
            raise WeComCryptoError(f"corpid 不匹配: {from_corpid.decode(errors='replace')}")
        return msg.decode("utf-8")


def parse_xml(xml_str: str) -> dict:
    """解析企微推送的 XML 消息为字典。"""
    root = ET.fromstring(xml_str)
    return {child.tag: (child.text or "").strip() for child in root}
