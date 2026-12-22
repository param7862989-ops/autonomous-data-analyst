"""Executes analysis runs in a bounded background thread pool.

The HTTP request that starts an analysis only records it as queued and returns; a worker thread
loads the dataset into a fresh sandboxed engine, runs the agent, and persists activity events
as they happen and the outcome at the end. Clients follow the run over a live-update stream
(woken through ``RunNotifier`` after each commit) or by polling.

Trade-off (documented in KNOWN_LIMITATIONS): runs live in the API process, so a restart
interrupts them. On startup, any run left queued or running is marked failed.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session, sessionmaker

from app.agent.context import DatasetContext
from app.agent.graph import AgentDeps, AgentLimits, AnalysisAgent
from app.agent.llm.base import LLMError, LLMProvider
from app.agent.schemas import ActivityEvent, AgentOutcome
from app.agent.tools import ToolExecutor
from app.analytics.engine import EngineLimits
from app.analytics.isolation import IsolatedEngine
from app.config import Settings
from app.datasets.service import restore_file
from app.datasets.storage import DatasetStorage
from app.db.base import utcnow
from app.db.models import AnalysisEvent, AnalysisRun, Conversation, Dataset
from app.services.conversations import ACTIVE_STATUSES, prior_turns
from app.services.run_events import RunNotifier

logger = logging.getLogger(__name__)

ProviderFactory = Callable[[], LLMProvider]
_CANCEL_CHECK_INTERVAL = 1.0
# Waits between attempts to save a finished run while the database is unreachable (about two
# minutes in total). Without them the run stays "running" and blocks its conversation.
_SAVE_RETRY_DELAYS: tuple[float, ...] = (1, 5, 15, 30, 60)
_DATABASE_UNREACHABLE = (OperationalError, InterfaceError, PoolTimeoutError)


class EventRecorder:
    """Persists activity events, upserting by key so a step's status can progress."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        run_id: uuid.UUID,
        notifier: RunNotifier | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._run_id = run_id
        self._notifier = notifier
        self._seq: dict[str, int] = {}

    def __call__(self, event: ActivityEvent) -> None:
        seq = self._seq.setdefault(event.key, len(self._seq) + 1)
        now = utcnow()
        values = {
            "run_id": self._run_id,
            "key": event.key[:64],
            "seq": seq,
            "kind": event.kind,
            "label": event.label[:300],
            "status": event.status,
            "detail": event.detail,
            "result_id": event.result_id,
            "created_at": now,
            "updated_at": now,
        }
        statement = insert(AnalysisEvent).values(**values)
        statement = statement.on_conflict_do_update(
            constraint="uq_analysis_events_run_id_key",
            set_={
                "label": statement.excluded.label,
                "status": statement.excluded.status,
                "detail": statement.excluded.detail,
                "result_id": statement.excluded.result_id,
                "updated_at": statement.excluded.updated_at,
            },
        )
        try:
            with self._session_factory() as db:
                db.execute(statement)
                db.commit()
        except Exception:
            logger.exception("Failed to record an activity event")
            return
        if self._notifier is not None:
            self._notifier.notify(self._run_id)


class CancelChecker:
    """Reads the run's cancel flag, at most once per interval."""

    def __init__(self, session_factory: sessionmaker[Session], run_id: uuid.UUID) -> None:
        self._session_factory = session_factory
        self._run_id = run_id
        self._checked_at = 0.0
        self._cancelled = False

    def __call__(self) -> bool:
        if self._cancelled:
            return True
        now = time.monotonic()
        if now - self._checked_at < _CANCEL_CHECK_INTERVAL:
            return False
        self._checked_at = now
        try:
            with self._session_factory() as db:
                row = db.execute(
                    select(AnalysisRun.cancel_requested).where(AnalysisRun.id == self._run_id)
                ).first()
        except _DATABASE_UNREACHABLE:
            logger.exception("Could not check for cancellation; the analysis continues")
            return False
        # A run whose row disappeared (conversation or dataset deleted) is cancelled too.
        self._cancelled = row is None or bool(row[0])
        return self._cancelled


class AnalysisRunner:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        settings: Settings,
        storage: DatasetStorage,
        provider_factory: ProviderFactory,
        executor: Executor | None = None,
        notifier: RunNotifier | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._notifier = notifier
        self._settings = settings
        self._storage = storage
        self._provider_factory = provider_factory
        self._executor = executor or ThreadPoolExecutor(
            max_workers=settings.analysis_workers, thread_name_prefix="analysis"
        )
        self._futures: set[Future[None]] = set()
        self._lock = threading.Lock()

    def submit(self, run_id: uuid.UUID) -> None:
        future = self._executor.submit(self._execute_safely, run_id)
        with self._lock:
            self._futures.add(future)
        future.add_done_callback(self._forget)

    def _forget(self, future: Future[None]) -> None:
        with self._lock:
            self._futures.discard(future)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def recover_interrupted(self) -> int:
        """Mark runs left unfinished by a previous process as failed. Returns how many."""
        with self._session_factory() as db:
            result = db.execute(
                update(AnalysisRun)
                .where(AnalysisRun.status.in_(ACTIVE_STATUSES))
                .values(
                    status="failed",
                    stop_reason="error",
                    error_code="interrupted",
                    error_message="The analysis was interrupted by a server restart. Ask again.",
                    finished_at=utcnow(),
                )
            )
            db.commit()
            count = int(getattr(result, "rowcount", 0) or 0)
        if count:
            logger.warning("Marked %d interrupted analysis run(s) as failed", count)
        return count

    # --- Execution ---------------------------------------------------------------------------

    def _execute_safely(self, run_id: uuid.UUID) -> None:
        try:
            self._execute(run_id)
        except Exception:
            logger.exception("Analysis run crashed")
            self._finish(
                run_id,
                status="failed",
                stop_reason="error",
                error_code="internal_error",
                error_message="The analysis failed unexpectedly.",
            )

    def _execute(self, run_id: uuid.UUID) -> None:
        with self._session_factory() as db:
            run = db.get(AnalysisRun, run_id)
            if run is None or run.status != "queued":
                return  # deleted or cancelled before it started
            dataset = db.get(Dataset, run.dataset_id)
            if dataset is None:
                return
            run.status = "running"
            run.started_at = utcnow()
            db.commit()
            self._notify(run_id)
            question = run.question
            history = prior_turns(db, run)
            context = DatasetContext.from_dataset(
                name=dataset.name, columns=dataset.columns, profile=dataset.profile
            )
            profile = dataset.profile
            storage_key = dataset.storage_key
            restore_file(db, self._storage, dataset)

        try:
            provider = self._provider_factory()
        except LLMError as error:
            self._finish(
                run_id,
                status="failed",
                stop_reason="error",
                error_code=error.code,
                error_message=error.message,
            )
            return

        settings = self._settings
        with IsolatedEngine(
            self._storage.path_for(storage_key),
            EngineLimits.from_settings(settings),
            address_space_bytes=settings.analytics_process_memory_bytes or None,
        ) as engine:
            agent = AnalysisAgent(
                AgentDeps(
                    provider=provider,
                    executor=ToolExecutor(engine=engine, context=context, profile=profile),
                    context=context,
                    history=history,
                    limits=AgentLimits(
                        max_iterations=settings.agent_max_iterations,
                        max_tool_calls=settings.agent_max_tool_calls,
                        max_tool_calls_per_turn=settings.agent_max_tool_calls_per_turn,
                        deadline_seconds=settings.agent_deadline_seconds,
                    ),
                    emit=EventRecorder(self._session_factory, run_id, self._notifier),
                    should_cancel=CancelChecker(self._session_factory, run_id),
                )
            )
            outcome = agent.run(question)
        self._finish(
            run_id,
            status=outcome.status,
            stop_reason=outcome.stop_reason,
            error_code=outcome.error_code,
            error_message=outcome.error_message,
            outcome=outcome,
            model=provider.model_name,
        )

    def _finish(self, run_id: uuid.UUID, **values: Any) -> None:
        """Save the end of a run, waiting out a short database outage."""
        for delay in _SAVE_RETRY_DELAYS:
            try:
                self._save_finished(run_id, **values)
                break
            except _DATABASE_UNREACHABLE:
                logger.warning("Could not save a finished analysis; retrying in %s s", delay)
                time.sleep(delay)
        else:
            self._save_finished(run_id, **values)
        self._notify(run_id)

    def _save_finished(
        self,
        run_id: uuid.UUID,
        *,
        status: str,
        stop_reason: str,
        error_code: str | None = None,
        error_message: str | None = None,
        outcome: AgentOutcome | None = None,
        model: str | None = None,
    ) -> None:
        with self._session_factory() as db:
            run = db.get(AnalysisRun, run_id)
            if run is None:
                logger.info("Analysis run was deleted before it finished")
                return
            run.status = status
            run.stop_reason = stop_reason
            run.error_code = error_code
            run.error_message = error_message
            run.outcome = outcome.model_dump(mode="json") if outcome else None
            run.model = model
            run.finished_at = utcnow()
            conversation = db.get(Conversation, run.conversation_id)
            if conversation is not None:
                conversation.updated_at = utcnow()
            db.commit()

    def _notify(self, run_id: uuid.UUID) -> None:
        if self._notifier is not None:
            self._notifier.notify(run_id)
