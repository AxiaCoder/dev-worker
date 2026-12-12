"""The disposable container of a run, driven through the `docker` command line.

A run pulls its image when the daemon does not have it, within the time left in the
run, then creates one container with `docker create --rm`, the worktree bind-mounted at
`WORKDIR`, read only for a guard review, and the plugin checkout bind-mounted read only
at `PLUGIN_DIR`, nothing else mounted, then starts it; `--rm` has Docker remove it once
it ends. The container runs Claude Code headless on the ticket (see `agent_command`), or
on the review of a change (see `review_command`); what
it writes to stdout and its exit code are handed back (see `ContainerExit`). It
receives no environment variable but those the run names, whose values never appear on
the docker command line. A rescue also runs git in disposable tool containers of the same
image, with no network and no token (see `Container.tool_command`). The container is named, so that a run reaching its duration ceiling, or
interrupted, can remove it by force: created before it is started, it exists by then,
and once removed it can no longer start. It is labelled
`OWNER_LABEL` with the instance that started it, so that the running containers of an
instance can be listed and killed. Every docker call other than the pull and the run of
the container is bounded by
`DOCKER_TIMEOUT_SECONDS` (60 seconds).
"""

import csv
import io
import json
import os
import subprocess
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from textwrap import indent
from typing import NoReturn

from dev_worker.github import failure_reason
from dev_worker.repositories import OpenThread, PullRequestFeedback
from dev_worker.text import writable_text
from dev_worker.tickets import Ticket

DOCKER_TIMEOUT_SECONDS = 60.0
WORKDIR = "/workspace"
PLUGIN_DIR = "/plugin"
AGENT_PROGRAM = "claude"
NAME_PREFIX = "dev-worker-"
OWNER_LABEL = "dev-worker.instance"
DOCKER_FAILURE_CODES = (125, 126, 127)
MISSING_COMMAND_CODE = 127
SAFE_DIRECTORY_SETTINGS = (
    "GIT_CONFIG_COUNT=1",
    "GIT_CONFIG_KEY_0=safe.directory",
    f"GIT_CONFIG_VALUE_0={WORKDIR}",
)
REVIEWER_AGENT = "atelier:reviewer"
DEFECT_FIELDS = ("file", "line", "summary")
MAX_STOP_CHARS = 16_000
STOP_HEADING = "What stopped the previous run:\n"
RED_CHECKS_HEADING = "Red checks:\n"
OPEN_THREADS_HEADING = "Open review threads:\n"
THREAD_COMMENT_INDENT = "  "
MAX_THREAD_CHARS = 4_000
THREAD_CUT_MARK = "[cut at the prompt limit]"


class ContainerError(Exception):
    """Raised when Docker cannot be reached, or a container cannot be run or stopped.

    The message is a sentence saying why.
    """


@dataclass(frozen=True)
class ContainerExit:
    """How a container that ran ended: its exit code, and what it wrote to stdout and stderr."""

    code: int
    stdout: str
    stderr: str


def _thread_item(thread: OpenThread) -> str:
    """Return the writable list item of `thread`, at most `MAX_THREAD_CHARS` characters.

    The item opens on `- path:line (thread <id>)`, or `- path (thread <id>)` without a
    line, then holds its comments indented. Measured once escaped (see `writable_text`),
    an item over the bound has its comments cut and ends on the line `THREAD_CUT_MARK`;
    a path too long for the bound is cut too, the line and the id always kept.
    """
    path = writable_text(thread.path)
    line = "" if thread.line is None else f":{thread.line}"
    place_end = writable_text(f"{line} (thread {thread.thread_id})\n")
    comments = writable_text(
        "".join(
            f"{indent(comment, THREAD_COMMENT_INDENT)}\n" for comment in thread.comments
        )
    )
    item = f"- {path}{place_end}{comments}"
    if len(item) <= MAX_THREAD_CHARS:
        return item
    mark = f"{THREAD_CUT_MARK}\n"
    room = MAX_THREAD_CHARS - len(mark) - len("\n")
    head = f"- {path[: room - len('- ') - len(place_end)]}{place_end}"
    kept = f"{head}{comments[: room - len(head)]}".rstrip("\n")
    return f"{kept}\n{mark}"


def _left_out(count: int) -> str:
    """Return the final line saying `count` items did not fit."""
    return f"{count} more items left out.\n"


def _with_leading_items(
    section: str, heading: str, items: Sequence[str], held: int, after: int
) -> tuple[str, int]:
    """Return `section` with the leading `items` that fit, and how many were added.

    `heading` precedes the first one added. Adding stops at the first item that would
    not leave `held` characters free under `MAX_STOP_CHARS`, plus the room of the line
    counting the items not added and the `after` items that follow them.
    """
    for rank, item in enumerate(items):
        added = item if rank else heading + item
        remaining = len(items) - rank - 1 + after
        needed = len(_left_out(remaining)) if remaining else 0
        if len(section) + len(added) + held + needed > MAX_STOP_CHARS:
            return section, rank
        section += added
    return section, len(items)


def stop_section(stopped: str, feedback: PullRequestFeedback | None) -> str:
    """Return the prompt section telling a run what stopped the previous one, at most `MAX_STOP_CHARS` characters.

    It holds `stopped`, then the red checks and the open review threads of `feedback`, an
    empty group having no heading. The first thread is always listed: its room is held
    before `stopped` and the checks are placed. Each thread is bounded (see
    `_thread_item`). Other items are added whole and in order; within a group, once the
    next one does not fit, it and those after it are left out, and a final line gives
    their exact count. `stopped` is cut when it leaves no room for the first thread and
    that line. The returned text is writable as UTF-8 (see `writable_text`).
    """
    checks = [
        writable_text(f"- {name}\n")
        for name in (feedback.red_checks if feedback else ())
    ]
    threads = [
        _thread_item(thread) for thread in (feedback.threads if feedback else ())
    ]
    first_thread = f"{OPEN_THREADS_HEADING}{threads[0]}" if threads else ""
    later_threads = threads[1:]
    item_count = len(checks) + len(threads)
    count_room = len(_left_out(item_count)) if item_count else 0
    room = (
        MAX_STOP_CHARS - len(STOP_HEADING) - len("\n") - len(first_thread) - count_room
    )
    section = f"{STOP_HEADING}{writable_text(stopped)[:room]}\n"
    section, listed_checks = _with_leading_items(
        section, RED_CHECKS_HEADING, checks, len(first_thread), len(later_threads)
    )
    left_out_checks = len(checks) - listed_checks
    section, listed_threads = _with_leading_items(
        section + first_thread, "", later_threads, 0, left_out_checks
    )
    left_out = left_out_checks + len(later_threads) - listed_threads
    return section + _left_out(left_out) if left_out else section


def ticket_prompt(
    ticket: Ticket, ci_deadline: datetime, previous_stop: str = ""
) -> str:
    """Return the prompt of a run on `ticket`: its key, title, CI deadline, description, required fields and what stopped the previous run.

    `ci_deadline` is an aware datetime, written in UTC to the second as
    `YYYY-MM-DDTHH:MM:SSZ`. Each required field follows the description as a section of
    its own, its shown name then its text, in the ticket's order. `previous_stop`, a
    `stop_section`, closes the prompt after a blank line; empty, it adds nothing.
    """
    deadline = ci_deadline.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sections = "".join(f"{name}:\n{text}\n" for name, text in ticket.fields)
    closing = f"\n{previous_stop}" if previous_stop else ""
    return (
        f"Ticket: {ticket.key}\n"
        f"Title: {ticket.title}\n"
        f"CI deadline: {deadline}\n"
        "\n"
        f"Description:\n{ticket.description}\n"
        f"{sections}"
        f"{closing}"
    )


def outcome_schema(outcomes: Sequence[str]) -> dict[str, object]:
    """Return the JSON schema of the outcome a run ends on.

    The outcome is an object holding exactly `outcome`, one of `outcomes`, and `message`,
    a string: the summary of the work on `done`, the reason otherwise.
    """
    return {
        "type": "object",
        "properties": {
            "outcome": {"type": "string", "enum": list(outcomes)},
            "message": {"type": "string"},
        },
        "required": ["outcome", "message"],
        "additionalProperties": False,
    }


def agent_command(
    ticket: Ticket,
    rules: str,
    max_turns: int,
    outcomes: Sequence[str],
    ci_deadline: datetime,
    model: str,
    previous_stop: str = "",
) -> tuple[str, ...]:
    """Return the command that runs Claude Code headless on `ticket` in the container.

    The prompt carries `ci_deadline` and `previous_stop` (see `ticket_prompt`). `rules` is appended to its
    system prompt, `max_turns` caps its turns and `outcomes`
    are the outcomes it may end on (see `outcome_schema`); it loads the plugin mounted at
    `PLUGIN_DIR`, runs on `model`, passed by `--model`, runs in `bypassPermissions` mode, never prompting for a permission, and
    writes its events as JSON lines, its result last.
    """
    return (
        AGENT_PROGRAM,
        "-p",
        ticket_prompt(ticket, ci_deadline, previous_stop),
        "--append-system-prompt",
        rules,
        "--plugin-dir",
        PLUGIN_DIR,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        "bypassPermissions",
        "--json-schema",
        json.dumps(outcome_schema(outcomes)),
        "--output-format",
        "stream-json",
        "--verbose",
    )


def verdict_schema() -> dict[str, object]:
    """Return the JSON schema of the verdict a guard review ends on.

    The verdict is an object holding exactly `reviewed`, a boolean, `reason`, a string,
    and `defects`, a list of objects each holding exactly `file`, a string, `line`, an
    integer from 1, and `summary`, a string. `reviewed` false means the review did not
    take place, `reason` saying why; `reviewed` true with an empty list means the review
    found no reachable defect.
    """
    defect = {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "line": {"type": "integer", "minimum": 1},
            "summary": {"type": "string"},
        },
        "required": list(DEFECT_FIELDS),
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "reviewed": {"type": "boolean"},
            "reason": {"type": "string"},
            "defects": {"type": "array", "items": defect},
        },
        "required": ["reviewed", "reason", "defects"],
        "additionalProperties": False,
    }


def review_prompt(base: str, head: str) -> str:
    """Return the prompt of a guard review of the change from the commit `base` to the commit `head`."""
    return (
        "Review the change checked out, read only, in the current directory: a git "
        f"repository whose HEAD is the head commit {head}. The change runs from the "
        f"base commit {base} to that head commit; read it locally with "
        f"`git diff {base}...{head}` and `git log {base}..{head}`, and read the files "
        "around it as you need.\n"
        "\n"
        "The CI of the change has already passed. `gh` and the network are not "
        "available: no pull request is named and no token is given, so do not run `gh` "
        "or reach the network, and review only from the local git diff. Change nothing: "
        "the checkout is read only.\n"
        "\n"
        "Judge only reachable defects: a bug, a security flaw or a broken behaviour that "
        "a real input or a real use of the code can reach. Leave style, naming and "
        "suggestions out.\n"
        "\n"
        "Answer by the schema. When the review was done, `reviewed` is true, `reason` "
        "is empty and `defects` holds one entry per reachable defect, with the path of "
        "its file relative to the repository root, its line in the head commit and a "
        "one-sentence summary; an empty list when there is none. When the review could "
        "not be done, `reviewed` is false, `reason` says why and `defects` is empty: "
        "never an empty list in place of a review that did not take place.\n"
    )


def review_command(base: str, head: str, max_turns: int, model: str) -> tuple[str, ...]:
    """Return the command that runs the guard review of the change from the commit `base` to the commit `head`.

    Claude Code runs headless as the `REVIEWER_AGENT` of the plugin mounted at
    `PLUGIN_DIR` (see `review_prompt`) on `model`, passed by `--model`, `max_turns`
    capping its turns, in
    `bypassPermissions` mode, and answers in JSON by `verdict_schema`.
    """
    return (
        AGENT_PROGRAM,
        "-p",
        review_prompt(base, head),
        "--agent",
        REVIEWER_AGENT,
        "--plugin-dir",
        PLUGIN_DIR,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        "bypassPermissions",
        "--json-schema",
        json.dumps(verdict_schema()),
        "--output-format",
        "json",
    )


def mount_option(source: Path, target: str = WORKDIR, readonly: bool = False) -> str:
    """Return the `--mount` value binding the directory `source` at `target`, read only if `readonly`.

    Each field is quoted as CSV when it needs to be, so a path holding a comma or a
    quote is passed whole.
    """
    fields = ["type=bind", f"source={source}", f"target={target}"]
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow(
        [*fields, "readonly"] if readonly else fields
    )
    return buffer.getvalue()


class Container:
    """The container a run of the instance `owner` starts from `image`."""

    def __init__(
        self,
        image: str,
        owner: str,
        command: Sequence[str] = ("docker",),
        timeout: float = DOCKER_TIMEOUT_SECONDS,
    ) -> None:
        """Keep what later calls need; nothing is run yet.

        `owner` names the instance, and is the value of `OWNER_LABEL` on the containers
        it runs. `timeout` bounds, in seconds, each docker call other than the pull of the
        image and the run of the container, which the time left in the run bounds.
        """
        self._image = image
        self._owner = owner
        self._command = tuple(command)
        self._timeout = timeout

    def check_access(self) -> None:
        """Ask the Docker daemon for its version; raise `ContainerError` when it cannot answer."""
        self._docker(
            "reaching the Docker daemon", "version", "--format", "{{.Server.Version}}"
        )

    def run(
        self,
        worktree: Path,
        time_left: float,
        plugin: Path,
        command: Sequence[str],
        environment: Mapping[str, str],
        readonly: bool = False,
    ) -> ContainerExit:
        """Run `command` in a new container with `worktree` mounted, wait for it to end and return how it ended.

        `worktree` is mounted at `WORKDIR`, read only when `readonly` is true. The plugin
        checkout `plugin` is mounted read only at `PLUGIN_DIR`. The container
        receives the variables of `environment`, by name and value, and no other; the
        values are handed to docker through its environment, never on its command line.

        The image is pulled when it is missing, then the container is created and
        started. `time_left` is the time left in the run, in seconds, counted from the
        call; it bounds the pull and the run of the container, and a container still
        there when it runs out is removed by force. A container that ends with any exit
        code but those `DOCKER_FAILURE_CODES` holds, by which docker reports it could not
        run the command, is returned, its output kept. Raises `ContainerError` when the
        image cannot be pulled, the container cannot be created or started, docker
        exits with one of `DOCKER_FAILURE_CODES`, or `time_left` runs out, whether the
        container could then be removed or not. Any other exception raised meanwhile, such as `KeyboardInterrupt`, has
        the container removed by force and is raised again; a removal that fails is
        added to it as a note.
        """
        name = f"{NAME_PREFIX}{uuid.uuid4().hex}"
        deadline = time.monotonic() + time_left
        self._pull_missing_image(deadline)
        try:
            self._docker(
                "creating the container",
                "create",
                "--pull",
                "never",
                "--rm",
                "--name",
                name,
                "--label",
                f"{OWNER_LABEL}={self._owner}",
                "--mount",
                mount_option(worktree, readonly=readonly),
                "--mount",
                mount_option(plugin, PLUGIN_DIR, readonly=True),
                "--workdir",
                WORKDIR,
                *(option for name in environment for option in ("--env", name)),
                self._image,
                *command,
                environment=environment,
            )
            start_time_left = deadline - time.monotonic()
            if start_time_left <= 0:
                self._remove_at_ceiling(
                    name,
                    f"the run reached its ceiling before the container {name} "
                    "was started",
                )
            done = self._execute(
                "running the container",
                "start",
                "--attach",
                name,
                timeout=start_time_left,
            )
            if done.returncode in DOCKER_FAILURE_CODES:
                raise ContainerError(
                    f"docker failed while running the container: {failure_reason(done)}"
                )
        except subprocess.TimeoutExpired:
            self._remove_at_ceiling(
                name,
                f"the container {name} was still running when the run reached "
                "its ceiling",
            )
        except ContainerError:
            raise
        except BaseException as error:
            try:
                self._remove(name)
            except ContainerError as removal_error:
                error.add_note(
                    f"the container {name} could not be removed: {removal_error}"
                )
            raise
        return ContainerExit(done.returncode, done.stdout, done.stderr)

    def tool_command(self, mount: Path, readonly: bool = False) -> list[str]:
        """Return the docker command line, short of the command run inside, of a disposable tool container.

        The container is removed once it ends, keeps its stdin open, has no network,
        is named and labelled with the owner (see `running`), mounts only `mount`, at
        `WORKDIR`, read only when `readonly` is true, works in `WORKDIR`, and receives
        no environment variable but `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_0` and
        `GIT_CONFIG_VALUE_0`, which mark `WORKDIR` as a git `safe.directory`, their
        values written on the command line. The command to run inside is to be appended.
        """
        return [
            *self._command,
            "run",
            "--rm",
            "--interactive",
            "--network",
            "none",
            "--name",
            f"{NAME_PREFIX}{uuid.uuid4().hex}",
            "--label",
            f"{OWNER_LABEL}={self._owner}",
            "--mount",
            mount_option(mount, readonly=readonly),
            "--workdir",
            WORKDIR,
            *(
                option
                for setting in SAFE_DIRECTORY_SETTINGS
                for option in ("--env", setting)
            ),
            self._image,
        ]

    def run_tool(
        self,
        mount: Path,
        command: Sequence[str],
        timeout: float,
        environment: Mapping[str, str],
    ) -> str:
        """Run `command` in a disposable tool container mounting `mount` (see `tool_command`) and return its stdout.

        Docker itself is given `environment` as its whole environment, never the
        worker's. `timeout` bounds the run, in seconds; a container still there then is
        removed by force. Raises `ContainerError` when docker cannot be started, the
        timeout runs out, the image has no `command[0]` to run (exit code 127), or
        the container exits nonzero.
        """
        arguments = self.tool_command(mount)
        name = arguments[arguments.index("--name") + 1]
        action = f"running {command[0]} in the container {name}"
        try:
            done = subprocess.run(
                [*arguments, *command],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
                env=dict(environment),
            )
        except subprocess.TimeoutExpired:
            self._remove_at_ceiling(
                name, f"the container {name} did not end within {timeout:g} seconds"
            )
        except OSError as error:
            reason = error.strerror or type(error).__name__
            raise ContainerError(f"docker could not be started: {reason}") from None
        if done.returncode == MISSING_COMMAND_CODE:
            raise ContainerError(
                f"the image {self._image} cannot run {command[0]}: "
                f"{failure_reason(done)}"
            )
        if done.returncode != 0:
            raise ContainerError(
                f"docker failed while {action}: {failure_reason(done)}"
            )
        return done.stdout

    def running(self) -> list[str]:
        """Return the names of the containers of the owner still running, in Docker's order.

        Raises `ContainerError` when docker cannot list them.
        """
        listed = self._docker(
            "listing the containers of the instance",
            "ps",
            "--filter",
            f"label={OWNER_LABEL}={self._owner}",
            "--format",
            "{{.Names}}",
        )
        return listed.split()

    def check_none_running(self) -> None:
        """Raise `ContainerError` naming them when containers of the owner are running.

        Also raises `ContainerError` when docker cannot list them.
        """
        names = self.running()
        if names:
            raise ContainerError(
                f"the container {', '.join(names)} of the instance is still running"
                if len(names) == 1
                else f"the containers {', '.join(names)} of the instance are still running"
            )

    def kill_running(self) -> None:
        """Kill each container of the owner still running.

        Raises `ContainerError` when docker cannot list them or kill one; the
        containers listed after it are then left running.
        """
        for name in self.running():
            self._kill(name)

    def _kill(self, name: str) -> None:
        """Kill the container `name`; raise `ContainerError` when docker cannot."""
        self._docker(f"killing the container {name}", "kill", name)

    def _pull_missing_image(self, deadline: float) -> None:
        """Pull the image when the daemon does not have it, within `deadline`.

        `deadline` is a `time.monotonic()` reading. Raises `ContainerError` when the pull
        fails or is still going on at `deadline`.
        """
        try:
            self._docker(
                "inspecting the image",
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                self._image,
            )
            return
        except ContainerError:
            pass
        try:
            self._docker(
                f"pulling the image {self._image}",
                "pull",
                self._image,
                timeout=max(deadline - time.monotonic(), 0),
            )
        except subprocess.TimeoutExpired:
            raise ContainerError(
                f"the image {self._image} was still being pulled when the run "
                "reached its ceiling"
            ) from None

    def _remove_at_ceiling(self, name: str, reached: str) -> NoReturn:
        """Remove the container `name` by force, then raise `ContainerError` from `reached`.

        `reached` is the sentence saying where the run was at its ceiling; the error
        adds whether the container was removed.
        """
        try:
            self._remove(name)
        except ContainerError as removal_error:
            raise ContainerError(
                f"{reached} and could not be removed: {removal_error}"
            ) from None
        raise ContainerError(f"{reached} and was removed") from None

    def _remove(self, name: str) -> None:
        """Remove the container `name`, killing it first when it runs.

        Raises `ContainerError` when docker cannot, such as when no container has that name.
        """
        self._docker(f"removing the container {name}", "rm", "--force", name)

    def _docker(
        self,
        action: str,
        *arguments: str,
        timeout: float | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        """Run docker with `arguments` and return what it wrote to stdout.

        Raises what `_execute` raises, and `ContainerError` when docker exits nonzero.
        """
        done = self._execute(
            action, *arguments, timeout=timeout, environment=environment
        )
        if done.returncode != 0:
            raise ContainerError(
                f"docker failed while {action}: {failure_reason(done)}"
            )
        return done.stdout

    def _execute(
        self,
        action: str,
        *arguments: str,
        timeout: float | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run docker with `arguments` and return the finished process, whatever its exit code.

        `action` names the call in error sentences. `environment` is added to the
        environment docker inherits. `timeout` bounds the call, in
        seconds, `self._timeout` when None; a call reaching it is stopped and raises
        `subprocess.TimeoutExpired` when `timeout` was given, `ContainerError` otherwise.
        Raises `ContainerError` when docker cannot be started.
        """
        try:
            done = subprocess.run(
                [*self._command, *arguments],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=self._timeout if timeout is None else timeout,
                env=None if environment is None else {**os.environ, **environment},
            )
        except subprocess.TimeoutExpired:
            if timeout is not None:
                raise
            raise ContainerError(
                f"docker did not answer within {self._timeout:g} seconds while {action}"
            ) from None
        except OSError as error:
            reason = error.strerror or type(error).__name__
            raise ContainerError(f"docker could not be started: {reason}") from None
        return done
