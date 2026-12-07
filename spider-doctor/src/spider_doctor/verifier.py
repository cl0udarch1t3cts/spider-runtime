"""Deterministic publish gate: run the candidate scraper before publication.

The agent's own claim of having verified a scraper is only as honest as the
model that wrote it. Before a candidate is committed, the host runs the
scraper once, exactly the way the Executor will (``python -m core.run``), in a
disposable, credential-free container on the egress network, and refuses to
publish unless the run produced a clean record whose non-null values carry
provenance from the business's own website.

On top of those Doctor-only rules, the record must also pass the Executor's
own acceptance check (``spider_contract.validate_record``) against the
expectations the Executor will derive when it activates this result. A
scraper the Executor would reject is never published.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import ValidationError
from spider_contract import RecordExpectations, ScrapedRecord, validate_record


class VerificationError(ValueError):
    """The candidate scraper did not prove itself; the attempt must not publish."""


@dataclass(frozen=True)
class VerifierConfig:
    image: str
    docker_binary: str = "docker"
    network: str = "spider-doctor-egress"
    egress_proxy_url: str = "http://spider-doctor-egress-proxy:3128"
    no_proxy: str = "localhost,127.0.0.1"
    timeout_seconds: int = 120
    memory: str = "1g"
    cpus: str = "1"
    pids_limit: int = 64
    max_output_bytes: int = 2 * 1024 * 1024

    def __post_init__(self) -> None:
        if not self.image.strip() or any(ch.isspace() for ch in self.image):
            raise ValueError("verifier image must be a non-empty image reference")
        if self.timeout_seconds < 1:
            raise ValueError("verifier timeout must be positive")


def _host(url: str | None) -> str | None:
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    return parsed.hostname.lower()


def _same_site(host: str, site: str) -> bool:
    """True when ``host`` is the site itself or one of its subdomains."""
    host = host.removeprefix("www.")
    site = site.removeprefix("www.")
    return host == site or host.endswith("." + site)


def evaluate_record(record: Any, *, entry_id: str, website: str | None) -> dict[str, Any]:
    """Apply the publish rules to a record produced by ``core.run``.

    Returns a small verification summary on success; raises
    :class:`VerificationError` naming the first broken rule otherwise.
    """
    site = _host(website)
    if site is None:
        raise VerificationError("meta.json has no http(s) website to verify against")
    if not isinstance(record, dict):
        raise VerificationError("scraper output is not a JSON record")
    if record.get("entry_id") != entry_id:
        raise VerificationError(
            f"record entry_id {record.get('entry_id')!r} does not match task entry {entry_id!r}"
        )
    errors = record.get("errors")
    if errors:
        first = str(errors[0]).splitlines()[0] if errors else ""
        raise VerificationError(f"live run reported {len(errors)} error(s): {first[:300]}")
    record_site = _host(record.get("website"))
    if record_site is None or not _same_site(record_site, site):
        raise VerificationError(
            f"record website {record.get('website')!r} is not the verified site {website!r}"
        )
    fields = record.get("fields")
    if not isinstance(fields, dict):
        raise VerificationError("record has no fields")
    found: dict[str, str] = {}
    for name, entry in fields.items():
        if not isinstance(entry, dict) or entry.get("value") is None:
            continue
        source_host = _host(entry.get("source"))
        if source_host is None:
            raise VerificationError(f"field {name} has a value but no provenance URL")
        if not _same_site(source_host, site):
            raise VerificationError(
                f"field {name} was read from {source_host}, not from the verified site {site}"
            )
        found[name] = str(entry.get("source"))
    if not found:
        raise VerificationError(
            "the live run extracted no values at all; a scraper that finds nothing on the "
            "verified site proves nothing"
        )
    return {
        "website": website,
        "fields_found": sorted(found),
        "sources": sorted(set(found.values())),
    }


def check_executor_acceptance(record: Any, expectations: RecordExpectations) -> None:
    """Refuse a record the Executor would reject in production.

    Same schema, same function, same expectations as the Executor's worker,
    so a published scraper cannot fail there on validation alone.
    """
    try:
        parsed = ScrapedRecord.model_validate(record)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", ()))
        raise VerificationError(
            f"record does not match the Executor's record schema at {where or 'record'}: "
            f"{first.get('msg', exc)}"
        ) from exc
    result = validate_record(parsed, expectations)
    if not result.valid:
        raise VerificationError(
            f"the Executor would reject this record: {'; '.join(result.errors)[:600]}"
        )


class DockerScraperVerifier:
    """Run ``core.run`` for one entry in a hardened throwaway container."""

    def __init__(self, config: VerifierConfig) -> None:
        self.config = config

    @staticmethod
    def _container_name(entry_id: str) -> str:
        safe = re.sub(r"[^a-z0-9_.-]", "-", entry_id.lower()).strip("-.")
        return f"spider-doctor-verify-{safe[:40]}-{os.getpid()}"

    def build_command(self, workspace: Path, entry_id: str) -> list[str]:
        return [
            self.config.docker_binary,
            "run",
            "--rm",
            "--init",
            f"--name={self._container_name(entry_id)}",
            "--label=spider-doctor.managed=true",
            f"--label=spider-doctor.verify-entry={entry_id}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m",
            f"--pids-limit={self.config.pids_limit}",
            f"--memory={self.config.memory}",
            f"--cpus={self.config.cpus}",
            f"--user={os.getuid()}:{os.getgid()}",
            f"--network={self.config.network}",
            f"--env=HTTP_PROXY={self.config.egress_proxy_url}",
            f"--env=HTTPS_PROXY={self.config.egress_proxy_url}",
            f"--env=NO_PROXY={self.config.no_proxy}",
            f"--env=http_proxy={self.config.egress_proxy_url}",
            f"--env=https_proxy={self.config.egress_proxy_url}",
            f"--env=no_proxy={self.config.no_proxy}",
            "--env=HOME=/tmp",
            "--env=PYTHONDONTWRITEBYTECODE=1",
            "--env=PYTHONUNBUFFERED=1",
            f"--volume={workspace.resolve()}:/workspace:ro",
            "--workdir=/workspace",
            self.config.image,
            "python",
            "-m",
            "core.run",
            f"--entry-id={entry_id}",
        ]

    def verify(
        self,
        workspace: Path,
        entry_id: str,
        *,
        output_dir: Path,
        expectations: RecordExpectations,
    ) -> dict[str, Any]:
        meta_file = workspace / "scrapers" / entry_id / "meta.json"
        if not meta_file.is_file():
            raise VerificationError("scrapers/<entry_id>/meta.json is missing")
        try:
            meta = json.loads(meta_file.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise VerificationError(f"meta.json is unreadable: {exc}") from exc
        website = meta.get("website") if isinstance(meta, dict) else None

        command = self.build_command(workspace, entry_id)
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=self.config.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            self._remove_container(entry_id)
            raise VerificationError(
                f"live run did not finish within {self.config.timeout_seconds}s"
            ) from exc
        stdout = completed.stdout[: self.config.max_output_bytes]
        stderr = completed.stderr[: self.config.max_output_bytes]
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "verify-stdout.log").write_bytes(stdout)
        (output_dir / "verify-stderr.log").write_bytes(stderr)

        text = stdout.decode("utf-8", errors="replace")
        try:
            record = json.loads(text)
        except json.JSONDecodeError as exc:
            tail = stderr.decode("utf-8", errors="replace").strip()[-400:]
            raise VerificationError(
                f"live run exited {completed.returncode} without a JSON record: {tail or exc}"
            ) from exc
        summary = evaluate_record(record, entry_id=entry_id, website=website)
        if completed.returncode != 0:
            raise VerificationError(f"live run exited {completed.returncode}")
        check_executor_acceptance(record, expectations)
        return {**summary, "executor_expectations": expectations.model_dump(mode="json")}

    def _remove_container(self, entry_id: str) -> None:
        subprocess.run(
            [self.config.docker_binary, "rm", "-f", self._container_name(entry_id)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
