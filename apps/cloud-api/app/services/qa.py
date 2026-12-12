import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal

from ..cloud.maas import MaaSUnavailable
from ..cloud.registry import CloudRegistry
from ..core.config import Settings
from ..core.safety import MEDICAL_DISCLAIMER
from ..repositories.store import Store
from ..schemas.qa import QaRequest, QaResponse

logger = logging.getLogger("riseloop.qa")

_PATHS = Path(__file__).resolve().parents
KNOWLEDGE_PATH = (_PATHS[4] if len(_PATHS) > 4 else _PATHS[2]) / "data" / "knowledge" / "articles.json"
NO_MATCH_ANSWER = (
    "这个问题在资料中没有直接对应的条目，我没有足够依据给出具体结论。"
    "可以补充一点背景，或换成久坐、颈肩、动作执行相关的问题；"
    "如果症状持续加重，请及时就医。"
)
NO_MATCH_NOTE = "资料中没有直接对应的条目。"
MAX_ANSWER_CHARS = 400


@lru_cache
def load_articles() -> tuple[dict, ...]:
    if not KNOWLEDGE_PATH.exists():
        return ()
    return tuple(json.loads(KNOWLEDGE_PATH.read_text(encoding="utf-8")))


def search_articles(question: str, limit: int = 2) -> list[dict]:
    text = question.lower()
    scored: list[tuple[int, dict]] = []
    for article in load_articles():
        score = sum(2 for tag in article["tags"] if tag.lower() in text)
        if article["title"] in question:
            score += 3
        if score:
            scored.append((score, article))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [article for _, article in scored[:limit]]


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n")).strip()
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text


def _clip(text: str) -> str:
    text = _normalize(text)
    return text if len(text) <= MAX_ANSWER_CHARS else text[: MAX_ANSWER_CHARS - 1] + "…"


def _with_missing_note(answer: str) -> str:
    if NO_MATCH_NOTE in answer:
        return _clip(answer)
    room = max(MAX_ANSWER_CHARS - len(NO_MATCH_NOTE) - 1, 40)
    body = _normalize(answer)
    body = body if len(body) <= room else body[: room - 1] + "…"
    if body and body[-1] not in "。！？；;.!?…":
        body += "。"
    return f"{body}\n\n{NO_MATCH_NOTE}" if body else NO_MATCH_NOTE


def compose_answer(articles: list[dict]) -> str:
    if not articles:
        return NO_MATCH_ANSWER
    primary = articles[0]
    summary = (primary.get("summary") or "").strip()
    actions = primary.get("actions", [])[:2]
    parts = []
    if summary:
        parts.append(summary if summary[-1] in "。！？" else f"{summary}。")
    if actions:
        numbered = "\n".join(f"{index}. {action}" for index, action in enumerate(actions, 1))
        parts.append(f"可以这样做：\n{numbered}\n\n")
    parts.append(f"依据：{primary['title']}。")
    return _clip("".join(parts))


async def answer_question(
    store: Store,
    cloud: CloudRegistry,
    settings: Settings,
    user_id: str,
    request: QaRequest,
) -> QaResponse:
    articles = search_articles(request.question)
    answer = compose_answer(articles)
    source: Literal["model", "template"] = "template"
    fallback_reason: str | None = None

    session = await store.get_session(user_id)
    state_hint = request.state or (session.state.value if session else None)

    # 先正面回答，再标注依据。只有 MaaS 真的返回文本才算 model；未配置、超时、
    # 空回复都保留知识库拼装结果，并在响应里标出 source 与失败原因。
    if settings.cloud_provider == "huawei":
        if not cloud.maas.configured:
            fallback_reason = "maas_not_configured"
        else:
            cited = [
                {
                    "id": article["citation"],
                    "title": article["title"],
                    "summary": article.get("summary", ""),
                    "actions": article.get("actions", []),
                }
                for article in articles
            ]
            try:
                answer = _clip(await cloud.maas.answer(request.question, cited, state_hint))
                source = "model"
            except MaaSUnavailable as exc:
                fallback_reason = f"maas_unavailable:{exc.reason}"
                logger.warning("qa fell back to knowledge answer: %s", fallback_reason)
            except Exception as exc:
                fallback_reason = f"maas_error:{type(exc).__name__}"
                logger.warning("qa fell back to knowledge answer: %s", fallback_reason)

    if not articles:
        answer = _with_missing_note(answer)

    citations = [article["citation"] for article in articles]
    await store.add_qa_log(user_id, request.question, answer, citations)

    return QaResponse(
        answer=answer,
        citations=citations,
        state_hint=state_hint,
        escalated_to_medical=False,
        source=source,
        fallback_reason=fallback_reason,
        disclaimer=MEDICAL_DISCLAIMER,
    )