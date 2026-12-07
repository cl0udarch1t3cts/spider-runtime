from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator

from spider_executor.doctor_retry import DEFAULT_BULK_STATUSES, RetrySelection
from spider_executor.model_policy import ModelPolicy
from spider_executor.models import (
    Entry,
    EntryId,

    ExecutionJob,
    ExecutionRun,
    ScrapedRecord,
)


class Control(Protocol):
    def ready(self) -> bool: ...
    def enqueue(self, job: ExecutionJob) -> ExecutionJob: ...
    def get_job(self, job_id: str) -> ExecutionJob | None: ...

    def get_entry(self, entry_id: str) -> Entry | None: ...
    def list_runs(self, entry_id: str) -> list[ExecutionRun]: ...
    def get_record(self, record_id: str) -> ScrapedRecord | None: ...
    def register(self, entry_id: str, businessname: str, address: str) -> dict: ...

    def list_entries(self) -> list[dict]: ...
    def list_recent_runs(self, limit: int, unresolved: bool = False) -> list[dict]: ...
    def list_doctor_tasks(
        self, limit: int, status: str | None = None, entry_id: str | None = None
    ) -> list[dict]: ...
    def get_run_log(self, run_id: str) -> dict | None: ...
    def request_repair(self, run_id: str) -> dict | None: ...
    def request_doctor(self, entry_id: str) -> dict | None: ...
    def quarantine_entry(self, entry_id: str, reason: str | None) -> dict | None: ...
    def release_quarantine(self, entry_id: str) -> dict | None: ...
    def doctor_halt(self) -> dict | None: ...
    def clear_doctor_halt(self) -> None: ...
    def model_policy(self) -> dict: ...
    def set_model_policy(self, policy: ModelPolicy) -> dict: ...
    def clear_model_policy(self) -> dict: ...
    def retry_doctor_task(self, task_id: str) -> dict | None: ...
    def retry_doctor_tasks(
        self, selection: RetrySelection, *, apply: bool, priority: int | None = None
    ) -> dict: ...
    def enqueue_all(self, trigger: str = "console") -> dict: ...
    def enqueue_failing(self, trigger: str = "console") -> dict: ...
    def stats(self) -> dict: ...
    def doctor_paused(self) -> bool: ...
    def set_doctor_paused(self, paused: bool) -> bool: ...
    def doctor_budget(self) -> dict: ...
    def set_doctor_budget(
        self,
        daily_percent: float | None = None,
        reserve_percent: float | None = None,
    ) -> dict: ...


class JobRequest(BaseModel):
    entry_id: str
    trigger: str = "manual"
    priority: int = 50
    idempotency_key: str | None = None


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entry_id: EntryId
    businessname: str = Field(min_length=1, max_length=256)
    address: str = Field(min_length=1, max_length=1000)


class RegisterResponse(BaseModel):
    entry_id: str
    task_id: str
    status: str
    operation: str


class EntryRunSummary(BaseModel):
    id: str
    status: str | None = None
    failure_class: str | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class EntryTaskSummary(BaseModel):
    id: str
    type: str | None = None
    status: str | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


class EntryView(BaseModel):
    id: str
    businessname: str | None = None
    website: str | None = None
    active: bool = True
    scraper_release: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_scraped_at: datetime | None = None
    last_run: EntryRunSummary | None = None
    last_doctor_task: EntryTaskSummary | None = None
    quarantine: QuarantineView | None = None


class EntryDoctorView(BaseModel):
    task_id: str
    entry_id: str | None = None
    type: str | None = None
    status: str | None = None
    created: bool


class DoctorLeaseView(BaseModel):
    # Deliberately omits the fencing token; extra fields are dropped.
    worker_id: str | None = None
    expires_at: datetime | None = None


class DoctorTaskView(BaseModel):
    id: str
    entry_id: str | None = None
    type: str | None = None
    status: str | None = None
    attempts: int = 0
    max_attempts: int = 0
    failure_class: str | None = None
    last_error: str | None = None
    candidate_sha: str | None = None
    model: str | None = None
    attempt_seconds: float | None = None
    hermes_seconds: float | None = None
    available_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    lease: DoctorLeaseView | None = None


class RunView(BaseModel):
    id: str
    job_id: str | None = None
    entry_id: str | None = None
    scraper_release: str | None = None
    scraper_model: str | None = None
    scraper_provider: str | None = None
    status: str | None = None
    failure_class: str | None = None
    record_id: str | None = None
    errors: list[str] = Field(default_factory=list)
    failed_attempts: int | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class ScrapeAllView(BaseModel):
    enqueued: int
    skipped: int


class RepairRequestView(BaseModel):
    task_id: str | None = None
    entry_id: str | None = None
    status: str | None = None


class DoctorRetryView(BaseModel):
    task_id: str
    entry_id: str | None = None
    status: str | None = None
    retried: bool
    reason: str | None = None


class DoctorRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: list[str] = Field(default_factory=list, max_length=1000)
    entry_ids: list[str] = Field(default_factory=list, max_length=1000)
    statuses: list[str] = Field(default_factory=lambda: list(DEFAULT_BULK_STATUSES))
    error_contains: str | None = Field(default=None, min_length=1, max_length=500)
    since: datetime | None = None
    limit: int = Field(default=200, ge=1, le=1000)
    all: bool = False
    apply: bool = False
    priority: int | None = Field(default=None, ge=0, le=100)


class DoctorRetryTask(BaseModel):
    task_id: str
    entry_id: str | None = None
    type: str | None = None
    status: str | None = None
    last_error: str | None = None
    reason: str | None = None


class DoctorRetryOutcome(BaseModel):
    dry_run: bool
    retryable: list[DoctorRetryTask]
    skipped: list[DoctorRetryTask]
    retried: list[DoctorRetryTask]
    lost: list[DoctorRetryTask]


class RunLogView(BaseModel):
    id: str
    entry_id: str | None = None
    status: str | None = None
    failure_class: str | None = None
    errors: list[str] = Field(default_factory=list)
    log_tail: str | None = None


class OverviewStats(BaseModel):
    entries: int
    records: int
    doctor_tasks: dict[str, int]
    execution_jobs: dict[str, int]
    execution_runs: dict[str, int]
    doctor_paused: bool = False
    doctor_halted: DoctorHaltView | None = None
    doctor_budget: dict[str, float | None] | None = None
    doctor_throughput: dict[str, int] | None = None


class DoctorControl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool | None = None
    daily_percent: float | None = Field(default=None, gt=0, le=100)
    reserve_percent: float | None = Field(default=None, ge=0, lt=100)
    # Clear a halt by the Doctor's breaker (spider_doctor.guard).
    resume: bool | None = None

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "DoctorControl":
        if (
            self.paused is None
            and self.daily_percent is None
            and self.reserve_percent is None
            and not self.resume
        ):
            raise ValueError("provide paused, daily_percent, reserve_percent, or resume")
        return self


class DoctorHaltView(BaseModel):
    reason: str | None = None
    since: datetime | None = None
    last_task: str | None = None
    last_error: str | None = None


class DoctorControlView(BaseModel):
    paused: bool
    daily_percent: float | None = None
    reserve_percent: float | None = None
    halted: DoctorHaltView | None = None


class QuarantineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)


class QuarantineView(BaseModel):
    entry_id: str | None = None
    active: bool
    by: str | None = None
    reason: str | None = None
    since: datetime | None = None
    failures: int = 0
    last_error: str | None = None


def create_app(control: Control) -> FastAPI:
    app = FastAPI(title="Spider Executor", version="0.1.0")

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready(response: Response) -> dict[str, str]:
        if not control.ready():
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "unavailable"}
        return {"status": "ok"}

    @app.post("/api/v1/register", response_model=RegisterResponse, status_code=202)
    def register(request: RegisterRequest) -> dict:
        return control.register(request.entry_id, request.businessname, request.address)


    @app.get("/api/v1/entries/{entry_id}", response_model=Entry)
    def get_entry(entry_id: str) -> Entry:
        entry = control.get_entry(entry_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="entry not found")
        return entry

    @app.get("/api/v1/entries/{entry_id}/runs", response_model=list[ExecutionRun])
    def list_runs(entry_id: str) -> list[ExecutionRun]:
        return control.list_runs(entry_id)

    @app.post("/api/v1/execution-jobs/scrape-all", response_model=ScrapeAllView, status_code=202)
    def scrape_all() -> dict:
        return control.enqueue_all(trigger="console")

    @app.post("/api/v1/execution-jobs/scrape-failed", response_model=ScrapeAllView, status_code=202)
    def scrape_failed() -> dict:
        return control.enqueue_failing(trigger="console")

    @app.post("/api/v1/execution-jobs", response_model=ExecutionJob, status_code=201)
    def create_job(request: JobRequest) -> ExecutionJob:
        key = request.idempotency_key or f"{request.trigger}:{request.entry_id}:{uuid4()}"
        try:
            return control.enqueue(
                ExecutionJob(
                    entry_id=request.entry_id,
                    trigger=request.trigger,
                    priority=request.priority,
                    idempotency_key=key,
                )
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/v1/execution-jobs/{job_id}", response_model=ExecutionJob)
    def get_job(job_id: str) -> ExecutionJob:
        job = control.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.get("/api/v1/records/{record_id}", response_model=ScrapedRecord)
    def get_record(record_id: str) -> ScrapedRecord:
        record = control.get_record(record_id)
        if record is None:
            raise HTTPException(status_code=404, detail="record not found")
        return record

    # --- read-only console listings -----------------------------------------

    @app.get("/api/v1/entries", response_model=list[EntryView])
    def list_entries() -> list[dict]:
        return control.list_entries()

    @app.post(
        "/api/v1/entries/{entry_id}/doctor", response_model=EntryDoctorView, status_code=202
    )
    def request_doctor(entry_id: str) -> dict:
        """Create or repair this entry's scraper (or return its active task)."""
        try:
            outcome = control.request_doctor(entry_id)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if outcome is None:
            raise HTTPException(status_code=404, detail="entry not found")
        return outcome

    @app.get("/api/v1/runs", response_model=list[RunView])
    def list_recent_runs(
        limit: int = Query(default=50, ge=1, le=200),
        unresolved: bool = Query(default=False),
    ) -> list[dict]:
        return control.list_recent_runs(limit, unresolved)

    @app.post("/api/v1/runs/{run_id}/repair", response_model=RepairRequestView, status_code=202)
    def request_repair(run_id: str) -> dict:
        try:
            outcome = control.request_repair(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if outcome is None:
            raise HTTPException(status_code=404, detail="run not found")
        return outcome

    @app.get("/api/v1/runs/{run_id}/log", response_model=RunLogView)
    def get_run_log(run_id: str) -> dict:
        log = control.get_run_log(run_id)
        if log is None:
            raise HTTPException(status_code=404, detail="run not found")
        return log

    @app.get("/api/v1/doctor-tasks", response_model=list[DoctorTaskView])
    def list_doctor_tasks(
        limit: int = Query(default=50, ge=1, le=200),
        status: str | None = Query(default=None, min_length=1, max_length=64),
        entry_id: str | None = Query(default=None, min_length=1, max_length=128),
    ) -> list[dict]:
        return control.list_doctor_tasks(limit, status, entry_id)

    @app.post(
        "/api/v1/doctor-tasks/retry", response_model=DoctorRetryOutcome
    )
    def retry_doctor_tasks(request: DoctorRetryRequest) -> dict:
        """Preview (default) or apply a bulk retry of failed Doctor tasks."""
        try:
            selection = RetrySelection(
                task_ids=tuple(request.task_ids),
                entry_ids=tuple(request.entry_ids),
                statuses=tuple(request.statuses),
                error_contains=request.error_contains,
                since=request.since,
                limit=request.limit,
                all=request.all,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return control.retry_doctor_tasks(
            selection, apply=request.apply, priority=request.priority
        )

    @app.post(
        "/api/v1/doctor-tasks/{task_id}/retry",
        response_model=DoctorRetryView,
        status_code=202,
    )
    def retry_doctor_task(task_id: str) -> dict:
        outcome = control.retry_doctor_task(task_id)
        if outcome is None:
            raise HTTPException(status_code=404, detail="Doctor task not found")
        if not outcome["retried"]:
            raise HTTPException(status_code=409, detail=outcome["reason"])
        return outcome

    @app.get("/api/v1/stats", response_model=OverviewStats)
    def overview_stats() -> dict:
        return control.stats()

    @app.get("/api/v1/model-policy")
    def get_model_policy() -> dict:
        return control.model_policy()

    @app.put("/api/v1/model-policy")
    def set_model_policy(policy: ModelPolicy) -> dict:
        """Replace the Doctor's model policy; it applies from the next claimed task."""
        return control.set_model_policy(policy)

    @app.delete("/api/v1/model-policy")
    def clear_model_policy() -> dict:
        """Remove the policy: every attempt uses the Doctor's configured Codex model."""
        return control.clear_model_policy()

    def doctor_control_view() -> dict:
        return {
            "paused": control.doctor_paused(),
            **control.doctor_budget(),
            "halted": control.doctor_halt(),
        }

    @app.get("/api/v1/doctor-control", response_model=DoctorControlView)
    def get_doctor_control() -> dict:
        return doctor_control_view()

    @app.put("/api/v1/doctor-control", response_model=DoctorControlView)
    def set_doctor_control(request: DoctorControl) -> dict:
        if request.paused is not None:
            control.set_doctor_paused(request.paused)
        if request.daily_percent is not None or request.reserve_percent is not None:
            control.set_doctor_budget(request.daily_percent, request.reserve_percent)
        if request.resume:
            control.clear_doctor_halt()
        return doctor_control_view()

    @app.post("/api/v1/entries/{entry_id}/quarantine", response_model=QuarantineView)
    def quarantine_entry(entry_id: str, request: QuarantineRequest | None = None) -> dict:
        """No Doctor claims, automatic repairs or sweeps for this entry until released."""
        state = control.quarantine_entry(entry_id, request.reason if request else None)
        if state is None:
            raise HTTPException(status_code=404, detail="entry not found")
        return state

    @app.delete("/api/v1/entries/{entry_id}/quarantine", response_model=QuarantineView)
    def release_quarantine(entry_id: str) -> dict:
        state = control.release_quarantine(entry_id)
        if state is None:
            raise HTTPException(status_code=404, detail="entry not found")
        return state

    return app
