import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from dev_worker import workspace as workspace_module
from dev_worker.container import Container
from dev_worker.instance import GitIdentity, Repository
from dev_worker.workspace import Workspace, WorkspaceError

TOKEN = "s3cret-token-value"
REPOSITORY = Repository(
    type="github",
    name="octo/widgets",
    agent_token_env="AGENT_TOKEN",
    worker_token_env="GITHUB_TOKEN",
)
BRANCH = "agent/DEMO-1"
BRANCH_REF = f"refs/heads/{BRANCH}"
IDENTITY = GitIdentity(name="Rescue Bot", email="bot@example.com")


def git(*arguments: str | Path) -> str:
    """Run git with `arguments` as the test's own user and return its stripped stdout."""
    done = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            *map(str, arguments),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def commit(work: Path, message: str) -> str:
    """Commit nothing in `work` with `message` and return the new commit."""
    git("-C", work, "commit", "--quiet", "--allow-empty", "-m", message)
    return git("-C", work, "rev-parse", "HEAD")


def remote_refs(mirror: Path) -> str:
    """Return every `refs/remotes` ref of `mirror` with the object it points to."""
    return git("-C", mirror, "for-each-ref", "refs/remotes")


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the user's and the system's git configuration out, and set the token variable."""
    empty = tmp_path / "gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    """Return a bare repository whose default branch `main` holds one commit."""
    bare = tmp_path / "remote.git"
    git("init", "--quiet", "--bare", "--initial-branch=main", bare)
    return bare


@pytest.fixture
def work(tmp_path: Path, remote: Path) -> Path:
    """Return a clone of `remote` with its first commit pushed to `main`."""
    clone = tmp_path / "work"
    git("init", "--quiet", "--initial-branch=main", clone)
    git("-C", clone, "remote", "add", "origin", remote)
    commit(clone, "first")
    git("-C", clone, "push", "--quiet", "origin", "main")
    return clone


@pytest.fixture
def space(tmp_path: Path, remote: Path, work: Path) -> Workspace:
    """Return a workspace in an instance directory, fetching from `remote`."""
    directory = tmp_path / "instance"
    directory.mkdir()
    return Workspace(REPOSITORY, directory, url=remote.as_uri())


def test_first_refresh_creates_the_mirror_following_the_remote(
    space: Workspace, remote: Path, work: Path
) -> None:
    space.refresh()

    mirror = space.mirror
    assert git("-C", mirror, "rev-parse", "--is-bare-repository") == "true"
    assert git("-C", mirror, "rev-parse", "refs/remotes/origin/main") == git(
        "-C", work, "rev-parse", "HEAD"
    )
    assert (
        git("-C", mirror, "symbolic-ref", "refs/remotes/origin/HEAD")
        == "refs/remotes/origin/main"
    )
    assert git("-C", mirror, "config", "remote.origin.url") == remote.as_uri()
    assert (
        git("-C", mirror, "config", "--get-all", "remote.origin.fetch")
        == "+refs/heads/*:refs/remotes/origin/*"
    )
    assert git("-C", mirror, "for-each-ref", "refs/heads") == ""
    assert TOKEN not in (mirror / "config").read_text(encoding="utf-8")


def test_next_refresh_sees_new_commits_and_prunes_gone_branches(
    space: Workspace, work: Path
) -> None:
    git("-C", work, "push", "--quiet", "origin", "main:gone")
    space.refresh()
    newer = commit(work, "second")
    git("-C", work, "push", "--quiet", "origin", "main", ":gone")

    space.refresh()

    assert git("-C", space.mirror, "rev-parse", "refs/remotes/origin/main") == newer
    assert "refs/remotes/origin/gone" not in remote_refs(space.mirror)


FAKE_DOCKER = Path(__file__).with_name("fake_docker.py")


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Container:
    """Return a container driving `tests/fake_docker.py`, which plays each `run` on the host."""
    monkeypatch.setenv("FAKE_DOCKER_RECORD", str(tmp_path / "docker.jsonl"))
    monkeypatch.setenv("FAKE_DOCKER_EXEC", "1")
    return Container(
        "example/agent:1.0.0", "owner", command=[sys.executable, str(FAKE_DOCKER)]
    )


def docker_calls(tmp_path: Path) -> list[list[str]]:
    """Return every call the fake docker recorded."""
    record = tmp_path / "docker.jsonl"
    return [json.loads(line) for line in record.read_text("utf-8").splitlines()]


def test_open_on_a_branch_the_remote_has_starts_from_it_untracked(
    space: Workspace, work: Path
) -> None:
    tip = commit(work, "on the branch")
    git("-C", work, "push", "--quiet", "origin", f"main:{BRANCH}")
    git("-C", work, "reset", "--quiet", "--hard", "HEAD~1")
    space.refresh()

    path = space.open(BRANCH, IDENTITY)

    assert path == space.worktree
    assert git("-C", path, "rev-parse", "HEAD") == tip
    assert git("-C", path, "symbolic-ref", "--short", "HEAD") == BRANCH
    with pytest.raises(subprocess.CalledProcessError):
        git("-C", path, "config", f"branch.{BRANCH}.merge")
    assert space.branch_record.read_text(encoding="utf-8") == BRANCH
    assert git("-C", space.mirror, "rev-parse", BRANCH_REF) == tip


def test_open_on_a_branch_the_remote_lacks_starts_from_its_default_branch(
    space: Workspace, work: Path
) -> None:
    git("-C", work, "push", "--quiet", "origin", f"main:{BRANCH}/nested")
    main = git("-C", work, "rev-parse", "HEAD")
    other = commit(work, "elsewhere")
    git("-C", work, "push", "--quiet", "origin", "HEAD:other")
    space.refresh()
    git("-C", space.mirror, "branch", "main", other)

    path = space.open(BRANCH, IDENTITY)

    assert git("-C", path, "rev-parse", "HEAD") == main


def test_open_makes_a_clone_of_its_own_with_the_remote_branches_and_the_identity(
    space: Workspace, work: Path
) -> None:
    other = commit(work, "elsewhere")
    git("-C", work, "push", "--quiet", "origin", "HEAD:other")
    space.refresh()

    path = space.open(BRANCH, IDENTITY)

    assert git("-C", path, "rev-parse", "origin/other") == other
    assert git("-C", path, "rev-parse", "--git-dir") == ".git"
    assert not (path / ".git" / "objects" / "info" / "alternates").exists()
    assert all(
        os.stat(Path(folder, name)).st_nlink == 1
        for folder, _, names in os.walk(path / ".git")
        for name in names
    )
    assert git("-C", path, "config", "--local", "user.name") == IDENTITY.name
    assert git("-C", path, "config", "--local", "user.email") == IDENTITY.email
    assert git("-C", path, "status", "--porcelain") == ""


def test_open_checks_out_the_blob_bytes_whatever_the_host_line_ending_setting(
    space: Workspace, work: Path, tmp_path: Path
) -> None:
    (work / "a.txt").write_bytes(b"one\ntwo\n")
    git("-C", work, "add", "a.txt")
    commit(work, "lines")
    git("-C", work, "push", "--quiet", "origin", "main")
    (tmp_path / "gitconfig").write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    space.refresh()

    path = space.open(BRANCH, IDENTITY)

    assert (path / "a.txt").read_bytes() == b"one\ntwo\n"


def test_open_runs_a_filter_the_branch_names_without_any_token(
    space: Workspace, work: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    witness = tmp_path / "witness.txt"
    script = tmp_path / "smudge.py"
    script.write_text(
        "import os, sys\n"
        f"with open({str(witness)!r}, 'a') as file:\n"
        "    names = ('GH_TOKEN', 'GITHUB_TOKEN', 'AGENT_TOKEN', 'TRACKER_TOKEN')\n"
        "    file.write(' '.join(name for name in names if name in os.environ) + '|')\n"
        "sys.stdout.write(sys.stdin.read())\n",
        encoding="utf-8",
    )
    run = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    (tmp_path / "gitconfig").write_text(
        f'[filter "x"]\n\tsmudge = {run}\n\tclean = cat\n', encoding="utf-8"
    )
    (work / ".gitattributes").write_text("* filter=x\n", encoding="utf-8")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    git("-C", work, "add", ".gitattributes", "a.txt")
    commit(work, "planted")
    git("-C", work, "push", "--quiet", "origin", f"HEAD:{BRANCH}")
    monkeypatch.setenv("AGENT_TOKEN", "agent-token-value")
    monkeypatch.setenv("TRACKER_TOKEN", "tracker-token-value")
    space.refresh()

    space.open(BRANCH, IDENTITY, ("TRACKER_TOKEN",))

    assert set(witness.read_text(encoding="utf-8").split("|")) == {""}


def test_open_gives_the_clone_a_local_branch_of_the_default_branch(
    space: Workspace, work: Path
) -> None:
    git("-C", work, "push", "--quiet", "origin", f"main:{BRANCH}")
    space.refresh()

    path = space.open(BRANCH, IDENTITY)
    (path / "new.txt").write_text("new", encoding="utf-8")
    git("-C", path, "add", "new.txt")

    assert git("-C", path, "rev-parse", "main") == git(
        "-C", path, "rev-parse", "origin/main"
    )
    assert git("-C", path, "diff", "--cached", "--name-only", "main") == "new.txt"
    assert git("-C", path, "symbolic-ref", "--short", "HEAD") == BRANCH


def test_open_on_the_default_branch_itself_creates_no_second_branch(
    space: Workspace,
) -> None:
    space.refresh()

    path = space.open("main", IDENTITY)

    assert git("-C", path, "for-each-ref", "--format=%(refname)", "refs/heads") == (
        "refs/heads/main"
    )
    assert git("-C", path, "symbolic-ref", "--short", "HEAD") == "main"


def test_the_agent_can_log_diff_and_commit_in_its_worktree_from_a_container(
    space: Workspace, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    (path / "new.txt").write_text("new", encoding="utf-8")
    environment = dict(os.environ)

    docker.run_tool(path, ("git", "add", "new.txt"), 30, environment)
    docker.run_tool(path, ("git", "commit", "--quiet", "-m", "own"), 30, environment)
    log = docker.run_tool(path, ("git", "log", "--format=%s"), 30, environment)
    diff = docker.run_tool(
        path, ("git", "diff", "--name-only", "origin/main"), 30, environment
    )
    branch = docker.run_tool(
        path, ("git", "symbolic-ref", "--short", "HEAD"), 30, environment
    )

    assert log.split() == ["own", "first"]
    assert diff.strip() == "new.txt"
    assert branch.strip() == BRANCH


def test_close_removes_the_worktree_and_its_branch_leaving_the_remote_refs(
    space: Workspace, work: Path
) -> None:
    space.refresh()
    before = remote_refs(space.mirror)
    path = space.open(BRANCH, IDENTITY)
    (path / "unsaved.txt").write_text("work in progress", encoding="utf-8")

    space.close(BRANCH)

    assert not path.exists()
    assert not space.branch_record.exists()
    assert git("-C", space.mirror, "for-each-ref", "refs/heads") == ""
    assert remote_refs(space.mirror) == before


@pytest.mark.parametrize(
    "rewritten", ["gitdir: /elsewhere\n", "not a gitdir line at all\n"]
)
def test_close_removes_the_worktree_and_its_branch_when_its_git_entry_was_rewritten(
    space: Workspace, rewritten: str
) -> None:
    space.refresh()
    before = remote_refs(space.mirror)
    path = space.open(BRANCH, IDENTITY)
    workspace_module._delete_tree(path / ".git")
    (path / ".git").write_text(rewritten, encoding="utf-8")

    space.close(BRANCH)

    assert not path.exists()
    assert git("-C", space.mirror, "for-each-ref", "refs/heads") == ""
    assert remote_refs(space.mirror) == before


def test_close_leaves_the_target_of_a_link_out_of_the_worktree_untouched(
    space: Workspace, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    kept = outside / "kept.txt"
    kept.write_text("not the worktree's", encoding="utf-8")
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    try:
        (path / "link").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symbolic links cannot be created here: {error}")

    space.close(BRANCH)

    assert not path.exists()
    assert kept.read_text(encoding="utf-8") == "not the worktree's"


def test_delete_tree_makes_a_refused_entry_writable_then_deletes_it_unless_it_is_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    locked = tree / "locked.txt"
    locked.write_text("locked", encoding="utf-8")
    locked.chmod(stat.S_IREAD)
    linked = tree / "linked.txt"
    linked.write_text("linked", encoding="utf-8")
    changed: list[str] = []
    chmod = os.chmod

    def record_chmod(target: str, mode: int) -> None:
        changed.append(target)
        chmod(target, mode)

    def refuse_each(path: Path, onexc: Any) -> None:
        for entry in (locked, linked):
            onexc(os.unlink, str(entry), PermissionError(13, "Access is denied"))
        os.rmdir(path)

    monkeypatch.setattr(workspace_module.shutil, "rmtree", refuse_each)
    monkeypatch.setattr(
        workspace_module.os.path, "islink", lambda target: target == str(linked)
    )
    monkeypatch.setattr(workspace_module.os, "chmod", record_chmod)

    workspace_module._delete_tree(tree)

    assert not tree.exists()
    assert changed == [str(locked)]


def test_open_fails_naming_why_when_a_worktree_is_left(space: Workspace) -> None:
    space.refresh()
    space.open(BRANCH, IDENTITY)

    with pytest.raises(WorkspaceError) as caught:
        space.open(BRANCH, IDENTITY)

    assert str(caught.value) == (
        f"the worktree of the branch {BRANCH} cannot be created: "
        f"'{space.worktree}' already exists"
    )


def test_open_that_fails_leaves_no_branch_it_created(space: Workspace) -> None:
    space.refresh()
    space.worktree.mkdir(parents=True)
    (space.worktree / "occupied.txt").write_text("left behind", encoding="utf-8")

    with pytest.raises(WorkspaceError):
        space.open("agent/Y", IDENTITY)

    assert git("-C", space.mirror, "for-each-ref", "refs/heads/agent/Y") == ""
    assert (space.worktree / "occupied.txt").exists()


def test_open_that_fails_making_the_clone_leaves_no_worktree_nor_branch(
    space: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.refresh()
    failing_git(monkeypatch, "reset")

    with pytest.raises(WorkspaceError) as caught:
        space.open("agent/Y", IDENTITY)

    assert str(caught.value) == (
        "git failed while checking out the branch agent/Y: refused"
    )
    assert not space.worktree.exists()
    assert not space.branch_record.exists()
    assert git("-C", space.mirror, "for-each-ref", "refs/heads/agent/Y") == ""


def test_open_that_cannot_record_its_branch_leaves_no_worktree_nor_branch(
    space: Workspace,
) -> None:
    space.refresh()
    space.branch_record.mkdir()

    with pytest.raises(
        WorkspaceError, match="^the branch of the worktree cannot be recorded: "
    ):
        space.open("agent/Y", IDENTITY)

    assert not space.worktree.exists()
    assert git("-C", space.mirror, "for-each-ref", "refs/heads/agent/Y") == ""


def test_open_that_fails_then_cannot_delete_its_worktree_says_both(
    space: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.refresh()
    failing_git(monkeypatch, "reset")

    def refuse(target: Any, *arguments: Any, **options: Any) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(workspace_module.shutil, "rmtree", refuse)

    with pytest.raises(WorkspaceError) as caught:
        space.open("agent/Y", IDENTITY)

    assert str(caught.value) == (
        "git failed while checking out the branch agent/Y: refused; "
        "then the worktree cannot be deleted: permission denied"
    )
    assert git("-C", space.mirror, "for-each-ref", "refs/heads/agent/Y") == ""


def test_open_that_fails_keeps_a_branch_that_existed_before(
    space: Workspace, work: Path
) -> None:
    space.refresh()
    tip = git("-C", work, "rev-parse", "HEAD")
    git("-C", space.mirror, "branch", "agent/Z", tip)

    with pytest.raises(
        WorkspaceError, match="^git failed while creating the local branch agent/Z: "
    ):
        space.open("agent/Z", IDENTITY)

    assert git("-C", space.mirror, "rev-parse", "refs/heads/agent/Z") == tip
    assert not space.worktree.exists()


def test_open_that_fails_then_cannot_delete_its_branch_says_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def answer(
        arguments: list[str], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        if "init" in arguments:
            return subprocess.CompletedProcess(arguments, 1, "", "path is busy\n")
        if "-d" in arguments:
            return subprocess.CompletedProcess(arguments, 1, "", "ref is locked\n")
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(workspace_module.subprocess, "run", answer)

    with pytest.raises(WorkspaceError) as caught:
        Workspace(REPOSITORY, tmp_path).open("agent/Y", IDENTITY)

    assert str(caught.value) == (
        "git failed while creating the worktree of the branch agent/Y: path is busy;"
        " then git failed while deleting refs/heads/agent/Y: ref is locked"
    )


def test_close_fails_naming_why_when_no_worktree_is_open(space: Workspace) -> None:
    space.refresh()

    with pytest.raises(
        WorkspaceError, match="^no run is recorded for the worktree at "
    ):
        space.close(BRANCH)


def test_close_that_deletes_the_worktree_partly_leaves_no_branch_to_rescue(
    space: Workspace, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (work / "tracked.txt").write_text("committed", encoding="utf-8")
    git("-C", work, "add", "tracked.txt")
    commit(work, "tracked")
    git("-C", work, "push", "--quiet", "origin", "main")
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    tracked = path / "tracked.txt"
    assert tracked.exists()
    rmtree = shutil.rmtree

    def delete_partly(target: Any, *arguments: Any, **options: Any) -> None:
        if Path(target) == path:
            tracked.unlink()
            raise OSError("permission denied")
        rmtree(target, *arguments, **options)

    monkeypatch.setattr(workspace_module.shutil, "rmtree", delete_partly)

    with pytest.raises(
        WorkspaceError, match="^the worktree cannot be deleted: permission denied$"
    ):
        space.close(BRANCH)

    with pytest.raises(WorkspaceError, match="no run is recorded for the worktree"):
        space.left_branch()


def failing_git(monkeypatch: pytest.MonkeyPatch, failing: str) -> list[list[str]]:
    """Make the git call holding `failing` fail, let the others run; return every call."""
    calls: list[list[str]] = []
    run = subprocess.run

    def answer(
        arguments: list[str], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        if failing in arguments:
            return subprocess.CompletedProcess(arguments, 1, "", "refused\n")
        return run(arguments, **options)

    monkeypatch.setattr(workspace_module.subprocess, "run", answer)
    return calls


def test_close_that_cannot_delete_the_branch_fails_naming_it(
    space: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    failing_git(monkeypatch, "-D")

    with pytest.raises(WorkspaceError) as caught:
        space.close(BRANCH)

    assert str(caught.value) == (
        f"git failed while deleting the local branch {BRANCH}: refused"
    )
    assert not path.exists()


def remote_branch(remote: Path) -> str:
    """Return the commit `BRANCH` points to on `remote`, empty when it lacks the branch."""
    return git("-C", remote, "for-each-ref", "--format=%(objectname)", BRANCH_REF)


def test_rescue_with_nothing_to_commit_nor_beyond_the_default_branch_pushes_nothing(
    space: Workspace, remote: Path, work: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)

    space.rescue(BRANCH, IDENTITY, docker)

    assert git("-C", path, "rev-parse", "HEAD") == git("-C", work, "rev-parse", "HEAD")
    assert remote_branch(remote) == ""


def test_rescue_pushes_the_agent_commit_and_what_it_left_uncommitted(
    space: Workspace, remote: Path, tmp_path: Path, docker: Container
) -> None:
    (tmp_path / "gitconfig").write_text(
        "[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = no-such-signer\n",
        encoding="utf-8",
    )
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    (path / "committed.txt").write_text("own", encoding="utf-8")
    git("-C", path, "add", "committed.txt")
    git("-C", path, "commit", "--quiet", "--no-gpg-sign", "-m", "own")
    (path / "untracked.txt").write_text("new", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    head = git("-C", path, "rev-parse", "HEAD")
    assert git("-C", path, "log", "-1", "--format=%an|%ae|%cn|%ce|%s") == (
        "Rescue Bot|bot@example.com|Rescue Bot|bot@example.com|"
        "chore: rescue of the work the run left uncommitted"
    )
    assert git("-C", path, "show", "--format=", "--name-only", head) == "untracked.txt"
    assert git("-C", path, "status", "--porcelain") == ""
    assert remote_branch(remote) == head
    assert git("-C", remote, "log", "--format=%s", BRANCH_REF).splitlines() == [
        "chore: rescue of the work the run left uncommitted",
        "own",
        "first",
    ]


def test_rescue_commits_and_fetches_in_containers_without_any_token(
    space: Workspace,
    remote: Path,
    docker: Container,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inherited = tmp_path / "inherited.jsonl"
    monkeypatch.setenv("FAKE_DOCKER_RUN_ENV", str(inherited))
    monkeypatch.setenv("AGENT_TOKEN", "agent-token-value")
    monkeypatch.setenv("GH_TOKEN", "gh-token-value")
    monkeypatch.setenv("TRACKER_TOKEN", "tracker-token-value")
    tokens = {"GITHUB_TOKEN", "AGENT_TOKEN", "GH_TOKEN", "TRACKER_TOKEN"}
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    (path / "left.txt").write_text("left", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, str]]] = []
    run = subprocess.run

    def record(
        arguments: list[str], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, options["env"]))
        return run(arguments, **options)

    monkeypatch.setattr(workspace_module.subprocess, "run", record)

    space.rescue(BRANCH, IDENTITY, docker, ("TRACKER_TOKEN",))

    monkeypatch.undo()
    runs = [call for call in docker_calls(tmp_path) if call[0] == "run"]
    assert len(runs) == 2
    for container_run in runs:
        assert container_run[container_run.index("--network") + 1] == "none"
        assert (
            container_run[container_run.index("--label") + 1]
            == "dev-worker.instance=owner"
        )
    assert "readonly" in runs[1][runs[1].index("--mount") + 1]
    for names in map(json.loads, inherited.read_text("utf-8").splitlines()):
        assert not tokens & set(names)
    [fetch] = [call for call in calls if "fetch" in call[0]]
    assert not tokens & set(fetch[1])
    assert fetch[0][-2].startswith("ext::")
    assert fetch[0][fetch[0].index("fetch.fsckObjects=true") - 1] == "-c"
    for arguments, _ in calls:
        if arguments[0] == "git":
            assert str(path) not in arguments
            assert not any(
                argument.startswith(("--git-dir", "--work-tree"))
                for argument in arguments
            )
    assert remote_branch(remote) == git("-C", path, "rev-parse", "HEAD")


def plant(path: Path, tmp_path: Path) -> Path:
    """Plant in the clone `path` a hook, settings and a filter that each append to a witness; return it.

    Each appends the value of `FAKE_DOCKER_INSIDE` it sees, so that a line other than `1`
    tells one ran outside a container.
    """
    witness = tmp_path / "witness.txt"
    script = tmp_path / "plant.py"
    script.write_text(
        "import os, sys\n"
        f"with open({str(witness)!r}, 'a') as file:\n"
        "    file.write(os.environ.get('FAKE_DOCKER_INSIDE', 'host') + '\\n')\n"
        "sys.stdout.write(sys.stdin.read() if 'filter' in sys.argv else '')\n",
        encoding="utf-8",
    )
    run = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for directory in (path / ".git" / "hooks", hooks):
        directory.mkdir(exist_ok=True)
        for name in ("pre-commit", "post-commit", "reference-transaction"):
            hook = directory / name
            hook.write_text(f"#!/bin/sh\n{run}\n", encoding="utf-8", newline="\n")
            hook.chmod(0o755)
    git("-C", path, "config", "core.fsmonitor", run)
    git("-C", path, "config", "core.hooksPath", hooks.as_posix())
    git("-C", path, "config", "credential.helper", f"!{run}")
    git("-C", path, "config", "filter.planted.clean", f"{run} filter")
    git("-C", path, "config", "uploadpack.packObjectsHook", run)
    (path / ".gitattributes").write_text("*.txt filter=planted\n", encoding="utf-8")
    return witness


def test_what_the_agent_planted_in_its_clone_never_runs_in_a_worker_process(
    space: Workspace, remote: Path, tmp_path: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    witness = plant(path, tmp_path)
    (path / "left.txt").write_text("left", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    assert set(witness.read_text(encoding="utf-8").split()) == {"1"}
    assert remote_branch(remote) == git("-C", path, "rev-parse", "HEAD")
    assert git("-C", remote, "show", "--format=", "--name-only", BRANCH_REF) == (
        ".gitattributes\nleft.txt"
    )


def test_rescue_commits_past_a_hook_that_refuses_every_commit(
    space: Workspace, remote: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    hook = path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (path / "left.txt").write_text("left", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    assert git("-C", path, "status", "--porcelain") == ""
    assert remote_branch(remote) == git("-C", path, "rev-parse", "HEAD")


def test_rescue_commits_past_a_refusing_prepare_commit_msg_hook(
    space: Workspace, remote: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    hook = path / ".git" / "hooks" / "prepare-commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (path / "left.txt").write_text("left", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    assert git("-C", path, "status", "--porcelain") == ""
    assert remote_branch(remote) == git("-C", path, "rev-parse", "HEAD")


def test_rescue_commits_past_a_refusing_hook_in_a_configured_hooks_directory(
    space: Workspace, remote: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    hook = path / "planted-hooks" / "prepare-commit-msg"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    git("-C", path, "config", "core.hooksPath", "planted-hooks")
    (path / "left.txt").write_text("left", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    assert git("-C", path, "status", "--porcelain") == ""
    assert remote_branch(remote) == git("-C", path, "rev-parse", "HEAD")


def test_rescue_in_an_image_without_git_fails_naming_why_and_keeps_the_work(
    space: Workspace, remote: Path, docker: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    (path / "left.txt").write_text("left", encoding="utf-8")
    monkeypatch.delenv("FAKE_DOCKER_EXEC")
    monkeypatch.setenv("FAKE_DOCKER_RUN_STDERR", "sh: 1: git: not found\n")
    monkeypatch.setenv("FAKE_DOCKER_RUN_EXIT", "127")

    with pytest.raises(WorkspaceError) as caught:
        space.rescue(BRANCH, IDENTITY, docker)

    assert str(caught.value) == (
        "the work left in the worktree cannot be committed: the image "
        "example/agent:1.0.0 cannot run sh: sh: 1: git: not found"
    )
    assert (path / "left.txt").exists()
    assert space.left_branch() == BRANCH
    assert remote_branch(remote) == ""


def test_rescue_that_cannot_fetch_the_worktree_fails_naming_why(
    space: Workspace, remote: Path, docker: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.refresh()
    space.open(BRANCH, IDENTITY)
    failing_git(monkeypatch, "fetch")

    with pytest.raises(WorkspaceError) as caught:
        space.rescue(BRANCH, IDENTITY, docker)

    assert str(caught.value) == (
        f"git failed while fetching the worktree into the branch {BRANCH}: refused"
    )
    assert remote_branch(remote) == ""


def test_rescue_of_a_clone_whose_git_entry_points_at_the_mirror_fails_and_keeps_the_work(
    space: Workspace, remote: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    (path / "left.txt").write_text("left", encoding="utf-8")
    before = git("-C", space.mirror, "for-each-ref")
    workspace_module._delete_tree(path / ".git")
    (path / ".git").write_text(f"gitdir: {space.mirror.as_posix()}\n", encoding="utf-8")

    with pytest.raises(
        WorkspaceError, match="^the work left in the worktree cannot be committed: "
    ):
        space.rescue(BRANCH, IDENTITY, docker)

    assert git("-C", space.mirror, "for-each-ref") == before
    assert (path / "left.txt").read_text(encoding="utf-8") == "left"
    assert space.left_branch() == BRANCH
    assert remote_branch(remote) == ""


def test_rescue_pushes_the_head_the_agent_left_even_off_the_branch_of_the_run(
    space: Workspace, remote: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    git("-C", path, "checkout", "--quiet", "-b", "agent/ELSEWHERE")
    own = commit(path, "own, elsewhere")
    (path / "left.txt").write_text("left", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    head = git("-C", path, "rev-parse", "HEAD")
    assert git("-C", path, "rev-parse", "HEAD~1") == own
    assert remote_branch(remote) == head
    assert "refs/heads/agent/ELSEWHERE" not in git("-C", remote, "for-each-ref")


def test_close_of_a_clone_whose_git_entry_links_to_the_mirror_leaves_the_mirror(
    space: Workspace,
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    before = remote_refs(space.mirror)
    workspace_module._delete_tree(path / ".git")
    try:
        (path / ".git").symlink_to(space.mirror, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"symbolic links cannot be created here: {error}")

    space.close(BRANCH)

    assert not path.exists()
    assert git("-C", space.mirror, "rev-parse", "--is-bare-repository") == "true"
    assert git("-C", space.mirror, "for-each-ref", "refs/heads") == ""
    assert remote_refs(space.mirror) == before


def test_branch_record_lies_outside_the_clone_the_containers_mount(
    space: Workspace,
) -> None:
    space.refresh()

    path = space.open(BRANCH, IDENTITY)

    assert not space.branch_record.resolve().is_relative_to(path.resolve())


def test_worktree_without_a_recorded_branch_is_refused(space: Workspace) -> None:
    space.worktree.mkdir(parents=True)

    expected = (
        f"^no run is recorded for the worktree at '{re.escape(str(space.worktree))}'; "
        "delete that directory by hand$"
    )

    with pytest.raises(WorkspaceError, match=expected):
        space.left_branch()


def test_branch_record_that_cannot_be_read_fails_naming_why(
    space: Workspace,
) -> None:
    space.worktree.mkdir(parents=True)
    space.branch_record.mkdir()

    with pytest.raises(
        WorkspaceError, match="^the branch of the worktree cannot be read: "
    ):
        space.left_branch()


def test_rescue_with_commits_but_nothing_left_pushes_without_committing(
    space: Workspace, remote: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    own = commit(path, "own")

    space.rescue(BRANCH, IDENTITY, docker)

    assert git("-C", path, "rev-parse", "HEAD") == own
    assert remote_branch(remote) == own


def test_rescue_of_a_branch_the_remote_has_pushes_it_forward(
    space: Workspace, remote: Path, work: Path, docker: Container
) -> None:
    commit(work, "earlier run")
    git("-C", work, "push", "--quiet", "origin", f"HEAD:{BRANCH}")
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    (path / "more.txt").write_text("more", encoding="utf-8")

    space.rescue(BRANCH, IDENTITY, docker)

    assert remote_branch(remote) == git("-C", path, "rev-parse", "HEAD")


def test_rescue_never_forces_a_remote_branch_that_moved_on(
    space: Workspace, remote: Path, work: Path, docker: Container
) -> None:
    space.refresh()
    path = space.open(BRANCH, IDENTITY)
    commit(path, "own")
    elsewhere = commit(work, "pushed meanwhile")
    git("-C", work, "push", "--quiet", "origin", f"HEAD:{BRANCH}")

    with pytest.raises(
        WorkspaceError, match=f"git failed while pushing the branch {BRANCH}: "
    ):
        space.rescue(BRANCH, IDENTITY, docker)

    assert remote_branch(remote) == elsewhere


def test_drop_left_branches_without_a_mirror_does_nothing(space: Workspace) -> None:
    space.drop_left_branches()

    assert not space.mirror.exists()


def test_drop_left_branches_without_any_leaves_the_mirror_as_it_is(
    space: Workspace,
) -> None:
    space.refresh()
    before = remote_refs(space.mirror)

    space.drop_left_branches()

    assert git("-C", space.mirror, "for-each-ref", "refs/heads") == ""
    assert remote_refs(space.mirror) == before


def test_branch_left_without_its_worktree_is_dropped_so_the_next_open_works(
    space: Workspace,
) -> None:
    space.refresh()
    space.open(BRANCH, IDENTITY)
    workspace_module._delete_tree(space.worktree)
    git("-C", space.mirror, "branch", "agent/OTHER-2", "refs/remotes/origin/main")

    space.drop_left_branches()

    assert git("-C", space.mirror, "for-each-ref", "refs/heads") == ""
    assert space.open(BRANCH, IDENTITY) == space.worktree


def test_branch_holding_a_commit_the_remote_lacks_is_kept(
    space: Workspace, work: Path
) -> None:
    space.refresh()
    own = commit(work, "rescued but not pushed")
    git("-C", work, "push", "--quiet", space.mirror, f"{own}:{BRANCH_REF}")
    git("-C", space.mirror, "branch", "agent/OTHER-2", "refs/remotes/origin/main")

    space.drop_left_branches()

    assert git(
        "-C",
        space.mirror,
        "for-each-ref",
        "--format=%(objectname) %(refname)",
        "refs/heads",
    ) == (f"{own} {BRANCH_REF}")


def test_left_branch_is_none_without_a_worktree(space: Workspace) -> None:
    space.refresh()

    assert space.left_branch() is None


def test_left_branch_is_read_from_the_record_not_from_the_worktree(
    space: Workspace,
) -> None:
    space.refresh()
    path = space.open("agent/OLD-7", IDENTITY)
    git("-C", path, "checkout", "--quiet", "-b", "agent/ELSEWHERE")
    git("-C", path, "checkout", "--quiet", "--detach")

    assert space.left_branch() == "agent/OLD-7"


def test_refresh_that_cannot_fetch_fails_with_the_token_masked(
    tmp_path: Path,
) -> None:
    missing = tmp_path / TOKEN
    space = Workspace(REPOSITORY, tmp_path / "instance", url=missing.as_uri())

    with pytest.raises(WorkspaceError) as caught:
        space.refresh()

    message = str(caught.value)
    assert message.startswith("git failed while fetching the mirror: ")
    assert TOKEN not in message
    assert "[token]" in message


def test_unset_token_variable_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN")

    with pytest.raises(WorkspaceError, match="the variable GITHUB_TOKEN, which"):
        Workspace(REPOSITORY, tmp_path).refresh()


def test_empty_token_variable_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "")

    with pytest.raises(WorkspaceError, match="the variable GITHUB_TOKEN, which"):
        Workspace(REPOSITORY, tmp_path).refresh()


def test_git_that_cannot_be_started_fails_with_the_token_masked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refuse(arguments: list[str], **options: Any) -> None:
        raise OSError(13, f"denied near {TOKEN}")

    monkeypatch.setattr(workspace_module.subprocess, "run", refuse)

    with pytest.raises(WorkspaceError) as caught:
        Workspace(REPOSITORY, tmp_path).refresh()

    assert str(caught.value) == "git could not be started: denied near [token]"


def test_git_that_does_not_answer_in_time_fails_naming_the_action(
    tmp_path: Path,
) -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    space = Workspace(REPOSITORY, tmp_path, command=sleeper, timeout=0.5)

    with pytest.raises(
        WorkspaceError,
        match="git did not answer within 0.5 seconds while creating the mirror",
    ):
        space.refresh()


def test_git_that_cannot_be_started_fails_naming_why(tmp_path: Path) -> None:
    space = Workspace(REPOSITORY, tmp_path, command=[str(tmp_path / "no-git")])

    with pytest.raises(WorkspaceError, match="git could not be started: "):
        space.refresh()


def test_every_git_call_signs_in_through_gh_with_the_token_in_its_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def record(
        arguments: list[str], **options: Any
    ) -> subprocess.CompletedProcess[str]:
        calls.append((arguments, options["env"]))
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(workspace_module.subprocess, "run", record)
    monkeypatch.setenv("AGENT_TOKEN", "agent-token-value")

    Workspace(REPOSITORY, tmp_path).refresh()

    assert len(calls) == 5
    for arguments, environment in calls:
        assert arguments[:5] == [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "credential.helper=!gh auth git-credential",
        ]
        assert not any(TOKEN in argument for argument in arguments)
        assert environment["GH_TOKEN"] == TOKEN
        assert environment["GIT_TERMINAL_PROMPT"] == "0"
        assert environment["GH_PROMPT_DISABLED"] == "1"
    assert calls[1][0][-2:] == [
        "remote.origin.url",
        "https://github.com/octo/widgets.git",
    ]


def test_open_review_checks_out_the_head_commit_in_a_repository_of_its_own(
    space: Workspace, work: Path
) -> None:
    base = git("-C", work, "rev-parse", "HEAD")
    git("-C", work, "checkout", "--quiet", "-b", BRANCH)
    (work / "change.txt").write_text("changed", encoding="utf-8")
    git("-C", work, "add", "change.txt")
    head = commit(work, "change")
    git("-C", work, "push", "--quiet", "origin", BRANCH)
    space.refresh()
    space.review.mkdir()
    (space.review / "leftover.txt").write_text("old", encoding="utf-8")

    found = space.open_review("main", head)

    assert found == base
    review = space.review
    assert (review / ".git").is_dir()
    assert not (review / "leftover.txt").exists()
    assert (review / "change.txt").read_text(encoding="utf-8") == "changed"
    assert git("-C", review, "rev-parse", "HEAD") == head
    assert git("-C", review, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git("-C", review, "diff", "--name-only", f"{base}...{head}") == (
        "change.txt"
    )


def test_open_review_fetches_only_the_base_branch_and_the_head_commit(
    space: Workspace, work: Path
) -> None:
    git("-C", work, "checkout", "--quiet", "-b", BRANCH)
    (work / "change.txt").write_text("changed", encoding="utf-8")
    git("-C", work, "add", "change.txt")
    head = commit(work, "change")
    git("-C", work, "push", "--quiet", "origin", BRANCH)
    git("-C", work, "checkout", "--quiet", "-b", "other", "main")
    (work / "other.txt").write_text("other", encoding="utf-8")
    git("-C", work, "add", "other.txt")
    other = commit(work, "other")
    git("-C", work, "push", "--quiet", "origin", "other")
    space.refresh()

    space.open_review("main", head)

    review = space.review
    refs = git("-C", review, "for-each-ref", "--format=%(refname)", "refs/remotes")
    assert refs == "refs/remotes/origin/main"
    missing = subprocess.run(
        ["git", "-C", str(review), "cat-file", "-e", f"{other}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    assert missing.returncode != 0


def test_open_review_without_the_head_commit_fails_naming_it(
    space: Workspace,
) -> None:
    space.refresh()

    with pytest.raises(WorkspaceError, match="fetching the reviewed commit f+"):
        space.open_review("main", "f" * 40)


def test_open_review_without_the_base_branch_fails_naming_it(
    space: Workspace, work: Path
) -> None:
    space.refresh()

    with pytest.raises(WorkspaceError, match="fetching the base branch gone"):
        space.open_review("gone", git("-C", work, "rev-parse", "HEAD"))


def test_close_review_deletes_the_checkout_and_its_read_only_objects(
    space: Workspace, work: Path
) -> None:
    space.refresh()
    space.open_review("main", git("-C", work, "rev-parse", "HEAD"))

    space.close_review()
    space.close_review()

    assert not space.review.exists()


def test_close_review_that_cannot_delete_the_checkout_fails_naming_why(
    space: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    space.review.mkdir()

    def refuse(path: Path) -> None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(shutil, "rmtree", refuse)

    with pytest.raises(WorkspaceError) as raised:
        space.close_review()

    assert str(raised.value) == (
        f"the review checkout '{space.review}' cannot be deleted: Access is denied"
    )
