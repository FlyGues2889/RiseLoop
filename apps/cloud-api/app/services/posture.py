from intervention_engine import State, compute_brli, RiskInput
from intervention_engine.risk import DISCLAIMER

from ..repositories.store import Store
from ..schemas.posture import PostureRiskRequest, PostureRiskResponse
from ..schemas.sitting import ActionPayload
from .guidelines import citations_for
from .heartbeat import LOWER_STATE, _match_reason, _rank_actions, _to_payload

PLAN_LABELS = {"quick": "快速缓解", "standard": "标准干预", "intense": "强化训练"}
PLAN_STRENGTH = {"quick": 1, "standard": 2, "intense": 3}
# 风险分级决定方案强度上限：高风险只做快速缓解，不强推强化训练。
RISK_PLAN_CEILING = {
    "low": "maintain",
    "medium": "standard",
    "high": "quick",
    "very_high": "quick",
}
PAIN_FORCE_QUICK = 7
RISK_LABELS = {"low": "低", "medium": "中", "high": "高", "very_high": "极高"}


def _effective_plan(risk_level: str, requested: str, pain_score: int) -> str:
    if pain_score >= PAIN_FORCE_QUICK:
        return "quick"
    ceiling = RISK_PLAN_CEILING[risk_level]
    if ceiling == "maintain":
        return "maintain"
    if PLAN_STRENGTH[requested] <= PLAN_STRENGTH[ceiling]:
        return requested
    return ceiling


def _sort_for_plan(actions: list[ActionPayload], plan: str) -> list[ActionPayload]:
    if plan == "quick":
        return sorted(
            actions,
            key=lambda action: (
                0 if action.intensity == "gentle" else 1,
                0 if action.desk_friendly else 1,
                action.duration_minutes,
            ),
        )
    if plan == "intense":
        return sorted(
            actions,
            key=lambda action: (
                0 if action.intensity == "normal" else 1,
                0 if action.desk_friendly else 1,
                -action.duration_minutes,
            ),
        )
    return actions


async def handle_posture_risk(
    store: Store, user_id: str, request: PostureRiskRequest
) -> PostureRiskResponse:
    session = await store.get_session(user_id)
    state = session.state if session else State.S1
    body_parts = [part.value for part in request.body_parts]

    risk_input = RiskInput(
        posture_class=request.posture_class,
        posture_confidence=request.confidence,
        deviation_deg=request.deviation_deg,
        posture_duration_minutes=request.posture_duration_minutes,
        continuous_sitting_minutes=request.sitting_minutes,
        daily_sitting_minutes=request.daily_sitting_minutes,
        minutes_since_last_break=request.minutes_since_last_break,
        micro_activity_minutes=request.micro_activity_minutes,
        rest_minutes=request.rest_minutes,
        activity_density_2h=request.activity_density_2h,
        pain_score=request.pain_score,
        fatigue_score=request.fatigue_score,
        body_parts=tuple(request.body_parts),
        red_flags=tuple(request.red_flags),
    )
    result = compute_brli(risk_input)
    plan = _effective_plan(result.risk_level, request.plan, request.pain_score)
    citations = citations_for(
        evidence_id for factor in result.factors for evidence_id in factor.evidence_ids
    )

    if request.red_flags:
        return PostureRiskResponse(
            brli=result.brli,
            risk_level=result.risk_level,
            recommended_plan="maintain",
            actions=[],
            factors=list(result.factors),
            citations=citations,
            needs_medical_advice=True,
            reason="检测到需要就医的信号，已停止动作推荐。",
            disclaimer=DISCLAIMER,
        )

    if result.risk_level == "low":
        return PostureRiskResponse(
            brli=result.brli,
            risk_level=result.risk_level,
            recommended_plan="maintain",
            actions=[],
            factors=list(result.factors),
            citations=citations,
            needs_medical_advice=False,
            reason="当前负荷不高，暂不打断工作。",
            disclaimer=DISCLAIMER,
        )

    current_actions = await store.list_actions(state.value)
    if not current_actions:
        return PostureRiskResponse(
            brli=result.brli,
            risk_level=result.risk_level,
            recommended_plan=plan,
            actions=[],
            factors=list(result.factors),
            citations=citations,
            needs_medical_advice=result.needs_medical_advice,
            reason="当前阶段暂无合适的动作，请稍后再检查。",
            disclaimer=DISCLAIMER,
        )

    candidates = [(action, state) for action in current_actions]
    has_fallback = False
    if body_parts:
        matched = [action for action in current_actions if set(action.body_parts) & set(body_parts)]
        if len(matched) < 2:
            lower = LOWER_STATE.get(state)
            if lower is not None:
                lower_actions = await store.list_actions(lower.value, body_parts)
                candidates.extend((action, lower) for action in lower_actions[:2])
                has_fallback = True

    ranked = _rank_actions(
        candidates, state, body_parts, max_same_state=2 if has_fallback else None
    )
    payloads = [
        _to_payload(action, _match_reason(action, source_state, state, body_parts))
        for action, source_state in ranked
    ]
    payloads = _sort_for_plan(payloads, plan)[:3]
    plan_label = PLAN_LABELS.get(plan, "标准干预")
    reason = f"已按{plan_label}方案选取 {len(payloads)} 个动作，建议先完成第一个。"
    if plan != request.plan:
        reason = (
            f"{reason}方案强度受{RISK_LABELS[result.risk_level]}风险分级约束，"
            f"未采用{PLAN_LABELS[request.plan]}。"
        )

    return PostureRiskResponse(
        brli=result.brli,
        risk_level=result.risk_level,
        recommended_plan=plan,
        actions=payloads,
        factors=list(result.factors),
        citations=citations,
        needs_medical_advice=result.needs_medical_advice,
        reason=reason,
        disclaimer=DISCLAIMER,
    )
