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
    links_to,
)

SITE = "https://example-restaurant.ch/"
# The Executor's rules for an entry without a field contract.
ANY_RULES = RecordExpectations(allowed_source_hosts=["example-restaurant.ch"])

HOURS = {
    "regular_hours": {"MONDAY": [{"start": "11:30", "end": "14:00", "type": "OPEN"}]},
    "special_periods": [],
    "exceptions": [{"date": "2026-12-24", "hours": [], "description": "Heiligabend geschlossen"}],
    "additional_texts": {"de": "", "fr": "", "en": "", "it": ""},
    "provider_name": {"de": "operaitor", "fr": "", "en": "", "it": ""},
}
JOBS = [
    {
        "title": "Koch/Köchin EFZ",
        "url": "https://jobs.dualoo.com/portal/abc/1",
        "workload": "100%",
        "location": "Zürich",
        "employment_type": None,
        "provider": "dualoo",
    }
]
PORTAL = "https://jobs.dualoo.com/portal/abc"
CAREERS = "https://example-restaurant.ch/jobs/"


def record(**overrides):
    base = {
        "entry_id": "example",
        "website": SITE,
        "fetched_at": "2026-12-08T20:00:00+00:00",
        "fields": {
            "OPENING_HOURS": {"value": HOURS, "source": "https://example-restaurant.ch/kontakt/"},
            "MENU": {"value": None, "source": None},
            "JOBS": {"value": None, "source": None},
        },
        "errors": [],
    }
    base.update(overrides)
    return base


def with_fields(**fields):
    built = record()
    built["fields"] = {**built["fields"], **fields}
    return built


# --- record rules ---------------------------------------------------------


def test_clean_record_with_own_site_provenance_passes() -> None:
    summary = evaluate_record(record(), entry_id="example", website=SITE)

    assert summary["fields_found"] == ["OPENING_HOURS"]
    assert summary["sources"] == ["https://example-restaurant.ch/kontakt/"]
    assert summary["via"] == {}


def test_www_and_subdomain_provenance_count_as_the_same_site() -> None:
    for source in ("https://www.example-restaurant.ch/kontakt/", "https://jobs.example-restaurant.ch/"):
        built = with_fields(OPENING_HOURS={"value": HOURS, "source": source})
        assert evaluate_record(built, entry_id="example", website=SITE)["fields_found"] == ["OPENING_HOURS"]


def test_live_run_errors_reject_publication() -> None:
    with pytest.raises(VerificationError, match="1 error"):
        evaluate_record(record(errors=["fetch failed"]), entry_id="example", website=SITE)


def test_value_from_a_foreign_host_rejects_publication() -> None:
    built = with_fields(OPENING_HOURS={"value": HOURS, "source": "https://www.google.com/maps/x"})
    with pytest.raises(VerificationError, match="not from the verified site"):
        evaluate_record(built, entry_id="example", website=SITE)


def test_offsite_jobs_need_a_via_page_on_the_verified_site() -> None:
    offsite = with_fields(JOBS={"value": JOBS, "source": PORTAL, "via": CAREERS})
    summary = evaluate_record(offsite, entry_id="example", website=SITE)
    assert summary["via"] == {"JOBS": (CAREERS, PORTAL)}

    without_via = with_fields(JOBS={"value": JOBS, "source": PORTAL})
    with pytest.raises(VerificationError, match="name the official page"):
        evaluate_record(without_via, entry_id="example", website=SITE)

    directory_via = with_fields(
        JOBS={"value": JOBS, "source": PORTAL, "via": "https://www.local.ch/de/d/x"}
    )
    with pytest.raises(VerificationError, match="via page www.local.ch"):
        evaluate_record(directory_via, entry_id="example", website=SITE)


def test_retired_fields_reject_publication() -> None:
    built = with_fields(NAME={"value": "Example", "source": SITE})
    with pytest.raises(VerificationError, match="retired field NAME"):
        evaluate_record(built, entry_id="example", website=SITE)


def test_value_without_provenance_rejects_publication() -> None:
    built = with_fields(OPENING_HOURS={"value": HOURS, "source": None})
    with pytest.raises(VerificationError, match="no provenance"):
        evaluate_record(built, entry_id="example", website=SITE)


def test_scraper_that_finds_nothing_rejects_publication() -> None:
    built = with_fields(OPENING_HOURS={"value": None, "source": None})
    with pytest.raises(VerificationError, match="extracted no values"):
        evaluate_record(built, entry_id="example", website=SITE)


def test_wrong_entry_or_missing_website_rejects_publication() -> None:
    with pytest.raises(VerificationError, match="does not match"):
        evaluate_record(record(entry_id="other"), entry_id="example", website=SITE)
    with pytest.raises(VerificationError, match="no http"):
        evaluate_record(record(), entry_id="example", website=None)


# --- via link check -------------------------------------------------------


@pytest.mark.parametrize(
    ("html", "source", "linked"),
    [
        ('<a href="https://jobs.dualoo.com/portal/abc?lang=DE">Jobs</a>', PORTAL, True),
        ('<iframe src="https://jobs.dualoo.com/portal/abc"></iframe>', PORTAL + "/jobs/1", True),
        ('<a href="/menu/karte.pdf">Karte</a>', "https://example-restaurant.ch/menu/karte.pdf", True),
        ('<a href="https://jobs.dualoo.com/portal/other">Jobs</a>', PORTAL, False),
        ('<p>see jobs.dualoo.com</p>', PORTAL, False),
        ('<a href="https://evil.example/portal/abc">x</a>', PORTAL, False),
    ],
)
def test_links_to(html: str, source: str, linked: bool) -> None:
    assert links_to(html, CAREERS, source) is linked


# --- container runs -------------------------------------------------------


def _workspace(tmp_path: Path, website: str = SITE, *, with_test: bool = True) -> Path:
    workspace = tmp_path / "workspace"
    scraper = workspace / "scrapers" / "example"
    scraper.mkdir(parents=True)
    (scraper / "meta.json").write_text(json.dumps({"website": website}))
    if with_test:
        (scraper / "test_scrape.py").write_text("def test_x():\n    pass\n")
    return workspace


def _fake_docker(tmp_path: Path, *, run: str, test: str = "echo '1 passed'\n", fetch: str = "echo '{}'\n") -> str:
    """A docker stand-in that answers each verifier container by its command."""
    binary = tmp_path / "fake-docker"
    binary.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        # Most specific first: workspace paths under pytest's tmp dir contain "pytest".
        f"  *fetch_pages*) {fetch} ;;\n"
        f"  *core.run*) {run} ;;\n"
        f"  *no:cacheprovider*) {test} ;;\n"
        "esac\n"
    )
    binary.chmod(0o700)
    return str(binary)


def _print(value) -> str:
    return "printf '%s\\n' '" + json.dumps(value) + "'\n"


def test_live_command_runs_core_run_in_a_credential_free_read_only_sandbox(tmp_path: Path) -> None:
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


def test_offline_test_command_has_no_network(tmp_path: Path) -> None:
    verifier = DockerScraperVerifier(VerifierConfig(image="spider-doctor-verifier"))
    command = verifier.build_test_command(_workspace(tmp_path), "example")

    assert "--network=none" in command
    assert not any("PROXY" in value for value in command)
    assert "--read-only" in command
    assert command[-1] == "scrapers/example/test_scrape.py"
    assert "pytest" in command and "no:cacheprovider" in command


def test_verify_accepts_a_clean_run_and_keeps_the_transcripts(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, run=_print(record()) + "echo 'fetched 2 pages' >&2")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    output_dir = tmp_path / "result"

    summary = verifier.verify(_workspace(tmp_path), "example", output_dir=output_dir, expectations=ANY_RULES)

    assert summary["fields_found"] == ["OPENING_HOURS"]
    assert "OPENING_HOURS" in (output_dir / "verify-stdout.log").read_text()
    assert "fetched 2 pages" in (output_dir / "verify-stderr.log").read_text()
    assert "1 passed" in (output_dir / "verify-test.log").read_text()


def test_verify_requires_the_scrapers_own_offline_test(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, run=_print(record()))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="test_scrape.py is missing"):
        verifier.verify(
            _workspace(tmp_path, with_test=False), "example", output_dir=tmp_path / "r", expectations=ANY_RULES
        )


def test_verify_rejects_a_failing_offline_test(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, run=_print(record()), test="echo 'FAILED test_menu - KeyError'; exit 1")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="offline test failed.*FAILED test_menu"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "r", expectations=ANY_RULES)


def test_verify_checks_that_the_via_page_links_to_the_offsite_source(tmp_path: Path) -> None:
    offsite = with_fields(JOBS={"value": JOBS, "source": PORTAL, "via": CAREERS})
    linked = {CAREERS: f'<a href="{PORTAL}">Offene Stellen</a>'}
    docker = _fake_docker(tmp_path, run=_print(offsite), fetch=_print(linked))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    workspace = _workspace(tmp_path)
    summary = verifier.verify(workspace, "example", output_dir=tmp_path / "r", expectations=ANY_RULES)
    assert summary["fields_found"] == ["JOBS", "OPENING_HOURS"]

    unlinked = {CAREERS: "<p>Keine offenen Stellen</p>"}
    docker = _fake_docker(tmp_path, run=_print(offsite), fetch=_print(unlinked))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    with pytest.raises(VerificationError, match="does not link to"):
        verifier.verify(workspace, "example", output_dir=tmp_path / "r2", expectations=ANY_RULES)


def test_verify_rejects_a_failed_live_run_with_the_runner_error(tmp_path: Path) -> None:
    failed = record(errors=["fetch failed: Failed to fetch 'https://example-restaurant.ch/' after 3 attempts"])
    docker = _fake_docker(tmp_path, run=_print(failed) + "exit 2")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="fetch failed"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_output_that_is_not_a_record(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, run="echo 'Traceback: boom' >&2; exit 1")
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="without a JSON record: Traceback: boom"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_when_meta_is_missing(tmp_path: Path) -> None:
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary="/bin/false"))

    with pytest.raises(VerificationError, match="meta.json is missing"):
        verifier.verify(tmp_path / "empty", "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_a_run_the_executor_would_reject(tmp_path: Path) -> None:
    # The agent claimed hours and menu, so the Executor will require both. A
    # live run that only finds hours passes the Doctor's own rules but would
    # fail in production and bounce straight back as a repair task.
    docker = _fake_docker(tmp_path, run=_print(record()))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    rules = RecordExpectations(
        required_fields=["OPENING_HOURS", "MENU"],
        minimum_non_null_fields=2,
        allowed_source_hosts=["example-restaurant.ch"],
    )

    with pytest.raises(VerificationError, match="Executor would reject") as error:
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=rules)
    assert "required field MENU is null" in str(error.value)


def test_verify_rejects_a_legacy_value_shape(tmp_path: Path) -> None:
    # Production tolerates legacy shapes from old scrapers; a new one must
    # publish the canonical form.
    legacy = with_fields(MENU={"value": "Speisekarte als PDF", "source": "https://example-restaurant.ch/menu"})
    docker = _fake_docker(tmp_path, run=_print(legacy))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="field MENU shape"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_rejects_a_record_outside_the_shared_schema(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, run=_print(record(fetched_at="last tuesday")))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))

    with pytest.raises(VerificationError, match="record schema"):
        verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=ANY_RULES)


def test_verify_summary_names_the_executor_rules_it_passed(tmp_path: Path) -> None:
    docker = _fake_docker(tmp_path, run=_print(record()))
    verifier = DockerScraperVerifier(VerifierConfig(image="img", docker_binary=docker))
    rules = RecordExpectations(required_fields=["OPENING_HOURS"], minimum_non_null_fields=1)

    summary = verifier.verify(_workspace(tmp_path), "example", output_dir=tmp_path / "result", expectations=rules)

    assert summary["executor_expectations"]["required_fields"] == ["OPENING_HOURS"]
    assert summary["executor_expectations"]["strict_shapes"] is True
