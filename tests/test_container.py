import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from dev_worker.container import (
    MAX_STOP_CHARS,
    Container,
    ContainerError,
    ContainerExit,
    agent_command,
    mount_option,
    outcome_schema,
    review_command,
    review_prompt,
    stop_section,
    ticket_prompt,
    verdict_schema,
)
from dev_worker.repositories import OpenThread, PullRequestFeedback
from dev_worker.text import writable_text
from dev_worker.tickets import Ticket

FAKE_DOCKER = Path(__file__).with_name("fake_docker.py")
IMAGE = "example/agent:1.0.0"
NAME = re.compile(r"dev-worker-[0-9a-f]{32}")
OWNER = "/srv/instances/demo"
PLUGIN = Path("instance", "plugin")
COMMAND = ("claude", "-p", "Ticket: ABC-1")
OUTCOMES = ("done", "blocked", "needs_human", "abandoned")
DEADLINE = datetime(2026, 11, 17, 10, 30, tzinfo=UTC)
TICKET = Ticket(
    key="ABC-1",
    status="To Do",
    labels=(),
    blockers=(),
    title="Add a login page",
    description="The page asks for an email.\nThen a password.",
)


@pytest.fixture
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "record.jsonl"
    monkeypatch.setenv("FAKE_DOCKER_RECORD", str(path))
    return path


def answer(
    monkeypatch: pytest.MonkeyPatch,
    subcommand: str,
    *,
    stdout: str = "",
    stderr: str = "",
    code: int = 0,
    sleep: float = 0,
) -> None:
    prefix = f"FAKE_DOCKER_{subcommand.upper()}_"
    monkeypatch.setenv(f"{prefix}STDOUT", stdout)
    monkeypatch.setenv(f"{prefix}STDERR", stderr)
    monkeypatch.setenv(f"{prefix}EXIT", str(code))
    monkeypatch.setenv(f"{prefix}SLEEP", str(sleep))


def container(timeout: float = 60) -> Container:
    return Container(
        IMAGE, OWNER, command=[sys.executable, str(FAKE_DOCKER)], timeout=timeout
    )


def calls(record: Path) -> list[list[str]]:
    return [json.loads(line) for line in record.read_text("utf-8").splitlines()]


def test_check_access_asks_the_daemon_for_its_version(record: Path) -> None:
    container().check_access()

    assert calls(record) == [["version", "--format", "{{.Server.Version}}"]]


def test_a_daemon_that_cannot_be_reached_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "version", stderr="Cannot connect to the daemon\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().check_access()

    assert str(raised.value) == (
        "docker failed while reaching the Docker daemon: Cannot connect to the daemon"
    )


def test_docker_that_cannot_be_started_raises(tmp_path: Path) -> None:
    absent = Container(IMAGE, OWNER, command=[str(tmp_path / "no-docker")])

    with pytest.raises(ContainerError) as raised:
        absent.check_access()

    assert str(raised.value).startswith("docker could not be started: ")


def test_docker_that_does_not_answer_raises(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "version", sleep=5)

    with pytest.raises(ContainerError) as raised:
        container(timeout=0.5).check_access()

    assert str(raised.value) == (
        "docker did not answer within 0.5 seconds while reaching the Docker daemon"
    )


INSPECT = ["image", "inspect", "--format", "{{.Id}}", IMAGE]


def created(record: Path) -> str:
    """Return the name given to the one `docker create` call `record` holds."""
    (create,) = [call for call in calls(record) if call[0] == "create"]
    return create[create.index("--name") + 1]


def test_run_creates_one_named_disposable_container_of_its_owner_with_only_the_worktree_and_the_plugin_mounted_then_starts_it(
    record: Path, tmp_path: Path
) -> None:
    worktree = tmp_path / "worktree"

    container().run(worktree, 60, PLUGIN, COMMAND, {})

    _, create, start = calls(record)
    assert create[:5] == ["create", "--pull", "never", "--rm", "--name"]
    name = create[5]
    assert NAME.fullmatch(name)
    assert create[6:] == [
        "--label",
        f"dev-worker.instance={OWNER}",
        "--mount",
        f"type=bind,source={worktree},target=/workspace",
        "--mount",
        f"type=bind,source={PLUGIN},target=/plugin,readonly",
        "--workdir",
        "/workspace",
        IMAGE,
        *COMMAND,
    ]
    assert start == ["start", "--attach", name]


def test_run_passes_each_variable_by_name_only_and_its_value_through_docker_environment(
    record: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = tmp_path / "environment.json"
    monkeypatch.setenv("FAKE_DOCKER_ENV_PROBE", str(probe))
    environment = {"GH_TOKEN": "s3cret-gh", "TWG_SITE": "example.atlassian.net"}

    container().run(tmp_path, 60, PLUGIN, COMMAND, environment)

    _, create, _ = calls(record)
    image_at = create.index(IMAGE)
    assert create[image_at - 4 : image_at] == [
        "--env",
        "GH_TOKEN",
        "--env",
        "TWG_SITE",
    ]
    assert not any("s3cret-gh" in argument for argument in create)
    assert json.loads(probe.read_text("utf-8")) == environment


def test_run_hands_the_container_no_variable_of_the_worker_but_those_it_names(
    record: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORKER_ONLY_SECRET", "s3cret-worker")
    environment = {"CLAUDE_CODE_OAUTH_TOKEN": "s3cret-agent"}

    container().run(tmp_path, 60, PLUGIN, COMMAND, environment)

    _, create, _ = calls(record)
    options = create[: create.index(IMAGE)]
    assert [
        options[index + 1] for index, option in enumerate(options) if option == "--env"
    ] == ["CLAUDE_CODE_OAUTH_TOKEN"]
    assert not any(
        option in ("-e", "--env-file") or option.startswith("--env=")
        for option in options
    )
    assert not any(
        secret in argument
        for argument in create
        for secret in ("s3cret-agent", "s3cret-worker", "WORKER_ONLY_SECRET")
    )


def test_ticket_prompt_holds_the_key_title_ci_deadline_in_utc_and_description() -> None:
    deadline = datetime(
        2026, 11, 17, 11, 30, 5, 900000, tzinfo=timezone(timedelta(hours=1))
    )

    assert ticket_prompt(TICKET, deadline) == (
        "Ticket: ABC-1\n"
        "Title: Add a login page\n"
        "CI deadline: 2026-11-17T10:30:05Z\n"
        "\n"
        "Description:\n"
        "The page asks for an email.\nThen a password.\n"
    )


def test_outcome_schema_requires_one_of_the_outcomes_and_a_message() -> None:
    assert outcome_schema(OUTCOMES) == {
        "type": "object",
        "properties": {
            "outcome": {"type": "string", "enum": list(OUTCOMES)},
            "message": {"type": "string"},
        },
        "required": ["outcome", "message"],
        "additionalProperties": False,
    }


def test_agent_command_runs_claude_headless_with_the_rules_plugin_model_turns_and_schema() -> (
    None
):
    command = agent_command(
        TICKET, "# Worker\nRules.\n", 40, OUTCOMES, DEADLINE, "claude-opus-4-1"
    )

    assert command == (
        "claude",
        "-p",
        ticket_prompt(TICKET, DEADLINE),
        "--append-system-prompt",
        "# Worker\nRules.\n",
        "--plugin-dir",
        "/plugin",
        "--model",
        "claude-opus-4-1",
        "--max-turns",
        "40",
        "--permission-mode",
        "bypassPermissions",
        "--json-schema",
        json.dumps(outcome_schema(OUTCOMES)),
        "--output-format",
        "stream-json",
        "--verbose",
    )


def test_an_image_the_daemon_has_is_not_pulled(record: Path, tmp_path: Path) -> None:
    container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert calls(record)[0] == INSPECT
    assert [call[0] for call in calls(record)] == ["image", "create", "start"]


def test_an_image_the_daemon_lacks_is_pulled_before_the_container_is_created(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "image", stderr="No such image\n", code=1)

    container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    inspect, pull, create, start = calls(record)
    assert inspect == INSPECT
    assert pull == ["pull", IMAGE]
    assert create[0] == "create"
    assert start[0] == "start"


def test_an_image_that_cannot_be_pulled_raises_naming_why_and_creates_no_container(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "image", stderr="No such image\n", code=1)
    answer(monkeypatch, "pull", stderr="manifest unknown\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert str(raised.value) == (
        f"docker failed while pulling the image {IMAGE}: manifest unknown"
    )
    assert [call[0] for call in calls(record)] == ["image", "pull"]


def test_an_image_still_being_pulled_when_the_time_is_up_raises_and_creates_no_container(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "image", stderr="No such image\n", code=1)
    answer(monkeypatch, "pull", sleep=10)
    began = time.monotonic()

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 0.5, PLUGIN, COMMAND, {})

    assert time.monotonic() - began < 5
    assert str(raised.value) == (
        f"the image {IMAGE} was still being pulled when the run reached its ceiling"
    )
    assert [call[0] for call in calls(record)] in (["image"], ["image", "pull"])


def test_an_interrupted_pull_raises_again_without_removing_any_container(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "image", stderr="No such image\n", code=1)
    interrupt(monkeypatch, "pull")

    with pytest.raises(KeyboardInterrupt):
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert [call[0] for call in calls(record)] == ["image"]


def test_each_run_names_its_container_anew(record: Path, tmp_path: Path) -> None:
    container().run(tmp_path, 60, PLUGIN, COMMAND, {})
    first = created(record)
    record.unlink()
    container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert first != created(record)


def test_a_worktree_path_holding_a_comma_or_a_quote_is_mounted_whole() -> None:
    assert mount_option(Path("a,b")) == 'type=bind,"source=a,b",target=/workspace'
    assert mount_option(Path('a"b')) == 'type=bind,"source=a""b",target=/workspace'
    assert (
        mount_option(Path("a,b"), "/plugin", readonly=True)
        == 'type=bind,"source=a,b",target=/plugin,readonly'
    )


def test_a_container_that_cannot_be_created_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "create", stderr="Unable to find image\n", code=125)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert str(raised.value) == (
        "docker failed while creating the container: Unable to find image"
    )
    assert [call[0] for call in calls(record)] == ["image", "create"]


def test_a_container_whose_command_docker_cannot_run_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "start", stderr="exec failed\n", code=126)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert str(raised.value) == (
        "docker failed while running the container: exec failed"
    )
    assert [call[0] for call in calls(record)] == ["image", "create", "start"]


@pytest.mark.parametrize("code", [125, 126, 127])
def test_docker_exiting_with_a_code_of_its_own_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    answer(monkeypatch, "start", stderr="daemon error\n", code=code)

    with pytest.raises(
        ContainerError,
        match="^docker failed while running the container: daemon error$",
    ):
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})


@pytest.mark.parametrize("code", [0, 1, 124, 128])
def test_a_container_that_ends_gives_back_its_exit_code_and_output(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, code: int
) -> None:
    answer(
        monkeypatch, "start", stdout='{"type": "result"}', stderr="note\n", code=code
    )

    exited = container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert exited == ContainerExit(code, '{"type": "result"}', "note\n")


def test_a_container_still_running_when_the_time_is_up_is_removed_by_its_name(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "start", sleep=5)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 1.5, PLUGIN, COMMAND, {})

    name = created(record)
    assert [call[0] for call in calls(record)] == ["image", "create", "start", "rm"]
    assert calls(record)[-1] == ["rm", "--force", name]
    assert str(raised.value) == (
        f"the container {name} was still running when the run reached its ceiling "
        "and was removed"
    )


def test_the_time_spent_creating_the_container_counts_against_the_ceiling(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "create", sleep=2)
    answer(monkeypatch, "start", sleep=10)
    began = time.monotonic()

    with pytest.raises(ContainerError):
        container().run(tmp_path, 4, PLUGIN, COMMAND, {})

    assert time.monotonic() - began < 5.5
    assert "start" in [call[0] for call in calls(record)]


def test_a_ceiling_reached_while_the_container_is_created_removes_it_unstarted(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "create", sleep=1)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 0.5, PLUGIN, COMMAND, {})

    name = created(record)
    assert [call[0] for call in calls(record)] == ["image", "create", "rm"]
    assert calls(record)[-1] == ["rm", "--force", name]
    assert str(raised.value) == (
        f"the run reached its ceiling before the container {name} was started "
        "and was removed"
    )


def test_a_container_that_cannot_be_removed_when_the_ceiling_comes_before_its_start_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "create", sleep=1)
    answer(monkeypatch, "rm", stderr="permission denied\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 0.5, PLUGIN, COMMAND, {})

    name = created(record)
    assert str(raised.value) == (
        f"the run reached its ceiling before the container {name} was started "
        f"and could not be removed: docker failed while removing the container {name}: "
        "permission denied"
    )


def test_a_container_that_cannot_be_removed_when_the_time_is_up_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "start", sleep=5)
    answer(monkeypatch, "rm", stderr="permission denied\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().run(tmp_path, 1.5, PLUGIN, COMMAND, {})

    name = created(record)
    assert str(raised.value) == (
        f"the container {name} was still running when the run reached its ceiling "
        f"and could not be removed: docker failed while removing the container {name}: "
        "permission denied"
    )


def interrupt(monkeypatch: pytest.MonkeyPatch, subcommand: str) -> None:
    """Make `docker <subcommand>` raise `KeyboardInterrupt`; every other docker call runs as usual."""
    real_run = subprocess.run

    def run(arguments: list[str], **options: Any) -> Any:
        if arguments[2] == subcommand:
            raise KeyboardInterrupt
        return real_run(arguments, **options)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("subcommand", ["create", "start"])
def test_an_interrupted_run_removes_its_container_and_raises_again(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, subcommand: str
) -> None:
    interrupt(monkeypatch, subcommand)

    with pytest.raises(KeyboardInterrupt) as raised:
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    remove = calls(record)[-1]
    assert remove[:2] == ["rm", "--force"]
    assert NAME.fullmatch(remove[2])
    assert not hasattr(raised.value, "__notes__")


def test_an_interrupted_run_whose_container_cannot_be_removed_notes_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    interrupt(monkeypatch, "start")
    answer(monkeypatch, "rm", stderr="permission denied\n", code=1)

    with pytest.raises(KeyboardInterrupt) as raised:
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    name = created(record)
    note = (
        f"the container {name} could not be removed: docker failed while removing "
        f"the container {name}: permission denied"
    )
    assert raised.value.__notes__ == [note]


PS = ["ps", "--filter", f"label=dev-worker.instance={OWNER}", "--format", "{{.Names}}"]


def test_running_lists_the_containers_of_the_owner_by_name(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "ps", stdout="dev-worker-a\ndev-worker-b\n")

    assert container().running() == ["dev-worker-a", "dev-worker-b"]
    assert calls(record) == [PS]


def test_check_none_running_passes_when_no_container_of_the_owner_runs(
    record: Path,
) -> None:
    container().check_none_running()

    assert calls(record) == [PS]


@pytest.mark.parametrize(
    ("listed", "message"),
    [
        (
            "dev-worker-a\n",
            "the container dev-worker-a of the instance is still running",
        ),
        (
            "dev-worker-a\ndev-worker-b\n",
            "the containers dev-worker-a, dev-worker-b of the instance are still running",
        ),
    ],
)
def test_check_none_running_raises_naming_the_containers_still_running(
    record: Path, monkeypatch: pytest.MonkeyPatch, listed: str, message: str
) -> None:
    answer(monkeypatch, "ps", stdout=listed)

    with pytest.raises(ContainerError) as raised:
        container().check_none_running()

    assert str(raised.value) == message


def test_containers_that_cannot_be_listed_raise_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "ps", stderr="Cannot connect to the daemon\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().check_none_running()

    assert str(raised.value) == (
        "docker failed while listing the containers of the instance: "
        "Cannot connect to the daemon"
    )


def test_kill_running_kills_each_container_of_the_owner_still_running(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "ps", stdout="dev-worker-a\ndev-worker-b\n")

    container().kill_running()

    assert calls(record) == [PS, ["kill", "dev-worker-a"], ["kill", "dev-worker-b"]]


def test_kill_running_raises_on_the_first_container_it_cannot_kill(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, "ps", stdout="dev-worker-a\ndev-worker-b\n")
    answer(monkeypatch, "kill", stderr="permission denied\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().kill_running()

    assert str(raised.value) == (
        "docker failed while killing the container dev-worker-a: permission denied"
    )
    assert calls(record) == [PS, ["kill", "dev-worker-a"]]


def test_kill_running_kills_nothing_when_no_container_of_the_owner_runs(
    record: Path,
) -> None:
    container().kill_running()

    assert calls(record) == [PS]


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make the fake docker keep its containers, made 30 seconds after `run` asks."""
    path = tmp_path / "containers.json"
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(path))
    monkeypatch.setenv("FAKE_DOCKER_CREATION_DELAY", "30")
    return path


def left_over(daemon: Path) -> list[str]:
    """Name the containers the fake daemon made, or will make, and did not remove."""
    containers = json.loads(daemon.read_text("utf-8"))
    return [name for name, state in containers.items() if not state["removed"]]


def test_a_ceiling_reached_before_the_daemon_made_the_container_leaves_no_container(
    record: Path, daemon: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "run", sleep=10)
    answer(monkeypatch, "start", sleep=10)

    with pytest.raises(ContainerError):
        container().run(tmp_path, 0.5, PLUGIN, COMMAND, {})

    assert left_over(daemon) == []


def interrupt_once_the_container_is_asked_to_start(
    record: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make `docker run` or `docker start` raise `KeyboardInterrupt` once it reached the fake.

    The docker client is stopped with the interruption; every other docker call runs as usual.
    """
    real_run = subprocess.run

    def run(arguments: list[str], **options: Any) -> Any:
        if arguments[2] not in ("run", "start"):
            return real_run(arguments, **options)
        before = len(calls(record)) if record.exists() else 0
        client = subprocess.Popen(
            arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        while not record.exists() or len(calls(record)) == before:
            time.sleep(0.05)
        client.kill()
        client.wait()
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", run)


def test_an_interruption_before_the_daemon_made_the_container_leaves_no_container(
    record: Path, daemon: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "run", sleep=10)
    answer(monkeypatch, "start", sleep=10)
    interrupt_once_the_container_is_asked_to_start(record, monkeypatch)

    with pytest.raises(KeyboardInterrupt):
        container().run(tmp_path, 60, PLUGIN, COMMAND, {})

    assert left_over(daemon) == []


def test_run_mounts_the_worktree_read_only_when_asked(
    record: Path, tmp_path: Path
) -> None:
    worktree = tmp_path / "review"

    container().run(worktree, 60, PLUGIN, COMMAND, {}, readonly=True)

    _, create, _ = calls(record)
    assert create[create.index("--mount") + 1] == (
        f"type=bind,source={worktree},target=/workspace,readonly"
    )


def test_verdict_schema_requires_whether_reviewed_a_reason_and_a_list_of_defects() -> (
    None
):
    assert verdict_schema() == {
        "type": "object",
        "properties": {
            "reviewed": {"type": "boolean"},
            "reason": {"type": "string"},
            "defects": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string"},
                        "line": {"type": "integer", "minimum": 1},
                        "summary": {"type": "string"},
                    },
                    "required": ["file", "line", "summary"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["reviewed", "reason", "defects"],
        "additionalProperties": False,
    }


def test_review_prompt_names_the_base_and_head_commits_and_no_pull_request() -> None:
    prompt = review_prompt("b" * 40, "h" * 40)

    assert f"git diff {'b' * 40}...{'h' * 40}" in prompt
    assert f"HEAD is the head commit {'h' * 40}" in prompt
    assert "pull request is named" in prompt
    assert "reachable defects" in prompt


def test_review_prompt_keeps_the_review_off_gh_and_asks_for_reviewed_false_when_it_could_not_be_done() -> (
    None
):
    prompt = review_prompt("b" * 40, "h" * 40)

    assert "CI of the change has already passed" in prompt
    assert "do not run `gh`" in prompt
    assert "`reviewed` is false, `reason` says why" in prompt


def test_review_command_runs_the_reviewer_agent_headless_with_its_model_turns_and_schema() -> (
    None
):
    command = review_command("b" * 40, "h" * 40, 25, "sonnet")

    assert command == (
        "claude",
        "-p",
        review_prompt("b" * 40, "h" * 40),
        "--agent",
        "atelier:reviewer",
        "--plugin-dir",
        "/plugin",
        "--model",
        "sonnet",
        "--max-turns",
        "25",
        "--permission-mode",
        "bypassPermissions",
        "--json-schema",
        json.dumps(verdict_schema()),
        "--output-format",
        "json",
    )


def test_ticket_prompt_gives_each_required_field_a_section_after_the_description() -> (
    None
):
    ticket = replace(
        TICKET,
        fields=(("Acceptance criteria", "It logs in."), ("Environment", "Staging")),
    )

    assert ticket_prompt(ticket, DEADLINE).endswith(
        "Description:\n"
        "The page asks for an email.\nThen a password.\n"
        "Acceptance criteria:\nIt logs in.\n"
        "Environment:\nStaging\n"
    )


def red(*names: str) -> PullRequestFeedback:
    return PullRequestFeedback(names, ())


def test_stop_section_lists_the_reason_the_red_checks_and_the_open_threads() -> None:
    feedback = PullRequestFeedback(
        ("build", "lint"),
        (
            OpenThread("src/a.py", 3, ("Fix.\nNow.", "Agreed."), "PRRT_a"),
            OpenThread("src/b.py", None, ("Why?",), "PRRT_b"),
        ),
    )

    assert stop_section("Reason.", feedback) == (
        "What stopped the previous run:\n"
        "Reason.\n"
        "Red checks:\n"
        "- build\n"
        "- lint\n"
        "Open review threads:\n"
        "- src/a.py:3 (thread PRRT_a)\n"
        "  Fix.\n"
        "  Now.\n"
        "  Agreed.\n"
        "- src/b.py (thread PRRT_b)\n"
        "  Why?\n"
    )


@pytest.mark.parametrize("feedback", [None, PullRequestFeedback((), ())])
def test_stop_section_without_items_has_no_group_heading(
    feedback: PullRequestFeedback | None,
) -> None:
    assert stop_section("Reason.", feedback) == (
        "What stopped the previous run:\nReason.\n"
    )


def test_stop_section_omits_an_empty_group_of_threads() -> None:
    assert "Open review threads" not in stop_section("Reason.", red("build"))


def test_stop_section_omits_an_empty_group_of_checks() -> None:
    feedback = PullRequestFeedback((), (OpenThread("a.py", 1, ("Fix.",), "PRRT_a"),))

    assert "Red checks" not in stop_section("Reason.", feedback)


@pytest.mark.parametrize("count", [9, 10, 99, 100, 5000])
def test_stop_section_of_many_items_stays_bound_and_counts_those_left_out(
    count: int,
) -> None:
    names = tuple(f"check-{rank:04}-{'n' * 200}" for rank in range(count))

    section = stop_section("Reason.", red(*names))

    assert len(section) <= MAX_STOP_CHARS
    kept = section.count("- check-")
    left_out = re.search(r"(\d+) more items left out\.\n\Z", section)
    assert (int(left_out.group(1)) if left_out else 0) == count - kept


def test_stop_section_cuts_a_huge_reason_alone_to_the_bound() -> None:
    section = stop_section("x" * (2 * MAX_STOP_CHARS), None)

    assert len(section) == MAX_STOP_CHARS
    assert section.endswith("x\n")


def test_stop_section_cuts_a_huge_reason_and_keeps_room_to_count_the_items() -> None:
    section = stop_section("x" * (2 * MAX_STOP_CHARS), red("a" * 100, "b" * 100, "c"))

    assert len(section) <= MAX_STOP_CHARS
    assert section.endswith("x\n3 more items left out.\n")


def test_stop_section_leaves_out_a_huge_first_item_and_those_after_it() -> None:
    section = stop_section("Reason.", red("y" * MAX_STOP_CHARS, "z"))

    assert section == (
        "What stopped the previous run:\nReason.\n2 more items left out.\n"
    )


def test_stop_section_keeps_the_checks_before_a_huge_check() -> None:
    assert stop_section("Reason.", red("build", "y" * MAX_STOP_CHARS)) == (
        "What stopped the previous run:\n"
        "Reason.\n"
        "Red checks:\n"
        "- build\n"
        "1 more items left out.\n"
    )


def test_stop_section_keeps_the_checks_before_a_huge_thread_and_cuts_it() -> None:
    feedback = PullRequestFeedback(
        ("build",), (OpenThread("a.py", 1, ("y" * MAX_STOP_CHARS,), "PRRT_a"),)
    )

    section = stop_section("Reason.", feedback)

    assert section.startswith(
        "What stopped the previous run:\n"
        "Reason.\n"
        "Red checks:\n"
        "- build\n"
        "Open review threads:\n"
        "- a.py:1 (thread PRRT_a)\n"
    )
    assert section.endswith(f"\n{THREAD_CUT_MARK}\n")


def test_stop_section_keeps_a_last_item_that_fits_exactly() -> None:
    name = "a" * (len("1 more items left out.\n") - len("Red checks:\n- \n"))

    section = stop_section("x" * MAX_STOP_CHARS, red(name))

    assert len(section) == MAX_STOP_CHARS
    assert section.endswith(f"Red checks:\n- {name}\n")


def test_stop_section_leaves_out_a_last_item_one_character_too_long() -> None:
    name = "a" * (len("1 more items left out.\n") - len("Red checks:\n- \n") + 1)

    section = stop_section("x" * MAX_STOP_CHARS, red(name))

    assert len(section) == MAX_STOP_CHARS
    assert section.endswith("x\n1 more items left out.\n")


def in_thread_comment(text: str) -> PullRequestFeedback:
    return PullRequestFeedback((), (OpenThread("a.py", 1, (text,), "PRRT_a"),))


def in_thread_path(text: str) -> PullRequestFeedback:
    return PullRequestFeedback((), (OpenThread(text, 1, ("Fix.",), "PRRT_a"),))


@pytest.mark.parametrize("character", ["\x00", "\ud800"], ids=["nul", "surrogate"])
@pytest.mark.parametrize(
    "place",
    [
        lambda text: (text, None),
        lambda text: ("Reason.", red(text)),
        lambda text: ("Reason.", in_thread_comment(text)),
        lambda text: ("Reason.", in_thread_path(text)),
    ],
    ids=["stopped", "check_name", "thread_comment", "thread_path"],
)
def test_stop_section_is_already_writable_and_within_the_bound(
    character: str,
    place: Callable[[str], tuple[str, PullRequestFeedback | None]],
) -> None:
    stopped, feedback = place(character * (MAX_STOP_CHARS // 2))

    section = stop_section(stopped, feedback)

    assert writable_text(section) == section
    assert len(section) <= MAX_STOP_CHARS


def test_stop_section_keeps_room_to_count_what_follows_an_item_filling_the_bound() -> (
    None
):
    filling = "y" * (MAX_STOP_CHARS - len(stop_section("Reason.", red(""))))

    section = stop_section("Reason.", red(filling, "z"))

    assert len(section) <= MAX_STOP_CHARS
    assert filling not in section


THREAD_ITEM_BOUND = 4_000
THREAD_CUT_MARK = "[cut at the prompt limit]"
THREAD_LINE = "- a.py:1 (thread PRRT_a)\n"
COMMENT_FILLING_THE_ITEM = "y" * (THREAD_ITEM_BOUND - len(THREAD_LINE) - len("  \n"))


def thread_item(section: str, line: str = THREAD_LINE) -> str:
    """Return the item of `section` opening on `line`, up to the next item or the count."""
    rest = section[section.index(line) :]
    end = re.search(r"\n(?=- |\d+ more items left out\.\n\Z)", rest)
    return rest[: end.end()] if end else rest


def left_out_count(section: str) -> int:
    """Return the count on the last line of `section`, 0 without that line."""
    line = re.search(r"(\d+) more items left out\.\n\Z", section)
    return int(line.group(1)) if line else 0


@pytest.mark.parametrize(
    "comments",
    [
        ("y" * (2 * MAX_STOP_CHARS),),
        (COMMENT_FILLING_THE_ITEM + "y",),
        ("y" * 3_000, "z" * 3_000),
    ],
    ids=["twice_the_section", "one_over_the_item", "two_comments"],
)
def test_stop_section_cuts_a_long_thread_and_keeps_its_id(
    comments: tuple[str, ...],
) -> None:
    feedback = PullRequestFeedback((), (OpenThread("a.py", 1, comments, "PRRT_a"),))

    section = stop_section("Reason.", feedback)

    assert THREAD_LINE in section
    item = thread_item(section)
    assert len(item) <= THREAD_ITEM_BOUND
    assert item.splitlines()[-1] == THREAD_CUT_MARK
    assert left_out_count(section) == 0


@pytest.mark.parametrize("character", ["\x00", "\ud800"], ids=["nul", "surrogate"])
def test_stop_section_measures_a_thread_after_escaping_it(character: str) -> None:
    comment = character * (THREAD_ITEM_BOUND - 100)
    feedback = PullRequestFeedback((), (OpenThread("a.py", 1, (comment,), "PRRT_a"),))

    section = stop_section("Reason.", feedback)

    assert THREAD_LINE in section
    item = thread_item(section)
    assert writable_text(section) == section
    assert len(item) <= THREAD_ITEM_BOUND
    assert item.splitlines()[-1] == THREAD_CUT_MARK


@pytest.mark.parametrize(
    "comment", ["Fix.", COMMENT_FILLING_THE_ITEM], ids=["short", "fills_the_item"]
)
def test_stop_section_leaves_a_thread_within_its_bound_unchanged(comment: str) -> None:
    feedback = PullRequestFeedback((), (OpenThread("a.py", 1, (comment,), "PRRT_a"),))

    section = stop_section("Reason.", feedback)

    assert section == (
        "What stopped the previous run:\n"
        "Reason.\n"
        "Open review threads:\n"
        f"{THREAD_LINE}"
        f"  {comment}\n"
    )


@pytest.mark.parametrize(
    "comment", ["Fix.", "y" * (2 * MAX_STOP_CHARS)], ids=["short", "huge"]
)
def test_stop_section_lists_the_only_thread_after_a_huge_reason(comment: str) -> None:
    feedback = PullRequestFeedback((), (OpenThread("a.py", 1, (comment,), "PRRT_a"),))

    section = stop_section("x" * (2 * MAX_STOP_CHARS), feedback)

    assert len(section) <= MAX_STOP_CHARS
    assert THREAD_LINE in section
    assert left_out_count(section) == 0


@pytest.mark.parametrize(
    "stopped", ["Reason.", "x" * (2 * MAX_STOP_CHARS)], ids=["short", "huge"]
)
@pytest.mark.parametrize(
    "checks",
    [
        tuple(f"check-{rank:04}-{'n' * 200}" for rank in range(500)),
        ("check-huge-" + "n" * (2 * MAX_STOP_CHARS), "check-after"),
    ],
    ids=["many_checks", "huge_check"],
)
@pytest.mark.parametrize(
    "comment", ["Fix.", "y" * (2 * MAX_STOP_CHARS)], ids=["short", "huge"]
)
def test_stop_section_always_lists_the_first_thread_and_counts_those_left_out(
    stopped: str, checks: tuple[str, ...], comment: str
) -> None:
    feedback = PullRequestFeedback(
        checks,
        (
            OpenThread("a.py", 1, (comment,), "PRRT_a"),
            OpenThread("b.py", 2, ("Second.",), "PRRT_b"),
        ),
    )

    section = stop_section(stopped, feedback)

    assert len(section) <= MAX_STOP_CHARS
    assert THREAD_LINE in section
    kept = section.count("- check-") + section.count("(thread PRRT_")
    assert left_out_count(section) == len(checks) + 2 - kept
    if "- check-" in section:
        assert section.rindex("- check-") < section.index("Open review threads:\n")


def test_ticket_prompt_without_a_previous_stop_is_unchanged() -> None:
    expected = (
        "Ticket: ABC-1\n"
        "Title: Add a login page\n"
        "CI deadline: 2026-11-17T10:30:00Z\n"
        "\n"
        "Description:\nThe page asks for an email.\nThen a password.\n"
    )

    assert ticket_prompt(TICKET, DEADLINE) == expected
    assert ticket_prompt(TICKET, DEADLINE, "") == expected


def test_ticket_prompt_closes_on_the_previous_stop_after_a_blank_line() -> None:
    section = stop_section("Reason.", None)

    assert ticket_prompt(TICKET, DEADLINE, section) == (
        f"{ticket_prompt(TICKET, DEADLINE)}\n{section}"
    )


def test_agent_command_carries_the_previous_stop_in_its_prompt() -> None:
    section = stop_section("Reason.", None)

    command = agent_command(TICKET, "Rules", 5, OUTCOMES, DEADLINE, "opus", section)

    assert command[2] == ticket_prompt(TICKET, DEADLINE, section)


def test_tool_command_runs_a_disposable_container_with_no_network_and_only_the_safe_directory_setting(
    tmp_path: Path,
) -> None:
    arguments = container().tool_command(tmp_path, readonly=True)

    assert arguments[:2] == [sys.executable, str(FAKE_DOCKER)]
    name = arguments[arguments.index("--name") + 1]
    assert NAME.fullmatch(name)
    assert arguments[2:] == [
        "run",
        "--rm",
        "--interactive",
        "--network",
        "none",
        "--name",
        name,
        "--label",
        f"dev-worker.instance={OWNER}",
        "--mount",
        mount_option(tmp_path, readonly=True),
        "--workdir",
        "/workspace",
        "--env",
        "GIT_CONFIG_COUNT=1",
        "--env",
        "GIT_CONFIG_KEY_0=safe.directory",
        "--env",
        "GIT_CONFIG_VALUE_0=/workspace",
        IMAGE,
    ]


def test_run_tool_gives_docker_only_the_environment_it_is_handed_and_returns_stdout(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inherited = tmp_path / "inherited.jsonl"
    answer(monkeypatch, "run", stdout="done\n")
    monkeypatch.setenv("WORKER_SECRET", "s3cret")
    environment = {
        "PATH": "",
        "SYSTEMROOT": "",
        "FAKE_DOCKER_RECORD": str(record),
        "FAKE_DOCKER_RUN_STDOUT": "done\n",
        "FAKE_DOCKER_RUN_ENV": str(inherited),
    }

    stdout = container().run_tool(tmp_path, ("git", "status"), 5, environment)

    assert stdout == "done\n"
    [call] = calls(record)
    assert call[0] == "run"
    assert call[-3:] == [IMAGE, "git", "status"]
    assert "WORKER_SECRET" not in json.loads(inherited.read_text("utf-8"))


def test_run_tool_in_an_image_lacking_the_program_raises_naming_it(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "run", stderr="sh: 1: git: not found\n", code=127)

    with pytest.raises(ContainerError) as raised:
        container().run_tool(tmp_path, ("sh", "-c", "git add"), 5, dict(os.environ))

    assert str(raised.value) == (
        f"the image {IMAGE} cannot run sh: sh: 1: git: not found"
    )


def test_run_tool_whose_command_fails_raises_naming_why(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "run", stderr="fatal: refused\n", code=1)

    with pytest.raises(ContainerError) as raised:
        container().run_tool(tmp_path, ("git", "add"), 5, dict(os.environ))

    [call] = calls(record)
    name = call[call.index("--name") + 1]
    assert str(raised.value) == (
        f"docker failed while running git in the container {name}: fatal: refused"
    )


def test_run_tool_still_running_when_the_time_is_up_is_removed_by_its_name(
    record: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answer(monkeypatch, "run", sleep=5)

    with pytest.raises(ContainerError) as raised:
        container().run_tool(tmp_path, ("git", "add"), 1.5, dict(os.environ))

    run_call, remove_call = calls(record)
    name = run_call[run_call.index("--name") + 1]
    assert remove_call == ["rm", "--force", name]
    assert str(raised.value) == (
        f"the container {name} did not end within 1.5 seconds and was removed"
    )


def test_run_tool_with_docker_that_cannot_be_started_raises(tmp_path: Path) -> None:
    absent = Container(IMAGE, OWNER, command=[str(tmp_path / "no-docker")])

    with pytest.raises(ContainerError) as raised:
        absent.run_tool(tmp_path, ("git", "add"), 5, dict(os.environ))

    assert str(raised.value).startswith("docker could not be started: ")
