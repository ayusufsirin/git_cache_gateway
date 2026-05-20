from pathlib import Path

from git_cache_gateway.config import Config, GitLabConfig
from git_cache_gateway.mirror import MirrorManager
from git_cache_gateway.util import run


def _git(cmd, cwd: Path):
    result = run(["git", *cmd], cwd=cwd, check=False)
    assert result.returncode == 0, result.stderr
    return result


def test_safe_push_refspecs_excludes_hidden_and_head_refs(tmp_path, monkeypatch):
    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")

    src = tmp_path / "src"
    _git(["init", str(src)], cwd=tmp_path)
    _git(["config", "user.email", "test@example.local"], cwd=src)
    _git(["config", "user.name", "Test User"], cwd=src)
    (src / "README.md").write_text("hello\n")
    _git(["add", "README.md"], cwd=src)
    _git(["commit", "-m", "init"], cwd=src)
    _git(["tag", "v1"], cwd=src)

    mirror = tmp_path / "mirror.git"
    _git(["clone", "--mirror", str(src), str(mirror)], cwd=tmp_path)
    head_sha = run(["git", "rev-parse", "refs/heads/master"], cwd=mirror, check=True).stdout.strip()
    _git(["update-ref", "refs/merge-requests/1/head", head_sha], cwd=mirror)
    _git(["update-ref", "refs/heads/HEAD", head_sha], cwd=mirror)

    cfg = Config(gitlab=GitLabConfig(base_url="https://gitlab.example.local"))
    manager = MirrorManager(cfg)
    refspecs, skipped = manager._safe_push_refspecs(mirror)

    assert "+refs/heads/master:refs/heads/master" in refspecs
    assert "+refs/tags/v1:refs/tags/v1" in refspecs
    assert all("refs/merge-requests" not in spec for spec in refspecs)
    assert all("refs/heads/HEAD" not in spec for spec in refspecs)
    assert "refs/heads/HEAD" in skipped


def test_push_refspec_branch_extraction_and_protected_error(monkeypatch):
    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")
    manager = MirrorManager(Config(gitlab=GitLabConfig(base_url="https://gitlab.example.local")))

    batch = [
        "+refs/heads/main:refs/heads/main",
        "+refs/heads/feature/test:refs/heads/feature/test",
        "+refs/tags/v1:refs/tags/v1",
    ]

    assert manager._branches_in_refspec_batch(batch) == ["main", "feature/test"]
    assert manager._protected_branch_push_error(
        "remote: GitLab: You are not allowed to force push code to a protected branch on this project."
    )


def test_lfs_missing_push_error_detection(monkeypatch):
    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")
    manager = MirrorManager(Config(gitlab=GitLabConfig(base_url="https://gitlab.example.local")))

    assert manager._lfs_missing_push_error(
        'remote: GitLab: LFS objects are missing. Ensure LFS is properly set up or try a manual "git lfs push --all".'
    )
    assert manager._lfs_missing_push_error('try a manual "git lfs push --all"')
    assert not manager._lfs_missing_push_error("remote rejected: protected branch")


def test_push_recovers_from_lfs_missing(monkeypatch, tmp_path):
    import subprocess

    from git_cache_gateway.urlmap import RepoMapping

    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")
    manager = MirrorManager(
        Config(
            gitlab=GitLabConfig(base_url="https://gitlab.example.local"),
        )
    )

    mapping = RepoMapping(
        provider="github.com",
        repo_path="example/repo",
        remote_url="https://github.com/example/repo.git",
        gitlab_full_path="mirror/github.com/example/repo",
        gitlab_http_url="https://gitlab.example.local/mirror/github.com/example/repo.git",
    )

    refspecs = ["+refs/heads/main:refs/heads/main"]
    push_attempts = {"count": 0}
    lfs_syncs = {"count": 0}

    def fake_run_git(args, **kwargs):
        if args and args[0] == "push":
            push_attempts["count"] += 1
            if push_attempts["count"] == 1:
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "",
                    'remote: GitLab: LFS objects are missing. Ensure LFS is properly set up or try a manual "git lfs push --all".\n',
                )
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def fake_sync_lfs(*args, **kwargs):
        lfs_syncs["count"] += 1
        return kwargs["refspecs"]

    monkeypatch.setattr(manager, "_run_git_with_retries", fake_run_git)
    monkeypatch.setattr(manager, "_safe_push_refspecs", lambda _mirror_dir: (refspecs, []))
    monkeypatch.setattr(manager, "_sync_lfs_to_gitlab", fake_sync_lfs)
    monkeypatch.setattr(manager, "_sync_gitlab_default_branch", lambda _mapping: None)

    manager._push_local_mirror_to_gitlab(mapping)

    assert lfs_syncs["count"] == 1
    assert push_attempts["count"] == 2


def test_lfs_upstream_missing_object_error_detection(monkeypatch):
    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")
    manager = MirrorManager(Config(gitlab=GitLabConfig(base_url="https://gitlab.example.local")))

    assert manager._lfs_upstream_missing_object_error("Object does not exist on the server: [404]")
    assert manager._lfs_upstream_missing_object_error("error: failed to fetch some objects from info/lfs")
    assert not manager._lfs_upstream_missing_object_error("remote rejected: protected branch")


def test_push_allows_incomplete_lfs_by_disabling_gitlab_lfs(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    from git_cache_gateway.mirror import LFSIncompleteError
    from git_cache_gateway.urlmap import RepoMapping

    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")
    manager = MirrorManager(Config(gitlab=GitLabConfig(base_url="https://gitlab.example.local")))

    mapping = RepoMapping(
        provider="github.com",
        repo_path="example/repo",
        remote_url="https://github.com/example/repo.git",
        gitlab_full_path="mirror/github.com/example/repo",
        gitlab_http_url="https://gitlab.example.local/mirror/github.com/example/repo.git",
    )

    refspecs = ["+refs/heads/main:refs/heads/main"]
    push_attempts = {"count": 0}
    disabled = {"count": 0}

    def fake_run_git(args, **kwargs):
        if args and args[0] == "push":
            push_attempts["count"] += 1
            if push_attempts["count"] == 1:
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "",
                    'remote: GitLab: LFS objects are missing. Ensure LFS is properly set up or try a manual "git lfs push --all".\n',
                )
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def fake_sync_lfs(*args, **kwargs):
        raise LFSIncompleteError("all refs have missing upstream LFS objects")

    def fake_set_lfs(project_id, enabled):
        assert project_id == 123
        assert enabled is False
        disabled["count"] += 1

    monkeypatch.setattr(manager, "_run_git_with_retries", fake_run_git)
    monkeypatch.setattr(manager, "_safe_push_refspecs", lambda _mirror_dir: (refspecs, []))
    monkeypatch.setattr(manager, "_sync_lfs_to_gitlab", fake_sync_lfs)
    monkeypatch.setattr(manager, "_sync_gitlab_default_branch", lambda _mapping: None)
    monkeypatch.setattr(manager.gitlab, "set_project_lfs_enabled", fake_set_lfs)

    manager._push_local_mirror_to_gitlab(mapping, project=SimpleNamespace(id=123))

    assert disabled["count"] == 1
    assert push_attempts["count"] == 2
