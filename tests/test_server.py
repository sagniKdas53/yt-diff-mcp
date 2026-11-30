"""End-to-end tests: the real server process, a stub yt-diff, no human input."""
from __future__ import annotations

import json


# --- Transport -------------------------------------------------------------


def test_initialize_over_newline_json(spawn):
    client = spawn()
    resp = client.initialize("2025-06-18")
    result = resp["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "yt-diff-mcp"
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert "wait_for_jobs" in result["instructions"]


def test_unknown_protocol_version_gets_the_newest(spawn):
    client = spawn()
    assert client.initialize("1999-01-01")["result"]["protocolVersion"] == "2025-06-18"
    assert spawn().initialize("2024-11-05")["result"]["protocolVersion"] == "2024-11-05"


def test_content_length_clients_are_answered_in_kind(spawn):
    client = spawn()
    body = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode()
    client.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
    stdout = client.proc.stdout
    header = stdout.readline()
    assert header.lower().startswith(b"content-length:")
    assert stdout.readline() in (b"\r\n", b"\n")
    reply = json.loads(stdout.read(int(header.split(b":")[1])))
    assert reply == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_bad_json_is_a_parse_error_and_the_server_keeps_going(spawn):
    client = spawn()
    client.write(b"{not json\n")
    err = client.recv()
    assert err["error"]["code"] == -32700 and err["id"] is None
    assert client.request("ping")["result"] == {}


def test_notifications_get_no_reply_and_unknown_methods_error(spawn):
    client = spawn()
    client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    resp = client.request("does/not/exist")
    assert resp["error"]["code"] == -32601


def test_batch_requests(spawn):
    client = spawn()
    client.send([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ])
    assert [r["id"] for r in client.recv()] == [1, 2]


def test_stdout_carries_only_protocol_messages(spawn, api):
    api.authed("/queuestatus", 200, {"status": "success", "generation": 1, "queue": [], "listings": []})
    client = spawn()
    client.initialize()
    client.call("queue_status")
    client.proc.stdin.close()
    rest = client.proc.stdout.read()
    assert rest == b""  # nothing stray after the last response
    assert client.proc.wait(timeout=5) == 0


# --- Tool discovery ---------------------------------------------------------


EXPECTED_TOOLS = {
    "health_check", "add_playlist", "add_video", "add_videos", "get_playlist",
    "search_playlists", "search_videos", "list_individual_videos", "library_summary",
    "library_facets", "locate_video", "get_file_link", "queue_status", "wait_for_jobs",
    "set_playlist_monitoring", "monitor_channel", "download", "sync_extras", "keep_file",
    "job_action", "cancel", "delete_playlist", "delete_videos", "reindex_all",
    "deduplicate", "raw_post", "check_sign_up_allowed", "sign_up", "login",
}


def test_tools_list_has_every_tool_with_schema_and_annotations(spawn):
    client = spawn()
    client.initialize()
    tools = client.request("tools/list")["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert set(by_name) == EXPECTED_TOOLS
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
        assert tool["description"]
        assert set(tool["annotations"]) == {"readOnlyHint", "destructiveHint", "idempotentHint"}
    assert by_name["queue_status"]["annotations"]["readOnlyHint"] is True
    assert by_name["delete_videos"]["annotations"]["destructiveHint"] is True
    assert by_name["job_action"]["inputSchema"]["required"] == ["action"]


# --- Headless auth ----------------------------------------------------------


def test_logs_in_from_env_once_and_reuses_the_token(spawn, api):
    api.authed("/library/summary", 200, {"inbox": 3})
    client = spawn()
    client.initialize()
    for _ in range(3):
        result, body = client.call("library_summary")
        assert "isError" not in result
        assert body == {"status_code": 200, "body": {"inbox": 3}}
    assert len(api.calls("/login")) == 1
    assert all(c["headers"]["authorization"] == "Bearer tok-1" for c in api.calls("/library/summary"))


def test_expired_token_logs_in_again_without_asking(spawn, api, tmp_path):
    (tmp_path / "token.json").write_text(json.dumps({"token": "stale", "base": api.base, "username": "agent"}))
    api.authed("/library/summary", 200, {"inbox": 1})
    client = spawn()
    result, body = client.call("library_summary")
    assert "isError" not in result and body["status_code"] == 200
    assert [c["headers"]["authorization"] for c in api.calls("/library/summary")] == ["Bearer stale", "Bearer tok-1"]
    assert json.loads((tmp_path / "token.json").read_text())["token"] == "tok-1"


def test_unwritable_token_cache_is_not_fatal(spawn, api):
    api.authed("/library/summary", 200, {})
    client = spawn(YT_DIFF_TOKEN_CACHE="/proc/definitely/not/writable/token.json")
    result, _ = client.call("library_summary")
    assert "isError" not in result
    result, _ = client.call("library_summary")
    assert len(api.calls("/login")) == 1  # kept in memory


def test_missing_credentials_fail_fast_with_a_clear_error(spawn, api):
    api.authed("/queuestatus", 200, {})
    client = spawn(YT_DIFF_USERNAME="", YT_DIFF_PASSWORD="")
    result, body = client.call("queue_status")
    assert result["isError"] is True
    assert "YT_DIFF_USERNAME" in body["error"] and "never asks" in body["error"]
    assert api.calls("/queuestatus") == []


def test_wrong_credentials_report_the_login_failure(spawn, api):
    client = spawn(YT_DIFF_PASSWORD="nope")
    result, body = client.call("queue_status")
    assert result["isError"] is True
    assert "401" in body["error"] and "Invalid credentials" in body["error"]


def test_unreachable_server_is_an_error_not_a_hang(spawn):
    client = spawn(YT_DIFF_BASE="http://127.0.0.1:9/ytdiff")
    result, body = client.call("queue_status")
    assert result["isError"] is True
    assert "cannot reach yt-diff" in body["error"]
    result, body = client.call("health_check")
    assert result["isError"] is True and body["reachable"] is False


def test_health_check(spawn, api):
    api.on("/isregallowed", (200, {"allowed": False}))
    result, body = spawn().call("health_check")
    assert "isError" not in result
    assert body["reachable"] is True and body["login_ok"] is True
    assert "tok-" not in json.dumps(body)


def test_login_tool_never_echoes_the_token(spawn, api):
    result, body = spawn(YT_DIFF_USERNAME="", YT_DIFF_PASSWORD="").call("login", {"username": "agent", "password": "pw"})
    assert "isError" not in result
    assert "token" not in body["body"]


# --- Errors -----------------------------------------------------------------


def test_http_error_status_sets_is_error(spawn, api):
    api.authed("/download", 409, {"status": "error", "message": "That video is paused; resume it."})
    result, body = spawn().call("download", {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
    assert result["isError"] is True
    assert body["status_code"] == 409 and "paused" in body["body"]["message"]


def test_rate_limit_with_short_retry_after_is_waited_out(spawn, api):
    def ok(body, headers):
        return 200, {"queue": [], "listings": []}, {}
    api.on("/queuestatus", lambda b, h: (429, {"status": "error"}, {"Retry-After": "0"}), ok)
    result, body = spawn().call("queue_status")
    assert "isError" not in result and body["status_code"] == 200
    assert len(api.calls("/queuestatus")) == 2


def test_a_rate_limited_login_is_waited_out(spawn, api):
    api.on("/login", lambda b, h: (429, {"status": "error", "message": "Too many requests"}, {"Retry-After": "0"}), api._login)
    api.authed("/queuestatus", 200, {"queue": [], "listings": []})
    result, body = spawn().call("queue_status")
    assert "isError" not in result and body["status_code"] == 200
    assert len(api.calls("/login")) == 2


def test_long_retry_after_is_handed_back(spawn, api):
    api.on("/queuestatus", lambda b, h: (429, {"status": "error", "message": "slow down"}, {"Retry-After": "120"}))
    result, body = spawn().call("queue_status")
    assert result["isError"] is True and body["status_code"] == 429
    assert len(api.calls("/queuestatus")) == 1


def test_bad_arguments_are_tool_errors(spawn):
    client = spawn()
    result, body = client.call("job_action", {"action": "move-up"})
    assert result["isError"] is True and "id is required" in body["error"]
    result, body = client.call("job_action", {"action": "explode", "id": "x"})
    assert result["isError"] is True
    unknown = client.request("tools/call", {"name": "nope", "arguments": {}})
    assert unknown["error"]["code"] == -32602


# --- Tools that map to endpoints -------------------------------------------


def test_job_action_payloads(spawn, api):
    api.authed("/jobaction", 200, {"status": "success", "outcome": "moved"})
    client = spawn()
    client.call("job_action", {"action": "move-top", "id": "job-9"})
    client.call("job_action", {"action": "pause-all", "id": "ignored"})
    assert [c["body"] for c in api.calls("/jobaction")] == [
        {"action": "move-top", "id": "job-9"},
        {"action": "pause-all"},
    ]


def test_cancel_normalizes_download_urls_only(spawn, api):
    api.authed("/cancel", 200, {"status": "success"})
    client = spawn()
    client.call("cancel", {"url": "https://youtu.be/dQw4w9WgXcQ?si=abc"})
    client.call("cancel", {"url": "https://www.youtube.com/playlist?list=PL1", "kind": "list"})
    assert [c["body"] for c in api.calls("/cancel")] == [
        {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "kind": "download"},
        {"url": "https://www.youtube.com/playlist?list=PL1", "kind": "list"},
    ]


def test_library_view_and_filter_are_passed_in_api_shape(spawn, api):
    api.authed("/getsub", 200, {"count": 0, "rows": []})
    api.authed("/library/facets", 200, {})
    client = spawn()
    client.call("list_individual_videos", {"view": "archive", "filter": {"saved": True, "year": 2024, "date_field": "uploaded"}})
    client.call("library_facets", {"view": "clips", "creator_query": "abc"})
    assert api.calls("/getsub")[0]["body"] == {
        "start": 0, "stop": 20, "sortDownloaded": False, "query": "", "url": "None",
        "view": "archive", "filter": {"saved": True, "year": 2024, "dateField": "uploaded"},
    }
    assert api.calls("/library/facets")[0]["body"] == {"view": "clips", "creatorQuery": "abc"}


def test_search_playlists_origin_and_kind(spawn, api):
    api.authed("/getplay", 200, {"count": 0, "rows": []})
    spawn().call("search_playlists", {"kind": "channel", "origin": "auto"})
    body = api.calls("/getplay")[0]["body"]
    assert body["kind"] == "channel" and body["origin"] == "auto"


def test_single_url_endpoints(spawn, api):
    for path in ("/locate", "/syncextras", "/keepfile", "/channels/monitor", "/getfile"):
        api.authed(path, 200, {"status": "success"})
    client = spawn()
    url = "https://m.youtube.com/watch?v=dQw4w9WgXcQ&utm_source=x"
    clean = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    client.call("locate_video", {"video_url": url, "page_size": 50})
    client.call("sync_extras", {"video_url": url})
    client.call("keep_file", {"video_url": url})
    client.call("monitor_channel", {"playlist_url": "auto:youtube:abc"})
    client.call("get_file_link", {"file_name": "a.mp4", "save_directory": "x"})
    assert api.calls("/locate")[0]["body"] == {"videoUrl": clean, "pageSize": 50}
    assert api.calls("/syncextras")[0]["body"] == {"videoUrl": clean}
    assert api.calls("/keepfile")[0]["body"] == {"videoUrl": clean}
    assert api.calls("/channels/monitor")[0]["body"] == {"playlistUrl": "auto:youtube:abc", "monitoringType": "Full"}
    assert api.calls("/getfile")[0]["body"] == {"fileName": "a.mp4", "saveDirectory": "x"}


def test_get_playlist_is_error_when_either_call_fails(spawn, api):
    api.authed("/getplay", 200, {"rows": []})
    api.authed("/getsub", 400, {"status": "error"})
    result, body = spawn().call("get_playlist", {"playlist_url": "https://x.example/p"})
    assert result["isError"] is True and body["video_count"] is None


def test_raw_post_allowlist(spawn, api):
    api.authed("/queuestatus", 200, {})
    client = spawn()
    result, _ = client.call("raw_post", {"path": "/queuestatus"})
    assert "isError" not in result
    result, body = client.call("raw_post", {"path": "/admin/drop"})
    assert result["isError"] is True and "not allowed" in body["error"]


# --- wait_for_jobs ----------------------------------------------------------


def _queue(*jobs):
    return {"status": "success", "generation": 1, "queue": list(jobs), "listings": []}


def test_wait_for_jobs_returns_once_the_url_leaves_the_queue(spawn, api):
    job = {"id": "j1", "kind": "download", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "state": "running"}
    other = {"id": "j2", "kind": "download", "url": "https://x.example/v/2", "state": "queued"}
    api.on("/login", api._login)
    api.on("/queuestatus", (200, _queue(job, other)), (200, _queue(other)))
    result, body = spawn().call("wait_for_jobs", {"url": "https://youtu.be/dQw4w9WgXcQ", "poll_seconds": 1, "timeout_seconds": 10})
    assert "isError" not in result
    assert body == {"done": True, "polls": 2, "paused": []}


def test_wait_for_jobs_treats_paused_as_settled(spawn, api):
    paused = {"id": "j1", "url": "https://x.example/v/1", "state": "paused"}
    api.on("/queuestatus", (200, _queue(paused)))
    _, body = spawn().call("wait_for_jobs", {"timeout_seconds": 5})
    assert body["done"] is True and body["paused"] == [paused]


def test_wait_for_jobs_times_out(spawn, api):
    running = {"id": "j1", "url": "https://x.example/v/1", "state": "running"}
    api.on("/queuestatus", (200, _queue(running)))
    _, body = spawn().call("wait_for_jobs", {"timeout_seconds": 1, "poll_seconds": 1})
    assert body["done"] is False and body["remaining"] == [running]


def test_wait_for_jobs_polls_within_a_timeout_shorter_than_the_interval(spawn, api):
    running = {"id": "j1", "url": "https://x.example/v/1", "state": "running"}
    api.on("/queuestatus", (200, _queue(running)), (200, _queue()))
    _, body = spawn().call("wait_for_jobs", {"timeout_seconds": 1, "poll_seconds": 30})
    assert body == {"done": True, "polls": 2, "paused": []}


def test_health_check_does_not_switch_the_active_account(spawn, api):
    api.authed("/library/summary", 200, {})
    api.on("/isregallowed", (200, {"allowed": False}))
    client = spawn()
    client.call("login", {"username": "agent", "password": "pw"})  # tok-1
    client.call("health_check")  # probes and gets tok-2, but must not adopt it
    client.call("library_summary")
    assert api.calls("/library/summary")[-1]["headers"]["authorization"] == "Bearer tok-1"


def test_a_token_cached_for_another_account_is_not_reused(spawn, api, tmp_path):
    (tmp_path / "token.json").write_text(json.dumps({"token": "someone-else", "base": api.base, "username": "other"}))
    api.valid_tokens.add("someone-else")
    api.authed("/library/summary", 200, {})
    spawn().call("library_summary")
    assert api.calls("/library/summary")[0]["headers"]["authorization"] == "Bearer tok-1"
