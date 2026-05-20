from pathlib import Path

from git_cache_gateway.config import CacheConfig, Config, GitLabConfig
from git_cache_gateway.mirror import MirrorManager
from git_cache_gateway.urlmap import RepoMapping


def test_resolve_relative_submodule_url(monkeypatch, tmp_path):
    monkeypatch.setenv("GITCACHE_GITLAB_TOKEN", "dummy")
    cfg = Config(
        gitlab=GitLabConfig(base_url="https://gitlab.example.local"),
        cache=CacheConfig(workdir=tmp_path / "cache", lockdir=tmp_path / "locks"),
    )
    manager = MirrorManager(cfg)
    mapping = RepoMapping(
        provider="github.com",
        repo_path="owner/project",
        remote_url="https://github.com/owner/project.git",
        gitlab_full_path="mirror/github.com/owner/project",
        gitlab_http_url="https://gitlab.example.local/mirror/github.com/owner/project.git",
    )

    assert manager._resolve_submodule_url(mapping, "../lib.git") == "https://github.com/owner/lib.git"
    assert manager._resolve_submodule_url(mapping, "./vendor/lib.git") == "https://github.com/owner/project/vendor/lib.git"
    assert manager._resolve_submodule_url(mapping, "https://gitlab.com/group/lib.git") == "https://gitlab.com/group/lib.git"


def test_read_urls_from_file(tmp_path):
    from git_cache_gateway.cli import _read_urls_from_file

    path = tmp_path / "repos.txt"
    path.write_text(
        "\n"
        "# comment\n"
        "https://github.com/one/repo.git\n"
        "  https://github.com/two/repo.git  \n",
        encoding="utf-8",
    )

    assert _read_urls_from_file(str(path)) == [
        "https://github.com/one/repo.git",
        "https://github.com/two/repo.git",
    ]
