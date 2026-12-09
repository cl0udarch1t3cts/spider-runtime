from datetime import UTC, datetime, timedelta
from pathlib import Path

from spider_doctor.models import DoctorResult, DoctorStatus, DoctorTask, Lease
from spider_doctor.verifier import VerificationError
from spider_doctor.worker import DoctorWorker


class FakeRepository:
    def __init__(self, task: DoctorTask) -> None:
        self.task = task
        self.candidate = None
        self.published = None
        self.failed = None
        self.no_website = None

    def resolve_no_website(self, task_id, lease_token, summary):
        self.no_website = (task_id, lease_token, summary)
        return True

    def claim(self, worker_id: str, lease_for: timedelta):
        return self.task

    def record_candidate(self, task_id, lease_token, candidate_sha, result):
        self.candidate = (task_id, lease_token, candidate_sha, result)
        return True

    def complete_publication(self, task_id, lease_token, candidate_sha):
        self.published = (task_id, lease_token, candidate_sha)
        return True

    def record_model(self, task_id, lease_token, model, provider):
        self.model = (task_id, model, provider)
        return True

    def fail_attempt(self, task_id, lease_token, error, **kwargs):
        self.failed = (task_id, lease_token, error)
        return DoctorStatus.QUEUED


class FakeEvidence:
    def load(self, task):
        return {"task": task.model_dump(mode="json", by_alias=True), "scraper_release": "a" * 40}


class FakeWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root

    def prepare(self, task_id, release):
        self.root.mkdir(parents=True)
        return self.root

    def resume(self, task_id, candidate_sha):
        return self.root

    def validate_changes(self, workspace, entry_id):
        return [f"scrapers/{entry_id}/scrape.py"]


class FakeLauncher:
    def run(self, task, *, workspace, task_file, output_dir, **_kwargs):
        return DoctorResult(
            status=DoctorStatus.AWAITING_REVIEW,
            summary="fixed",
            changed_files=["ignored-by-dispatcher"],
            tests=["pytest: passed"],
        )


class FakeVerifier:
    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.calls: list[tuple[Path, str]] = []
        self.expectations = []

    def verify(self, workspace, entry_id, *, output_dir, expectations):
        self.calls.append((workspace, entry_id))
        self.expectations.append(expectations)
        if self.error:
            raise VerificationError(self.error)
        return {"website": "https://example.ch/", "fields_found": ["PHONE"], "sources": ["https://example.ch/"]}


class FakePublisher:
    candidate_sha = "c" * 40

    def create_candidate(self, workspace, validated_files, message):
        return self.candidate_sha

    def publish(self, workspace, candidate_sha):
        assert candidate_sha == self.candidate_sha
        return candidate_sha


def running_task() -> DoctorTask:
    return DoctorTask(
        _id="task-1",
        entry_id="example",
        status=DoctorStatus.RUNNING,
        attempts=1,
        source_run_id="job:1",
        failure_class="SCRAPER_EXCEPTION",
        lease=Lease(
            worker_id="doctor-1",
            token="token",
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        ),
    )


def test_process_one_launches_ephemeral_agent_and_fences_completion(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.AWAITING_REVIEW
    assert result.changed_files == ["scrapers/example/scrape.py"]
    assert repository.candidate[0:3] == ("task-1", "token", "c" * 40)
    assert repository.candidate[3]["changed_files"] == ["scrapers/example/scrape.py"]
    assert repository.published == ("task-1", "token", "c" * 40)
    assert (tmp_path / "tasks" / "task-1" / "task.json").is_file()
    assert (tmp_path / "tasks" / "task-1" / "result-schema.json").is_file()


def test_resume_records_rebased_sha_before_completing_publication(tmp_path: Path) -> None:
    class RebasingPublisher:
        def create_candidate(self, workspace, validated_files, message):
            raise AssertionError("resume must not create a new candidate")

        def publish(self, workspace, candidate_sha):
            assert candidate_sha == "c" * 40
            return "d" * 40

    task = running_task()
    task.candidate_sha = "c" * 40
    task.candidate_result = {"status": "awaiting_review", "summary": "fixed"}
    repository = FakeRepository(task)
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        RebasingPublisher(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.AWAITING_REVIEW
    assert repository.candidate[0:3] == ("task-1", "token", "d" * 40)
    assert repository.published == ("task-1", "token", "d" * 40)


def test_process_one_returns_none_when_queue_is_empty(tmp_path: Path) -> None:
    repository = FakeRepository(None)
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    assert worker.process_one() is None


def test_success_records_generation_durations_in_result_metadata(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    worker.process_one()

    metadata = repository.candidate[3]["metadata"]
    assert metadata["hermes_seconds"] >= 0
    assert metadata["attempt_seconds"] >= metadata["hermes_seconds"]


def test_failure_error_carries_attempt_duration(tmp_path: Path) -> None:
    class FailedLauncher:
        def run(self, task, *, workspace, task_file, output_dir, **_kwargs):
            return DoctorResult(
                status=DoctorStatus.FAILED,
                summary="could not reproduce",
                errors=["network unavailable"],
            )

    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FailedLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    worker.process_one()

    assert "attempt_seconds=" in repository.failed[2]


def test_operational_failure_is_fenced_and_requeued(tmp_path: Path) -> None:
    class BrokenEvidence:
        def load(self, task):
            raise OSError("temporary storage failure")

    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        BrokenEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.FAILED
    assert "temporary storage failure" in result.errors[0]
    assert repository.failed[0:2] == ("task-1", "token")


def test_structured_agent_failure_uses_bounded_retry_path(tmp_path: Path) -> None:
    class FailedLauncher:
        def run(self, task, *, workspace, task_file, output_dir, **_kwargs):
            return DoctorResult(
                status=DoctorStatus.FAILED,
                summary="could not reproduce",
                errors=["network unavailable"],
            )

    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FailedLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.FAILED
    assert repository.candidate is None
    assert repository.failed[0:2] == ("task-1", "token")


def test_no_reliable_website_ends_the_task_without_retry(tmp_path: Path) -> None:
    class NoWebsiteLauncher:
        def run(self, task, *, workspace, task_file, output_dir, **_kwargs):
            return DoctorResult(
                status=DoctorStatus.FAILED,
                summary="no official website for this business could be verified",
                resolution="no_reliable_website",
            )

    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        NoWebsiteLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.FAILED
    assert repository.no_website == (
        "task-1",
        "token",
        "no official website for this business could be verified",
    )
    # A terminal finding, not an error: the bounded-retry path is not used.
    assert repository.failed is None


def test_agent_result_schema_exposes_only_untrusted_terminal_statuses() -> None:
    schema = DoctorResult.model_json_schema()
    status_schema = schema["properties"]["status"]
    if "$ref" in status_schema:
        status_schema = schema["$defs"][status_schema["$ref"].rsplit("/", 1)[-1]]

    assert set(status_schema["enum"]) == {"awaiting_review", "failed"}


class FakeBudgetGate:
    def __init__(self, allowed: bool) -> None:
        self.allowed = allowed
        self.checks = 0

    def check(self):
        from spider_doctor.budget import BudgetDecision

        self.checks += 1
        return BudgetDecision(self.allowed, "usage 12.0% of 10.0% allowed via api")


class MustNotLaunch:
    def run(self, task, *, workspace, task_file, output_dir, **_kwargs):
        raise AssertionError("Hermes must not be launched while over budget")


def test_budget_defer_releases_the_task_without_launching_hermes(tmp_path: Path) -> None:
    class ReleasingRepository(FakeRepository):
        def __init__(self, task):
            super().__init__(task)
            self.released = None

        def release(self, task_id, lease_token, *, retry_after):
            self.released = (task_id, lease_token, retry_after)
            return True

    repository = ReleasingRepository(running_task())
    gate = FakeBudgetGate(allowed=False)
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        MustNotLaunch(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        budget_gate=gate,
        budget_retry_after=timedelta(minutes=45),
    )

    result = worker.process_one()

    assert result is None
    assert gate.checks == 1
    assert repository.released == ("task-1", "token", timedelta(minutes=45))
    assert repository.failed is None
    assert repository.candidate is None


def test_budget_proceed_launches_hermes_normally(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    gate = FakeBudgetGate(allowed=True)
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        budget_gate=gate,
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.AWAITING_REVIEW
    assert gate.checks == 1
    assert repository.published is not None


def test_candidate_publication_skips_the_budget_gate(tmp_path: Path) -> None:
    class MustNotCheck:
        def check(self):
            raise AssertionError("publication of a persisted candidate spends no budget")

    task = running_task()
    task.candidate_sha = "c" * 40
    task.candidate_result = {"status": "awaiting_review", "summary": "fixed"}
    repository = FakeRepository(task)
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        MustNotLaunch(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        budget_gate=MustNotCheck(),
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.AWAITING_REVIEW
    assert repository.published == ("task-1", "token", "c" * 40)


def test_pause_flag_stops_claiming_entirely(tmp_path: Path) -> None:
    class MustNotClaim(FakeRepository):
        def claim(self, worker_id, lease_for):
            raise AssertionError("paused Doctor must not claim tasks")

    worker = DoctorWorker(
        MustNotClaim(running_task()),
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        MustNotLaunch(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        pause_check=lambda: True,
    )

    assert worker.process_one() is None


def test_pause_check_false_processes_normally(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        pause_check=lambda: False,
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.AWAITING_REVIEW
    assert repository.published is not None


class RecordingLauncher(FakeLauncher):
    def __init__(self) -> None:
        self.kwargs = None

    def run(self, task, *, workspace, task_file, output_dir, **kwargs):
        self.kwargs = kwargs
        return super().run(
            task, workspace=workspace, task_file=task_file, output_dir=output_dir
        )


class DeferGate:
    def __init__(self) -> None:
        self.checks = 0

    def check(self):
        self.checks += 1
        from spider_doctor.budget import BudgetDecision

        return BudgetDecision(False, "over budget")


def test_policy_model_reaches_launcher_and_skips_budget_gate(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    launcher = RecordingLauncher()
    gate = DeferGate()
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        launcher,
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        budget_gate=gate,
        model_policy=lambda: {"rules": [{"attempt": 1, "model": "qwen3-coder:free"}]},
    )

    result = worker.process_one()

    assert result is not None
    assert launcher.kwargs == {"model": "qwen3-coder:free", "provider": "doctor-openrouter"}
    # A non-codex model never consults the subscription budget gate.
    assert gate.checks == 0
    assert result.metadata["model"] == "qwen3-coder:free"


def test_budget_defer_falls_back_to_policy_fallback_model(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    launcher = RecordingLauncher()
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        launcher,
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        budget_gate=DeferGate(),
        model_policy=lambda: {"budget_fallback_model": "deepseek-r1:free"},
    )

    result = worker.process_one()

    assert result is not None
    assert launcher.kwargs == {"model": "deepseek-r1:free", "provider": "doctor-openrouter"}
    assert result.metadata["model"] == "deepseek-r1:free"


def test_budget_defer_without_fallback_still_releases(tmp_path: Path) -> None:
    class ReleasingRepository(FakeRepository):
        def __init__(self, task) -> None:
            super().__init__(task)
            self.released = None

        def release(self, task_id, lease_token, retry_after):
            self.released = (task_id, lease_token)
            return True

    repository = ReleasingRepository(running_task())
    launcher = RecordingLauncher()
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        launcher,
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        budget_gate=DeferGate(),
        model_policy=dict,
    )

    result = worker.process_one()

    assert result is None
    assert repository.released == ("task-1", "token")
    assert launcher.kwargs is None


def test_broken_policy_provider_degrades_to_codex_model(tmp_path: Path) -> None:
    def broken_policy():
        raise RuntimeError("mongo unavailable")

    repository = FakeRepository(running_task())
    launcher = RecordingLauncher()
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        launcher,
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        model_policy=broken_policy,
    )

    result = worker.process_one()

    assert result is not None
    assert launcher.kwargs == {"model": "gpt-6.2-sol", "provider": "doctor-codex"}


def test_no_website_finding_after_turn_limit_is_retried_not_terminal(tmp_path: Path) -> None:
    class ExhaustedLauncher:
        def run(self, task, *, workspace, task_file, output_dir, **_kwargs):
            return DoctorResult(
                status=DoctorStatus.FAILED,
                summary="could not find a website before running out of turns",
                resolution="no_reliable_website",
                metadata={"turn_limit_hit": True},
            )

    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        ExhaustedLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.FAILED
    # A "no website" verdict reached only because the agent ran out of turns
    # is not evidence; it takes the bounded-retry path instead of ending the task.
    assert repository.no_website is None
    assert repository.failed is not None
    assert "turn limit" in repository.failed[2]


def test_publish_gate_rejection_fails_the_attempt_without_a_candidate(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    publisher = FakePublisher()
    verifier = FakeVerifier(error="live run reported 1 error(s): fetch failed: Failed to fetch 'https://raw-zurich.ch/'")
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        publisher,
        verifier=verifier,
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.FAILED
    assert verifier.calls and verifier.calls[0][1] == "example"
    assert repository.candidate is None
    assert repository.failed is not None
    assert "publish gate rejected the scraper" in repository.failed[2]
    assert "raw-zurich.ch" in repository.failed[2]


def test_publish_gate_summary_is_recorded_on_the_published_result(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        verifier=FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.metadata["verification"]["fields_found"] == ["PHONE"]
    assert repository.candidate is not None


def test_missing_verifier_refuses_to_publish(tmp_path: Path) -> None:
    repository = FakeRepository(running_task())
    worker = DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        FakeLauncher(),
        FakePublisher(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )

    result = worker.process_one()

    assert result.status == DoctorStatus.FAILED
    assert repository.candidate is None
    assert "no scraper verifier" in repository.failed[2]


class EntryEvidence(FakeEvidence):
    def __init__(self, entry: dict) -> None:
        self.entry = entry

    def load(self, task):
        return {**super().load(task), "entry": self.entry}


class ClaimingLauncher(FakeLauncher):
    def __init__(self, metadata: dict) -> None:
        self.metadata = metadata

    def run(self, task, **kwargs):
        result = super().run(task, **kwargs)
        result.metadata = dict(self.metadata)
        return result


def _worker(tmp_path: Path, evidence, launcher, verifier) -> DoctorWorker:
    return DoctorWorker(
        FakeRepository(running_task()),
        evidence,
        FakeWorkspace(tmp_path / "workspace"),
        launcher,
        FakePublisher(),
        verifier=verifier,
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
    )


def test_publish_gate_checks_the_rules_the_executor_will_derive(tmp_path: Path) -> None:
    verifier = FakeVerifier()
    launcher = ClaimingLauncher(
        {"website": "https://www.example.ch/", "extracted_fields": ["OPENING_HOURS", "JOBS"], "null_fields": ["MENU"]}
    )
    worker = _worker(tmp_path, EntryEvidence({"website": None}), launcher, verifier)

    worker.process_one()

    (rules,) = verifier.expectations
    assert rules.required_fields == ["OPENING_HOURS", "JOBS"]
    assert rules.minimum_non_null_fields == 2
    assert rules.allowed_source_hosts == ["www.example.ch"]


def test_publish_gate_keeps_the_entry_rules_when_the_agent_reports_no_fields(tmp_path: Path) -> None:
    verifier = FakeVerifier()
    entry = {
        "website": "https://example.ch/",
        "validation": {"required_fields": ["MENU"], "minimum_non_null_fields": 1},
    }
    worker = _worker(tmp_path, EntryEvidence(entry), ClaimingLauncher({}), verifier)

    worker.process_one()

    (rules,) = verifier.expectations
    assert rules.required_fields == ["MENU"]
    assert rules.allowed_source_hosts == ["example.ch"]


# --- guard: breaker and quarantine ------------------------------------------


class FakeGuard:
    def __init__(self, *, halted=None, quarantined=(), opens=False, quarantines=False) -> None:
        self._halted = halted
        self._quarantined = set(quarantined)
        self.opens = opens
        self.quarantines = quarantines
        self.systemic: list[tuple[str, str]] = []
        self.terminal: list[tuple[str, str]] = []
        self.healthy_calls = 0
        self.succeeded: list[str] = []

    def halted(self):
        return self._halted

    def quarantined(self):
        return self._quarantined

    def systemic_failure(self, task_id, error):
        self.systemic.append((task_id, error))
        return self.opens

    def healthy(self):
        self.healthy_calls += 1

    def terminal_failure(self, entry_id, error):
        self.terminal.append((entry_id, error))
        return self.quarantines

    def entry_succeeded(self, entry_id):
        self.succeeded.append(entry_id)


class GuardedRepository(FakeRepository):
    def __init__(self, task, *, fail_status=DoctorStatus.QUEUED) -> None:
        super().__init__(task)
        self.fail_status = fail_status
        self.claim_kwargs = None
        self.released = None

    def claim(self, worker_id, lease_for, **kwargs):
        self.claim_kwargs = kwargs
        return self.task

    def release(self, task_id, lease_token, *, retry_after, error=None):
        self.released = (task_id, retry_after, error)
        return True

    def fail_attempt(self, task_id, lease_token, error, **kwargs):
        self.failed = (task_id, lease_token, error)
        return self.fail_status


class RefusingLauncher:
    def run(self, task, **_kwargs):
        raise RuntimeError(
            "Hermes Doctor container exited 1: HTTP 403: {\"error\":\"model not allowed\"}"
        )


def guarded_worker(tmp_path, repository, guard, launcher=None, verifier=None):
    return DoctorWorker(
        repository,
        FakeEvidence(),
        FakeWorkspace(tmp_path / "workspace"),
        launcher or FakeLauncher(),
        FakePublisher(),
        verifier=verifier or FakeVerifier(),
        worker_id="doctor-1",
        task_root=tmp_path / "tasks",
        guard=guard,
    )


def test_halted_doctor_claims_nothing(tmp_path: Path) -> None:
    class MustNotClaim(FakeRepository):
        def claim(self, worker_id, lease_for, **kwargs):
            raise AssertionError("a halted Doctor must not claim tasks")

    worker = guarded_worker(tmp_path, MustNotClaim(running_task()), FakeGuard(halted="refused"))

    assert worker.process_one() is None


def test_quarantined_entries_are_excluded_from_claims(tmp_path: Path) -> None:
    repository = GuardedRepository(running_task())

    guarded_worker(tmp_path, repository, FakeGuard(quarantined={"q1", "q2"})).process_one()

    assert repository.claim_kwargs == {"exclude_entries": {"q1", "q2"}}


def test_systemic_refusal_refunds_the_attempt_and_feeds_the_breaker(tmp_path: Path) -> None:
    repository = GuardedRepository(running_task())
    guard = FakeGuard()

    result = guarded_worker(tmp_path, repository, guard, launcher=RefusingLauncher()).process_one()

    assert repository.failed is None
    task_id, retry_after, error = repository.released
    assert task_id == "task-1"
    assert retry_after == timedelta(0)
    assert "model not allowed" in error
    assert guard.systemic[0][0] == "task-1"
    assert guard.terminal == []
    assert result.metadata["task_status"] == "queued"


def test_ordinary_failure_resets_the_breaker_and_counts_toward_quarantine(tmp_path: Path) -> None:
    repository = GuardedRepository(running_task(), fail_status=DoctorStatus.EXHAUSTED)
    guard = FakeGuard()

    guarded_worker(
        tmp_path, repository, guard, verifier=FakeVerifier("live run exited 1")
    ).process_one()

    assert repository.failed is not None
    assert guard.healthy_calls == 1
    assert guard.terminal[0][0] == "example"
    assert "live run exited 1" in guard.terminal[0][1]


def test_a_retried_failure_does_not_count_toward_quarantine(tmp_path: Path) -> None:
    repository = GuardedRepository(running_task(), fail_status=DoctorStatus.QUEUED)
    guard = FakeGuard()

    guarded_worker(
        tmp_path, repository, guard, verifier=FakeVerifier("live run exited 1")
    ).process_one()

    assert guard.terminal == []


def test_success_resets_breaker_and_entry_count(tmp_path: Path) -> None:
    repository = GuardedRepository(running_task())
    guard = FakeGuard()

    guarded_worker(tmp_path, repository, guard).process_one()

    assert repository.published is not None
    assert guard.healthy_calls == 1
    assert guard.succeeded == ["example"]
