from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import urllib.request
from urllib.parse import urlencode
from pathlib import Path
from urllib.parse import quote

from .config import load_config
from .mirror import MirrorManager
from .server import run_server
from .state import build_state
from .urlmap import map_gateway_path, map_remote_url


EXAMPLE_CONFIG = '''# git-cache-gateway config

[gitlab]
base_url = "https://gitlab.example.local"
token_env = "GITCACHE_GITLAB_TOKEN"
root_group = "mirror"
visibility = "internal"
# If GitLab rejects the requested visibility because of namespace policy, token
# permissions, or instance settings, use this fallback so mirrors still work.
# Set visibility_fallback = "" and strict_visibility = true to fail hard instead.
visibility_fallback = "private"
strict_visibility = false
verify_tls = true
git_http_username = "oauth2"

[providers]
hosts = ["github.com", "gitlab.com", "bitbucket.org"]
default_scheme = "https"

[upstream]
# Prefer true. Set false only for quick diagnostics. In company networks, mount
# your company CA and set [tls].ca_file instead of disabling verification.
verify_tls = true

[tls]
# Optional PEM CA bundle used by Python HTTPS calls and git commands.
# Example Docker mount: ./ca/company-ca.crt:/etc/git-cache-gateway/ca/company-ca.crt:ro
ca_file = ""
# Optional OpenSSL-hashed CA directory. Usually leave empty.
ca_path = ""

[cache]
workdir = "/var/cache/git-cache-gateway"
lockdir = "/var/lock/git-cache-gateway"
# 0 disables automatic refresh. Existing mirrors are still served offline.
update_if_older_than_seconds = 3600
# false means: if update fails but GitLab mirror exists, continue using local mirror.
fail_on_update_error = false
# Set true to proactively fetch/push Git LFS objects before pushing refs.
# When false, the gateway still auto-recovers if GitLab rejects a push because LFS objects are missing.
enable_lfs = false

[server]
listen_host = "0.0.0.0"
listen_port = 8080
# proxy is better for private GitLab because the gateway injects GitLab auth.
# redirect is simpler but clients need direct GitLab credentials.
mode = "proxy"
# proxy_upstream: first-time clients are served from the original provider while
# the GitLab mirror is created in the background. wait_for_mirror restores the
# old blocking behavior.
cache_miss_strategy = "proxy_upstream"
redirect_include_token = false
upstream_timeout_seconds = 3600
max_request_body_bytes = 2147483648


[state]
# sqlite stores operational job/mirror status under the persistent cache volume.
# Set backend = "none" to disable persistent state.
backend = "sqlite"
sqlite_path = "/var/cache/git-cache-gateway/state.db"

[background]
enabled = true
mirror_workers = 4
max_pending_jobs = 256
refresh_existing = true

[logging]
# Global gateway log level: DEBUG, INFO, WARNING, ERROR, CRITICAL.
level = "INFO"
# Severity for per-client request/access logs. Set to DEBUG to hide them unless level=DEBUG.
access_level = "INFO"
# Only enable headers during debugging; sensitive headers are redacted.
request_headers = false
upstream_headers = false
# Log mirror decisions such as create, repair, refresh, reuse.
mirror_events = true
'''


def cmd_init_config(args: argparse.Namespace) -> int:
    path = Path(args.path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not args.force:
        print(f"Config already exists: {path}. Use --force to overwrite.", file=sys.stderr)
        return 2
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    print(path)
    return 0


def cmd_map(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    m = map_remote_url(
        args.url,
        cfg.providers.hosts,
        cfg.gitlab.base_url,
        cfg.gitlab.root_group,
        cfg.providers.default_scheme,
    )
    print(f"remote_url={m.remote_url}")
    print(f"gitlab_full_path={m.gitlab_full_path}")
    print(f"gitlab_http_url={m.gitlab_http_url}")
    print(f"gateway_path=/{m.provider}/{m.repo_path}.git")
    return 0


def _read_urls_from_file(path: str) -> list[str]:
    urls: list[str] = []
    file_path = Path(path).expanduser()
    for line_no, raw_line in enumerate(file_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


def _map_url_for_ensure(cfg, url: str):
    return map_remote_url(
        url,
        cfg.providers.hosts,
        cfg.gitlab.base_url,
        cfg.gitlab.root_group,
        cfg.providers.default_scheme,
    )


def cmd_ensure(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    urls: list[str] = list(args.urls or [])
    for file_path in args.file or []:
        urls.extend(_read_urls_from_file(file_path))

    # Preserve a clear failure for accidental empty invocation.
    if not urls:
        print("ensure requires at least one URL or --file", file=sys.stderr)
        return 2

    manager = MirrorManager(cfg)
    queue: list[tuple[str, int, str]] = [(url, 0, "root") for url in urls]
    seen: set[str] = set()
    results: list[dict[str, object]] = []
    failed = 0

    while queue:
        url, depth, source = queue.pop(0)
        try:
            mapping = _map_url_for_ensure(cfg, url)
        except Exception as e:
            failed += 1
            results.append({"url": url, "depth": depth, "source": source, "status": "failed", "error": str(e)})
            print(f"ensure_failed url={url} depth={depth} error={e}")
            if not args.continue_on_error:
                break
            continue

        if mapping.cache_key in seen:
            results.append({"url": mapping.remote_url, "depth": depth, "source": source, "status": "skipped", "reason": "duplicate"})
            if args.verbose:
                print(f"ensure_skip_duplicate url={mapping.remote_url} depth={depth}")
            continue
        seen.add(mapping.cache_key)

        if args.dry_run:
            results.append({"url": mapping.remote_url, "depth": depth, "source": source, "status": "dry-run"})
            print(f"ensure_dry_run url={mapping.remote_url} depth={depth} source={source}")
        else:
            try:
                mirror_url = manager.ensure(mapping)
                results.append({"url": mapping.remote_url, "depth": depth, "source": source, "status": "ok", "mirror": mirror_url})
                print(f"ensure_ok url={mapping.remote_url} depth={depth} mirror={mirror_url}")
            except Exception as e:
                failed += 1
                results.append({"url": mapping.remote_url, "depth": depth, "source": source, "status": "failed", "error": repr(e)})
                print(f"ensure_failed url={mapping.remote_url} depth={depth} error={e!r}")
                if not args.continue_on_error:
                    break
                continue

        if args.recursive and depth < args.max_depth and not args.dry_run:
            try:
                for sub_path, sub_url in manager.discover_submodule_urls(mapping):
                    queue.append((sub_url, depth + 1, f"submodule:{sub_path or '<unknown>'}"))
                    if args.verbose:
                        print(f"submodule_found parent={mapping.remote_url} path={sub_path or '<unknown>'} url={sub_url} depth={depth + 1}")
            except Exception as e:
                failed += 1
                results.append({"url": mapping.remote_url, "depth": depth, "source": source, "status": "submodule-discovery-failed", "error": repr(e)})
                print(f"submodule_discovery_failed url={mapping.remote_url} depth={depth} error={e!r}")
                if not args.continue_on_error:
                    break

    counts: dict[str, int] = {}
    for item in results:
        status = str(item.get("status"))
        counts[status] = counts.get(status, 0) + 1

    summary = {
        "seen": len(seen),
        "total_events": len(results),
        "ok": counts.get("ok", 0),
        "failed": failed,
        "skipped": counts.get("skipped", 0),
        "dry_run": counts.get("dry-run", 0),
    }
    if args.json:
        _print_json({"summary": summary, "results": results})
    else:
        print(
            "summary "
            f"seen={summary['seen']} ok={summary['ok']} failed={summary['failed']} "
            f"skipped={summary['skipped']} dry_run={summary['dry_run']}"
        )
    return 1 if failed else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    manager = MirrorManager(cfg)
    for line in manager.doctor():
        print(line)
    return 0





def _gateway_admin_url(cfg, override: str | None = None) -> str:
    """Return the HTTP base URL used by CLI admin commands.

    The CLI may run inside the gateway container, where 127.0.0.1:<port> is the
    most reliable default. Operators can override with --gateway-url or
    GITCACHE_GATEWAY_ADMIN_URL when running from another host.
    """
    base = override or os.environ.get("GITCACHE_GATEWAY_ADMIN_URL")
    if base:
        return base.rstrip("/")
    return f"http://127.0.0.1:{cfg.server.listen_port}"


def _http_json(method: str, base_url: str, path: str, params: dict[str, str | int | None] | None = None):
    params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    query = urlencode(params)
    url = base_url.rstrip("/") + path + (("?" + query) if query else "")
    data = b"" if method.upper() == "POST" else None
    req = urllib.request.Request(url, data=data, method=method.upper())
    with urllib.request.urlopen(req, timeout=30) as resp:  # nosec - admin CLI endpoint selected by operator
        return json.loads(resp.read().decode("utf-8"))


def _print_json(payload) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def cmd_failed_jobs(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    base = _gateway_admin_url(cfg, args.gateway_url)
    payload = _http_json("GET", base, "/failed-jobs", {"limit": args.limit})
    if args.json:
        _print_json(payload)
        return 0
    jobs = payload.get("failed_jobs", [])
    print(f"failed_jobs={len(jobs)}")
    for job in jobs:
        print(f"- key={job.get('key')} remote={job.get('remote')} reason={job.get('reason')} age_seconds={job.get('age_seconds'):.1f}")
        if job.get("error"):
            print(f"  error={job.get('error')}")
    return 0


def cmd_retry_failed(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    base = _gateway_admin_url(cfg, args.gateway_url)
    payload = _http_json(
        "POST",
        base,
        "/retry-failed",
        {
            "url": args.url,
            "key": args.key,
            "provider": args.provider,
            "limit": args.limit,
            "reason": args.reason,
        },
    )
    if args.json:
        _print_json(payload)
        return 0
    retry = payload.get("retry", {})
    for key in ("matched", "submitted", "not_submitted"):
        print(f"{key}={retry.get(key, 0)}")
    errors = retry.get("errors") or []
    if errors:
        print("errors:")
        for err in errors:
            print(f"  - {err}")
    jobs = retry.get("jobs") or []
    if jobs:
        print("jobs:")
        for job in jobs:
            print(f"  - key={job.get('key')} remote={job.get('remote')} reason={job.get('reason')}")
    return 0 if not errors else 1



def cmd_mirror_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    base = _gateway_admin_url(cfg, args.gateway_url)
    payload = _http_json(
        "GET",
        base,
        "/mirror-status",
        {"limit": args.limit, "unhealthy_only": "true" if args.unhealthy_only else None},
    )
    if args.json:
        _print_json(payload)
        return 0
    records = payload.get("mirror_status", [])
    print(f"mirror_status={len(records)}")
    for rec in records:
        state = "healthy" if rec.get("healthy") else "unhealthy"
        print(f"- key={rec.get('key')} state={state} remote={rec.get('remote')}")
        if rec.get("last_error"):
            print(f"  error={rec.get('last_error')}")
    return 0

def _format_age(seconds: object) -> str:
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if value < 60:
        return f"{value:.0f}s"
    if value < 3600:
        return f"{value / 60:.1f}m"
    if value < 86400:
        return f"{value / 3600:.1f}h"
    return f"{value / 86400:.1f}d"


def _shorten(value: object, width: int) -> str:
    text = "" if value is None else str(value)
    if width <= 1 or len(text) <= width:
        return text
    return text[: max(0, width - 1)] + "…"


def cmd_list_mirrors(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    state = build_state(cfg)
    if not state.enabled:
        print("state backend is disabled; set [state].backend = 'sqlite' to use list-mirrors", file=sys.stderr)
        return 2
    if args.unhealthy_only and args.healthy_only:
        print("--unhealthy-only and --healthy-only cannot be used together", file=sys.stderr)
        return 2

    limit = None if args.all else args.limit
    records = state.list_mirror_status(
        limit=limit,
        unhealthy_only=args.unhealthy_only,
        healthy_only=args.healthy_only,
        provider=args.provider,
        stale_seconds=args.stale_seconds,
        search=args.search,
    )
    payload = {"count": len(records), "mirrors": [record.to_dict() for record in records]}
    if args.json:
        _print_json(payload)
        return 0

    print(f"mirrors={len(records)}")
    if not records:
        return 0

    header = f"{'STATE':<9} {'PROVIDER':<15} {'AGE':>8} {'REASON':<18} REMOTE"
    print(header)
    print("-" * len(header))
    for record in records:
        rec = record.to_dict()
        state_text = "healthy" if rec.get("healthy") else "unhealthy"
        provider = _shorten(rec.get("provider"), 15)
        age = _format_age(rec.get("updated_age_seconds"))
        reason = _shorten(rec.get("last_reason") or "-", 18)
        remote = rec.get("remote")
        print(f"{state_text:<9} {provider:<15} {age:>8} {reason:<18} {remote}")
        if args.verbose:
            print(f"  key={rec.get('key')}")
            print(f"  gitlab_url={rec.get('gitlab_url') or '-'}")
            if rec.get("last_error"):
                print(f"  error={rec.get('last_error')}")
    return 0

def cmd_enforce_visibility(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    visibility = args.visibility or cfg.gitlab.visibility
    manager = MirrorManager(cfg)
    counts = manager.gitlab.enforce_visibility_tree(
        cfg.gitlab.root_group,
        visibility,
        strict=args.strict,
    )
    print(f"root_group={cfg.gitlab.root_group}")
    print(f"visibility={visibility}")
    print(f"mode={'strict' if args.strict else 'best-effort'}")
    for key in (
        "groups_seen",
        "groups_updated",
        "groups_failed",
        "projects_seen",
        "projects_updated",
        "projects_failed",
    ):
        print(f"{key}={counts[key]}")
    errors = counts.get("errors", [])
    if errors:
        print("errors:")
        for err in errors:
            print(f"  - {err}")
    if not args.strict and (counts.get("groups_failed") or counts.get("projects_failed")):
        print("note=some visibility updates were skipped by GitLab authorization/settings; use an owner/admin token or adjust GitLab visibility restrictions if all objects must become internal")
    return 1 if (args.fail_on_skipped and (counts.get("groups_failed") or counts.get("projects_failed"))) else 0

def cmd_repair_default_branches(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    manager = MirrorManager(cfg)
    mappings = None
    if args.urls:
        mappings = [
            map_remote_url(
                url,
                cfg.providers.hosts,
                cfg.gitlab.base_url,
                cfg.gitlab.root_group,
                cfg.providers.default_scheme,
            )
            for url in args.urls
        ]
    result = manager.repair_default_branches(mappings)
    for key in ("seen", "repaired", "already_ok", "skipped", "failed"):
        print(f"{key}={result[key]}")
    errors = result.get("errors", [])
    if errors:
        print("errors:")
        for err in errors:
            print(f"  - {err}")
    return 1 if result.get("failed") else 0

def _verify_gitlab_mirror(manager: MirrorManager, mapping) -> tuple[bool, str | None, dict[str, object]]:
    details: dict[str, object] = {}
    heads = manager._gitlab_mirror_heads(mapping)
    advertised = manager._gitlab_advertised_head(mapping)
    details["heads"] = len(heads)
    details["advertised_head"] = advertised
    if not heads:
        return False, "no_heads", details
    if not advertised:
        return False, "missing_advertised_head", details
    if advertised not in heads:
        return False, f"advertised_head_not_in_heads:{advertised}", details
    return True, None, details


def cmd_sync_state(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    manager = MirrorManager(cfg)
    state = build_state(cfg)
    if not state.enabled:
        print("state backend is disabled; set [state].backend = 'sqlite' to use sync-state", file=sys.stderr)
        return 2

    result: dict[str, object] = {
        "seen": 0,
        "inserted": 0,
        "updated": 0,
        "healthy": 0,
        "unhealthy": 0,
        "repaired": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
    }
    records: list[dict[str, object]] = []
    errors: list[str] = []

    for mapping in manager.iter_gitlab_mirror_mappings():
        result["seen"] = int(result["seen"]) + 1
        record: dict[str, object] = {
            "key": mapping.cache_key,
            "remote": mapping.remote_url,
            "gitlab_url": mapping.gitlab_http_url,
            "provider": mapping.provider,
        }
        try:
            healthy: bool | None = True
            error: str | None = None
            reason = "sync-state"

            if args.repair_default_branches:
                before = None
                try:
                    before = manager._gitlab_advertised_head(mapping)
                except Exception:
                    before = None
                ok = manager.repair_gitlab_default_branch(mapping, use_upstream=not args.no_upstream)
                after = None
                try:
                    after = manager._gitlab_advertised_head(mapping)
                except Exception:
                    after = None
                record["repair_ok"] = ok
                record["advertised_head_before"] = before
                record["advertised_head_after"] = after
                if ok and before != after:
                    result["repaired"] = int(result["repaired"]) + 1

            if args.verify:
                healthy, error, details = _verify_gitlab_mirror(manager, mapping)
                record.update(details)
                reason = "sync-state-verify"

            action = state.upsert_mirror_discovered(
                mapping,
                healthy=healthy,
                error=error,
                reason=reason,
            )
            record["status"] = action
            record["healthy"] = healthy
            if error:
                record["error"] = error

            if action == "inserted":
                result["inserted"] = int(result["inserted"]) + 1
            elif action == "updated":
                result["updated"] = int(result["updated"]) + 1
            else:
                result["skipped"] = int(result["skipped"]) + 1

            if healthy is False:
                result["unhealthy"] = int(result["unhealthy"]) + 1
            else:
                result["healthy"] = int(result["healthy"]) + 1

            records.append(record)
            if args.verbose and not args.json:
                state_text = "healthy" if healthy is not False else "unhealthy"
                extra = f" error={error}" if error else ""
                print(f"sync_state_{action} key={mapping.cache_key} state={state_text}{extra}")
        except Exception as e:
            result["failed"] = int(result["failed"]) + 1
            msg = f"{mapping.gitlab_full_path}: {e!r}"
            errors.append(msg)
            records.append({**record, "status": "failed", "error": repr(e)})
            if not args.continue_on_error:
                break

    result["errors"] = errors
    payload = {"summary": result, "records": records}
    if args.json:
        _print_json(payload)
    else:
        for key in ("seen", "inserted", "updated", "healthy", "unhealthy", "repaired", "skipped", "failed"):
            print(f"{key}={result[key]}")
        if errors:
            print("errors:")
            for err in errors:
                print(f"  - {err}")
    return 1 if result.get("failed") else 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    run_server(cfg)
    return 0


def cmd_install_client(args: argparse.Namespace) -> int:
    gateway = args.gateway.rstrip("/") + "/"
    hosts = args.hosts
    git = shutil.which("git")
    if not git:
        print("git not found", file=sys.stderr)
        return 1

    import subprocess

    def existing_values(key: str) -> set[str]:
        proc = subprocess.run([git, "config", "--global", "--get-all", key], text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if proc.returncode != 0:
            return set()
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}

    for host in hosts:
        base = gateway + host + "/"
        key = f"url.{base}.insteadOf"
        existing = existing_values(key)
        prefixes = [
            f"https://{host}/",
            f"http://{host}/",
            f"ssh://git@{host}/",
            f"git@{host}:",
        ]
        for prefix in prefixes:
            if prefix in existing:
                print(f"already: {prefix} -> {base}")
                continue
            subprocess.check_call([git, "config", "--global", "--add", key, prefix])
            print(f"rewrite: {prefix} -> {base}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="git-cache-gateway")
    p.add_argument("--config", help="Config file path")
    sub = p.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init-config", help="write example config")
    init.add_argument("--path", default="~/.config/git-cache-gateway/config.toml")
    init.add_argument("--force", action="store_true")
    init.set_defaults(func=cmd_init_config)

    m = sub.add_parser("map", help="map a remote URL to the internal mirror path")
    m.add_argument("url")
    m.set_defaults(func=cmd_map)

    e = sub.add_parser("ensure", help="ensure one or more mirrors exist")
    e.add_argument("urls", nargs="*", help="remote URLs to ensure")
    e.add_argument("--file", action="append", help="read remote URLs from a file; blank lines and # comments are ignored")
    e.add_argument("--recursive", action="store_true", help="discover and ensure submodules from .gitmodules after each successful mirror")
    e.add_argument("--max-depth", type=int, default=3, help="maximum recursive submodule depth when --recursive is used")
    e.add_argument("--continue-on-error", action="store_true", help="continue processing remaining URLs after a failure")
    e.add_argument("--dry-run", action="store_true", help="show what would be ensured without cloning/updating mirrors")
    e.add_argument("--json", action="store_true", help="print a JSON summary")
    e.add_argument("--verbose", action="store_true", help="print discovered submodules and duplicate skips")
    e.set_defaults(func=cmd_ensure)

    d = sub.add_parser("doctor", help="check config, GitLab API and git tools")
    d.set_defaults(func=cmd_doctor)

    v = sub.add_parser("enforce-visibility", help="force all mirror groups/projects under root_group to a visibility")
    v.add_argument("--visibility", choices=["private", "internal", "public"], help="override [gitlab].visibility")
    v.add_argument("--strict", action="store_true", help="fail on the first GitLab API error instead of continuing best-effort")
    v.add_argument("--fail-on-skipped", action="store_true", help="return non-zero if any object could not be updated")
    v.set_defaults(func=cmd_enforce_visibility)

    r = sub.add_parser("repair-default-branches", help="repair GitLab default_branch/remote HEAD for existing mirrors")
    r.add_argument("urls", nargs="*", help="optional remote URLs to repair; if omitted, scans GitLab mirror projects under root_group")
    r.set_defaults(func=cmd_repair_default_branches)

    fj = sub.add_parser("failed-jobs", help="show recent failed mirror jobs from the running gateway")
    fj.add_argument("--gateway-url", help="gateway admin base URL; default is GITCACHE_GATEWAY_ADMIN_URL or http://127.0.0.1:<listen_port>")
    fj.add_argument("--limit", type=int, default=25)
    fj.add_argument("--json", action="store_true")
    fj.set_defaults(func=cmd_failed_jobs)

    rf = sub.add_parser("retry-failed", help="retry recent failed mirror jobs in the running gateway")
    rf.add_argument("--gateway-url", help="gateway admin base URL; default is GITCACHE_GATEWAY_ADMIN_URL or http://127.0.0.1:<listen_port>")
    rf.add_argument("--url", help="retry only this remote URL")
    rf.add_argument("--key", help="retry only this scheduler key, e.g. github.com/openssl/openssl")
    rf.add_argument("--provider", help="retry failed jobs for one provider, e.g. github.com")
    rf.add_argument("--limit", type=int, help="maximum number of failed jobs to retry")
    rf.add_argument("--reason", default="manual-retry")
    rf.add_argument("--json", action="store_true")
    rf.set_defaults(func=cmd_retry_failed)

    lm = sub.add_parser("list-mirrors", help="list persisted mirrors from local state")
    lm.add_argument("--limit", type=int, default=100, help="maximum mirrors to show; default: 100")
    lm.add_argument("--all", action="store_true", help="show all mirrors")
    lm.add_argument("--provider", help="filter by provider, e.g. github.com")
    lm.add_argument("--unhealthy-only", action="store_true", help="show only unhealthy mirrors")
    lm.add_argument("--healthy-only", action="store_true", help="show only healthy mirrors")
    lm.add_argument("--stale-seconds", type=float, help="show mirrors whose state was not updated in this many seconds")
    lm.add_argument("--search", help="case-insensitive substring search over key, remote URL and GitLab URL")
    lm.add_argument("--json", action="store_true", help="print JSON output")
    lm.add_argument("--verbose", action="store_true", help="print key, GitLab URL and last error details")
    lm.set_defaults(func=cmd_list_mirrors)

    ms = sub.add_parser("mirror-status", help="show persisted mirror health/status from the running gateway")
    ms.add_argument("--gateway-url", help="gateway admin base URL; default is GITCACHE_GATEWAY_ADMIN_URL or http://127.0.0.1:<listen_port>")
    ms.add_argument("--limit", type=int, default=25)
    ms.add_argument("--unhealthy-only", action="store_true")
    ms.add_argument("--json", action="store_true")
    ms.set_defaults(func=cmd_mirror_status)

    ss = sub.add_parser("sync-state", help="rebuild SQLite mirror status from existing GitLab mirror projects")
    ss.add_argument("--verify", action="store_true", help="verify each discovered mirror with git ls-remote before marking it healthy")
    ss.add_argument("--repair-default-branches", action="store_true", help="repair advertised HEAD/default_branch while syncing")
    ss.add_argument("--no-upstream", action="store_true", help="do not contact upstream providers during default-branch repair")
    ss.add_argument("--continue-on-error", action="store_true", help="continue syncing after a project-level failure")
    ss.add_argument("--json", action="store_true", help="print JSON output")
    ss.add_argument("--verbose", action="store_true", help="print each inserted/updated mirror")
    ss.set_defaults(func=cmd_sync_state)

    s = sub.add_parser("serve", help="run the HTTP cache gateway")
    s.set_defaults(func=cmd_serve)

    c = sub.add_parser("install-client", help="configure global git url.insteadOf rules")
    c.add_argument("--gateway", required=True, help="gateway base URL, e.g. http://git-cache.example.local/")
    c.add_argument("--hosts", nargs="+", default=["github.com", "gitlab.com", "bitbucket.org"])
    c.set_defaults(func=cmd_install_client)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
