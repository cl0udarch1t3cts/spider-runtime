import os
import subprocess
from pathlib import Path

import pytest

from spider_doctor.launcher import DockerHermesLauncher, LauncherConfig
from spider_doctor.models import DoctorTask

DIGEST = "nousresearch/hermes-agent@sha256:" + "a" * 64


def task() -> DoctorTask:
    return DoctorTask.model_validate(
        {
            "_id": "task-1",
            "entry_id": "example",
            "type": "repair",
            "status": "running",
            "attempts": 1,
            "max_attempts": 2,
            "source_run_id": "job:1",
            "failure_class": "SCRAPER_EXCEPTION",
            "errors": ["boom"],
            "lease": {"worker_id": "doctor", "token": "lease", "expires_at": "2030-01-01T00:00:00Z"},
        }
    )


def test_launcher_rejects_mutable_image_reference(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="digest"):
        LauncherConfig(image="nousresearch/hermes-agent:latest", hermes_home=tmp_path)


def test_launcher_rejects_nonofficial_digest_pinned_image(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="official stock Hermes"):
        LauncherConfig(image="attacker/hermes-agent@sha256:" + "a" * 64, hermes_home=tmp_path)


def test_command_has_fail_closed_container_boundaries(tmp_path: Path) -> None:
    config = LauncherConfig(image=DIGEST, hermes_home=tmp_path / "hermes", timeout_seconds=600)
    launcher = DockerHermesLauncher(config)
    command = launcher.build_command(
        task(),
        workspace=tmp_path / "workspace",
        task_file=tmp_path / "task.json",
        output_dir=tmp_path / "output",
    )
    joined = " ".join(command)

    assert command[:4] == ["docker", "run", "--rm", "--init"]
    # The official image detects Docker's injected PID-1 init and uses its
    # supported direct-bootstrap path for this one-shot command. That avoids
    # starting the writable s6 supervision tree and keeps /run non-executable.
    assert "--read-only" not in command
    assert "--tmpfs=/run:rw,noexec,nosuid,nodev,size=64m" in command
    assert "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=512m" in command
    assert not any(value.startswith("--tmpfs=/run:") and ",exec," in value for value in command)
    assert not any(value.startswith("--tmpfs=/tmp:") and ",exec," in value for value in command)
    assert "--cap-drop=ALL" in command
    assert "--cap-add=CHOWN" in command
    assert "--cap-add=SETUID" in command
    assert "--cap-add=SETGID" in command
    assert "--cap-add=DAC_READ_SEARCH" in command
    assert not any(
        value.startswith("--cap-add=")
        and value
        not in {
            "--cap-add=CHOWN",
            "--cap-add=SETUID",
            "--cap-add=SETGID",
            "--cap-add=DAC_READ_SEARCH",
        }
        for value in command
    )
    assert "--security-opt=no-new-privileges:true" in command
    assert "--pids-limit=128" in command
    assert "--memory=4g" in command
    assert "--cpus=2" in command
    assert "--ulimit=fsize=104857600:104857600" in command
    assert "--ulimit=nofile=1024:1024" in command
    assert "--label=spider-doctor.managed=true" in command
    assert "--label=spider-doctor.task-id=task-1" in command
    assert "--env=HTTP_PROXY=http://spider-doctor-egress-proxy:3128" in command
    assert "--env=HTTPS_PROXY=http://spider-doctor-egress-proxy:3128" in command
    assert "--env=NO_PROXY=spider-doctor-broker,localhost,127.0.0.1" in command
    assert "--env=https_proxy=http://spider-doctor-egress-proxy:3128" in command
    assert "--env=no_proxy=spider-doctor-broker,localhost,127.0.0.1" in command
    assert f"--env=HERMES_UID={os.getuid()}" in command
    assert f"--env=HERMES_GID={os.getgid()}" in command
    assert "--env=UV_CACHE_DIR=/tmp/uv-cache" in command
    assert "--env=PIP_CACHE_DIR=/tmp/pip-cache" in command
    assert "--env=XDG_CACHE_HOME=/tmp/cache" in command
    assert ":/workspace:rw" in joined
    assert ":/workspace/.git:ro" in joined
    assert ":/task/task.json:ro" in joined
    assert ":/result:rw" in joined
    assert "/var/run/docker.sock" not in joined
    assert "MONGODB" not in joined.upper()
    assert command[-1].startswith("Repair or create exactly one deterministic scraper")


def test_agent_file_tools_may_write_the_workspace_and_result(tmp_path: Path) -> None:
    # The pinned stock image sets HERMES_WRITE_SAFE_ROOT=/opt/data, so its
    # write_file/patch tools refused every write to /workspace and /result:
    # tasks ended in "the repository edit tools rejected writes to /workspace".
    # The rail stays on, pointed at exactly the directories a task may write.
    config = LauncherConfig(image=DIGEST, hermes_home=tmp_path / "hermes", timeout_seconds=600)
    command = DockerHermesLauncher(config).build_command(
        task(),
        workspace=tmp_path / "workspace",
        task_file=tmp_path / "task.json",
        output_dir=tmp_path / "output",
    )
    assert "--env=HERMES_WRITE_SAFE_ROOT=/workspace:/result:/opt/data" in command


def test_command_mounts_scoped_broker_token_without_embedding_secret(tmp_path: Path) -> None:
    token_file = tmp_path / "proxy-token"
    token_file.write_text("scoped-broker-token\n")
    token_file.chmod(0o600)
    config = LauncherConfig(
        image=DIGEST,
        hermes_home=tmp_path / "hermes",
        proxy_token_file=token_file,
    )

    command = DockerHermesLauncher(config).build_command(
        task(),
        workspace=tmp_path / "workspace",
        task_file=tmp_path / "task.json",
        output_dir=tmp_path / "output",
    )

    snapshot = tmp_path / "proxy-token.snapshot"
    assert f"--volume={snapshot.resolve()}:/task/proxy-token:ro" in command
    assert snapshot.read_text() == "scoped-broker-token\n"
    assert "scoped-broker-token" not in " ".join(command)


def test_startup_reconciliation_force_removes_all_managed_task_containers(
    tmp_path: Path, monkeypatch
) -> None:
    calls = []
    ps_results = ["container-a\ncontainer-b\n", ""]

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["ps", "-aq"]:
            return subprocess.CompletedProcess(argv, 0, stdout=ps_results.pop(0), stderr="")
        if argv[1:3] == ["rm", "-f"]:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected Docker command: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    launcher = DockerHermesLauncher(LauncherConfig(image=DIGEST, hermes_home=tmp_path))

    launcher.reconcile_orphans()

    assert calls == [
        ["docker", "ps", "-aq", "--filter", "label=spider-doctor.managed=true"],
        ["docker", "rm", "-f", "container-a", "container-b"],
        ["docker", "ps", "-aq", "--filter", "label=spider-doctor.managed=true"],
    ]


def test_launcher_rejects_insecure_broker_token_file(tmp_path: Path) -> None:
    token_file = tmp_path / "proxy-token"
    token_file.write_text("scoped-broker-token\n")
    token_file.chmod(0o644)

    with pytest.raises(ValueError, match="0600"):
        LauncherConfig(
            image=DIGEST,
            hermes_home=tmp_path / "hermes",
            proxy_token_file=token_file,
        )


def test_launcher_revalidates_broker_token_before_each_container(tmp_path: Path) -> None:
    token_file = tmp_path / "proxy-token"
    token_file.write_text("scoped-broker-token\n")
    token_file.chmod(0o600)
    config = LauncherConfig(
        image=DIGEST,
        hermes_home=tmp_path / "hermes",
        proxy_token_file=token_file,
    )
    token_file.chmod(0o644)

    with pytest.raises(ValueError, match="0600"):
        DockerHermesLauncher(config).build_command(
            task(),
            workspace=tmp_path / "workspace",
            task_file=tmp_path / "task.json",
            output_dir=tmp_path / "output",
        )


def test_result_normalizes_exact_workspace_mount_prefix() -> None:
    result = DockerHermesLauncher.parse_result(
        '{"status":"awaiting_review","summary":"fixed","changed_files":['
        '"/workspace/scrapers/example/meta.json",'
        '"/workspace/scrapers/example/scrape.py"],"tests":[],"errors":[]}'
    )

    assert result.changed_files == [
        "scrapers/example/meta.json",
        "scrapers/example/scrape.py",
    ]


def test_result_rejects_path_traversal(tmp_path: Path) -> None:
    launcher = DockerHermesLauncher(LauncherConfig(image=DIGEST, hermes_home=tmp_path))
    with pytest.raises(ValueError, match="unsafe changed file"):
        launcher.parse_result(
            '{"status":"awaiting_review","summary":"fixed","changed_files":["../secret"],"tests":[],"errors":[]}'
        )


RESULT_JSON = (
    '{"status":"awaiting_review","summary":"fixed","changed_files":'
    '["scrapers/example/scrape.py"],"tests":["tests/verify.py"],"errors":[]}'
)


def test_parse_result_extracts_json_embedded_in_hermes_noise() -> None:
    content = (
        "[hermes] WARNING: container entrypoint is not PID 1; falling back\n"
        "Done. Here is the result:\n```json\n" + RESULT_JSON + "\n```\nsession_id: abc\n"
    )

    result = DockerHermesLauncher.parse_result(content)

    assert result.summary == "fixed"
    assert result.changed_files == ["scrapers/example/scrape.py"]


def test_parse_result_skips_objects_that_are_not_doctor_results() -> None:
    content = 'Fetched {"name": "Example", "city": "Bern"} from meta.json.\n' + RESULT_JSON

    result = DockerHermesLauncher.parse_result(content)

    assert result.summary == "fixed"


def test_parse_result_error_carries_sanitized_excerpt() -> None:
    content = "\x1b[33m[hermes] WARNING\x1b[0m nothing useful here\n" + "x" * 5000

    with pytest.raises(ValueError, match="invalid JSON") as excinfo:
        DockerHermesLauncher.parse_result(content)

    message = str(excinfo.value)
    assert "\x1b" not in message
    assert "[hermes] WARNING nothing useful here" in message
    assert len(message) < 1500


def test_parse_result_reports_turn_limit_exhaustion() -> None:
    content = "I reached the maximum iterations (40) but couldn't summarize."

    with pytest.raises(ValueError, match="turn limit"):
        DockerHermesLauncher.parse_result(content)


def _fake_docker(tmp_path: Path, script: str) -> Path:
    binary = tmp_path / "fake-docker"
    binary.write_text("#!/bin/sh\n" + script)
    binary.chmod(0o700)
    return binary


def _run_dirs(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    hermes_home = tmp_path / "hermes"
    hermes_home.mkdir()
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    task_file = task_dir / "task.json"
    task_file.write_text("{}")
    (task_dir / "result-schema.json").write_text("{}")
    output_dir = task_dir / "result"
    output_dir.mkdir()
    return hermes_home, workspace, task_file, output_dir


def test_run_recovers_result_from_noisy_stdout_and_keeps_transcript(tmp_path: Path) -> None:
    hermes_home, workspace, task_file, output_dir = _run_dirs(tmp_path)
    docker = _fake_docker(
        tmp_path,
        "printf '[hermes] banner\\n%s\\n' '" + RESULT_JSON + "'\n"
        "echo 'deprecated .env' >&2\n",
    )
    config = LauncherConfig(
        image=DIGEST,
        hermes_home=hermes_home,
        docker_binary=str(docker),
        verify_network_policy=False,
    )

    result = DockerHermesLauncher(config).run(
        task(), workspace=workspace, task_file=task_file, output_dir=output_dir
    )

    assert result.summary == "fixed"
    assert "[hermes] banner" in (output_dir / "hermes-stdout.log").read_text()
    assert "deprecated .env" in (output_dir / "hermes-stderr.log").read_text()


def test_run_failure_names_missing_result_file_and_keeps_transcript(tmp_path: Path) -> None:
    hermes_home, workspace, task_file, output_dir = _run_dirs(tmp_path)
    docker = _fake_docker(tmp_path, "echo '[hermes] I gave up without writing anything'\n")
    config = LauncherConfig(
        image=DIGEST,
        hermes_home=hermes_home,
        docker_binary=str(docker),
        verify_network_policy=False,
    )

    with pytest.raises(ValueError, match="invalid JSON") as excinfo:
        DockerHermesLauncher(config).run(
            task(), workspace=workspace, task_file=task_file, output_dir=output_dir
        )

    assert "/result/result.json was not written" in str(excinfo.value)
    assert "I gave up" in (output_dir / "hermes-stdout.log").read_text()


def test_prompt_orders_result_file_before_final_message(tmp_path: Path) -> None:
    config = LauncherConfig(image=DIGEST, hermes_home=tmp_path / "hermes")
    command = DockerHermesLauncher(config).build_command(
        task(),
        workspace=tmp_path / "workspace",
        task_file=tmp_path / "task.json",
        output_dir=tmp_path / "output",
    )
    prompt = command[-1]

    assert "/result/result.json" in prompt
    assert prompt.index("/result/result.json") < prompt.index("final message")
    assert "turn" in prompt.lower()


def test_parse_result_recognises_hermes_turn_limit_wording() -> None:
    content = "⚠️  Reached maximum iterations (40). Requesting summary...\nI could not finish."

    with pytest.raises(ValueError, match="turn limit"):
        DockerHermesLauncher.parse_result(content)


def test_run_flags_results_written_after_the_turn_limit(tmp_path: Path) -> None:
    hermes_home, workspace, task_file, output_dir = _run_dirs(tmp_path)
    docker = _fake_docker(
        tmp_path,
        "printf 'Reached maximum iterations (40). Requesting summary...\\n%s\\n' '"
        + RESULT_JSON
        + "'\n",
    )
    config = LauncherConfig(
        image=DIGEST,
        hermes_home=hermes_home,
        docker_binary=str(docker),
        verify_network_policy=False,
    )

    result = DockerHermesLauncher(config).run(
        task(), workspace=workspace, task_file=task_file, output_dir=output_dir
    )

    assert result.summary == "fixed"
    assert result.metadata["turn_limit_hit"] is True
