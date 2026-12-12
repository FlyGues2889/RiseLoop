import json
import logging
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

from intervention_engine import State, StateCounters
from sqlalchemy import delete, func, select

from ..cloud.dcs import DcsService
from ..db.models import (
    Action,
    Assessment,
    Base,
    InterventionLog,
    PostureSummary,
    QaLog,
    RevokedToken,
    SafetyEvent,
    SittingEvent,
    StateTransition,
    User,
)
from ..db.session import get_sessionmaker, init_sessionmaker
from ..db.seed import load_seed_actions
from .store import ActionRecord, SessionState, UserRecord, rebuild_counters_from_logs

logger = logging.getLogger("riseloop.store")

# 重建窗口：连续计数的语义只可能落在近期，超过窗口的记录不再参与重建。
REBUILD_LOG_WINDOW = timedelta(days=90)

# 实时态短缓存：事实与计数在 RDS，缓存过期由 _rebuild_session 重建，不靠长 TTL 保命。
SESSION_TTL_SECONDS = 2 * 60 * 60


_metrics: Counter[str] = Counter()


def get_store_metrics() -> dict[str, int]:
    """存储层失败计数；/health 未接线，先由日志与运维直接读取。"""
    return dict(_metrics)


class StoreUnavailableError(ConnectionError):
    """实时存储不可用；由 main.py 已注册的 ConnectionError 处理器转 503。"""


def _session_key(user_id: str) -> str:
    return f"session:{user_id}:state"


class SqlStore:
    def __init__(self, settings) -> None:
        self._settings = settings
        self._sessionmaker = init_sessionmaker(settings)
        self._redis = DcsService(settings)
        self._redis_enabled = bool(settings.resolved_redis_url())
        self._local_sessions: dict[str, SessionState] = {}
        if settings.cloud_provider != "mock" and not self._redis_enabled:
            logger.error(
                "cloud_provider=%s without RISELOOP_REDIS_URL: session state is process-local, "
                "single replica only, counters rebuild on restart",
                settings.cloud_provider,
            )

    def _session(self):
        if self._sessionmaker is None:
            raise RuntimeError("RDS is not configured")
        return self._sessionmaker()

    async def create_schema(self) -> None:
        if self._sessionmaker is None:
            return
        async with self._sessionmaker() as session:
            connection = await session.connection()
            await connection.run_sync(Base.metadata.create_all)
            await session.commit()
        await self.seed_actions()

    async def seed_actions(self) -> None:
        async with self._session() as session:
            existing = (await session.execute(select(Action.id))).scalars().all()
            known = set(existing)
            for item in load_seed_actions():
                if item["id"] in known:
                    continue
                session.add(Action(**item))
            await session.commit()

    async def create_user(self, email: str, password_hash: str) -> UserRecord:
        async with self._session() as session:
            user = User(id=str(uuid.uuid4()), email=email.lower(), password_hash=password_hash)
            session.add(user)
            await session.commit()
            return UserRecord(id=user.id, email=user.email, password_hash=user.password_hash)

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        async with self._session() as session:
            user = (
                await session.execute(select(User).where(User.email == email.lower()))
            ).scalar_one_or_none()
            if user is None:
                return None
            return UserRecord(id=user.id, email=user.email, password_hash=user.password_hash)

    async def get_user(self, user_id: str) -> UserRecord | None:
        async with self._session() as session:
            user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
            if user is None:
                return None
            return UserRecord(id=user.id, email=user.email, password_hash=user.password_hash)

    async def add_assessment(self, user_id: str, payload: dict) -> str:
        async with self._session() as session:
            record = Assessment(
                id=str(uuid.uuid4()),
                user_id=user_id,
                body_parts=payload["body_parts"],
                sedentary_minutes=payload["sedentary_minutes"],
                available_minutes=payload["available_minutes"],
                pain_score=payload["pain_score"],
                red_flags=payload.get("red_flags", []),
                initial_state=payload["initial_state"],
                risk_level=payload["risk_level"],
                plan=payload.get("plan", {}),
            )
            session.add(record)
            await session.commit()
            return record.id

    async def latest_assessment(self, user_id: str) -> dict | None:
        async with self._session() as session:
            record = (
                await session.execute(
                    select(Assessment)
                    .where(Assessment.user_id == user_id)
                    .order_by(Assessment.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if record is None:
                return None
            return {
                "id": record.id,
                "body_parts": record.body_parts,
                "sedentary_minutes": record.sedentary_minutes,
                "available_minutes": record.available_minutes,
                "pain_score": record.pain_score,
                "red_flags": record.red_flags,
                "initial_state": record.initial_state,
                "risk_level": record.risk_level,
                "plan": record.plan,
            }

    async def add_transition(
        self, user_id: str, from_state: str, to_state: str, reason: str, transition_type: str
    ) -> None:
        async with self._session() as session:
            session.add(
                StateTransition(
                    id=str(uuid.uuid4()),
                    user_id=user_id,
                    from_state=from_state,
                    to_state=to_state,
                    reason=reason,
                    transition_type=transition_type,
                )
            )
            await session.commit()

    async def add_intervention_log(self, user_id: str, payload: dict) -> str:
        async with self._session() as session:
            record = InterventionLog(
                id=str(uuid.uuid4()),
                user_id=user_id,
                action_id=payload["action_id"],
                state=payload["state"],
                completion=payload["completion"],
                feeling=payload["feeling"],
                pain_score=payload["pain_score"],
                obstacle=payload.get("obstacle"),
                pushed_at=payload.get("pushed_at"),
            )
            session.add(record)
            await session.commit()
            return record.id

    async def list_actions(
        self, state: str, body_parts: list[str] | None = None, max_minutes: int | None = None
    ) -> list[ActionRecord]:
        async with self._session() as session:
            statement = select(Action).where(Action.state == state, Action.enabled.is_(True))
            if max_minutes is not None:
                statement = statement.where(Action.duration_minutes <= max_minutes)
            rows = (await session.execute(statement)).scalars().all()
        actions = [
            ActionRecord(
                id=row.id,
                name=row.name,
                state=row.state,
                body_parts=row.body_parts,
                duration_minutes=row.duration_minutes,
                intensity=row.intensity,
                desk_friendly=getattr(row, "desk_friendly", True),
                steps=row.steps,
                caution=row.caution or "",
            )
            for row in rows
        ]
        if body_parts:
            actions = [action for action in actions if set(action.body_parts) & set(body_parts)]
        return sorted(
            actions, key=lambda action: (not action.desk_friendly, action.duration_minutes)
        )

    async def add_sitting_event(self, user_id: str, event_type: str, source: str = "manual") -> None:
        async with self._session() as session:
            session.add(
                SittingEvent(
                    id=str(uuid.uuid4()), user_id=user_id, event_type=event_type, source=source
                )
            )
            await session.commit()

    async def record_safety_event(
        self, user_id: str | None, source: str, red_flags: list[str], action_taken: str
    ) -> None:
        async with self._session() as session:
            session.add(
                SafetyEvent(
                    id=str(uuid.uuid4()),
                    user_id=user_id,
                    source=source,
                    red_flags=list(red_flags),
                    action_taken=action_taken,
                )
            )
            await session.commit()

    async def add_qa_log(
        self, user_id: str, question: str, answer: str, citations: list[str]
    ) -> None:
        async with self._session() as session:
            session.add(
                QaLog(
                    id=str(uuid.uuid4()),
                    user_id=user_id,
                    question=question,
                    answer=answer,
                    citations=list(citations),
                )
            )
            await session.commit()

    async def list_intervention_logs(self, user_id: str, since: datetime) -> list[dict]:
        async with self._session() as session:
            rows = (
                await session.execute(
                    select(InterventionLog)
                    .where(
                        InterventionLog.user_id == user_id,
                        InterventionLog.created_at >= since,
                    )
                    .order_by(InterventionLog.created_at.asc())
                )
            ).scalars().all()
        return [
            {
                "state": row.state,
                "completion": row.completion,
                "feeling": row.feeling,
                "pain_score": row.pain_score,
                "obstacle": row.obstacle,
                "occurred_at": row.created_at,
            }
            for row in rows
        ]

    async def list_transitions(self, user_id: str, since: datetime) -> list[dict]:
        async with self._session() as session:
            rows = (
                await session.execute(
                    select(StateTransition).where(
                        StateTransition.user_id == user_id,
                        StateTransition.created_at >= since,
                    )
                )
            ).scalars().all()
        return [
            {
                "from_state": row.from_state,
                "to_state": row.to_state,
                "transition_type": row.transition_type,
                "timestamp": row.created_at,
            }
            for row in rows
        ]

    async def count_safety_events(self, user_id: str, since: datetime) -> int:
        # 只统计真正触发短路的记录；exempted:* 是文本豁免留痕，不是安全中断
        async with self._session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(SafetyEvent)
                        .where(
                            SafetyEvent.user_id == user_id,
                            SafetyEvent.action_taken == "short_circuit",
                            SafetyEvent.created_at >= since,
                        )
                    )
                ).scalar_one()
            )

    async def count_sitting_events(self, user_id: str, since: datetime) -> int:
        async with self._session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count())
                        .select_from(SittingEvent)
                        .where(
                            SittingEvent.user_id == user_id,
                            SittingEvent.occurred_at >= since,
                        )
                    )
                ).scalar_one()
            )

    async def add_posture_summary(self, user_id: str, payload: dict) -> str:
        async with self._session() as session:
            row = PostureSummary(id=str(uuid.uuid4()), user_id=user_id, **payload)
            session.add(row)
            await session.commit()
            return row.id

    async def list_posture_summaries(
        self, user_id: str, since: datetime, limit: int = 500
    ) -> list[dict]:
        async with self._session() as session:
            rows = (
                (
                    await session.execute(
                        select(PostureSummary)
                        .where(
                            PostureSummary.user_id == user_id,
                            PostureSummary.created_at >= since,
                        )
                        .order_by(PostureSummary.created_at.desc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        return [
            {
                "id": row.id,
                "posture_class": row.posture_class,
                "confidence": row.confidence,
                "deviation_deg": row.deviation_deg,
                "risk_level": row.risk_level,
                "brli": row.brli,
                "duration_minutes": row.duration_minutes,
                "source": row.source,
                "model": row.model_name,
                "created_at": row.created_at,
            }
            for row in rows
        ]

    async def _last_transition(self, user_id: str) -> dict | None:
        async with self._session() as session:
            row = (
                await session.execute(
                    select(StateTransition)
                    .where(StateTransition.user_id == user_id)
                    .order_by(StateTransition.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            created_at = row.created_at
            if created_at is not None and created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            return {
                "to_state": row.to_state,
                "transition_type": row.transition_type,
                "timestamp": created_at,
            }

    async def get_session(self, user_id: str) -> SessionState | None:
        raw = await self._read_cached(user_id)
        if raw is None:
            return await self._rebuild_session(user_id)
        payload = json.loads(raw)
        return SessionState(
            state=State(payload["state"]),
            counters=StateCounters(**payload.get("counters", {})),
            sitting_minutes=payload.get("sitting_minutes", 0),
            last_push_at=datetime.fromisoformat(payload["last_push_at"])
            if payload.get("last_push_at")
            else None,
            pending_action_id=payload.get("pending_action_id"),
            updated_at=datetime.fromisoformat(payload["updated_at"])
            if payload.get("updated_at")
            else datetime.now(UTC),
        )

    async def _rebuild_session(self, user_id: str) -> SessionState | None:
        """缓存失效时用 RDS 事实重建会话，而不是回落进程内状态。

        状态取最近一次迁移的 to_state，取不到再看最近一次评估的 initial_state；
        计数器只重建可从日志无歧义推导的部分（见 rebuild_counters_from_logs）。
        """

        transition = await self._last_transition(user_id)
        if transition is not None:
            state = State(transition["to_state"])
        else:
            assessment = await self.latest_assessment(user_id)
            if not assessment or not assessment.get("initial_state"):
                return None
            state = State(assessment["initial_state"])

        logs = await self.list_intervention_logs(user_id, datetime.now(UTC) - REBUILD_LOG_WINDOW)
        boundary = None
        if transition is not None and transition["transition_type"] != "hold":
            boundary = transition["timestamp"]
        counters = rebuild_counters_from_logs(logs, state, boundary)

        session = SessionState(state=state, counters=counters)
        _metrics["session_rebuilt"] += 1
        logger.warning(
            "session rebuilt: user=%s state=%s completed_streak=%d s0_completed=%d",
            user_id,
            state.value,
            counters.completed_streak,
            counters.s0_completed,
        )

        if self._redis_enabled:
            try:
                await self._redis.set(
                    _session_key(user_id), self._dump(session), ttl_seconds=SESSION_TTL_SECONDS
                )
            except Exception as exc:
                _metrics["session_cache_write_failed"] += 1
                logger.error(
                    "session rebuild backfill failed: user=%s error=%s",
                    user_id,
                    type(exc).__name__,
                )
        return session

    @staticmethod
    def _dump(session: SessionState) -> str:
        return json.dumps(session.model_dump(mode="json"), ensure_ascii=False)

    async def save_session(self, user_id: str, session: SessionState) -> None:
        session = session.model_copy(update={"updated_at": datetime.now(UTC)})
        if not self._redis_enabled:
            self._local_sessions[user_id] = session
            return
        try:
            await self._redis.set(
                _session_key(user_id), self._dump(session), ttl_seconds=SESSION_TTL_SECONDS
            )
        except Exception as exc:
            _metrics["session_cache_write_failed"] += 1
            logger.error(
                "session cache write failed: user=%s error=%s", user_id, type(exc).__name__
            )
            raise StoreUnavailableError("session_cache_write_failed") from exc
        self._local_sessions.pop(user_id, None)

    async def _read_cached(self, user_id: str) -> str | None:
        if not self._redis_enabled:
            cached = self._local_sessions.get(user_id)
            return self._dump(cached) if cached else None
        try:
            return await self._redis.get(_session_key(user_id))
        except Exception as exc:
            _metrics["session_cache_read_failed"] += 1
            logger.error(
                "session cache read failed: user=%s error=%s", user_id, type(exc).__name__
            )
            raise StoreUnavailableError("session_cache_read_failed") from exc

    async def revoke_token(self, jti: str, expires_at: datetime) -> None:
        if not jti:
            return
        async with self._session() as session:
            existing = (
                await session.execute(select(RevokedToken).where(RevokedToken.jti == jti))
            ).scalar_one_or_none()
            if existing is None:
                session.add(RevokedToken(jti=jti, expires_at=expires_at))
                await session.commit()

    async def is_token_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        async with self._session() as session:
            row = (
                await session.execute(select(RevokedToken).where(RevokedToken.jti == jti))
            ).scalar_one_or_none()
            if row is None:
                return False
            expires_at = row.expires_at
            if expires_at is not None and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)
            if expires_at is not None and expires_at <= datetime.now(UTC):
                await session.execute(delete(RevokedToken).where(RevokedToken.jti == jti))
                await session.commit()
                return False
            return True

    async def delete_user(self, user_id: str) -> bool:
        async with self._session() as session:
            user = (
                await session.execute(select(User).where(User.id == user_id))
            ).scalar_one_or_none()
            if user is None:
                return False
            for model in (
                Assessment,
                StateTransition,
                InterventionLog,
                SittingEvent,
                QaLog,
                PostureSummary,
                SafetyEvent,
            ):
                await session.execute(delete(model).where(model.user_id == user_id))
            await session.delete(user)
            await session.commit()
        self._local_sessions.pop(user_id, None)
        if self._redis_enabled:
            try:
                await self._redis.delete(_session_key(user_id))
            except Exception as exc:
                _metrics["session_cache_delete_failed"] += 1
                logger.error(
                    "session cache delete failed: user=%s error=%s",
                    user_id,
                    type(exc).__name__,
                )
        return True

    async def close(self) -> None:
        await self._redis.close()