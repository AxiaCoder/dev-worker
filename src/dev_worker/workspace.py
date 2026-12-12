"""The workspace of a run: a git mirror of the repository, the clone of a run drawn from it, and the checkout a guard review reads.

All three live in the instance directory. The mirror is a bare repository whose
`refs/remotes/origin/*` follow the remote; a run only adds, then deletes, the local
branch it works on. Its clone, the worktree, is a repository of its own made from the
mirror before the container starts, which the agent works and commits in; once the
container has started, the worker never runs git in it again (see `Workspace.rescue`).
Every git call on the mirror signs in through `gh` with the instance token, which is
never written in an argument or in the mirror's configuration, and is bounded: one that
has not answered within `GIT_TIMEOUT_SECONDS` (600 seconds) is stopped and raises
`WorkspaceError`.
"""

import os
import shutil
import stat
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path

from dev_worker.container import WORKDIR, Container, ContainerError
from dev_worker.github import REDACTED, failure_reason
from dev_worker.instance import GitIdentity, Repository

GIT_TIMEOUT_SECONDS = 600.0
MIRROR_DIRECTORY = "mirror.git"
WORKTREE_DIRECTORY = "worktree"
BRANCH_RECORD = "worktree.branch"
REVIEW_DIRECTORY = "review"
REMOTE = "origin"
FETCH_REFSPEC = f"+refs/heads/*:refs/remotes/{REMOTE}/*"
DEFAULT_BRANCH_REF = f"refs/remotes/{REMOTE}/HEAD"
CREDENTIAL_HELPER = "!gh auth git-credential"
RESCUE_MESSAGE = "chore: rescue of the work the run left uncommitted"
RESCUE_SCRIPT = (
    "git -c core.hooksPath=/dev/null add --all && "
    "if git diff --cached --quiet; then exit 0; fi && "
    'exec git -c core.hooksPath=/dev/null -c user.name="$1" -c user.email="$2" '
    'commit --quiet --no-verify --no-gpg-sign --message "$3"'
)
TOKEN_VARIABLES = ("GH_TOKEN", "GITHUB_TOKEN")


class WorkspaceError(Exception):
    """Raised when the mirror cannot be refreshed or a worktree cannot be read, opened, rescued or removed.

    The message is a sentence saying why; it never holds a token.
    """


def _ext_argument(argument: str) -> str:
    """Return `argument` escaped for a git `ext::` command line: `%` doubled, spaces as `% `."""
    return argument.replace("%", "%%").replace(" ", "% ")


def _delete_tree(path: Path) -> None:
    """Delete the directory `path` without following any symbolic link in it.

    A read-only file or directory that cannot be deleted is made writable, unless it
    is a link, and deleted again. Raises `OSError` when it still cannot be.
    """

    def writable_then_again(
        function: Callable[[str], object], target: str, error: BaseException
    ) -> None:
        if not os.path.islink(target):
            os.chmod(target, stat.S_IREAD | stat.S_IWRITE)
        function(target)

    shutil.rmtree(path, onexc=writable_then_again)


class Workspace:
    """The mirror and the worktree of an instance, kept in its `directory`."""

    def __init__(
        self,
        repository: Repository,
        directory: Path,
        command: Sequence[str] = ("git",),
        url: str | None = None,
        timeout: float = GIT_TIMEOUT_SECONDS,
    ) -> None:
        """Keep what later calls need; nothing is run or read yet.

        `url` is the address the mirror fetches from, by default the GitHub address of
        `repository`; `timeout` bounds each git call, and each container of a rescue,
        in seconds.
        """
        self._repository = repository
        self._command = tuple(command)
        self._url = url or f"https://github.com/{repository.name}.git"
        self._timeout = timeout
        self.mirror = directory / MIRROR_DIRECTORY
        self.worktree = directory / WORKTREE_DIRECTORY
        self.branch_record = directory / BRANCH_RECORD
        self.review = directory / REVIEW_DIRECTORY

    def refresh(self) -> None:
        """Create the mirror when it is missing, then fetch every branch of the remote into it.

        Branches gone from the remote are pruned, and `refs/remotes/origin/HEAD` is set to
        the remote's default branch. Raises `WorkspaceError` when a git call fails.
        """
        if not self.mirror.exists():
            self._git(
                "creating the mirror", "init", "--bare", "--quiet", str(self.mirror)
            )
        self._git_mirror(
            "setting the mirror remote", "config", f"remote.{REMOTE}.url", self._url
        )
        self._git_mirror(
            "setting the mirror refspec",
            "config",
            "--replace-all",
            f"remote.{REMOTE}.fetch",
            FETCH_REFSPEC,
        )
        self._git_mirror("fetching the mirror", "fetch", "--prune", "--quiet", REMOTE)
        self._git_mirror(
            "reading the default branch", "remote", "set-head", REMOTE, "--auto"
        )

    def open(
        self, branch: str, identity: GitIdentity, hidden: Collection[str] = ()
    ) -> Path:
        """Create the worktree, a clone of the mirror on a new local `branch`, and return its path.

        The branch starts from `refs/remotes/origin/<branch>` when the remote has it, else
        from the remote's default branch; never from a local branch. It is created in the
        mirror, then the worktree is made as a repository of its own, sharing no file
        with the mirror: it holds the branch, checked out and untracked, every
        `refs/remotes/origin/*` ref of the mirror, a local branch of the remote's default
        branch at the same commit, unless `branch` has its name, and `identity` as its git
        user; its
        `core.autocrlf` is off, so its files hold the bytes of the repository whatever
        the host's git configuration. Every git call on the worktree runs without any credential
        helper, and without any token in its environment: neither `GH_TOKEN`,
        `GITHUB_TOKEN`, the repository's token variables, nor those `hidden` names. The
        branch is then written to `branch_record`, outside the worktree. Raises
        `WorkspaceError` when the worktree path is taken, as when a worktree is left
        from an earlier run, when a local `branch` is left in the mirror, or when a git
        call fails.

        An `open` that fails leaves no worktree and no local `branch` it created; a
        deletion that fails is added to the error message. A local `branch` that existed
        before, and whatever occupies the worktree path, are left as they are.
        """
        remote_ref = f"refs/remotes/{REMOTE}/{branch}"
        local_ref = f"refs/heads/{branch}"
        listed = self._git_mirror(
            f"looking for the branch {branch}",
            "for-each-ref",
            "--format=%(refname)",
            remote_ref,
        ).splitlines()
        start = remote_ref if remote_ref in listed else DEFAULT_BRANCH_REF
        if os.path.lexists(self.worktree):
            raise WorkspaceError(
                f"the worktree of the branch {branch} cannot be created: "
                f"'{self.worktree}' already exists"
            )
        self._git_mirror(
            f"creating the local branch {branch}", "update-ref", local_ref, start, ""
        )
        try:
            self._make_clone(branch, local_ref, identity, hidden)
        except WorkspaceError as error:
            self._undo_open(error, local_ref)
        return self.worktree

    def close(self, branch: str) -> None:
        """Remove the worktree, whatever it holds, then delete the local `branch` from the mirror.

        `branch_record` is deleted first, so a worktree only partly deleted can no longer
        be rescued; then the worktree is deleted without running git in it and without
        following any symbolic link in it. Raises `WorkspaceError` when no branch is
        recorded, when either cannot be deleted, or when a git call fails.
        """
        self._recorded_branch()
        try:
            self.branch_record.unlink()
            _delete_tree(self.worktree)
        except OSError as error:
            raise WorkspaceError(f"the worktree cannot be deleted: {error}") from error
        self._git_mirror(
            f"deleting the local branch {branch}", "branch", "--quiet", "-D", branch
        )

    def left_branch(self) -> str | None:
        """Return the branch of the worktree left on the host, or None when there is no worktree.

        The branch is read from `branch_record`, never from the worktree. Raises
        `WorkspaceError` when the worktree path exists but no branch is recorded for it.
        """
        if not os.path.lexists(self.worktree):
            return None
        return self._recorded_branch()

    def drop_left_branches(self) -> None:
        """Forget worktrees gone from the host, then delete the local branches the remote holds.

        A local branch is deleted only when its tip is in a `refs/remotes/origin/*` ref
        of the mirror; one holding a commit the remote lacks is kept. Nothing is done
        when the mirror does not exist yet. Meant for when no worktree is left: the
        local branches are then all from earlier runs. Raises `WorkspaceError` when a
        git call fails.
        """
        if not self.mirror.exists():
            return
        self._git_mirror("forgetting the removed worktrees", "worktree", "prune")
        branches = self._git_mirror(
            "listing the local branches",
            "for-each-ref",
            "--format=%(refname:short)",
            "refs/heads",
        ).split()
        left = [
            branch
            for branch in branches
            if self._git_mirror(
                f"looking for the branch {branch} on the remote",
                "for-each-ref",
                "--count=1",
                "--contains",
                f"refs/heads/{branch}",
                f"refs/remotes/{REMOTE}",
            ).strip()
        ]
        if left:
            self._git_mirror(
                "deleting the local branches left by earlier runs",
                "branch",
                "--quiet",
                "-D",
                *left,
            )

    def rescue(
        self,
        branch: str,
        identity: GitIdentity,
        container: Container,
        hidden: Collection[str] = (),
    ) -> None:
        """Commit what the worktree holds uncommitted, then push `branch` when it is ahead.

        No git command of the worker runs in the worktree: both steps below run git in a
        disposable container of `container`, with no network and no token (see
        `Container.tool_command`), so that whatever hook or setting the worktree holds
        runs there.

        First, every change, untracked files included, goes into one commit with
        `RESCUE_MESSAGE`, authored and committed by `identity`, unsigned, with every
        hook turned off for the `git add` and the `git commit`; nothing is committed when there is no change. Then the worktree's
        HEAD is fetched into the mirror's local `branch`, served from a second container
        mounting the worktree read only, and pushed to `refs/heads/<branch>` on the
        remote, never forced, only when it holds commits the remote's default branch
        lacks.

        Neither the containers nor docker receive any variable named in `hidden`, nor
        `GH_TOKEN`, `GITHUB_TOKEN` or the repository's token variables. Raises
        `WorkspaceError` when a container or a git call fails, as when the image has no
        git or the remote branch has moved on; the worktree is then left as it is.
        """
        environment = self._tool_environment(hidden)
        try:
            container.run_tool(
                self.worktree,
                (
                    "sh",
                    "-c",
                    RESCUE_SCRIPT,
                    "rescue",
                    identity.name,
                    identity.email,
                    RESCUE_MESSAGE,
                ),
                self._timeout,
                environment,
            )
        except ContainerError as error:
            raise WorkspaceError(
                f"the work left in the worktree cannot be committed: {error}"
            ) from None
        local_ref = f"refs/heads/{branch}"
        served = " ".join(
            _ext_argument(argument)
            for argument in container.tool_command(self.worktree, readonly=True)
        )
        self._run(
            f"fetching the worktree into the branch {branch}",
            [
                "-c",
                "credential.helper=",
                "-c",
                "protocol.ext.allow=always",
                "-c",
                "fetch.fsckObjects=true",
                "-C",
                str(self.mirror),
                "fetch",
                "--quiet",
                "--no-tags",
                f"ext::{served} git %s {WORKDIR}",
                f"+HEAD:{local_ref}",
            ],
            environment,
        )
        ahead = self._git_mirror(
            "counting the commits beyond the default branch",
            "rev-list",
            "--count",
            f"{DEFAULT_BRANCH_REF}..{local_ref}",
        )
        if int(ahead) > 0:
            self._git_mirror(
                f"pushing the branch {branch}",
                "push",
                "--quiet",
                REMOTE,
                f"{local_ref}:{local_ref}",
            )

    def _make_clone(
        self,
        branch: str,
        local_ref: str,
        identity: GitIdentity,
        hidden: Collection[str],
    ) -> None:
        """Make the worktree a repository of its own holding `local_ref` of the mirror, checked out, and its remote refs.

        Every git call runs without any token (see `_git_clone`), `hidden` naming the
        further variables left out. Raises `WorkspaceError` when a git call fails.
        """
        self._git_clone(
            hidden,
            f"creating the worktree of the branch {branch}",
            "init",
            "--quiet",
            f"--initial-branch={branch}",
            str(self.worktree),
        )
        self._git_clone(
            hidden,
            f"filling the worktree of the branch {branch}",
            "fetch",
            "--quiet",
            "--no-tags",
            "--update-head-ok",
            str(self.mirror),
            f"+{local_ref}:{local_ref}",
            f"+refs/remotes/{REMOTE}/*:refs/remotes/{REMOTE}/*",
        )
        default = (
            self._git_mirror(
                "reading the default branch name",
                "symbolic-ref",
                DEFAULT_BRANCH_REF,
            )
            .strip()
            .removeprefix(f"refs/remotes/{REMOTE}/")
        )
        if default != branch:
            self._git_clone(
                hidden,
                f"creating the local branch {default}",
                "update-ref",
                f"refs/heads/{default}",
                f"refs/remotes/{REMOTE}/{default}",
            )
        self._git_clone(
            hidden, "setting the git user name", "config", "user.name", identity.name
        )
        self._git_clone(
            hidden, "setting the git user email", "config", "user.email", identity.email
        )
        self._git_clone(
            hidden,
            "keeping the line endings of the repository",
            "config",
            "core.autocrlf",
            "false",
        )
        self._git_clone(
            hidden, f"checking out the branch {branch}", "reset", "--quiet", "--hard"
        )
        try:
            self.branch_record.write_text(branch, encoding="utf-8")
        except OSError as error:
            raise WorkspaceError(
                f"the branch of the worktree cannot be recorded: {error}"
            ) from error

    def _undo_open(self, error: WorkspaceError, local_ref: str) -> None:
        """Delete the worktree and `local_ref` from the mirror after `error` made an `open` fail, then raise.

        Raises a `WorkspaceError` holding the message of `error`, followed by why each
        deletion that fails does.
        """
        problems = [str(error)]
        if os.path.lexists(self.worktree):
            try:
                _delete_tree(self.worktree)
            except OSError as cleanup_error:
                problems.append(f"the worktree cannot be deleted: {cleanup_error}")
        try:
            self._git_mirror(f"deleting {local_ref}", "update-ref", "-d", local_ref)
        except WorkspaceError as cleanup_error:
            problems.append(str(cleanup_error))
        raise WorkspaceError("; then ".join(problems)) from error

    def _recorded_branch(self) -> str:
        """Return the branch `branch_record` holds.

        Raises `WorkspaceError` when it is missing, empty or cannot be read.
        """
        try:
            branch = self.branch_record.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            branch = ""
        except OSError as error:
            raise WorkspaceError(
                f"the branch of the worktree cannot be read: {error}"
            ) from error
        if not branch:
            raise WorkspaceError(
                f"no run is recorded for the worktree at '{self.worktree}'; "
                "delete that directory by hand"
            )
        return branch

    def _tool_environment(self, hidden: Collection[str]) -> dict[str, str]:
        """Return the environment of the worker, short of every token variable, for git and docker to run a rescue in.

        Left out are the variables named in `hidden`, `TOKEN_VARIABLES` and the
        repository's token variables, compared regardless of letter case; git is told
        never to prompt.
        """
        left_out = {
            name.upper()
            for name in (
                *hidden,
                *TOKEN_VARIABLES,
                self._repository.worker_token_env,
                self._repository.agent_token_env,
            )
        }
        kept = {
            name: value
            for name, value in os.environ.items()
            if name.upper() not in left_out
        }
        return kept | {"GIT_TERMINAL_PROMPT": "0"}

    def open_review(self, base: str, head: str) -> str:
        """Create the review checkout at the commit `head` and return the commit the branch `base` points to.

        The review checkout is a repository of its own, whose `.git` needs nothing
        outside it: whatever an earlier review left there is deleted first (see
        `close_review`), then it is created and fetches from the mirror, the mirror being
        expected refreshed, only the ref `refs/remotes/origin/<base>` and the commit
        `head`; its HEAD is then detached at `head`, its files checked out. Raises
        `WorkspaceError` when a leftover cannot be deleted, a git call fails, or the
        mirror holds no branch `base` or no commit `head`.
        """
        self.close_review()
        self._git("creating the review checkout", "init", "--quiet", str(self.review))
        self._git_review(
            f"fetching the base branch {base}",
            "fetch",
            "--quiet",
            "--no-tags",
            str(self.mirror),
            f"+refs/remotes/{REMOTE}/{base}:refs/remotes/{REMOTE}/{base}",
        )
        self._git_review(
            f"fetching the reviewed commit {head}",
            "fetch",
            "--quiet",
            "--no-tags",
            str(self.mirror),
            head,
        )
        base_commit = self._git_review(
            f"reading the base branch {base}",
            "rev-parse",
            "--verify",
            f"refs/remotes/{REMOTE}/{base}^{{commit}}",
        ).strip()
        self._git_review(
            f"checking out the reviewed commit {head}",
            "checkout",
            "--quiet",
            "--detach",
            head,
            "--",
        )
        return base_commit

    def close_review(self) -> None:
        """Delete the review checkout, if it exists, without following any symbolic link in it.

        The read-only files git keeps its objects in are made writable first. Raises
        `WorkspaceError` when it cannot be deleted.
        """
        if not self.review.exists():
            return
        try:
            for folder, _, names in os.walk(self.review / ".git" / "objects"):
                for name in names:
                    os.chmod(Path(folder, name), stat.S_IREAD | stat.S_IWRITE)
            shutil.rmtree(self.review)
        except OSError as error:
            reason = error.strerror or type(error).__name__
            raise WorkspaceError(
                f"the review checkout '{self.review}' cannot be deleted: {reason}"
            ) from None

    def _git_review(self, action: str, *arguments: str) -> str:
        """Run git with `arguments` in the review checkout and return what it wrote to stdout; see `_git`."""
        return self._git(action, "-C", str(self.review), *arguments)

    def _token(self) -> str:
        """Return the token held by the variable `worker_token_env` names; raise `WorkspaceError` if unset."""
        name = self._repository.worker_token_env
        token = os.environ.get(name)
        if not token:
            raise WorkspaceError(
                f"the variable {name}, which should hold the GitHub token, is not set"
            )
        return token

    def _git_mirror(self, action: str, *arguments: str) -> str:
        """Run git with `arguments` in the mirror and return what it wrote to stdout; see `_git`."""
        return self._git(action, "-C", str(self.mirror), *arguments)

    def _git_clone(self, hidden: Collection[str], action: str, *arguments: str) -> str:
        """Run git with `arguments` on the worktree and return what it wrote to stdout; see `_run`.

        Only for the worktree `open` is making, before any container mounts it. The
        worktree is given as the directory to create for `init`, as the working
        directory otherwise. Git runs without any credential helper and in the
        environment `_tool_environment` gives for `hidden`, holding no token.
        """
        place = [] if arguments[0] == "init" else ["-C", str(self.worktree)]
        return self._run(
            action,
            ["-c", "credential.helper=", *place, *arguments],
            self._tool_environment(hidden),
        )

    def _git(self, action: str, *arguments: str) -> str:
        """Run git with `arguments` and return what it wrote to stdout.

        Inherited credential helpers are cleared and `gh` is the only one, reading the
        token from `GH_TOKEN`; git and `gh` never prompt. `action` names the call in error
        sentences. Raises `WorkspaceError` when the token variable is not set, or as
        `_run` does.
        """
        token = self._token()
        environment = {
            **os.environ,
            "GH_TOKEN": token,
            "GH_PROMPT_DISABLED": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        helpers = [
            "-c",
            "credential.helper=",
            "-c",
            f"credential.helper={CREDENTIAL_HELPER}",
        ]
        return self._run(action, [*helpers, *arguments], environment, token)

    def _run(
        self,
        action: str,
        arguments: Sequence[str],
        environment: Mapping[str, str],
        secret: str | None = None,
    ) -> str:
        """Run git with `arguments` and `environment` as its whole environment; return what it wrote to stdout.

        `action` names the call in error sentences, in which `secret`, when given, is
        masked. Raises `WorkspaceError` when git cannot be started, does not answer
        within the timeout, or exits nonzero.
        """

        def masked(text: str) -> str:
            return text.replace(secret, REDACTED) if secret else text

        try:
            done = subprocess.run(
                [*self._command, *arguments],
                env=dict(environment),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=self._timeout,
            )
        except subprocess.TimeoutExpired:
            raise WorkspaceError(
                f"git did not answer within {self._timeout:g} seconds while {action}"
            ) from None
        except OSError as error:
            reason = masked(error.strerror or type(error).__name__)
            raise WorkspaceError(f"git could not be started: {reason}") from None
        if done.returncode != 0:
            reason = masked(failure_reason(done))
            raise WorkspaceError(f"git failed while {action}: {reason}")
        return done.stdout
