#!/usr/bin/env python3
"""Stdio MCP server for yt-diff.

This server is dependency-free: it implements the small MCP JSON-RPC over
stdio surface required for tool discovery and tool calls. Configure it with
environment variables; do not hard-code credentials.

It is built to run headless, under an agent with nobody watching: it logs in
from the environment on its own, logs in again when a token expires, and every
failure comes back as a tool result with ``isError`` set rather than a hang or
a prompt. Nothing but protocol messages is ever written to stdout.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_BASE = "http://localhost:8888/ytdiff"
DEFAULT_USERNAME = ""
DEFAULT_PASSWORD = ""
DEFAULT_CACHE = str(Path.home() / ".cache" / "yt-diff-mcp" / "token.json")

BASE = os.environ.get("YT_DIFF_BASE", DEFAULT_BASE).rstrip("/")
USERNAME = os.environ.get("YT_DIFF_USERNAME", DEFAULT_USERNAME)
PASSWORD = os.environ.get("YT_DIFF_PASSWORD", DEFAULT_PASSWORD)
CACHE = Path(os.environ.get("YT_DIFF_TOKEN_CACHE", DEFAULT_CACHE))
TIMEOUT = float(os.environ.get("YT_DIFF_TIMEOUT", "90"))
# The longest Retry-After a rate-limited call waits out on its own before
# handing the 429 back to the agent.
RETRY_WAIT = float(os.environ.get("YT_DIFF_RETRY_WAIT", "15"))

SERVER_VERSION = "0.2.0"
# Newest first. An initialize asking for one of these gets it back; anything
# else gets the newest, which is what the spec asks a server to do.
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


def log(message: str) -> None:
    print(f"[yt-diff-mcp] {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# URL normalization (mirrors normalizeUrl() in process-manager.ts)
# ---------------------------------------------------------------------------

# YouTube video-ID pattern (11 chars, base64url alphabet)
_YT_VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')
_YT_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "www.m.youtube.com",
    "youtu.be", "www.youtu.be",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}
_IWARA_HOSTS_RE = re.compile(r'(?:^|\.)iwara\.tv$')
_STRIP_PARAMS = {"utm_source", "utm_medium", "utm_campaign", "utm_term",
                  "utm_content", "fbclid", "gclid", "si", "pp"}


def _extract_yt_video_id(parsed) -> str | None:
    """Extract YouTube video ID from various URL forms."""
    host = parsed.netloc
    path = parsed.path
    qs = dict(re.findall(r'([^&=?]+)=([^&]*)', parsed.query))
    # youtu.be/{id}
    if host in ("youtu.be", "www.youtu.be"):
        vid = path.lstrip("/").split("/")[0]
        if _YT_VIDEO_ID_RE.match(vid):
            return vid
        return None
    # watch?v=ID
    v = qs.get("v", "")
    if v and _YT_VIDEO_ID_RE.match(v):
        return v
    # /shorts/ID or /embed/ID
    m = re.search(r'/(?:shorts|embed)/([A-Za-z0-9_-]{11})', path)
    if m:
        return m.group(1)
    return None


def normalize_url(url: str) -> str:
    """Canonicalize a URL for stable deduplication, mirroring the TS normalizeUrl().

    Steps:
      1. Force https://
      2. Strip trailing slashes from path
      3. Remove tracking query params (utm_*, fbclid, si, pp)
      4. Apply site-specific rules (YouTube video ID extraction, iwara slug strip)
    """
    url = url.strip()
    if not url:
        raise ValueError("url is required")

    from urllib.parse import urlparse, urlunparse, urlencode, parse_qsl
    try:
        parsed = urlparse(url)
    except Exception:
        return url

    # 1. Force https
    parsed = parsed._replace(scheme="https")

    # 2. Strip trailing slashes
    path = parsed.path.rstrip("/") or "/"
    parsed = parsed._replace(path=path)

    # 3. Strip noise query params
    qs_pairs = [(k, v) for k, v in parse_qsl(parsed.query) if k not in _STRIP_PARAMS]

    host = parsed.netloc

    # 4a. YouTube
    if host in _YT_HOSTS:
        vid = _extract_yt_video_id(parsed._replace(query="&".join(f"{k}={v}" for k, v in parse_qsl(parsed.query))))
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
        # Non-video YouTube URL: normalize host, append /videos to channel handles
        normalized_host = "www.youtube.com"
        normalized_path = parsed.path
        if "/@" in normalized_path and not normalized_path.rstrip("/").endswith("/videos"):
            normalized_path = normalized_path.rstrip("/") + "/videos"
        clean_qs = urlencode(qs_pairs)
        return urlunparse(("https", normalized_host, normalized_path, "", clean_qs, ""))

    # 4b. iwara.tv — strip trailing slug: /video/{id}/{slug} → /video/{id}
    if _IWARA_HOSTS_RE.search(host):
        m = re.match(r'(/video/[A-Za-z0-9]+)', parsed.path)
        if m:
            return urlunparse(("https", host, m.group(1), "", "", ""))

    # 4c. spankbang.com — strip title slug: /{id}/video/{slug} → /{id}/video
    if host == "spankbang.com" or host.endswith(".spankbang.com"):
        m = re.match(r'(/[A-Za-z0-9]+/video)', parsed.path)
        if m:
            return urlunparse(("https", host, m.group(1), "", "", ""))

    # Generic: rebuild with cleaned params
    clean_qs = urlencode(qs_pairs)
    return urlunparse(("https", host, parsed.path, "", clean_qs, ""))


def extract_video_id(url_or_id: str) -> str:
    """Extract a YouTube video ID from a URL or return the input if it's already an ID."""
    text = url_or_id.strip()
    m = re.search(r"(?:v=|shorts/|youtu\.be/)([A-Za-z0-9_-]{6,})", text)
    return m.group(1) if m else text


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class ApiUnreachable(RuntimeError):
    """The yt-diff server could not be reached at all (DNS, refused, timeout)."""


def http_post(
    path: str,
    payload: dict[str, Any],
    token: str | None = None,
    timeout: float | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """POST JSON to the API. Returns (status, parsed body, lower-cased headers).

    An HTTP error status is a normal return; only a server that cannot be
    reached at all raises, as ApiUnreachable.
    """
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, parse_body(raw), {k.lower(): v for k, v in resp.headers.items()}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, parse_body(raw), {k.lower(): v for k, v in (e.headers or {}).items()}
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise ApiUnreachable(f"cannot reach yt-diff at {BASE}: {reason}") from e


def parse_body(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return raw


# ---------------------------------------------------------------------------
# Auth: env credentials only, token kept in memory and cached best-effort
# ---------------------------------------------------------------------------

_token: str | None = None


def _write_cache(token: str, username: str) -> None:
    # A read-only home or a sandbox without one must not break a headless run:
    # the in-memory token is enough, the file only saves a login per restart.
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(
            json.dumps({
                "token": token,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "base": BASE,
                "username": username,
            }),
            encoding="utf-8",
        )
        os.chmod(CACHE, 0o600)
    except OSError as exc:
        log(f"token cache not written ({exc}); keeping the token in memory only")


def _read_cache() -> str | None:
    try:
        cached = json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Keyed on the account too: a token cached for another user (or by an
    # older build, which stored no user) must not be picked up silently.
    if (
        isinstance(cached, dict)
        and cached.get("base") == BASE
        and cached.get("username") == USERNAME
        and cached.get("token")
    ):
        return str(cached["token"])
    return None


def login() -> str:
    global _token
    if not USERNAME or not PASSWORD:
        raise RuntimeError(
            "YT_DIFF_USERNAME and YT_DIFF_PASSWORD are not set in this server's environment. "
            "Set them in the MCP client config; this server never asks for them interactively."
        )
    creds = {"username": USERNAME, "password": PASSWORD}
    status, body, headers = http_post("/login", creds, timeout=20)
    if status == 429:
        # Logins share a tight limit; an agent restarted in a loop meets it
        # first. Wait out a short window once instead of failing the tool.
        wait = _retry_after(headers)
        if wait is not None and wait <= RETRY_WAIT:
            log(f"/login rate limited; retrying in {wait:g}s")
            time.sleep(wait)
            status, body, headers = http_post("/login", creds, timeout=20)
    if status != 200 or not isinstance(body, dict) or "token" not in body:
        message = body.get("message") if isinstance(body, dict) else str(body)[:300]
        raise RuntimeError(f"login as {USERNAME!r} failed with HTTP {status}: {message}")
    _token = str(body["token"])
    _write_cache(_token, USERNAME)
    return _token


def get_token(force_refresh: bool = False) -> str:
    global _token
    if not force_refresh:
        if _token:
            return _token
        cached = _read_cache()
        if cached:
            _token = cached
            return cached
    return login()


def authed_post(path: str, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
    """POST with the bearer token, logging in again once on a 401 and waiting
    out one short 429. Returns {"status_code", "body"}."""
    token = get_token()
    status, body, headers = http_post(path, payload, token=token, timeout=timeout)
    if status == 401:
        token = get_token(force_refresh=True)
        status, body, headers = http_post(path, payload, token=token, timeout=timeout)
    if status == 429:
        wait = _retry_after(headers)
        if wait is not None and wait <= RETRY_WAIT:
            log(f"{path} rate limited; retrying in {wait:g}s")
            time.sleep(wait)
            status, body, headers = http_post(path, payload, token=token, timeout=timeout)
    return {"status_code": status, "body": body}


def _retry_after(headers: dict[str, str]) -> float | None:
    try:
        return max(0.0, float(headers.get("retry-after", "")))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Tool results
# ---------------------------------------------------------------------------


def ok_status(status: Any) -> bool:
    return isinstance(status, int) and 200 <= status < 300


def content(obj: Any, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": json.dumps(obj, indent=2, ensure_ascii=False)}]}
    if is_error:
        result["isError"] = True
    return result


def api(result: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Wrap one API call's result; a non-2xx status sets isError so an agent
    with nobody watching sees the failure instead of reading it as data."""
    return content({**result, **extra}, is_error=not ok_status(result.get("status_code")))


def api_many(results: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Wrap several API calls; isError when any of them failed."""
    failed = any(
        isinstance(r, dict) and "status_code" in r and not ok_status(r["status_code"])
        for r in results.values()
    )
    return content({**results, **extra}, is_error=failed)


def require_str(args: dict[str, Any], key: str) -> str:
    value = str(args.get(key) or "").strip()
    if not value:
        raise ValueError(f"{key} is required")
    return value


def compact(d: dict[str, Any]) -> dict[str, Any]:
    """Drop keys whose value is None, so absent arguments stay absent."""
    return {k: v for k, v in d.items() if v is not None}


def library_filter(args: dict[str, Any]) -> dict[str, Any] | None:
    raw = args.get("filter")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("filter must be an object")
    return compact({
        "saved": raw.get("saved"),
        "site": raw.get("site"),
        "year": raw.get("year"),
        "month": raw.get("month"),
        "channel": raw.get("channel"),
        "length": raw.get("length"),
        "dateField": raw.get("date_field", raw.get("dateField")),
    }) or None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def tool_health_check(args: dict[str, Any]) -> dict[str, Any]:
    """Reachability and login, without exposing the token or password."""
    report: dict[str, Any] = {"base": BASE, "server_version": SERVER_VERSION, "credentials_set": bool(USERNAME and PASSWORD)}
    try:
        status, body, _ = http_post("/isregallowed", {"sendStats": False}, timeout=20)
        report["reachable"] = True
        report["registration_allowed_status"] = status
        report["registration_allowed"] = body
    except ApiUnreachable as exc:
        report["reachable"] = False
        report["error"] = str(exc)
        return content(report, is_error=True)
    # Probe the configured credentials without adopting the token: a client
    # that switched accounts with `login` keeps acting as that account.
    if not USERNAME or not PASSWORD:
        report["login_ok"] = False
        report["login_error"] = "YT_DIFF_USERNAME and YT_DIFF_PASSWORD are not set"
    else:
        status, body, _ = http_post("/login", {"username": USERNAME, "password": PASSWORD}, timeout=20)
        report["login_ok"] = status == 200 and isinstance(body, dict) and bool(body.get("token"))
        if not report["login_ok"]:
            message = body.get("message") if isinstance(body, dict) else str(body)[:300]
            report["login_error"] = f"HTTP {status}: {message}"
    return content(report, is_error=not report["login_ok"])


def _listing_payload(urls: list[str], args: dict[str, Any], default_chunk: int) -> dict[str, Any]:
    return {
        "urlList": urls,
        "chunkSize": args.get("chunk_size", default_chunk),
        "monitoringType": args.get("monitoring_type", "N/A"),
        "sleep": bool(args.get("sleep", True)),
    }


def tool_add_video(args: dict[str, Any]) -> dict[str, Any]:
    url = normalize_url(str(args.get("url", "")))
    return api(authed_post("/list", _listing_payload([url], args, 1)), cleaned_url=url)


def tool_add_videos(args: dict[str, Any]) -> dict[str, Any]:
    urls = args.get("urls") or []
    if not isinstance(urls, list) or not urls:
        raise ValueError("urls must be a non-empty array")
    cleaned = [normalize_url(str(u)) for u in urls]
    return api(authed_post("/list", _listing_payload(cleaned, args, 1)), cleaned_urls=cleaned)


def tool_add_playlist(args: dict[str, Any]) -> dict[str, Any]:
    url = require_str(args, "playlist_url")
    return api(authed_post("/list", _listing_payload([url], args, 50)), playlist_url=url)


def tool_search_playlists(args: dict[str, Any]) -> dict[str, Any]:
    payload = compact({
        "start": int(args.get("start", 0)),
        "stop": int(args.get("stop", 20)),
        "sort": args.get("sort", "updatedAt"),
        "order": str(args.get("order", "2")),
        "query": args.get("query", ""),
        "kind": args.get("kind"),
        "origin": args.get("origin"),
    })
    return api(authed_post("/getplay", payload))


def get_sublist_payload(args: dict[str, Any], default_playlist_url: str = "init") -> dict[str, Any]:
    query = args.get("query", "")
    if args.get("video_id"):
        query = "global:" + extract_video_id(str(args["video_id"]))
    return compact({
        "start": int(args.get("start", 0)),
        "stop": int(args.get("stop", 20)),
        "sortDownloaded": bool(args.get("sort_downloaded", False)),
        "query": query,
        "url": args.get("playlist_url", default_playlist_url),
        "view": args.get("view"),
        "filter": library_filter(args),
    })


def tool_search_videos(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/getsub", get_sublist_payload(args)))


def tool_list_individual_videos(args: dict[str, Any]) -> dict[str, Any]:
    payload = get_sublist_payload(args, default_playlist_url="None")
    payload["url"] = "None"
    result = authed_post("/getsub", payload)
    newest = None
    if isinstance(result.get("body"), dict) and isinstance(result["body"].get("rows"), list):
        rows = result["body"]["rows"]
        newest = rows[-1] if rows else None
    return api(result, newest_item=newest)


def tool_get_playlist(args: dict[str, Any]) -> dict[str, Any]:
    playlist_url = require_str(args, "playlist_url")
    playlist_result = authed_post("/getplay", {
        "start": 0, "stop": 20, "sort": "updatedAt", "order": "2", "query": f"url:{playlist_url}",
    })
    getsub_result = authed_post("/getsub", {
        "start": 0, "stop": 1, "sortDownloaded": False, "query": "", "url": playlist_url,
    })
    video_count = getsub_result["body"].get("count") if isinstance(getsub_result.get("body"), dict) else None
    return api_many(
        {"playlist": playlist_result, "sublist": getsub_result},
        playlist_url=playlist_url,
        video_count=video_count,
    )


def tool_library_summary(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/library/summary", {}))


def tool_library_facets(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/library/facets", compact({
        "view": args.get("view"),
        "filter": library_filter(args),
        "creatorQuery": args.get("creator_query"),
    })))


def tool_locate_video(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/locate", compact({
        "videoUrl": normalize_url(require_str(args, "video_url")),
        "pageSize": args.get("page_size"),
        "sortDownloaded": args.get("sort_downloaded"),
        "view": args.get("view"),
        "filter": library_filter(args),
    })))


def tool_set_playlist_monitoring(args: dict[str, Any]) -> dict[str, Any]:
    url = require_str(args, "url")
    return api(authed_post("/watch", {"url": url, "watch": str(args.get("watch", "N/A"))}))


def tool_monitor_channel(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/channels/monitor", {
        "playlistUrl": require_str(args, "playlist_url"),
        "monitoringType": str(args.get("monitoring_type", "Full")),
    }))


def _url_list(args: dict[str, Any]) -> list[str]:
    urls = args.get("urls") or ([] if not args.get("url") else [args.get("url")])
    if not isinstance(urls, list) or not urls:
        raise ValueError("provide url or urls")
    return [normalize_url(str(u)) for u in urls]


def tool_download(args: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {"urlList": _url_list(args)}
    if args.get("playlist_url"):
        payload["playListUrl"] = str(args["playlist_url"])
    return api(authed_post("/download", payload))


def tool_sync_extras(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/syncextras", {"videoUrl": normalize_url(require_str(args, "video_url"))}))


def tool_keep_file(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/keepfile", {"videoUrl": normalize_url(require_str(args, "video_url"))}))


def tool_get_file_link(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/getfile", compact({
        "fileName": require_str(args, "file_name"),
        "saveDirectory": args.get("save_directory"),
    })))


def tool_queue_status(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/queuestatus", {}))


JOB_ACTIONS = ["pause", "resume", "cancel", "move-up", "move-down", "move-top", "move-bottom", "pause-all", "resume-all"]


def tool_job_action(args: dict[str, Any]) -> dict[str, Any]:
    action = require_str(args, "action")
    if action not in JOB_ACTIONS:
        raise ValueError(f"action must be one of: {', '.join(JOB_ACTIONS)}")
    payload: dict[str, Any] = {"action": action}
    if action not in ("pause-all", "resume-all"):
        payload["id"] = require_str(args, "id")
    return api(authed_post("/jobaction", payload))


def tool_cancel(args: dict[str, Any]) -> dict[str, Any]:
    kind = str(args.get("kind", "download"))
    if kind not in ("download", "list"):
        raise ValueError("kind must be download or list")
    url = require_str(args, "url")
    return api(authed_post("/cancel", {"url": normalize_url(url) if kind == "download" else url, "kind": kind}))


MAX_WAIT_SECONDS = 600


def tool_wait_for_jobs(args: dict[str, Any]) -> dict[str, Any]:
    """Poll /queuestatus until the named URLs (or every job) have left the
    queues, or the timeout passes. Lets an agent wait for a download without a
    polling loop of its own."""
    timeout = min(float(args.get("timeout_seconds", 60)), MAX_WAIT_SECONDS)
    interval = max(1.0, float(args.get("poll_seconds", 5)))
    raw_urls = args.get("urls") or ([] if not args.get("url") else [args["url"]])
    if not isinstance(raw_urls, list):
        raise ValueError("urls must be an array")
    wanted = {normalize_url(str(u)) for u in raw_urls}

    def matching(jobs: list[Any]) -> list[Any]:
        out = []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            if not wanted:
                out.append(job)
                continue
            url = str(job.get("url", ""))
            try:
                key = normalize_url(url)
            except ValueError:
                key = url
            if url in wanted or key in wanted:
                out.append(job)
        return out

    deadline = time.monotonic() + timeout
    polls = 0
    while True:
        polls += 1
        result = authed_post("/queuestatus", {})
        if not ok_status(result["status_code"]):
            return api(result, polls=polls)
        body = result["body"] if isinstance(result["body"], dict) else {}
        remaining = matching(list(body.get("queue") or []) + list(body.get("listings") or []))
        # A paused job will not finish on its own; waiting on it only burns the
        # timeout, so it counts as settled and is reported back.
        active = [j for j in remaining if j.get("state") != "paused"]
        if not active:
            return content({"done": True, "polls": polls, "paused": remaining})
        # Sleep no longer than the budget left, then poll once more, so a job
        # finishing just before the deadline is still seen.
        left = deadline - time.monotonic()
        if left <= 0:
            return content({"done": False, "polls": polls, "remaining": remaining})
        time.sleep(min(interval, left))


def tool_reindex_all(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/reindexall", compact({
        "start": args.get("start"),
        "stop": args.get("stop"),
        "siteFilter": args.get("site_filter"),
        "chunkSize": args.get("chunk_size"),
    })))


def tool_delete_playlist(args: dict[str, Any]) -> dict[str, Any]:
    return api(authed_post("/delplay", {
        "playListUrl": require_str(args, "playlist_url"),
        "deleteAllVideosInPlaylist": bool(args.get("delete_all_videos", False)),
        "deletePlaylist": bool(args.get("delete_playlist", False)),
        "cleanUp": bool(args.get("cleanup", False)),
    }))


def tool_delete_videos(args: dict[str, Any]) -> dict[str, Any]:
    playlist_url = require_str(args, "playlist_url")
    mapping_ids = args.get("mapping_ids") or []
    video_urls = args.get("video_urls") or []
    if not isinstance(mapping_ids, list):
        raise ValueError("mapping_ids must be an array")
    if not isinstance(video_urls, list):
        raise ValueError("video_urls must be an array")
    if not mapping_ids and not video_urls:
        raise ValueError("provide at least one of mapping_ids or video_urls")
    return api(authed_post("/delsub", {
        "playListUrl": playlist_url,
        "mappingIds": [str(m) for m in mapping_ids],
        "videoUrls": [str(u) for u in video_urls],
        "cleanUp": bool(args.get("cleanup", False)),
        "deleteVideoMappings": bool(args.get("delete_video_mappings", True)),
        "deleteVideosInDB": bool(args.get("delete_videos_in_db", False)),
    }))


def tool_deduplicate(args: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {"dryRun": bool(args.get("dry_run", True))}
    if args.get("site_filter"):
        payload["siteFilter"] = str(args["site_filter"])
    target = args.get("target", "both")
    if target not in ("both", "unlisted", "playlists"):
        raise ValueError("target must be both, unlisted or playlists")
    results: dict[str, Any] = {}
    if target in ("both", "unlisted"):
        results["unlisted"] = authed_post("/dedup-unlisted", payload)
    if target in ("both", "playlists"):
        results["playlists"] = authed_post("/dedup-playlists", payload)
    return api_many(results)


PUBLIC_PATHS = {"/isregallowed", "/register", "/login"}
RAW_ALLOWED = {
    "/getplay", "/getsub", "/list", "/download", "/watch", "/delplay", "/delsub",
    "/getfile", "/getfiles", "/refreshfile", "/refreshfiles", "/reindexall",
    "/dedup-unlisted", "/dedup-playlists", "/queuestatus", "/jobaction", "/cancel",
    "/locate", "/library/summary", "/library/facets", "/channels/monitor",
    "/syncextras", "/keepfile",
} | PUBLIC_PATHS


def tool_raw_post(args: dict[str, Any]) -> dict[str, Any]:
    path = str(args.get("path", "")).strip()
    if not path.startswith("/"):
        raise ValueError("path must start with /")
    if path not in RAW_ALLOWED:
        raise ValueError(f"path not allowed: {path}")
    payload = args.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    if path in PUBLIC_PATHS:
        status, body, _ = http_post(path, payload)
        return api({"status_code": status, "body": body})
    return api(authed_post(path, payload))


def tool_check_sign_up_allowed(args: dict[str, Any]) -> dict[str, Any]:
    status, body, _ = http_post("/isregallowed", {"sendStats": False})
    return api({"status_code": status, "body": body})


def tool_sign_up(args: dict[str, Any]) -> dict[str, Any]:
    username = require_str(args, "username")
    password = str(args.get("password") or "")
    if not password:
        raise ValueError("password is required")
    status, body, _ = http_post("/register", {"username": username, "password": password})
    return api({"status_code": status, "body": body})


def tool_login(args: dict[str, Any]) -> dict[str, Any]:
    global _token
    username = require_str(args, "username")
    password = str(args.get("password") or "")
    if not password:
        raise ValueError("password is required")
    status, body, _ = http_post("/login", {"username": username, "password": password})
    if status == 200 and isinstance(body, dict) and "token" in body:
        _token = str(body["token"])
        _write_cache(_token, username)
        # Never echo the token back into the agent's transcript.
        body = {k: v for k, v in body.items() if k != "token"}
    return api({"status_code": status, "body": body})


# ---------------------------------------------------------------------------
# Tool table
# ---------------------------------------------------------------------------

LIBRARY_VIEW = {"type": "string", "enum": ["inbox", "bot", "clips", "archive"],
                "description": "Unlisted view; only applies to the 'None' playlist."}
LIBRARY_FILTER = {
    "type": "object",
    "description": "Narrow the list. A month needs a year.",
    "properties": {
        "saved": {"type": "boolean"},
        "site": {"type": "string"},
        "year": {"type": "integer", "minimum": 1970, "maximum": 2100},
        "month": {"type": "integer", "minimum": 1, "maximum": 12},
        "channel": {"type": "string"},
        "length": {"type": "string", "enum": ["clip", "short", "medium", "long", "unknown"]},
        "date_field": {"type": "string", "enum": ["added", "uploaded"]},
    },
    "additionalProperties": False,
}
PAGING = {
    "start": {"type": "integer", "default": 0},
    "stop": {"type": "integer", "default": 20},
}


class Tool:
    def __init__(
        self,
        description: str,
        properties: dict[str, Any],
        func: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        required: list[str] | None = None,
        read_only: bool = False,
        destructive: bool = False,
        idempotent: bool = False,
    ) -> None:
        self.description = description
        self.schema: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            self.schema["required"] = required
        self.func = func
        self.annotations = {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent or read_only,
        }


TOOLS: dict[str, Tool] = {
    # --- Health ---
    "health_check": Tool(
        "Check that yt-diff is reachable and that the configured credentials log in. Never exposes the token or password.",
        {}, tool_health_check, read_only=True,
    ),
    # --- Create ---
    "add_playlist": Tool(
        "Add a playlist, channel, or profile URL to yt-diff (indexes it; downloads nothing). "
        "For single videos use add_video or add_videos. Monitoring defaults to N/A.",
        {
            "playlist_url": {"type": "string"},
            "chunk_size": {"type": ["integer", "string"], "default": 50},
            "monitoring_type": {"type": "string", "default": "N/A"},
            "sleep": {"type": "boolean", "default": True},
        },
        tool_add_playlist, required=["playlist_url"], idempotent=True,
    ),
    "add_video": Tool(
        "Index one video URL (downloads nothing; call download after). The URL is normalized first.",
        {
            "url": {"type": "string"},
            "chunk_size": {"type": ["integer", "string"], "default": 1},
            "monitoring_type": {"type": "string", "default": "N/A"},
            "sleep": {"type": "boolean", "default": True},
        },
        tool_add_video, required=["url"], idempotent=True,
    ),
    "add_videos": Tool(
        "Index several video URLs in one listing request. Each URL is normalized first.",
        {
            "urls": {"type": "array", "items": {"type": "string"}},
            "chunk_size": {"type": ["integer", "string"], "default": 1},
            "monitoring_type": {"type": "string", "default": "N/A"},
            "sleep": {"type": "boolean", "default": True},
        },
        tool_add_videos, required=["urls"], idempotent=True,
    ),
    # --- Read ---
    "get_playlist": Tool(
        "Fetch a playlist's metadata row and its video count in one call. playlist_url='None' is the bucket of standalone videos.",
        {"playlist_url": {"type": "string"}},
        tool_get_playlist, required=["playlist_url"], read_only=True,
    ),
    "search_playlists": Tool(
        "Search or page through playlists (/getplay). kind='channel' lists channels; origin='auto' lists only the channels the filing job created, most videos first.",
        {
            "query": {"type": "string", "default": ""},
            **PAGING,
            "sort": {"type": "string", "default": "updatedAt"},
            "order": {"type": "string", "default": "2"},
            "kind": {"type": "string", "enum": ["playlist", "channel"]},
            "origin": {"type": "string", "enum": ["user", "auto"]},
        },
        tool_search_playlists, read_only=True,
    ),
    "search_videos": Tool(
        "Search or page through the videos in one playlist (/getsub). Standalone videos live under playlist_url='None'. "
        "video_id searches every playlist for that id.",
        {
            "query": {"type": "string", "default": ""},
            "video_id": {"type": "string"},
            "playlist_url": {"type": "string", "default": "init"},
            **PAGING,
            "sort_downloaded": {"type": "boolean", "default": False},
            "view": LIBRARY_VIEW,
            "filter": LIBRARY_FILTER,
        },
        tool_search_videos, read_only=True,
    ),
    "list_individual_videos": Tool(
        "Page through standalone videos (the 'None' playlist), optionally under an Unlisted view and filter. "
        "Without a query the newest is the last row, also returned as newest_item.",
        {
            "query": {"type": "string", "default": ""},
            "video_id": {"type": "string"},
            **PAGING,
            "sort_downloaded": {"type": "boolean", "default": False},
            "view": LIBRARY_VIEW,
            "filter": LIBRARY_FILTER,
        },
        tool_list_individual_videos, read_only=True,
    ),
    "library_summary": Tool(
        "Count the standalone videos in each Unlisted view (inbox, bot, clips, archive).",
        {}, tool_library_summary, read_only=True,
    ),
    "library_facets": Tool(
        "Count the filter options (sites, years, channels, lengths) under a view and filter.",
        {"view": LIBRARY_VIEW, "filter": LIBRARY_FILTER, "creator_query": {"type": "string"}},
        tool_library_facets, read_only=True,
    ),
    "locate_video": Tool(
        "Find which playlist a video opens in and which page of that list it is on.",
        {
            "video_url": {"type": "string"},
            "page_size": {"type": "integer", "minimum": 1},
            "sort_downloaded": {"type": "boolean"},
            "view": LIBRARY_VIEW,
            "filter": LIBRARY_FILTER,
        },
        tool_locate_video, required=["video_url"], read_only=True,
    ),
    "get_file_link": Tool(
        "Mint a short-lived signed URL for one downloaded file, using the fileName and saveDirectory from a video row.",
        {"file_name": {"type": "string"}, "save_directory": {"type": "string"}},
        tool_get_file_link, required=["file_name"], read_only=True,
    ),
    "queue_status": Tool(
        "List the download queue and the listing queue: each job's id, url, state (queued, running, paused), position and progress.",
        {}, tool_queue_status, read_only=True,
    ),
    "wait_for_jobs": Tool(
        "Wait until the given URLs (or, with none given, every job) have left the download and listing queues, "
        f"or timeout_seconds pass (max {MAX_WAIT_SECONDS}). Paused jobs count as settled and are reported. "
        "Returns done=true when nothing is left running or queued.",
        {
            "url": {"type": "string"},
            "urls": {"type": "array", "items": {"type": "string"}},
            "timeout_seconds": {"type": "number", "default": 60, "maximum": MAX_WAIT_SECONDS},
            "poll_seconds": {"type": "number", "default": 5, "minimum": 1},
        },
        tool_wait_for_jobs, read_only=True,
    ),
    # --- Update ---
    "set_playlist_monitoring": Tool(
        "Set a playlist's monitoring mode (Start, End, Full, N/A) via /watch.",
        {"url": {"type": "string"}, "watch": {"type": "string", "default": "N/A"}},
        tool_set_playlist_monitoring, required=["url"], idempotent=True,
    ),
    "monitor_channel": Tool(
        "Start monitoring a channel the filing job created (an auto: key from search_playlists origin='auto').",
        {
            "playlist_url": {"type": "string"},
            "monitoring_type": {"type": "string", "enum": ["Start", "End", "Full", "Refresh"], "default": "Full"},
        },
        tool_monitor_channel, required=["playlist_url"], idempotent=True,
    ),
    "download": Tool(
        "Queue downloads for one or more already-indexed video URLs. Use wait_for_jobs to wait for them.",
        {
            "url": {"type": "string"},
            "urls": {"type": "array", "items": {"type": "string"}},
            "playlist_url": {"type": "string"},
        },
        tool_download, idempotent=True,
    ),
    "sync_extras": Tool(
        "Fetch only the sidecar files (subtitles, thumbnail, metadata) a previous download missed.",
        {"video_url": {"type": "string"}},
        tool_sync_extras, required=["video_url"], idempotent=True,
    ),
    "keep_file": Tool(
        "Make a video's bot downloads permanent so the cleanup job never deletes them.",
        {"video_url": {"type": "string"}},
        tool_keep_file, required=["video_url"], idempotent=True,
    ),
    "job_action": Tool(
        "Act on one job by its id from queue_status: pause, resume, cancel, or move a queued download "
        "(move-up, move-down, move-top, move-bottom). pause-all and resume-all act on every download and take no id.",
        {
            "id": {"type": "string"},
            "action": {"type": "string", "enum": JOB_ACTIONS},
        },
        tool_job_action, required=["action"],
    ),
    "cancel": Tool(
        "Stop one queued or running download (kind='download', by video URL) or playlist listing (kind='list', by playlist URL).",
        {"url": {"type": "string"}, "kind": {"type": "string", "enum": ["download", "list"], "default": "download"}},
        tool_cancel, required=["url"], idempotent=True,
    ),
    # --- Delete ---
    "delete_playlist": Tool(
        "Delete a playlist via /delplay. Every flag defaults to false, so set delete_all_videos or delete_playlist or nothing happens. "
        "cleanup also deletes files from disk. The 'None' playlist cannot be deleted.",
        {
            "playlist_url": {"type": "string"},
            "delete_all_videos": {"type": "boolean", "default": False},
            "delete_playlist": {"type": "boolean", "default": False},
            "cleanup": {"type": "boolean", "default": False},
        },
        tool_delete_playlist, required=["playlist_url"], destructive=True,
    ),
    "delete_videos": Tool(
        "Remove videos from a playlist via /delsub, by mapping_ids (the row 'id' from search_videos, preferred) or video_urls. "
        "cleanup deletes downloaded files; delete_videos_in_db hard-deletes the video record.",
        {
            "playlist_url": {"type": "string"},
            "mapping_ids": {"type": "array", "items": {"type": "string"}, "default": []},
            "video_urls": {"type": "array", "items": {"type": "string"}, "default": []},
            "cleanup": {"type": "boolean", "default": False},
            "delete_video_mappings": {"type": "boolean", "default": True},
            "delete_videos_in_db": {"type": "boolean", "default": False},
        },
        tool_delete_videos, required=["playlist_url"], destructive=True,
    ),
    # --- Maintenance ---
    "reindex_all": Tool(
        "Re-index a range of playlists from the source sites (/reindexall).",
        {
            "start": {"type": ["integer", "string"]},
            "stop": {"type": ["integer", "string"]},
            "site_filter": {"type": "string"},
            "chunk_size": {"type": ["integer", "string"]},
        },
        tool_reindex_all, idempotent=True,
    ),
    "deduplicate": Tool(
        "Find duplicate videos (/dedup-unlisted) and playlists (/dedup-playlists), and merge them when dry_run=false. "
        "dry_run defaults to true; run that first. site_filter (e.g. 'iwara.tv') scopes the scan.",
        {
            "dry_run": {"type": "boolean", "default": True},
            "site_filter": {"type": "string"},
            "target": {"type": "string", "enum": ["both", "unlisted", "playlists"], "default": "both"},
        },
        tool_deduplicate, destructive=True,
    ),
    "raw_post": Tool(
        "Advanced: POST an object payload to an allow-listed yt-diff API path.",
        {"path": {"type": "string", "enum": sorted(RAW_ALLOWED)}, "payload": {"type": "object"}},
        tool_raw_post, required=["path"], destructive=True,
    ),
    # --- Accounts (not needed when YT_DIFF_USERNAME/PASSWORD are set) ---
    "check_sign_up_allowed": Tool(
        "Check whether the server currently allows new accounts.",
        {}, tool_check_sign_up_allowed, read_only=True,
    ),
    "sign_up": Tool(
        "Register a new yt-diff account.",
        {"username": {"type": "string"}, "password": {"type": "string"}},
        tool_sign_up, required=["username", "password"],
    ),
    "login": Tool(
        "Log in as a different account for this session. Not needed when the server's environment has YT_DIFF_USERNAME and "
        "YT_DIFF_PASSWORD: it logs in, and logs in again on expiry, by itself.",
        {"username": {"type": "string"}, "password": {"type": "string"}},
        tool_login, required=["username", "password"], idempotent=True,
    ),
}


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------

# The MCP stdio transport is newline-delimited JSON. Older builds of this
# server spoke LSP-style Content-Length framing, so a client that still sends a
# Content-Length header is answered the same way rather than left hanging.
_framing = "ndjson"


def read_message(stream: Any = None) -> Any:
    """Read one JSON-RPC message (or batch). Returns None at end of input.

    Raises ValueError, carrying the offending text, on a line that is not JSON.
    """
    global _framing
    stream = stream or sys.stdin.buffer
    while True:
        line = stream.readline()
        if line == b"":
            return None
        text = line.decode("utf-8", "replace").strip()
        if not text:
            continue
        if text.lower().startswith("content-length:"):
            _framing = "content-length"
            length = int(text.split(":", 1)[1].strip())
            # Skip any other headers up to the blank separator line.
            while True:
                header = stream.readline()
                if header == b"" or header.strip() == b"":
                    break
            data = stream.read(length)
            return json.loads(data.decode("utf-8"))
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(text[:200]) from exc


def send_message(message: Any, stream: Any = None) -> None:
    stream = stream or sys.stdout.buffer
    data = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if _framing == "content-length":
        stream.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
    else:
        stream.write(data + b"\n")
    stream.flush()


def result_response(msg_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def error_response(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def negotiate_version(requested: Any) -> str:
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return SUPPORTED_PROTOCOL_VERSIONS[0]


INSTRUCTIONS = (
    "yt-diff indexes and downloads videos. Indexing (add_video, add_videos, add_playlist) only records metadata; "
    "call download to fetch files, then wait_for_jobs to wait for them. Standalone videos live in the playlist 'None'. "
    "Authentication is automatic. Run deduplicate with dry_run=true before dry_run=false. "
    "A result with isError=true carries the HTTP status and the server's message."
)


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return TOOLS[name].func(args)
    except (ValueError, TypeError) as exc:
        return content({"error": f"invalid arguments: {exc}"}, is_error=True)
    except ApiUnreachable as exc:
        return content({"error": str(exc)}, is_error=True)
    except Exception as exc:  # noqa: BLE001 - the agent gets the message, stderr the trace
        log(traceback.format_exc())
        return content({"error": f"{type(exc).__name__}: {exc}"}, is_error=True)


def handle(req: Any) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return error_response(None, -32600, "invalid request")
    method = req.get("method")
    msg_id = req.get("id")
    params = req.get("params") or {}
    is_notification = "id" not in req

    if not isinstance(method, str):
        # A response from the client (we never send requests) or garbage.
        return None if is_notification else error_response(msg_id, -32600, "invalid request")
    if is_notification or method.startswith("notifications/"):
        return None

    if method == "initialize":
        return result_response(msg_id, {
            "protocolVersion": negotiate_version(params.get("protocolVersion")),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "yt-diff-mcp", "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return result_response(msg_id, {})
    if method == "tools/list":
        return result_response(msg_id, {"tools": [
            {"name": name, "description": t.description, "inputSchema": t.schema, "annotations": t.annotations}
            for name, t in TOOLS.items()
        ]})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in TOOLS:
            return error_response(msg_id, -32602, f"unknown tool: {name}")
        if not isinstance(args, dict):
            return error_response(msg_id, -32602, "arguments must be an object")
        return result_response(msg_id, call_tool(name, args))
    if method in ("resources/list", "prompts/list"):
        # Not offered, but some clients ask regardless; an empty list is kinder
        # than an error they may treat as fatal.
        return result_response(msg_id, {method.split("/")[0]: []})
    return error_response(msg_id, -32601, f"method not found: {method}")


def main() -> None:
    log(f"starting v{SERVER_VERSION} with base={BASE}")
    if not USERNAME or not PASSWORD:
        log("YT_DIFF_USERNAME/YT_DIFF_PASSWORD are not set; authenticated tools will fail until they are")
    while True:
        try:
            req = read_message()
        except ValueError as exc:
            send_message(error_response(None, -32700, f"parse error: {exc}"))
            continue
        if req is None:
            break
        if isinstance(req, list):
            responses = [r for r in (handle(item) for item in req) if r is not None]
            if responses:
                send_message(responses)
            continue
        resp = handle(req)
        if resp is not None:
            send_message(resp)


if __name__ == "__main__":
    main()
