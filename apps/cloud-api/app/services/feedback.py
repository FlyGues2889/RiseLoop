import asyncio
from collections import OrderedDict
from datetime import UTC, datetime, timedelta

from intervention_engine import EngineInput, Feedback, TransitionType, decide
from intervention_engine.machine import format_duration_range

from ..core.safety import MEDICAL_DISCLAIMER
from ..repositories.store import Store
from ..schemas.intervention import FeedbackRequest, FeedbackResponse
from .heartbeat import _to_payload

# 幂等窗口只覆盖客户端重试与双击提交，不承担跨实例去重。
IDEMPOTENCY_TTL = timedelta(minutes=10)
IDEMPOTENCY_MAX_ENTRIES = 2048

# 单进程内按用户串行化读改写；多实例部署需换成 Redis 锁或库级唯一索引。
_user_locks: dict[str, asyncio.Lock] = {}
_recent: "OrderedDict[tuple[str, str], tuple[datetime, FeedbackResponse]]" = OrderedDict()


def _lock_for(user_id: str) -> asyncio.Lock:
    lock = _user_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _user_locks[user_id] = lock
    return lock


def _replay(key: tuple[str, str], now: datetime) -> FeedbackResponse | None:
    entry = _recent.get(key)
    if entry is None:
        return None
    stored_at, response = entry
    if now - stored_at > IDEMPOTENCY_TTL:
        _recent.pop(key, None)
        return None
    return response


def _remember(key: tuple[str, str], response: FeedbackResponse, now: datetime) -> None:
    _recent[key] = (now, response)
    _recent.move_to_end(key)
    while len(_recent) > IDEMPOTENCY_MAX_ENTRIES:
        _recent.popitem(last=False)


def _record_transition(output) -> bool:
    if output.transition_type is TransitionType.HOLD:
        return False
    return not (
        output.transition_type is TransitionType.ROLLBACK
        and output.from_state is output.to_state
    )


def _assessment_required() -> FeedbackResponse:
    return FeedbackResponse(
        from_state="",
        to_state="",
        transition_type="assessment_required",
        reason="尚无评估记录，请先完成评估再提交反馈",
        duration_range="",
        intensity="normal",
        assessment_required=True,
        disclaimer=MEDICAL_DISCLAIMER,
    )


async def handle_feedback(
    store: Store, user_id: str, request: FeedbackRequest
) -> FeedbackResponse:
    if request.request_id is None:
        return await _apply(store, user_id, request)

    key = (user_id, request.request_id)
    async with _lock_for(user_id):
        now = datetime.now(UTC)
        replay = _replay(key, now)
        if replay is not None:
            return replay
        response = await _apply(store, user_id, request)
        _remember(key, response, now)
        return response


async def _apply(
    store: Store, user_id: str, request: FeedbackRequest
) -> FeedbackResponse:
    session = await store.get_session(user_id)
    if session is None:
        return _assessment_required()

    feedback = Feedback(
        completion=request.completion,
        feeling=request.feeling,
        pain_score=request.pain_score,
        next_day_worse=request.next_day_worse,
        red_flags=tuple(request.red_flags),
        obstacle=request.obstacle,
    )
    output = decide(
        EngineInput(state=session.state, feedback=feedback, counters=session.counters)
    )

    if _record_transition(output):
        await store.add_transition(
            user_id,
            from_state=output.from_state.value,
            to_state=output.to_state.value,
            reason=output.reason,
            transition_type=output.transition_type.value,
        )

    await store.add_intervention_log(
        user_id,
        {
            "action_id": request.action_id,
            "state": session.state.value,
            "completion": request.completion.value,
            "feeling": request.feeling.value,
            "pain_score": request.pain_score,
            "obstacle": request.obstacle.value if request.obstacle else None,
            "pushed_at": session.last_push_at,
        },
    )

    if output.stop_exercise:
        await store.record_safety_event(
            user_id,
            source="intervention/feedback",
            red_flags=[flag.value for flag in request.red_flags],
            action_taken="short_circuit",
        )

    await store.save_session(
        user_id,
        session.model_copy(
            update={
                "state": output.to_state,
                "counters": output.counters,
                "pending_action_id": None,
                "last_push_at": None,
                "sitting_minutes": 0,
            }
        ),
    )

    next_action = None
    if not output.stop_exercise:
        actions = await store.list_actions(
            output.to_state.value, max_minutes=output.duration_minutes[1]
        )
        if not actions:
            actions = await store.list_actions(output.to_state.value)
        if actions:
            next_action = _to_payload(actions[0])

    return FeedbackResponse(
        from_state=output.from_state.value,
        to_state=output.to_state.value,
        transition_type=output.transition_type.value,
        reason=output.reason,
        duration_range=format_duration_range(output.duration_minutes),
        intensity=output.intensity,
        stop_exercise=output.stop_exercise,
        medical_advice=output.medical_advice,
        next_action=next_action,
        disclaimer=MEDICAL_DISCLAIMER,
    )
