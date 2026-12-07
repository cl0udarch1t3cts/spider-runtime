import json
import os
from pathlib import Path

import pytest
from spider_contract import RecordExpectations

from spider_doctor.verifier import (
    DockerScraperVerifier,
    VerificationError,
    VerifierConfig,
    evaluate_record,
)

SITE = "https://example-restaurant.ch/"
# The Executor's rules for an entry without a field contract.
ANY_RULES = RecordExpectations(allowed_source_hosts=["example-restaurant.ch"])


def record(**overrides):
    base = {
        "entry_id": "example",
        "website": SITE,
        "fetched_at": "2026-09-06T20:00:00+00:00",
        "fields": {
            "PHONE": {"value": "+41 44 000 00 00", "source": "https://example-restaurant.ch/kontakt/"},
            "EMAIL": {"value": None, "source": None},
        },
        "errors": [],
    }
    base.update(overrides)
    return base


def test_clean_record_with_own_site_provenance_passes() -> None:
    summary = evaluate_record(record(), entry_id="example", website=SITE)

    assert summary["fields_found"] == ["PHONE"]
    assert summary["sources"] == ["https://example-restaurant.ch/kontakt/"]


def test_www_and_subdomain_provenance_count_as_the_same_site() -> None:
    fields = {
        "PHONE": {"value": "x", "source": "https://www.example-restaurant.ch/"},
        "OPENING_HOURS": {"value": "y", "source": "https://menu.example-restaurant.ch/hours"},
    }

    summary = evaluate_record(record(fields=fields), entry_id="example", website=SITE)

    assert summary["fields_found"] == ["OPENING_HOURS", "PHONE"]


def test_live_run_errors_reject_publication() -> None:
    with pytest.raises(VerificationError, match="fetch failed"):
        evaluate_record(
            record(errors=["fetch failed: Failed to fetch 'https://example-restaurant.ch/'"]),
            entry_id="example",
            website=SITE,
        )


def test_value_from_a_foreign_host_rejects_publication() -> None:
    fields = {"PHONE": {"value": "x", "source": "https://www.local.ch/d/example"}}

    with pytest.raises(VerificationError, match="not from the verified site"):
        evaluate_record(record(fields=fields), entry_id="example", website=SITE)


def test_value_without_provenance_rejects_publication() -> None:
    fields = {"PHONE": {"value": "x", "source": None}}

    with pytest.raises(VerificationError, match="no provenance"):
        evaluate_record(record(fields=fields), entry_id="example", website=SITE)


def test_scraper_that_finds_nothing_rejects_publication() -> None:
    fields = {"PHONE": {"value": None, "source": None}}

    with pytest.raises(VerificationError, match="extracted no values"):
        evaluate_record(record(fields=fields), entry_id="example", website=SITE)


def test_wrong_entry_or_missing_website_rejects_publication() -> None:
    with pytest.raises(VerificationError, match="does not match"):
        evaluate_record(record(entry_id="other"), entry_id="example", website=SITE)
    with pytest.raises(VerificationError, match="no http"):
        evaluate_record(record(), entry_id="example", website=None)


def _workspace(tmp_path: Path, website: str = SITE) -> Path:
    workspace = tmp_path / "workspace"
    scraper = workspace / "scrapers" / "example"
    scraper.mkdir(parents=True)
    (scraper / "meta.json").write_text(json.dumps({"website": website}))
    return workspace


def _fake_docker(tmp_path: Path, script: str) -> str:
    binary = tmp_path / "fake-docker"
    binary.write_text("#!/bin/sh\n" + script)
    binary.chmod(0o700)
    return str(binary)


def test_command_runs_core_run_in_a_credential_free_read_only_sandbox(tmp_path: Path) -> None:
    verifier = DockerScraperVerifier(VerifierConfig(image="spider-doctor-verifier"))
    command = verifier.build_command(_workspace(tmp_path), "example")
    joined = " ".join(command)

    assert command[:4] == ["docker", "run", "--rm", "--init"]
    assert command[-4:] == ["python", "-m", "core.run", "--entry-id=example"]
    assert "--cap-drop=ALL" in command
    assert "--security-opt=no-new-privileges:true" in command
    assert "--read-only" in command
    assert f"--user={os.getuid()}:{os.getgid()}" in command
    assert "--network=spider-doctor-egress" in command
    assert "--env=HTTPS_PROXY=http://spider-doctor-egress-proxy:3128" in command
    assert ":/workspace:ro" in joined
    assert "--label=spider-doctor.managed=true" in command
    assert "docker.sock" not in joined
    assert "token" not in joined.lower()
    assert not any(value.startswith("--volume=") and ":rw" in value for value in command)


def test_verify_accepts_a_clean_live_run_and_keeps_the_transcript(tmp_path: Path) -> None:
    docker = _fake_docker(
        tmp_path, "printf '%s\\n' '" + json.dumps(record()) + "'\necho 'fetched 2 pages' >&2\n"
    )
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    output_dir = tmp_path / "result"

    summary = verifier.verify(_workspace(tmp_path), "example", output_dir=output_dir, expectations=ANY_RULES)

    assert summary["fields_found"] == ["PHONE"]
    assert "PHONE" in (output_dir / "verify-stdout.log").read_text()
    assert "fetched 2 pages" in (output_dir / "verify-stderr.log").read_text()


def test_verify_rejects_a_failed_live_run_with_the_runner_error(tmp_path: Path) -> None:
    failed = record(errors=["fetch failed: Failed to fetch 'https://example-restaurant.ch/' after 3 attempts"])
    docker = _fake_docker(tmp_path, "printf '%s\\n' '" + json.dumps(failed) + "'\nexit 2\n")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="fetch failed"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_output_that_is_not_a_record(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, "echo 'Traceback: boom' >&2\nexit 1\n")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="without a JSON record: Traceback: boom"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_when_meta_is_missing(tmp_path: Path) -> None:
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary="/bin/false"))

    with pytest.raises(VerificationError, match="meta.json is missing"):
        verifier.verify(tmp_path / "empty", "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_a_run_the_executor_would_reject(tmp_path: Path) -> None:
    # The agent claimed PHONE and EMAIL, so the Executor will require both.
    # A live run that only finds PHONE passes the Doctor's own rules but would
    # fail in production and bounce straight back as a repair task.
    docker = _fake_docker(tmp_path, "printf '%s\\n' '" + json.dumps(record()) + "'\n")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    rules = RecordExpectations(
        required_fields=["PHONE", "EMAIL"],
        minimum_non_null_fields=2,
        allowed_source_hosts=["example-restaurant.ch"],
    )

    with pytest.raises(VerificationError, match="Executor would reject") as error:
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=rules)
    assert "required field EMAIL is null" in str(error.value)


def test_verify_rejects_a_record_outside_the_shared_schema(tmp_path: Path) -> None:
    broken = record(fetched_at="last tuesday")
    docker = _fake_docker(tmp_path, "printf '%s\\n' '" + json.dumps(broken) + "'\n")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="record schema"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_summary_names_the_executor_rules_it_passed(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, "printf '%s\\n' '" + json.dumps(record()) + "'\n")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    rules = RecordExpectations(required_fields=["PHONE"], minimum_non_null_fields=1)

    summary = verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=rules)

    assert summary["executor_expectations"]["required_fields"] == ["PHONE"]
