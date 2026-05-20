from __future__ import annotations

import logging
import posixpath
import shutil
import time
from pathlib import Path, PurePosixPath
from collections.abc import Iterable

from .config import Config
from .gitlab_api import GitLabAPI
from .locks import file_lock
from .urlmap import RepoMapping
from . import __version__
from .util import git_tls_env, inject_basic_auth, run


LOG = logging.getLogger("git-cache-gateway.mirror")


class MirrorError(RuntimeError):
    pass


class LFSIncompleteError(MirrorError):
    pass


class MirrorManager:
    """GitLab-backed mirror manager.

    The manager can be used in two modes:
      * synchronous (`ensure`) for CLI/manual tests or old blocking behavior
      * asynchronous (`mirror_once`) from the background scheduler

    The request path should usually call the cheap readiness methods first and
    avoid blocking clients on expensive upstream clone/push operations.
    """

    INIT_BRANCH = "__git_cache_gateway_init__"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.gitlab = GitLabAPI(cfg.gitlab, cfg.token, cfg.tls)
        self.cfg.cache.workdir.mkdir(parents=True, exist_ok=True)
        self.cfg.cache.lockdir.mkdir(parents=True, exist_ok=True)

    def _mirror_log(self, message: str, *args: object) -> None:
        if self.cfg.logging.mirror_events:
            LOG.info(message, *args)

    def _upstream_git_env(self) -> dict[str, str] | None:
        env = git_tls_env(
            verify_tls=self.cfg.upstream.verify_tls,
            ca_file=self.cfg.tls.ca_file,
            ca_path=self.cfg.tls.ca_path,
        )
        return env or None

    def _gitlab_git_env(self) -> dict[str, str] | None:
        env = git_tls_env(
            verify_tls=self.cfg.gitlab.verify_tls,
            ca_file=self.cfg.tls.ca_file,
            ca_path=self.cfg.tls.ca_path,
        )
        return env or None

    def _git_cmd(self, *args: str) -> list[str]:
        """Build a git command with configured HTTP transport tuning.

        These -c options are intentionally passed per command instead of using
        global git config in the container. This keeps the gateway deterministic
        and solves large-repository smart-HTTP failures such as:

            unable to rewind rpc post data - try increasing http.postBuffer
            RPC failed; curl 65 seek callback returned error 1
        """
        cmd = ["git"]
        if self.cfg.git.http_version:
            cmd += ["-c", f"http.version={self.cfg.git.http_version}"]
        if self.cfg.git.post_buffer > 0:
            cmd += ["-c", f"http.postBuffer={self.cfg.git.post_buffer}"]
        if self.cfg.git.low_speed_limit >= 0:
            cmd += ["-c", f"http.lowSpeedLimit={self.cfg.git.low_speed_limit}"]
        if self.cfg.git.low_speed_time >= 0:
            cmd += ["-c", f"http.lowSpeedTime={self.cfg.git.low_speed_time}"]
        cmd.extend(args)
        return cmd

    def _run_git_with_retries(
        self,
        args: list[str],
        *,
        context: str,
        cwd: Path | None = None,
        env_extra: dict[str, str] | None = None,
        cleanup_before_retry=None,
    ):
        attempts = max(1, self.cfg.git.operation_retries)
        delay = self.cfg.git.retry_backoff_seconds
        result = None
        for attempt in range(1, attempts + 1):
            if attempt > 1 and cleanup_before_retry is not None:
                cleanup_before_retry()
            result = run(self._git_cmd(*args), cwd=cwd, check=False, env_extra=env_extra)
            if result.returncode == 0:
                if attempt > 1:
                    self._mirror_log("mirror_git_retry_success context=%s attempt=%s", context, attempt)
                return result
            if attempt >= attempts:
                return result
            self._mirror_log(
                "mirror_git_retry context=%s attempt=%s/%s backoff_seconds=%s stderr=%r",
                context,
                attempt,
                attempts,
                delay,
                result.stderr[-500:].strip(),
            )
            if delay > 0:
                time.sleep(delay)
            delay *= self.cfg.git.retry_backoff_multiplier
        assert result is not None
        return result

    def local_mirror_dir(self, mapping: RepoMapping) -> Path:
        return self.cfg.cache.workdir / "mirrors" / mapping.provider / (mapping.repo_path + ".git")

    def iter_gitlab_mirror_mappings(self) -> Iterable[RepoMapping]:
        """Yield mappings for projects already present under the GitLab mirror root.

        This maintenance path does not depend on the local /data cache. It lets
        repair-default-branches inspect existing mirror projects after the local
        bare mirror cache has been deleted or moved.
        """
        root = self.gitlab.get_group(self.cfg.gitlab.root_group)
        if root is None:
            return

        def walk(group) -> Iterable[RepoMapping]:
            for project in self.gitlab.list_group_projects(group.id):
                full_path = project.path_with_namespace.strip("/")
                root_prefix = self.cfg.gitlab.root_group.strip("/") + "/"
                if not full_path.startswith(root_prefix):
                    continue
                rel = full_path[len(root_prefix):]
                parts = rel.split("/")
                if len(parts) < 3:
                    continue
                provider = parts[0]
                if provider not in self.cfg.providers.hosts:
                    continue
                repo_path = str(PurePosixPath(*parts[1:]))
                remote_url = f"{self.cfg.providers.default_scheme}://{provider}/{repo_path}.git"
                yield RepoMapping(
                    provider=provider,
                    repo_path=repo_path,
                    remote_url=remote_url,
                    gitlab_full_path=full_path,
                    gitlab_http_url=project.http_url_to_repo,
                )
            for subgroup in self.gitlab.list_group_subgroups(group.id):
                yield from walk(subgroup)

        yield from walk(root)

    def _stamp_path(self, mapping: RepoMapping) -> Path:
        return self.cfg.cache.workdir / "stamps" / mapping.provider / (mapping.repo_path.replace("/", "__") + ".stamp")

    def is_stale(self, mapping: RepoMapping) -> bool:
        if self.cfg.cache.update_if_older_than_seconds <= 0:
            return False
        stamp = self._stamp_path(mapping)
        if not stamp.exists():
            return True
        return (time.time() - stamp.stat().st_mtime) > self.cfg.cache.update_if_older_than_seconds

    def _touch_stamp(self, mapping: RepoMapping) -> None:
        stamp = self._stamp_path(mapping)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()

    def _is_gateway_init_branch(self, branch: str | None) -> bool:
        return bool(branch and branch.startswith(self.INIT_BRANCH))

    def _local_mirror_is_git_repo(self, mirror_dir: Path) -> bool:
        return (mirror_dir / "config").exists() and (mirror_dir / "objects").exists()

    def _local_mirror_has_refs(self, mirror_dir: Path) -> bool:
        if not self._local_mirror_is_git_repo(mirror_dir):
            return False
        result = run(["git", "show-ref", "--heads", "--tags"], cwd=mirror_dir, check=False)
        return result.returncode == 0 and bool(result.stdout.strip())

    def _local_mirror_branches(self, mirror_dir: Path) -> list[str]:
        if not self._local_mirror_is_git_repo(mirror_dir):
            return []
        result = run(["git", "for-each-ref", "--format=%(refname:short)", "refs/heads"], cwd=mirror_dir, check=False)
        if result.returncode != 0:
            return []
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def _local_mirror_default_branch(self, mirror_dir: Path) -> str | None:
        """Return the upstream default branch stored in the bare mirror."""
        if not self._local_mirror_is_git_repo(mirror_dir):
            return None

        result = run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=mirror_dir, check=False)
        if result.returncode == 0 and result.stdout.strip():
            branch = result.stdout.strip()
            if branch.startswith("refs/heads/"):
                branch = branch[len("refs/heads/") :]
            if branch and branch != "HEAD" and not branch.endswith("/HEAD"):
                return branch

        branches = self._local_mirror_branches(mirror_dir)
        for preferred in ("main", "master"):
            if preferred in branches:
                return preferred
        return branches[0] if branches else None

    def _sync_gitlab_default_branch(self, mapping: RepoMapping) -> None:
        if not self.repair_gitlab_default_branch(mapping):
            self._mirror_log(
                "mirror_default_branch_sync_skipped remote=%s project=%s",
                mapping.remote_url,
                mapping.gitlab_full_path,
            )

    def _gitlab_mirror_has_refs(self, mapping: RepoMapping) -> bool:
        repo_url = inject_basic_auth(
            mapping.gitlab_http_url,
            self.cfg.gitlab.git_http_username,
            self.cfg.token,
        )
        result = run(self._git_cmd("ls-remote", "--heads", "--tags", repo_url), check=False, env_extra=self._gitlab_git_env())
        return result.returncode == 0 and bool(result.stdout.strip())

    def _gitlab_mirror_heads(self, mapping: RepoMapping) -> list[str]:
        repo_url = inject_basic_auth(
            mapping.gitlab_http_url,
            self.cfg.gitlab.git_http_username,
            self.cfg.token,
        )
        result = run(self._git_cmd("ls-remote", "--heads", repo_url), check=False, env_extra=self._gitlab_git_env())
        if result.returncode != 0:
            raise MirrorError(
                f"Failed to list GitLab mirror heads {mapping.gitlab_http_url}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

        heads: list[str] = []
        prefix = "refs/heads/"
        for line in result.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) != 2 or not parts[1].startswith(prefix):
                continue
            branch = parts[1][len(prefix) :]
            if branch and branch not in heads:
                heads.append(branch)
        return heads

    def _upstream_default_branch(self, mapping: RepoMapping) -> str | None:
        """Return the upstream advertised HEAD branch without using local cache.

        This is used by default-branch repair when the local bare mirror cache
        under /data has been deleted. It is intentionally best-effort: offline
        gateways or private upstreams without credentials should still be able
        to repair from GitLab-local branch names using the normal main/master
        fallback below.
        """
        result = run(
            self._git_cmd("ls-remote", "--symref", mapping.remote_url, "HEAD"),
            check=False,
            env_extra=self._upstream_git_env(),
        )
        if result.returncode != 0:
            return None

        prefix = "ref: refs/heads/"
        suffix = "\tHEAD"
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith(prefix) and line.endswith(suffix):
                branch = line[len(prefix) : -len(suffix)].strip()
                return branch or None
        return None

    def _gitlab_advertised_head(self, mapping: RepoMapping) -> str | None:
        """Return the Git smart-HTTP advertised HEAD branch, if any."""
        repo_url = inject_basic_auth(
            mapping.gitlab_http_url,
            self.cfg.gitlab.git_http_username,
            self.cfg.token,
        )
        result = run(
            self._git_cmd("ls-remote", "--symref", repo_url, "HEAD"),
            check=False,
            env_extra=self._gitlab_git_env(),
        )
        if result.returncode != 0:
            raise MirrorError(
                f"Failed to read GitLab advertised HEAD {mapping.gitlab_http_url}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        prefix = "ref: refs/heads/"
        for line in result.stdout.splitlines():
            if line.startswith(prefix) and line.rstrip().endswith("HEAD"):
                return line[len(prefix):].split()[0]
        return None

    def _force_default_branch_refresh(
        self,
        mapping: RepoMapping,
        *,
        project_id: int,
        desired: str,
        heads: list[str],
    ) -> None:
        """Ask GitLab/Gitaly to rebuild repository HEAD metadata.

        Some GitLab installations do not advertise smart-HTTP HEAD for projects
        that were created empty and later populated by push. Re-setting the same
        default branch is sometimes a no-op, so temporarily toggle through a
        disposable branch created from the desired branch. This keeps the mirror
        path stable and avoids falling back to raw `git push --mirror`.
        """
        temp = "__git_cache_gateway_head_repair__"
        created_temp = False
        try:
            if temp not in heads:
                created_temp = self.gitlab.create_branch(project_id, temp, desired)
            self.gitlab.set_default_branch(project_id, temp)
            self.gitlab.set_default_branch(project_id, desired)
        finally:
            if created_temp:
                try:
                    self.gitlab.delete_branch(project_id, temp)
                except Exception as e:
                    self._mirror_log(
                        "mirror_default_branch_temp_delete_failed remote=%s project=%s branch=%s error=%r",
                        mapping.remote_url,
                        mapping.gitlab_full_path,
                        temp,
                        e,
                    )

    def _choose_gitlab_default_branch(
        self,
        mapping: RepoMapping,
        project_default: str | None,
        gitlab_heads: list[str],
        *,
        use_upstream: bool = True,
    ) -> str | None:
        if not gitlab_heads:
            return None

        if project_default in gitlab_heads and not self._is_gateway_init_branch(project_default):
            return project_default

        if use_upstream:
            upstream_default = self._upstream_default_branch(mapping)
            if upstream_default in gitlab_heads:
                return upstream_default

        local_default = self._local_mirror_default_branch(self.local_mirror_dir(mapping))
        if local_default in gitlab_heads:
            return local_default

        for preferred in ("main", "master"):
            if preferred in gitlab_heads:
                return preferred

        return gitlab_heads[0]

    def repair_gitlab_default_branch(self, mapping: RepoMapping, project=None, *, use_upstream: bool = True) -> bool:
        """Ensure GitLab advertises a cloneable HEAD for this mirror."""
        if project is None:
            project = self.gitlab.get_project(mapping.gitlab_full_path)
        if project is None:
            return False

        heads = self._gitlab_mirror_heads(mapping)
        desired = self._choose_gitlab_default_branch(mapping, project.default_branch, heads, use_upstream=use_upstream)
        if not desired:
            return False

        advertised = self._gitlab_advertised_head(mapping)
        if project.default_branch == desired and advertised == desired:
            return True

        self._mirror_log(
            "mirror_default_branch_repair remote=%s project=%s old=%s new=%s advertised=%s heads=%s",
            mapping.remote_url,
            mapping.gitlab_full_path,
            project.default_branch,
            desired,
            advertised or "<missing>",
            len(heads),
        )
        self.gitlab.set_default_branch(project.id, desired)
        advertised = self._gitlab_advertised_head(mapping)
        if advertised == desired:
            return True

        self._mirror_log(
            "mirror_default_branch_refresh remote=%s project=%s desired=%s advertised=%s",
            mapping.remote_url,
            mapping.gitlab_full_path,
            desired,
            advertised or "<missing>",
        )
        self._force_default_branch_refresh(mapping, project_id=project.id, desired=desired, heads=heads)
        advertised = self._gitlab_advertised_head(mapping)
        if advertised == desired:
            return True

        self._mirror_log(
            "mirror_default_branch_refresh_failed remote=%s project=%s desired=%s advertised=%s",
            mapping.remote_url,
            mapping.gitlab_full_path,
            desired,
            advertised or "<missing>",
        )
        return False

    def gitlab_mirror_ready(self, mapping: RepoMapping) -> bool:
        """Cheap readiness check used on the HTTP request path.

        This intentionally does not clone/fetch/push. It can still perform a
        lightweight GitLab API request and ls-remote against internal GitLab.
        """
        try:
            project = self.gitlab.get_project(mapping.gitlab_full_path)
            if project is None:
                return False
            if not self._gitlab_mirror_has_refs(mapping):
                return False
            try:
                self.repair_gitlab_default_branch(mapping, project=project)
            except Exception as e:
                # Do not make a populated mirror unusable just because HEAD
                # repair failed. The background mirror worker will retry and
                # the warning is less harmful than forcing every request to
                # upstream while offline.
                self._mirror_log(
                    "mirror_default_branch_repair_failed remote=%s project=%s error=%r",
                    mapping.remote_url,
                    mapping.gitlab_full_path,
                    e,
                )
            return True
        except Exception as e:
            self._mirror_log("mirror_ready_check_failed remote=%s project=%s error=%r", mapping.remote_url, mapping.gitlab_full_path, e)
            return False

    def _clone_or_update_local_mirror(self, mapping: RepoMapping) -> None:
        mirror_dir = self.local_mirror_dir(mapping)
        mirror_dir.parent.mkdir(parents=True, exist_ok=True)
        if mirror_dir.exists() and not self._local_mirror_is_git_repo(mirror_dir):
            shutil.rmtree(mirror_dir)

        if not mirror_dir.exists():
            self._mirror_log("mirror_clone_start remote=%s local=%s", mapping.remote_url, mirror_dir)

            def cleanup_partial_clone() -> None:
                if mirror_dir.exists() and not self._local_mirror_has_refs(mirror_dir):
                    shutil.rmtree(mirror_dir, ignore_errors=True)

            result = self._run_git_with_retries(
                ["clone", "--mirror", mapping.remote_url, str(mirror_dir)],
                context=f"clone {mapping.remote_url}",
                env_extra=self._upstream_git_env(),
                cleanup_before_retry=cleanup_partial_clone,
            )
            if result.returncode != 0:
                cleanup_partial_clone()
                raise MirrorError(
                    f"Failed to clone upstream mirror {mapping.remote_url}\n"
                    f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                )
            self._mirror_log("mirror_clone_done remote=%s local=%s", mapping.remote_url, mirror_dir)
        else:
            self._mirror_log("mirror_update_start remote=%s local=%s", mapping.remote_url, mirror_dir)
            result = self._run_git_with_retries(
                ["remote", "update", "--prune"],
                context=f"update {mapping.remote_url}",
                cwd=mirror_dir,
                env_extra=self._upstream_git_env(),
            )
            if result.returncode != 0:
                raise MirrorError(
                    f"Failed to update local mirror {mapping.remote_url}\n"
                    f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                )
            self._mirror_log("mirror_update_done remote=%s local=%s", mapping.remote_url, mirror_dir)

        if not self._local_mirror_has_refs(mirror_dir):
            raise MirrorError(f"Local mirror has no refs after upstream fetch: {mapping.remote_url}")

    def _safe_push_refspecs(self, mirror_dir: Path) -> tuple[list[str], list[str]]:
        """Return GitLab-safe mirror refspecs and skipped refs.

        `git push --mirror` pushes every ref namespace, including provider-
        specific/internal refs such as GitLab.com's `refs/merge-requests/*`.
        A GitLab server rejects those as hidden refs. Some upstream repositories
        also carry problematic branch names such as `refs/heads/HEAD`, which
        GitLab rejects as an invalid branch name.

        For a cache used by normal clones/submodules, branches and tags are the
        important public refs. Keep the push intentionally conservative.
        """
        result = run(
            ["git", "for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags"],
            cwd=mirror_dir,
            check=False,
        )
        if result.returncode != 0:
            raise MirrorError(
                f"Failed to list local mirror refs\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

        refspecs: list[str] = []
        skipped: list[str] = []
        for line in result.stdout.splitlines():
            ref = line.strip()
            if not ref:
                continue

            if ref.startswith("refs/heads/"):
                branch = ref[len("refs/heads/") :]
                # Git itself can store this ref, but GitLab rejects it as a
                # branch name. Pushing it also confuses default-branch handling.
                if branch == "HEAD" or branch.endswith("/HEAD"):
                    skipped.append(ref)
                    continue
                check = run(["git", "check-ref-format", ref], cwd=mirror_dir, check=False)
                if check.returncode != 0:
                    skipped.append(ref)
                    continue
                refspecs.append(f"+{ref}:{ref}")
                continue

            if ref.startswith("refs/tags/"):
                check = run(["git", "check-ref-format", ref], cwd=mirror_dir, check=False)
                if check.returncode != 0:
                    skipped.append(ref)
                    continue
                refspecs.append(f"+{ref}:{ref}")
                continue

            skipped.append(ref)

        return refspecs, skipped

    @staticmethod
    def _batches(values: list[str], size: int = 200) -> Iterable[list[str]]:
        for index in range(0, len(values), size):
            yield values[index : index + size]

    @staticmethod
    def _protected_branch_push_error(stderr: str) -> bool:
        text = stderr.lower()
        return "protected branch" in text or "not allowed to force push" in text

    @staticmethod
    def _branches_in_refspec_batch(batch: list[str]) -> list[str]:
        branches: list[str] = []
        for spec in batch:
            if spec.startswith("+"):
                spec = spec[1:]
            if ":" not in spec:
                continue
            _src, dst = spec.split(":", 1)
            prefix = "refs/heads/"
            if not dst.startswith(prefix):
                continue
            branch = dst[len(prefix) :]
            if branch and branch not in branches:
                branches.append(branch)
        return branches

    def _try_unprotect_push_branches(self, mapping: RepoMapping, project, batch: list[str]) -> None:
        if project is None:
            project = self.gitlab.get_project(mapping.gitlab_full_path)
        if project is None:
            self._mirror_log("mirror_push_unprotect_skip project_missing remote=%s project=%s", mapping.remote_url, mapping.gitlab_full_path)
            return
        for branch in self._branches_in_refspec_batch(batch):
            err = self.gitlab.try_unprotect_branch(project.id, branch)
            if err is None:
                self._mirror_log("mirror_push_unprotect_branch remote=%s project=%s branch=%s", mapping.remote_url, mapping.gitlab_full_path, branch)
            else:
                self._mirror_log("mirror_push_unprotect_branch_failed remote=%s project=%s branch=%s error=%s", mapping.remote_url, mapping.gitlab_full_path, branch, err)

    def _cleanup_init_branch(self, mapping: RepoMapping, project, desired_branch: str | None) -> None:
        if project is None or not desired_branch or desired_branch == self.INIT_BRANCH:
            return
        try:
            heads = self._gitlab_mirror_heads(mapping)
        except Exception as e:
            self._mirror_log("mirror_init_branch_cleanup_heads_failed remote=%s project=%s error=%r", mapping.remote_url, mapping.gitlab_full_path, e)
            return
        if self.INIT_BRANCH not in heads:
            return
        err = self.gitlab.try_unprotect_branch(project.id, self.INIT_BRANCH)
        if err is not None:
            self._mirror_log("mirror_init_branch_unprotect_failed remote=%s project=%s branch=%s error=%s", mapping.remote_url, mapping.gitlab_full_path, self.INIT_BRANCH, err)
        try:
            self.gitlab.delete_branch(project.id, self.INIT_BRANCH)
            self._mirror_log("mirror_init_branch_deleted remote=%s project=%s branch=%s", mapping.remote_url, mapping.gitlab_full_path, self.INIT_BRANCH)
        except Exception as e:
            self._mirror_log("mirror_init_branch_delete_failed remote=%s project=%s branch=%s error=%r", mapping.remote_url, mapping.gitlab_full_path, self.INIT_BRANCH, e)

    @staticmethod
    def _lfs_missing_push_error(stderr: str) -> bool:
        text = stderr.lower()
        return "lfs objects are missing" in text or "git lfs push --all" in text

    @staticmethod
    def _lfs_upstream_missing_object_error(stderr: str) -> bool:
        text = stderr.lower()
        return "object does not exist on the server" in text or "failed to fetch some objects" in text

    @staticmethod
    def _source_ref_from_refspec(refspec: str) -> str | None:
        if refspec.startswith("+"):
            refspec = refspec[1:]
        if ":" not in refspec:
            return None
        src, _dst = refspec.split(":", 1)
        if src.startswith("refs/heads/") or src.startswith("refs/tags/"):
            return src
        return None

    def _git_lfs_available(self, mapping: RepoMapping, mirror_dir: Path) -> None:
        version = self._run_git_with_retries(
            ["lfs", "version"],
            context=f"lfs version {mapping.remote_url}",
            cwd=mirror_dir,
            env_extra=self._upstream_git_env(),
        )
        if version.returncode != 0:
            raise MirrorError(
                f"Git LFS is required for {mapping.remote_url}, but git-lfs is unavailable\n"
                f"stdout:\n{version.stdout}\nstderr:\n{version.stderr}"
            )

    def _sync_lfs_all_to_gitlab(self, mapping: RepoMapping, *, push_url: str, git_env: dict[str, str] | None) -> bool:
        """Best-effort fast path: fetch/push all LFS objects for all refs.

        Some upstream repositories contain historical LFS pointers whose objects
        are no longer present on the upstream LFS server. In that case
        `git lfs fetch --all` fails even though current branches may still be
        mirrorable. The caller can then fall back to per-ref LFS sync.
        """
        mirror_dir = self.local_mirror_dir(mapping)
        self._mirror_log("mirror_lfs_fetch_all_start remote=%s", mapping.remote_url)
        lfs_fetch = self._run_git_with_retries(
            ["lfs", "fetch", "--all"],
            context=f"lfs fetch --all {mapping.remote_url}",
            cwd=mirror_dir,
            env_extra=self._upstream_git_env(),
        )
        if lfs_fetch.returncode != 0:
            self._mirror_log(
                "mirror_lfs_fetch_all_failed remote=%s missing_upstream_objects=%s stderr=%r",
                mapping.remote_url,
                self._lfs_upstream_missing_object_error(lfs_fetch.stderr),
                lfs_fetch.stderr[-500:].strip(),
            )
            return False
        self._mirror_log("mirror_lfs_fetch_all_done remote=%s", mapping.remote_url)

        self._mirror_log("mirror_lfs_push_all_start remote=%s project=%s", mapping.remote_url, mapping.gitlab_full_path)
        lfs_push = self._run_git_with_retries(
            ["lfs", "push", "--all", push_url],
            context=f"lfs push --all {mapping.remote_url}",
            cwd=mirror_dir,
            env_extra=git_env,
        )
        if lfs_push.returncode != 0:
            self._mirror_log(
                "mirror_lfs_push_all_failed remote=%s project=%s stderr=%r",
                mapping.remote_url,
                mapping.gitlab_full_path,
                lfs_push.stderr[-500:].strip(),
            )
            return False
        self._mirror_log("mirror_lfs_push_all_done remote=%s project=%s", mapping.remote_url, mapping.gitlab_full_path)
        return True

    def _sync_lfs_ref_to_gitlab(
        self,
        mapping: RepoMapping,
        *,
        push_url: str,
        git_env: dict[str, str] | None,
        ref: str,
    ) -> bool:
        mirror_dir = self.local_mirror_dir(mapping)
        self._mirror_log("mirror_lfs_fetch_ref_start remote=%s ref=%s", mapping.remote_url, ref)
        lfs_fetch = self._run_git_with_retries(
            ["lfs", "fetch", "origin", ref],
            context=f"lfs fetch {mapping.remote_url} {ref}",
            cwd=mirror_dir,
            env_extra=self._upstream_git_env(),
        )
        if lfs_fetch.returncode != 0:
            self._mirror_log(
                "mirror_lfs_fetch_ref_failed remote=%s ref=%s missing_upstream_objects=%s stderr=%r",
                mapping.remote_url,
                ref,
                self._lfs_upstream_missing_object_error(lfs_fetch.stderr),
                lfs_fetch.stderr[-500:].strip(),
            )
            return False

        self._mirror_log("mirror_lfs_push_ref_start remote=%s project=%s ref=%s", mapping.remote_url, mapping.gitlab_full_path, ref)
        lfs_push = self._run_git_with_retries(
            ["lfs", "push", "--all", push_url, ref],
            context=f"lfs push {mapping.remote_url} {ref}",
            cwd=mirror_dir,
            env_extra=git_env,
        )
        if lfs_push.returncode != 0:
            self._mirror_log(
                "mirror_lfs_push_ref_failed remote=%s project=%s ref=%s stderr=%r",
                mapping.remote_url,
                mapping.gitlab_full_path,
                ref,
                lfs_push.stderr[-500:].strip(),
            )
            return False
        self._mirror_log("mirror_lfs_push_ref_done remote=%s project=%s ref=%s", mapping.remote_url, mapping.gitlab_full_path, ref)
        return True

    def _sync_lfs_to_gitlab(
        self,
        mapping: RepoMapping,
        *,
        push_url: str,
        git_env: dict[str, str] | None,
        refspecs: list[str],
    ) -> list[str]:
        """Fetch upstream LFS objects and upload them to the internal mirror.

        Prefer a full LFS sync. If upstream has broken historical LFS pointers,
        fall back to syncing each branch/tag ref independently and return only
        the refspecs whose LFS objects could be fetched and pushed. This avoids
        failing a whole mirror just because old/unneeded refs reference LFS
        objects that the upstream server no longer has.
        """
        mirror_dir = self.local_mirror_dir(mapping)
        self._git_lfs_available(mapping, mirror_dir)

        if self._sync_lfs_all_to_gitlab(mapping, push_url=push_url, git_env=git_env):
            return refspecs

        self._mirror_log(
            "mirror_lfs_per_ref_fallback remote=%s project=%s refs=%s",
            mapping.remote_url,
            mapping.gitlab_full_path,
            len(refspecs),
        )
        good: list[str] = []
        skipped: list[tuple[str, str]] = []
        for spec in refspecs:
            ref = self._source_ref_from_refspec(spec)
            if ref is None:
                skipped.append((spec, "unsupported_refspec"))
                continue
            if self._sync_lfs_ref_to_gitlab(mapping, push_url=push_url, git_env=git_env, ref=ref):
                good.append(spec)
            else:
                skipped.append((spec, "lfs_sync_failed"))

        for spec, reason in skipped[:20]:
            self._mirror_log("mirror_lfs_skip_ref remote=%s refspec=%s reason=%s", mapping.remote_url, spec, reason)
        if len(skipped) > 20:
            self._mirror_log("mirror_lfs_skip_ref_more remote=%s count=%s", mapping.remote_url, len(skipped) - 20)

        if not good:
            raise LFSIncompleteError(
                f"Git LFS sync failed for all refs in {mapping.remote_url}; "
                "upstream LFS objects may be missing"
            )
        return good

    def _allow_incomplete_lfs(self) -> bool:
        policy = (self.cfg.cache.lfs_missing_policy or "fail").strip().lower()
        return policy in {"allow", "allow_incomplete", "incomplete", "best_effort", "best-effort"}

    def _allow_incomplete_lfs_push(self, mapping: RepoMapping, *, project) -> bool:
        """Disable GitLab LFS validation so Git refs can still be cached.

        Some upstream repositories contain LFS pointer files whose objects are no
        longer available from the upstream LFS server. A complete LFS mirror is
        impossible in that case. For a source-code cache, it is still useful to
        mirror normal Git refs while clearly marking/logging that LFS content is
        incomplete.
        """
        if not self._allow_incomplete_lfs():
            return False
        if project is None:
            project = self.gitlab.get_project(mapping.gitlab_full_path)
        if project is None:
            return False
        self._mirror_log(
            "mirror_lfs_incomplete_allowed remote=%s project=%s policy=%s",
            mapping.remote_url,
            mapping.gitlab_full_path,
            self.cfg.cache.lfs_missing_policy,
        )
        self.gitlab.set_project_lfs_enabled(project.id, False)
        self._mirror_log(
            "mirror_lfs_disabled remote=%s project=%s reason=upstream_lfs_objects_missing",
            mapping.remote_url,
            mapping.gitlab_full_path,
        )
        return True

    def _push_ref_batch_with_recovery(
        self,
        mapping: RepoMapping,
        *,
        project,
        push_url: str,
        git_env: dict[str, str] | None,
        batch_no: int,
        batch: list[str],
    ):
        mirror_dir = self.local_mirror_dir(mapping)
        result = self._run_git_with_retries(
            ["push", push_url, *batch],
            context=f"push {mapping.remote_url} batch={batch_no}",
            cwd=mirror_dir,
            env_extra=git_env,
        )
        if result.returncode != 0 and self._protected_branch_push_error(result.stderr):
            self._mirror_log(
                "mirror_push_protected_branch_recovery remote=%s project=%s batch=%s",
                mapping.remote_url,
                mapping.gitlab_full_path,
                batch_no,
            )
            self._try_unprotect_push_branches(mapping, project, batch)
            result = self._run_git_with_retries(
                ["push", push_url, *batch],
                context=f"push-after-unprotect {mapping.remote_url} batch={batch_no}",
                cwd=mirror_dir,
                env_extra=git_env,
            )
        return result

    def _push_local_mirror_to_gitlab(self, mapping: RepoMapping, *, project=None) -> None:
        mirror_dir = self.local_mirror_dir(mapping)
        push_url = inject_basic_auth(
            mapping.gitlab_http_url,
            self.cfg.gitlab.git_http_username,
            self.cfg.token,
        )
        git_env = self._gitlab_git_env()
        refspecs, skipped = self._safe_push_refspecs(mirror_dir)
        if not refspecs:
            raise MirrorError(f"Local mirror has no GitLab-safe refs to push: {mapping.remote_url}")

        self._mirror_log(
            "mirror_push_start remote=%s project=%s refs=%s skipped_refs=%s mode=safe-heads-tags",
            mapping.remote_url,
            mapping.gitlab_full_path,
            len(refspecs),
            len(skipped),
        )
        for skipped_ref in skipped[:20]:
            self._mirror_log("mirror_push_skip_ref remote=%s ref=%s", mapping.remote_url, skipped_ref)
        if len(skipped) > 20:
            self._mirror_log("mirror_push_skip_ref_more remote=%s count=%s", mapping.remote_url, len(skipped) - 20)

        lfs_synced = False
        lfs_incomplete_allowed = False
        if self.cfg.cache.enable_lfs:
            try:
                refspecs = self._sync_lfs_to_gitlab(mapping, push_url=push_url, git_env=git_env, refspecs=refspecs)
                lfs_synced = True
            except LFSIncompleteError:
                if not self._allow_incomplete_lfs_push(mapping, project=project):
                    raise
                lfs_synced = True
                lfs_incomplete_allowed = True

        while True:
            restart_after_lfs_sync = False
            for batch_no, batch in enumerate(self._batches(refspecs), start=1):
                result = self._push_ref_batch_with_recovery(
                    mapping,
                    project=project,
                    push_url=push_url,
                    git_env=git_env,
                    batch_no=batch_no,
                    batch=batch,
                )
                if result.returncode != 0 and not lfs_synced and self._lfs_missing_push_error(result.stderr):
                    self._mirror_log(
                        "mirror_push_lfs_missing_recovery remote=%s project=%s batch=%s",
                        mapping.remote_url,
                        mapping.gitlab_full_path,
                        batch_no,
                    )
                    try:
                        refspecs = self._sync_lfs_to_gitlab(mapping, push_url=push_url, git_env=git_env, refspecs=refspecs)
                        lfs_synced = True
                    except LFSIncompleteError:
                        if not self._allow_incomplete_lfs_push(mapping, project=project):
                            raise
                        lfs_synced = True
                        lfs_incomplete_allowed = True
                    restart_after_lfs_sync = True
                    break
                if result.returncode != 0:
                    raise MirrorError(
                        f"Failed to push mirror refs to GitLab {mapping.gitlab_http_url} batch={batch_no}\n"
                        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                    )
            if not restart_after_lfs_sync:
                break

        self._mirror_log("mirror_push_done remote=%s project=%s refs=%s", mapping.remote_url, mapping.gitlab_full_path, len(refspecs))
        self._sync_gitlab_default_branch(mapping)

    def mirror_once(self, mapping: RepoMapping, *, reason: str = "manual") -> str:
        """Clone/update upstream and push into GitLab once.

        This is the method background workers call. It clones/updates the local
        bare mirror before creating or repairing the GitLab project, so a failed
        upstream fetch does not create a permanently empty project.
        """
        with file_lock(self.cfg.cache.lockdir, mapping.cache_key):
            self._mirror_log("mirror_job_start reason=%s remote=%s project=%s", reason, mapping.remote_url, mapping.gitlab_full_path)
            self._clone_or_update_local_mirror(mapping)
            mirror_dir = self.local_mirror_dir(mapping)
            default_branch = self._local_mirror_default_branch(mirror_dir)
            project_exists = self.gitlab.get_project(mapping.gitlab_full_path) is not None
            init_branch = self.INIT_BRANCH if default_branch and not project_exists else default_branch
            project = self.gitlab.ensure_empty_project(
                mapping.gitlab_full_path,
                self.cfg.gitlab.visibility,
                default_branch=init_branch,
                initialize_with_readme=bool(init_branch and not project_exists),
            )
            if project.visibility != self.cfg.gitlab.visibility:
                self._mirror_log(
                    "mirror_visibility_fallback remote=%s project=%s requested=%s actual=%s strict=%s",
                    mapping.remote_url,
                    mapping.gitlab_full_path,
                    self.cfg.gitlab.visibility,
                    project.visibility,
                    self.cfg.gitlab.strict_visibility,
                )
            self._push_local_mirror_to_gitlab(mapping, project=project)
            self._cleanup_init_branch(mapping, project, default_branch)
            self._touch_stamp(mapping)
            self._mirror_log("mirror_job_done reason=%s remote=%s project=%s", reason, mapping.remote_url, mapping.gitlab_full_path)
            return mapping.gitlab_http_url


    def _resolve_submodule_url(self, parent: RepoMapping, raw_url: str) -> str:
        """Resolve a .gitmodules URL to an absolute upstream URL.

        Git supports relative submodule URLs such as ../lib.git. For the
        prewarm/ensure workflow we only need to resolve them into the same
        canonical provider URL shape used by the gateway. Normal runtime
        submodule handling is still delegated to Git and url.insteadOf.
        """
        url = raw_url.strip()
        if not url:
            return url
        if url.startswith("./") or url.startswith("../"):
            repo_path = posixpath.normpath(posixpath.join(parent.repo_path, url)).strip("/")
            if repo_path.startswith("../") or repo_path == "..":
                raise MirrorError(f"Submodule URL escapes provider root: parent={parent.remote_url} url={raw_url}")
            return f"{self.cfg.providers.default_scheme}://{parent.provider}/{repo_path}"
        return url

    def discover_submodule_urls(self, mapping: RepoMapping) -> list[tuple[str, str]]:
        """Read .gitmodules from the local bare mirror and return (path, url).

        This is used only by the CLI ensure --recursive/prewarm workflow. It is
        intentionally not used on the HTTP request path, where Git handles
        submodules normally and url.insteadOf sends each URL through the gateway.
        """
        mirror_dir = self.local_mirror_dir(mapping)
        if not self._local_mirror_is_git_repo(mirror_dir):
            return []

        result = run(self._git_cmd("show", "HEAD:.gitmodules"), cwd=mirror_dir, check=False)
        if result.returncode != 0 or not result.stdout.strip():
            return []

        modules: list[dict[str, str]] = []
        current: dict[str, str] | None = None
        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or line.startswith(";"):
                continue
            if line.startswith("[") and line.endswith("]"):
                if line.startswith('[submodule '):
                    current = {}
                    modules.append(current)
                else:
                    current = None
                continue
            if current is None or "=" not in line:
                continue
            key, value = line.split("=", 1)
            current[key.strip()] = value.strip()

        discovered: list[tuple[str, str]] = []
        for module in modules:
            raw_url = module.get("url", "").strip()
            if not raw_url:
                continue
            path = module.get("path", "").strip()
            discovered.append((path, self._resolve_submodule_url(mapping, raw_url)))
        return discovered

    def ensure(self, mapping: RepoMapping) -> str:
        """Blocking ensure for CLI and optional wait_for_mirror server mode."""
        return self.mirror_once(mapping, reason="sync-ensure")

    def repair_default_branches(
        self,
        mappings: Iterable[RepoMapping] | None = None,
        *,
        use_upstream: bool = True,
    ) -> dict[str, object]:
        """Repair default_branch and advertised Git HEAD for existing mirrors.

        When no explicit mappings are supplied, scan GitLab projects under the
        configured mirror root group. This does not depend on the local /data
        mirror cache, so it still works after the cache directory is deleted.

        Set use_upstream=False for offline repairs. In that mode, the repair
        uses only the branches already present in the internal GitLab mirror.
        """
        result: dict[str, object] = {
            "seen": 0,
            "repaired": 0,
            "already_ok": 0,
            "skipped": 0,
            "failed": 0,
            "errors": [],
        }
        selected = list(mappings) if mappings is not None else list(self.iter_gitlab_mirror_mappings())
        errors: list[str] = []

        for mapping in selected:
            result["seen"] = int(result["seen"]) + 1
            try:
                project = self.gitlab.get_project(mapping.gitlab_full_path)
                if project is None:
                    result["skipped"] = int(result["skipped"]) + 1
                    errors.append(f"skip project_missing {mapping.gitlab_full_path}")
                    continue

                advertised_before = self._gitlab_advertised_head(mapping)
                heads = self._gitlab_mirror_heads(mapping)
                desired = self._choose_gitlab_default_branch(mapping, project.default_branch, heads, use_upstream=use_upstream)
                if not desired:
                    result["skipped"] = int(result["skipped"]) + 1
                    errors.append(f"skip no_heads {mapping.gitlab_full_path}")
                    continue

                if project.default_branch == desired and advertised_before == desired:
                    result["already_ok"] = int(result["already_ok"]) + 1
                    continue

                ok = self.repair_gitlab_default_branch(mapping, project=project, use_upstream=use_upstream)
                advertised_after = self._gitlab_advertised_head(mapping) if ok else None
                if ok and advertised_after == desired:
                    result["repaired"] = int(result["repaired"]) + 1
                else:
                    result["failed"] = int(result["failed"]) + 1
                    errors.append(
                        f"fail advertised_head {mapping.gitlab_full_path}: "
                        f"desired={desired} before={advertised_before or '<missing>'} "
                        f"after={advertised_after or '<missing>'}"
                    )
            except Exception as e:
                result["failed"] = int(result["failed"]) + 1
                errors.append(f"fail {mapping.gitlab_full_path}: {e!r}")

        result["errors"] = errors
        return result

    def doctor(self) -> list[str]:
        lines: list[str] = []
        lines.append(f"Version: {__version__}")
        lines.append(f"GitLab: {self.cfg.gitlab.base_url}")
        lines.append(f"Root group: {self.cfg.gitlab.root_group}")
        lines.append(f"Mirror visibility: {self.cfg.gitlab.visibility}")
        lines.append(f"Mirror visibility fallback: {self.cfg.gitlab.visibility_fallback or '<disabled>'}")
        lines.append(f"Strict visibility: {self.cfg.gitlab.strict_visibility}")
        lines.append(f"Workdir: {self.cfg.cache.workdir}")
        lines.append(f"Lockdir: {self.cfg.cache.lockdir}")
        lines.append(f"Mode: {self.cfg.server.mode}")
        lines.append(f"Cache miss strategy: {self.cfg.server.cache_miss_strategy}")
        lines.append(f"Background enabled: {self.cfg.background.enabled}")
        lines.append(f"Background mirror workers: {self.cfg.background.mirror_workers}")
        lines.append(f"Background max pending jobs: {self.cfg.background.max_pending_jobs}")
        lines.append(f"GitLab TLS verify: {self.cfg.gitlab.verify_tls}")
        lines.append(f"Upstream TLS verify: {self.cfg.upstream.verify_tls}")
        lines.append(f"Git HTTP version: {self.cfg.git.http_version or '<git default>'}")
        lines.append(f"Git HTTP postBuffer: {self.cfg.git.post_buffer}")
        lines.append(f"Git operation retries: {self.cfg.git.operation_retries}")
        lines.append(f"LFS missing policy: {self.cfg.cache.lfs_missing_policy}")
        lines.append(f"Git retry backoff seconds: {self.cfg.git.retry_backoff_seconds}")
        lines.append(f"State backend: {self.cfg.state.backend}")
        lines.append(f"State SQLite path: {self.cfg.state.sqlite_path}")
        lines.append(f"TLS CA file: {self.cfg.tls.ca_file or '<system>'}")
        lines.append(f"TLS CA path: {self.cfg.tls.ca_path or '<system>'}")
        if self.cfg.tls.ca_file:
            lines.append(f"TLS CA file exists: {self.cfg.tls.ca_file.exists()}")
        if self.cfg.tls.ca_path:
            lines.append(f"TLS CA path exists: {self.cfg.tls.ca_path.exists()}")
        for binary in (["git", "--version"], ["git", "lfs", "version"]):
            result = run(binary, check=False)
            label = " ".join(binary[:-1]) if len(binary) > 2 else binary[0]
            if result.returncode == 0:
                lines.append(f"{label}: {result.stdout.strip()}")
            else:
                lines.append(f"{label}: unavailable")
        try:
            group = self.gitlab.ensure_group_path(self.cfg.gitlab.root_group)
            lines.append(f"GitLab token/API: OK, root group id={group.id}")
        except Exception as e:
            lines.append(f"GitLab token/API: ERROR: {e}")
        return lines
