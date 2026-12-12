"""ModelArts 在线推理适配层（mock / huawei 双模式）。

职责边界：
- 只接收 MediaPipe 33 点归一化关键点与派生特征，不接收像素、图像或视频；
- 业务层不得直连 ModelArts endpoint，一律经本适配层；
- mock 模式用确定性几何启发式，仅用于本地联调与录屏，不代表真实模型指标；
- 调用失败一律抛 `ModelArtsError`，由调用方显式降级，禁止伪造云端结果。
"""

from __future__ import annotations

import logging
from time import perf_counter
from typing import Any, Literal

import httpx
from pydantic import BaseModel

from ..core.config import Settings, secret_text
from ..schemas.posture import (
    UPPER_BODY_VISIBILITY_MIN,
    PostureBaseline,
    PostureFeatures,
)
from .base import ServiceStatus
from intervention_engine import PostureClass

logger = logging.getLogger("riseloop.modelarts")

PredictionSource = Literal["mock", "huawei"]

TILT_THRESHOLD_DEG = 8.0
HEAD_FORWARD_DELTA_THRESHOLD = 0.08

# 响应里出现任一项才算拿到了服务身份；否则只能证明"有人返回了 200"。
SERVICE_IDENTITY_KEYS = ("service_id", "service_name", "model_name", "model_version", "model")
MODEL_NAME_MAX_CHARS = 64
PROBE_TIMEOUT_SECONDS = 3.0


class ModelArtsError(RuntimeError):
    """模型服务不可用；调用方必须显式降级。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PosturePrediction(BaseModel):
    posture: PostureClass
    confidence: float
    model: str
    source: PredictionSource
    latency_ms: float
    verified: bool = True


def service_identity(payload: Any) -> str | None:
    """从响应里取服务/模型标识；取不到就说明来源无法核实。"""

    if not isinstance(payload, dict):
        return None
    for key in SERVICE_IDENTITY_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MODEL_NAME_MAX_CHARS]
    return None


def mock_predict(features: PostureFeatures) -> tuple[PostureClass, float]:
    """mock 模式的几何启发式：只保证链路可跑，不保证分类质量。"""
    if (
        features.upper_body_visibility < UPPER_BODY_VISIBILITY_MIN
        or features.shoulder_visibility < UPPER_BODY_VISIBILITY_MIN
    ):
        confidence = min(
            features.upper_body_visibility, features.shoulder_visibility
        )
        return PostureClass.UNDETERMINED, round(confidence, 3)
    if features.shoulder_width <= 0:
        return PostureClass.UNDETERMINED, 0.0

    if abs(features.shoulder_tilt_deg) >= TILT_THRESHOLD_DEG:
        confidence = min(0.95, 0.6 + abs(features.shoulder_tilt_deg) / 45)
        return PostureClass.LATERAL_TILT, round(confidence, 3)

    head_forward = -features.neck_ratio_delta
    if head_forward >= HEAD_FORWARD_DELTA_THRESHOLD:
        confidence = min(0.95, 0.6 + head_forward)
        return PostureClass.FORWARD_HEAD, round(confidence, 3)

    headroom = max(0.0, HEAD_FORWARD_DELTA_THRESHOLD - head_forward)
    return PostureClass.BASELINE, round(min(0.97, 0.6 + headroom), 3)


def parse_prediction(payload: Any) -> tuple[PostureClass, float]:
    """兼容三种常见返回：posture 标签、label 标签、probabilities 概率表。"""
    if not isinstance(payload, dict):
        raise ModelArtsError("invalid_response")

    label = payload.get("posture") or payload.get("label") or payload.get("prediction")
    probabilities = payload.get("probabilities")

    if label is None and isinstance(probabilities, dict) and probabilities:
        label = max(probabilities, key=probabilities.get)
        confidence = probabilities[label]
    else:
        confidence = payload.get("confidence", 0.0)

    if label is None:
        raise ModelArtsError("missing_posture_label")

    try:
        posture = PostureClass(str(label))
    except ValueError as exc:
        raise ModelArtsError("unknown_posture_label") from exc

    try:
        score = float(confidence)
    except (TypeError, ValueError) as exc:
        raise ModelArtsError("invalid_confidence") from exc

    return posture, round(max(0.0, min(1.0, score)), 3)


class ModelArtsService:
    name = "modelarts"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def configured(self) -> bool:
        return bool(self._settings.modelarts_endpoint)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = secret_text(self._settings.modelarts_api_key)
        if not key:
            return headers
        header = self._settings.modelarts_auth_header
        if header == "authorization":
            headers["Authorization"] = f"Bearer {key}"
        elif header == "x-api-key":
            headers["X-Api-Key"] = key
        elif header == "x-apig-appcode":
            headers["X-Apig-AppCode"] = key
        else:
            headers["X-Auth-Token"] = key
        return headers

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
                provider="huawei-modelarts",
                configured=False,
                reachable=None,
                detail="endpoint_not_configured",
            )

        started = perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=min(PROBE_TIMEOUT_SECONDS, self._settings.modelarts_timeout_seconds),
                verify=self._settings.modelarts_tls_verify,
            ) as client:
                response = await client.get(
                    self._settings.modelarts_endpoint, headers=self._headers()
                )
        except Exception as exc:
            return ServiceStatus(
                name=self.name,
                provider="huawei-modelarts",
                configured=True,
                reachable=False,
                detail=type(exc).__name__,
                latency_ms=round((perf_counter() - started) * 1000, 2),
            )

        latency_ms = round((perf_counter() - started) * 1000, 2)
        if response.status_code >= 500:
            return ServiceStatus(
                name=self.name,
                provider="huawei-modelarts",
                configured=True,
                reachable=False,
                detail=f"upstream_error_{response.status_code}",
                latency_ms=latency_ms,
            )
        return ServiceStatus(
            name=self.name,
            provider="huawei-modelarts",
            configured=True,
            reachable=True,
            detail=f"endpoint_reachable_{response.status_code}_inference_not_verified",
            latency_ms=latency_ms,
        )

    async def predict(
        self,
        *,
        keypoints: list[dict[str, float]],
        features: PostureFeatures,
        baseline: PostureBaseline | None = None,
    ) -> PosturePrediction:
        started = perf_counter()
        if self._settings.cloud_provider == "mock":
            if self._settings.posture_mock_policy == "unavailable":
                raise ModelArtsError("mock_disabled")
            posture, confidence = mock_predict(features)
            return PosturePrediction(
                posture=posture,
                confidence=confidence,
                model=f"{self._settings.modelarts_model_name}-mock",
                source="mock",
                latency_ms=round((perf_counter() - started) * 1000, 2),
            )

        if not self.configured:
            raise ModelArtsError("endpoint_not_configured")

        body = {
            "model": self._settings.modelarts_model_name,
            "source": "mediapipe-pose-33",
            "keypoints": keypoints,
            "features": features.model_dump(),
        }
        if baseline is not None:
            body["baseline"] = baseline.model_dump()
        if self._settings.modelarts_project_id:
            body["project_id"] = self._settings.modelarts_project_id

        try:
            async with httpx.AsyncClient(
                timeout=self._settings.modelarts_timeout_seconds,
                verify=self._settings.modelarts_tls_verify,
            ) as client:
                response = await client.post(
                    self._settings.modelarts_endpoint,
                    headers=self._headers(),
                    json=body,
                )
                response.raise_for_status()
                payload = response.json()
        except httpx.TimeoutException as exc:
            raise ModelArtsError("timeout") from exc
        except httpx.HTTPStatusError as exc:
            raise ModelArtsError(f"http_{exc.response.status_code}") from exc
        except httpx.HTTPError as exc:
            raise ModelArtsError(type(exc).__name__) from exc
        except ValueError as exc:
            raise ModelArtsError("invalid_response") from exc

        posture, confidence = parse_prediction(payload)
        identity = service_identity(payload)
        verified = identity is not None
        if not verified:
            logger.warning(
                "modelarts response has no service identity; result marked unverified "
                "(status=%s keys=%s)",
                response.status_code,
                sorted(payload) if isinstance(payload, dict) else type(payload).__name__,
            )
            model = f"{self._settings.modelarts_model_name}(unverified)"[:MODEL_NAME_MAX_CHARS]
        else:
            model = identity

        return PosturePrediction(
            posture=posture,
            confidence=confidence,
            model=model,
            source="huawei",
            verified=verified,
            latency_ms=round((perf_counter() - started) * 1000, 2),
        )

    async def close(self) -> None:
        return None
