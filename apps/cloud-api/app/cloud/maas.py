"""MaaS（ModelArts Studio 盘古预置模型）适配层。

职责边界：
- 只发问题与已检索到的知识条目，不发健康档案、用户标识或原始日志；
- 只接受 OpenAI 兼容的 `/chat/completions` 响应；
- 未配置、超时、非 2xx、空回复一律抛 `MaaSUnavailable`，由调用方降级到知识库原文，
  禁止把异常包装成一句"生成"的回答。
"""

from __future__ import annotations

import logging
from time import perf_counter

import httpx

from ..core.config import Settings, secret_text
from .base import ServiceStatus

logger = logging.getLogger("riseloop.maas")

PROBE_TIMEOUT_SECONDS = 3.0

SYSTEM_PROMPT = (
    "你是久坐与颈肩不适相关的行为指导助手。"
    "先回答用户真正问的问题：问「有哪些坏处 / 是什么 / 为什么 / 有什么区别」就正面解释，"
    "不要答成一串动作；问「怎么办 / 怎么缓解 / 现在能做什么」才先给 1–2 条能马上执行的动作。"
    "只有确实相关时才补一条可执行建议，不要每个问题都带回起身走动或同一组肩颈动作。"
    "最后用「依据：资料编号 标题」注明依据；没有可用资料时，末尾写「资料中没有直接对应的条目」。"
    "正文控制在 200 字以内；有多个并列要点或步骤时，用「1. 2. 3.」分行列出，每条一行，不要挤成一段。"
    "资料不足时仍可回答一般性问题，但不编造引用、不补充没把握的数据。"
    "不做诊断，不给用药、康复周期或影像解读建议。"
    "若问题涉及放射痛、麻木加重、眩晕、下肢无力、大小便异常、外伤后剧痛，只提示尽快就医。"
)


class MaaSUnavailable(RuntimeError):
    """预置模型不可用；调用方必须降级到知识库原文。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class MaaSClient:
    name = "maas"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def configured(self) -> bool:
        return bool(
            self._settings.maas_endpoint
            and secret_text(self._settings.maas_api_key)
            and self._settings.maas_model
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret_text(self._settings.maas_api_key) or ''}",
        }

    def _url(self) -> str:
        endpoint = (self._settings.maas_endpoint or "").rstrip("/")
        if endpoint.endswith("/chat/completions"):
            return endpoint
        if endpoint.endswith("/v1"):
            return f"{endpoint}/chat/completions"
        return f"{endpoint}/v1/chat/completions"

    def _models_url(self) -> str:
        endpoint = (self._settings.maas_endpoint or "").rstrip("/")
        if endpoint.endswith("/chat/completions"):
            endpoint = endpoint[: -len("/chat/completions")]
        if endpoint.endswith("/v1"):
            return f"{endpoint}/models"
        return f"{endpoint}/v1/models"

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
                provider="huawei-maas",
                configured=False,
                reachable=None,
                detail="endpoint_or_api_key_not_configured",
            )

        started = perf_counter()
        try:
            async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS) as client:
                response = await client.get(self._models_url(), headers=self._headers())
        except Exception as exc:
            return ServiceStatus(
                name=self.name,
                provider="huawei-maas",
                configured=True,
                reachable=False,
                detail=type(exc).__name__,
                latency_ms=round((perf_counter() - started) * 1000, 2),
            )

        latency_ms = round((perf_counter() - started) * 1000, 2)
        status = response.status_code
        if status in (401, 403):
            return ServiceStatus(
                name=self.name,
                provider="huawei-maas",
                configured=True,
                reachable=False,
                detail=f"auth_rejected_{status}",
                latency_ms=latency_ms,
            )
        if status >= 500:
            return ServiceStatus(
                name=self.name,
                provider="huawei-maas",
                configured=True,
                reachable=False,
                detail=f"upstream_error_{status}",
                latency_ms=latency_ms,
            )
        # 200 说明 /models 可用；其余 4xx 只证明网络可达、该探测路径不被支持。
        detail = "models_endpoint_ok" if status < 300 else f"probe_unsupported_{status}"
        return ServiceStatus(
            name=self.name,
            provider="huawei-maas",
            configured=True,
            reachable=True,
            detail=detail,
            latency_ms=latency_ms,
        )

    async def answer(
        self,
        question: str,
        citations: list[dict],
        state_hint: str | None,
    ) -> str:
        if not self.configured:
            raise MaaSUnavailable("not_configured")

        knowledge = (
            "\n".join(
                f"[{index + 1}] {item['title']}：{'；'.join(item.get('actions') or [])}。{item.get('summary') or ''}"
                for index, item in enumerate(citations)
            )
            or "（知识库未命中，没有可直接引用的条目）"
        )
        body = {
            "model": self._settings.maas_model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"问题：{question}\n当前阶段：{state_hint or '未知'}\n资料：\n{knowledge}",
                },
            ],
            "temperature": 0.3,
            "max_tokens": 500,
            "enable_thinking": self._settings.maas_enable_thinking,
        }

        try:
            async with httpx.AsyncClient(
                timeout=self._settings.maas_timeout_seconds
            ) as client:
                response = await client.post(self._url(), headers=self._headers(), json=body)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPError as exc:
            raise MaaSUnavailable(type(exc).__name__) from exc
        except ValueError as exc:
            raise MaaSUnavailable("invalid_response") from exc

        choices = payload.get("choices") or []
        if not choices:
            raise MaaSUnavailable("empty_choices")
        message = choices[0].get("message") or {}
        text = (message.get("content") or "").strip()
        if not text:
            raise MaaSUnavailable("empty_answer")
        return text

    async def complete(self, system: str, user: str, max_tokens: int = 300) -> str:
        if not self.configured:
            raise MaaSUnavailable("not_configured")
        body = {
            "model": self._settings.maas_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.3,
            "max_tokens": max_tokens,
            "enable_thinking": self._settings.maas_enable_thinking,
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._settings.maas_timeout_seconds
            ) as client:
                response = await client.post(self._url(), headers=self._headers(), json=body)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPError as exc:
            raise MaaSUnavailable(type(exc).__name__) from exc
        except ValueError as exc:
            raise MaaSUnavailable("invalid_response") from exc
        choices = payload.get("choices") or []
        if not choices:
            raise MaaSUnavailable("empty_choices")
        text = ((choices[0].get("message") or {}).get("content") or "").strip()
        if not text:
            raise MaaSUnavailable("empty_answer")
        return text

    async def close(self) -> None:
        return None
