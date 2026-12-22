"""Conversations and analysis runs through the HTTP API, with a scripted model.

Covers the full flow (upload -> conversation -> question -> real computation -> chart ->
grounded answer -> follow-up -> history), ownership, conversation isolation, failures,
cancellation and restart recovery.
"""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, inspect, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.agent.llm.base import LLMTimeoutError
from app.agent.llm.fake import FakeProvider
from app.db.models import AnalysisEvent, AnalysisRun, Conversation, User
from app.errors import ConflictError
from app.main import create_app
from app.services import runner as runner_module
from app.services.conversations import conversation_runs, list_runs, start_run
from app.services.runner import CancelChecker
from tests.conftest import CSRF_HEADERS, make_settings, new_client, register
from tests.factories import SAMPLE_SALES
from tests.scripted import QUESTION, HoldingExecutor, InlineExecutor, sales_provider


class ProviderSpy:
    """Hands out scripted providers and remembers them, to inspect what the model saw."""

    def __init__(self, factory: Any = sales_provider) -> None:
        self.factory = factory
        self.providers: list[FakeProvider] = []

    def __call__(self) -> FakeProvider:
        provider = self.factory()
        self.providers.append(provider)
        return provider

    def plan_prompt(self, index: int = -1) -> str:
        return self.providers[index].calls[0].messages[0].text  # type: ignore[union-attr]


@pytest.fixture
def spy() -> ProviderSpy:
    return ProviderSpy()


@pytest.fixture
def analysis_app(db_engine: Engine, tmp_path: Path, spy: ProviderSpy) -> FastAPI:
    return create_app(make_settings(tmp_path), provider_factory=spy, run_executor=InlineExecutor())


@pytest.fixture
def client(analysis_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(analysis_app, raise_server_exceptions=False, headers=CSRF_HEADERS) as c:
        yield c


def upload_sales(client: TestClient) -> str:
    response = client.post(
        "/api/datasets", files={"file": ("sales.csv", SAMPLE_SALES.read_bytes(), "text/csv")}
    )
    assert response.status_code == 201, response.text
    dataset_id: str = response.json()["id"]
    return dataset_id


def new_conversation(client: TestClient, dataset_id: str) -> str:
    response = client.post("/api/conversations", json={"dataset_id": dataset_id})
    assert response.status_code == 201, response.text
    conversation_id: str = response.json()["id"]
    return conversation_id


def ask(client: TestClient, conversation_id: str, question: str = QUESTION) -> dict[str, Any]:
    response = client.post(
        f"/api/conversations/{conversation_id}/analyses", json={"question": question}
    )
    assert response.status_code == 202, response.text
    run: dict[str, Any] = response.json()
    return run


def test_full_analysis_flow(client: TestClient, spy: ProviderSpy) -> None:
    register(client)
    dataset_id = upload_sales(client)
    conversation_id = new_conversation(client, dataset_id)

    queued = ask(client, conversation_id)
    detail = client.get(f"/api/analyses/{queued['id']}").json()
    assert detail["status"] == "completed", detail
    assert detail["stop_reason"] == "completed"
    assert detail["model"] == "scripted-test"

    # Activity events are ordered and reflect operations that actually ran.
    labels = [e["label"] for e in detail["events"]]
    assert labels[0] == "Inspecting dataset"
    assert labels[1] == "Planning analysis"
    assert any(label.startswith("Comparing periods: Sum of Revenue") for label in labels)
    assert any(label.startswith("Generating chart") for label in labels)
    assert labels[-2:] == ["Preparing answer", "Validating results"]
    assert [e["seq"] for e in detail["events"]] == sorted(e["seq"] for e in detail["events"])
    assert all(e["status"] == "completed" for e in detail["events"])

    outcome = detail["outcome"]
    result = outcome["results"][0]
    assert result["operation"] == "period_comparison"
    # The computed numbers match an independent pandas calculation.
    truth = pd.read_csv(SAMPLE_SALES, parse_dates=["Order Date"])
    q2 = truth[truth["Order Date"].between("2024-04-01", "2024-06-30")]["Revenue"].sum()
    q3 = truth[truth["Order Date"].between("2024-07-01", "2024-09-30")]["Revenue"].sum()
    assert result["summary"]["baseline_total"] == pytest.approx(q2)
    assert result["summary"]["current_total"] == pytest.approx(q3)
    # The chart is built from that result.
    chart = outcome["charts"][0]
    assert chart["source_result_id"] == result["id"]
    assert chart["traces"][0]["y"] == [row[3] for row in result["table"]["rows"]]
    # The answer is grounded and names the planted cause.
    assert outcome["grounding"]["unverified_numbers"] == []
    assert outcome["grounding"]["checked_numbers"] >= 4
    assert "West" in outcome["answer"]["summary"]
    assert outcome["answer"]["chart_ids"] == ["c1"]
    assert detail["answer_summary"] == outcome["answer"]["summary"]

    conversation = client.get(f"/api/conversations/{conversation_id}").json()
    assert conversation["title"] == QUESTION
    assert [r["id"] for r in conversation["runs"]] == [queued["id"]]
    assert conversation["run_count"] == 1


def test_an_analysis_restores_a_lost_dataset_file(
    db_engine: Engine, tmp_path: Path, spy: ProviderSpy
) -> None:
    settings = make_settings(tmp_path, store_files_in_database=True)
    app = create_app(settings, provider_factory=spy, run_executor=InlineExecutor())
    with TestClient(app, headers=CSRF_HEADERS) as client:
        register(client)
        conversation_id = new_conversation(client, upload_sales(client))
        shutil.rmtree(settings.storage_dir)
        run = ask(client, conversation_id)
        assert client.get(f"/api/analyses/{run['id']}").json()["status"] == "completed"


def test_follow_up_uses_earlier_turns_of_the_same_conversation_only(
    client: TestClient, spy: ProviderSpy
) -> None:
    register(client)
    dataset_id = upload_sales(client)
    first = new_conversation(client, dataset_id)
    ask(client, first)
    ask(client, first, "Which region contributed most to the decline?")
    follow_up_prompt = spy.plan_prompt()
    assert QUESTION in follow_up_prompt
    assert "contributed most of the decline" in follow_up_prompt  # earlier answer summary

    other = new_conversation(client, dataset_id)
    ask(client, other, "Show me the trend.")
    assert QUESTION not in spy.plan_prompt()
    assert "first question in the conversation" in spy.plan_prompt()

    runs = client.get(f"/api/conversations/{first}").json()["runs"]
    assert [r["question"] for r in runs] == [
        QUESTION,
        "Which region contributed most to the decline?",
    ]


def test_users_cannot_reach_each_others_conversations_or_analyses(client: TestClient) -> None:
    register(client, email="owner@example.com")
    dataset_id = upload_sales(client)
    conversation_id = new_conversation(client, dataset_id)
    run_id = ask(client, conversation_id)["id"]

    intruder = new_client(client.app)
    register(intruder, email="intruder@example.com")
    checks = [
        intruder.get(f"/api/conversations/{conversation_id}"),
        intruder.patch(f"/api/conversations/{conversation_id}", json={"title": "mine"}),
        intruder.delete(f"/api/conversations/{conversation_id}"),
        intruder.post(f"/api/conversations/{conversation_id}/analyses", json={"question": "steal"}),
        intruder.get(f"/api/analyses/{run_id}"),
        intruder.post(f"/api/analyses/{run_id}/cancel"),
        intruder.post("/api/conversations", json={"dataset_id": dataset_id}),
    ]
    assert [r.status_code for r in checks] == [404] * len(checks)
    assert intruder.get("/api/conversations").json()["total"] == 0
    assert intruder.get("/api/analyses").json()["total"] == 0
    # Filtering by someone else's ids reveals nothing either.
    assert intruder.get("/api/analyses", params={"dataset_id": dataset_id}).json()["total"] == 0
    # The owner is unaffected.
    assert client.get(f"/api/analyses/{run_id}").json()["status"] == "completed"


def test_analysis_requires_a_configured_model(db_engine: Engine, tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, anthropic_api_key=None))
    with TestClient(app, headers=CSRF_HEADERS) as c:
        register(c)
        assert c.get("/api/config").json() == {
            "analysis_enabled": False,
            "model": None,
            "max_question_length": 2000,
        }
        conversation_id = new_conversation(c, upload_sales(c))
        response = c.post(
            f"/api/conversations/{conversation_id}/analyses", json={"question": "Hi?"}
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "llm_not_configured"


def test_one_active_analysis_per_conversation(client: TestClient, db_engine: Engine) -> None:
    register(client)
    conversation_id = new_conversation(client, upload_sales(client))
    run_id = ask(client, conversation_id)["id"]
    with Session(db_engine) as db:
        db.execute(update(AnalysisRun).where(AnalysisRun.id == run_id).values(status="running"))
        db.commit()
    response = client.post(
        f"/api/conversations/{conversation_id}/analyses", json={"question": "Next?"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "analysis_in_progress"


def test_simultaneous_requests_cannot_start_two_analyses(
    client: TestClient, db_engine: Engine
) -> None:
    # Two requests arriving together both pass start_run's check; the partial unique index
    # decides. Simulate the other request committing between the check and this insert.
    register(client)
    conversation_id = uuid.UUID(new_conversation(client, upload_sales(client)))
    with Session(db_engine) as db:
        conversation = db.get(Conversation, conversation_id)
        assert conversation is not None
        user = db.get(User, conversation.user_id)
        assert user is not None

        def other_request_commits_first(session: Session) -> None:
            with Session(db_engine) as other:
                other.add(
                    AnalysisRun(
                        user_id=user.id,
                        conversation_id=conversation_id,
                        dataset_id=conversation.dataset_id,
                        question="first",
                        status="queued",
                    )
                )
                other.commit()

        event.listen(db, "before_commit", other_request_commits_first, once=True)
        with pytest.raises(ConflictError) as excinfo:
            start_run(
                db, user=user, conversation_id=conversation_id, question="second", max_active=5
            )
        assert excinfo.value.code == "analysis_in_progress"

        # The index only covers active runs: once the first one finishes, a new one starts.
        db.execute(update(AnalysisRun).values(status="completed"))
        db.commit()
        assert start_run(
            db, user=user, conversation_id=conversation_id, question="third", max_active=5
        )
    with Session(db_engine) as db:
        questions = db.scalars(select(AnalysisRun.question).order_by(AnalysisRun.created_at)).all()
    assert questions == ["first", "third"]


def test_cancel_queued_analysis(db_engine: Engine, tmp_path: Path) -> None:
    holding = HoldingExecutor()
    app = create_app(make_settings(tmp_path), provider_factory=sales_provider, run_executor=holding)
    with TestClient(app, headers=CSRF_HEADERS) as c:
        register(c)
        conversation_id = new_conversation(c, upload_sales(c))
        run = ask(c, conversation_id)
        assert run["status"] == "queued"
        cancelled = c.post(f"/api/analyses/{run['id']}/cancel")
        assert cancelled.status_code == 202
        assert cancelled.json()["status"] == "cancelled"
        # If a worker picks it up afterwards, it does nothing.
        fn, args = holding.held[0]
        fn(*args)
        assert c.get(f"/api/analyses/{run['id']}").json()["status"] == "cancelled"


def test_restart_recovery_marks_unfinished_runs_failed(
    client: TestClient, analysis_app: FastAPI, db_engine: Engine
) -> None:
    register(client)
    conversation_id = new_conversation(client, upload_sales(client))
    run_id = ask(client, conversation_id)["id"]
    with Session(db_engine) as db:
        db.execute(update(AnalysisRun).where(AnalysisRun.id == run_id).values(status="running"))
        db.commit()
    assert analysis_app.state.runner.recover_interrupted() == 1
    detail = client.get(f"/api/analyses/{run_id}").json()
    assert detail["status"] == "failed"
    assert detail["error_code"] == "interrupted"


def test_model_failure_is_stored_safely(db_engine: Engine, tmp_path: Path) -> None:
    def failing() -> FakeProvider:
        provider = sales_provider()
        provider._tool_step = lambda call: LLMTimeoutError(  # type: ignore[assignment]
            "The language model took too long to respond."
        )
        return provider

    app = create_app(
        make_settings(tmp_path), provider_factory=failing, run_executor=InlineExecutor()
    )
    with TestClient(app, headers=CSRF_HEADERS) as c:
        register(c)
        run = ask(c, new_conversation(c, upload_sales(c)))
        detail = c.get(f"/api/analyses/{run['id']}").json()
    assert detail["status"] == "failed"
    assert detail["error_code"] == "llm_timeout"
    assert detail["error_message"] == "The language model took too long to respond."
    assert detail["events"][-1]["status"] == "failed"


def test_history_listing_and_filters(client: TestClient) -> None:
    register(client)
    sales = upload_sales(client)
    other = upload_sales(client)
    ask(client, new_conversation(client, sales))
    ask(client, new_conversation(client, other), "Show me the trend.")
    history = client.get("/api/analyses").json()
    assert history["total"] == 2
    assert history["items"][0]["question"] == "Show me the trend."
    assert history["items"][0]["dataset_name"] == "sales"
    filtered = client.get("/api/analyses", params={"dataset_id": sales}).json()
    assert [i["question"] for i in filtered["items"]] == [QUESTION]
    conversations = client.get("/api/conversations", params={"dataset_id": other}).json()
    assert conversations["total"] == 1
    assert conversations["items"][0]["run_count"] == 1


def test_rename_and_delete_cascade(client: TestClient, db_engine: Engine) -> None:
    register(client)
    dataset_id = upload_sales(client)
    conversation_id = new_conversation(client, dataset_id)
    ask(client, conversation_id)
    renamed = client.patch(f"/api/conversations/{conversation_id}", json={"title": "Q3 review"})
    assert renamed.json()["title"] == "Q3 review"
    assert client.delete(f"/api/conversations/{conversation_id}").status_code == 204
    with Session(db_engine) as db:
        assert db.scalars(select(AnalysisRun)).all() == []
        assert db.scalars(select(AnalysisEvent)).all() == []
    # Deleting a dataset removes its conversations too.
    second = new_conversation(client, dataset_id)
    ask(client, second)
    assert client.delete(f"/api/datasets/{dataset_id}").status_code == 204
    with Session(db_engine) as db:
        assert db.scalars(select(Conversation)).all() == []


@pytest.mark.parametrize("question", ["", "x" * 2001, "   \n ", "Why\x00?"])
def test_question_validation(client: TestClient, question: str) -> None:
    register(client)
    conversation_id = new_conversation(client, upload_sales(client))
    response = client.post(
        f"/api/conversations/{conversation_id}/analyses", json={"question": question}
    )
    assert response.status_code == 422


def test_unknown_ids_return_404(client: TestClient) -> None:
    register(client)
    assert client.get(f"/api/analyses/{uuid.uuid4()}").status_code == 404
    assert client.get(f"/api/conversations/{uuid.uuid4()}").status_code == 404
    response = client.post("/api/conversations", json={"dataset_id": str(uuid.uuid4())})
    assert response.status_code == 404


def test_analysis_rate_limit(db_engine: Engine, tmp_path: Path) -> None:
    app = create_app(
        make_settings(tmp_path, analyses_per_user_per_hour=1),
        provider_factory=sales_provider,
        run_executor=InlineExecutor(),
    )
    with TestClient(app, headers=CSRF_HEADERS) as c:
        register(c)
        conversation_id = new_conversation(c, upload_sales(c))
        ask(c, conversation_id)
        response = c.post(
            f"/api/conversations/{conversation_id}/analyses", json={"question": "Again?"}
        )
    assert response.status_code == 429


def _fail_saving(app: FastAPI, times: int) -> list[str]:
    """Make the next ``times`` attempts to save a finished run fail like a lost connection."""
    failures: list[str] = []

    def lose_connection(
        conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: bool
    ) -> None:
        saving = statement.startswith("UPDATE analysis_runs") and "finished_at" in statement
        if saving and len(failures) < times:
            failures.append(statement)
            raise OperationalError(statement, {}, Exception("server closed the connection"))

    event.listen(app.state.session_factory.kw["bind"], "before_cursor_execute", lose_connection)
    return failures


def test_a_finished_analysis_survives_a_short_database_outage(
    client: TestClient, analysis_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_module, "_SAVE_RETRY_DELAYS", (0, 0, 0))
    register(client)
    conversation_id = new_conversation(client, upload_sales(client))
    failures = _fail_saving(analysis_app, times=3)
    run_id = ask(client, conversation_id)["id"]
    detail = client.get(f"/api/analyses/{run_id}").json()
    assert len(failures) == 3
    assert detail["status"] == "completed"
    assert detail["outcome"]["answer"]["summary"]


def test_a_failed_cancel_check_does_not_lose_the_analysis(db_engine: Engine) -> None:
    def unreachable() -> Session:
        raise OperationalError("SELECT", {}, Exception("connection refused"))

    checker = CancelChecker(unreachable, uuid.uuid4())  # type: ignore[arg-type]
    assert checker() is False


def test_titles_with_a_null_character_are_rejected(client: TestClient) -> None:
    # PostgreSQL cannot store one, so it used to end as a server error.
    register(client)
    dataset_id = upload_sales(client)
    created = client.post("/api/conversations", json={"dataset_id": dataset_id, "title": "a\x00b"})
    assert created.status_code == 422
    conversation_id = new_conversation(client, dataset_id)
    renamed = client.patch(f"/api/conversations/{conversation_id}", json={"title": "a\x00b"})
    assert renamed.status_code == 422


def test_one_user_cannot_occupy_every_worker(db_engine: Engine, tmp_path: Path) -> None:
    app = create_app(
        make_settings(tmp_path, max_active_analyses_per_user=2),
        provider_factory=sales_provider,
        run_executor=HoldingExecutor(),
    )
    with TestClient(app, headers=CSRF_HEADERS) as c:
        register(c)
        dataset_id = upload_sales(c)
        runs = [ask(c, new_conversation(c, dataset_id)) for _ in range(2)]
        third = new_conversation(c, dataset_id)
        url = f"/api/conversations/{third}/analyses"
        refused = c.post(url, json={"question": "And this?"})
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "too_many_active_analyses"
        # Other users are not affected, and finishing one frees a place.
        other = new_client(app)
        register(other, email="other@example.com")
        ask(other, new_conversation(other, upload_sales(other)))
        assert c.post(url, json={"question": "And this?"}).status_code == 409
        assert c.post(f"/api/analyses/{runs[0]['id']}/cancel").status_code == 202
        assert c.post(url, json={"question": "And this?"}).status_code == 202


def test_the_server_stops_at_its_daily_limit(db_engine: Engine, tmp_path: Path) -> None:
    app = create_app(
        make_settings(tmp_path, analyses_per_day=1),
        provider_factory=sales_provider,
        run_executor=InlineExecutor(),
    )
    with TestClient(app, headers=CSRF_HEADERS) as c:
        register(c)
        # A question that never starts does not use up the day's allowance.
        missing = c.post(f"/api/conversations/{uuid.uuid4()}/analyses", json={"question": "Hi?"})
        assert missing.status_code == 404
        ask(c, new_conversation(c, upload_sales(c)))
        # A new account does not get around it.
        other = new_client(app)
        register(other, email="other@example.com")
        conversation_id = new_conversation(other, upload_sales(other))
        response = other.post(
            f"/api/conversations/{conversation_id}/analyses", json={"question": "Again?"}
        )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "daily_limit_reached"


def test_lists_do_not_load_full_results(client: TestClient, db_engine: Engine) -> None:
    # An outcome holds every result table; 25 of them made one history page read 11 MB.
    register(client)
    conversation_id = new_conversation(client, upload_sales(client))
    ask(client, conversation_id)
    with Session(db_engine) as db:
        user = db.scalars(select(User)).one()
        rows, _ = list_runs(
            db, user=user, dataset_id=None, conversation_id=None, limit=10, offset=0
        )
        runs = [run for run, _ in rows] + conversation_runs(db, uuid.UUID(conversation_id))
        assert len(runs) == 2
        for run in runs:
            assert "outcome" in inspect(run).unloaded
            assert "West" in (run.answer_summary or "")
    # What the API returns is unchanged.
    history = client.get("/api/analyses").json()["items"][0]
    in_conversation = client.get(f"/api/conversations/{conversation_id}").json()["runs"][0]
    assert "West" in history["answer_summary"]
    assert in_conversation["answer_summary"] == history["answer_summary"]
