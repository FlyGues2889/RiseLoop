import json
from functools import lru_cache
from pathlib import Path

from ..cloud.registry import CloudRegistry
from ..core.config import Settings
from ..core.safety import MEDICAL_DISCLAIMER
from ..repositories.store import Store
from ..schemas.qa import QaRequest, QaResponse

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

    session = await store.get_session(user_id)
    state_hint = request.state or (session.state.value if session else None)

    # 先正面回答，再标注依据；没命中条目也交给模型作答，并在末尾说明资料里没有。
    # 优先用 MaaS 预置模型，未配置时再退回 AgentArts 智能体，两者都失败就保留本地拼装的原文。
    if settings.cloud_provider == "huawei":
        cited = [
            {
                "id": article["citation"],
                "title": article["title"],
                "summary": article.get("summary", ""),
                "actions": article.get("actions", []),
            }
            for article in articles
        ]
        if cloud.maas.configured:
            try:
                answer = _clip(await cloud.maas.answer(request.question, cited, state_hint))
            except Exception:
                pass
        elif cloud.codearts.configured:
            try:
                result = await cloud.codearts.invoke(
                    "planning",
                    {
                        "task": "answer_question",
                        "question": request.question,
                        "state": state_hint,
                        "body_parts": request.body_parts,
                        "citations": cited,
                    },
                )
                remote = result.get("output", {}).get("message")
                if isinstance(remote, str) and remote.strip():
                    answer = _clip(remote)
            except Exception:
                pass

    if not articles:
        answer = _with_missing_note(answer)

    citations = [article["citation"] for article in articles]
    await store.add_qa_log(user_id, request.question, answer, citations)

    return QaResponse(
        answer=answer,
        citations=citations,
        state_hint=state_hint,
        escalated_to_medical=False,
        disclaimer=MEDICAL_DISCLAIMER,
    )