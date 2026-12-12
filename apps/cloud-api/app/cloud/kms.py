import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..core.config import Settings, secret_text
from .base import ServiceStatus

KEY_BYTES = 32
NONCE_BYTES = 12
AAD = b"riseloop:field"


class KmsService:
    """字段级加密适配层：当前是本地 AES-GCM，不调用华为 KMS。

    `kms_endpoint` / `kms_key_id` 目前只作为"将来切到 KMS 托管密钥"的配置位，
    没有任何代码用它们发起 KMS 请求；`encrypt` / `decrypt` 也没有调用方。
    探活必须如实反映这一点，不能报成"华为 KMS 可用"。
    """

    name = "kms"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def configured(self) -> bool:
        return bool(self._settings.kms_endpoint and self._settings.kms_key_id)

    def _master_key(self) -> bytes:
        master = secret_text(self._settings.kms_master_key)
        if master:
            key = base64.b64decode(master)
            if len(key) != KEY_BYTES:
                raise ValueError("kms_master_key must be 32 bytes base64 encoded")
            return key
        if self._settings.cloud_provider == "mock":
            jwt = secret_text(self._settings.jwt_secret) or ""
            return hashlib.sha256(jwt.encode()).digest()
        raise RuntimeError("kms_master_key is not configured")

    async def check(self) -> ServiceStatus:
        if self._settings.cloud_provider == "mock":
            return ServiceStatus(
                name=self.name,
                provider="mock",
                configured=True,
                reachable=True,
                detail="mock provider",
            )
        if not self.configured:
            return ServiceStatus(
                name=self.name,
                provider="huawei-kms",
                configured=False,
                reachable=None,
                detail="kms_credentials_not_configured",
            )
        return ServiceStatus(
            name=self.name,
            provider="local-aesgcm",
            configured=True,
            reachable=None,
            detail="adapter_ready_no_kms_call_business_not_wired",
        )

    async def encrypt(self, plaintext: bytes) -> str:
        nonce = os.urandom(NONCE_BYTES)
        ciphertext = AESGCM(self._master_key()).encrypt(nonce, plaintext, AAD)
        return "v1:" + base64.b64encode(nonce + ciphertext).decode()

    async def decrypt(self, ciphertext: str) -> bytes:
        if not ciphertext.startswith("v1:"):
            raise ValueError("unsupported ciphertext version")
        raw = base64.b64decode(ciphertext[3:])
        if len(raw) <= NONCE_BYTES:
            raise ValueError("ciphertext is too short")
        return AESGCM(self._master_key()).decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], AAD)

    async def close(self) -> None:
        return None