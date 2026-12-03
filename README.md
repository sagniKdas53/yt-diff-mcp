# yt-diff MCP Server

A small stdio [Model Context Protocol](https://modelcontextprotocol.io/) server for controlling a [`yt-diff`](https://github.com/sagniKdas53/yt-diff) deployment through its HTTP API.

It is intentionally dependency-free at runtime: it speaks MCP JSON-RPC over stdio directly and uses Python's standard library for HTTP requests.

## Tools

Every tool returns its result as JSON text. When the API answers with an error status, or the server cannot be reached, the result has `isError: true` and carries the HTTP status and the server's message, so an agent running unattended sees the failure instead of reading it as data. Each tool also carries `readOnlyHint`, `destructiveHint` and `idempotentHint` annotations for clients that gate tools by risk.

### Content Discovery & Search

| Tool | Description |
| --- | --- |
| `health_check` | Check API reachability and that the configured credentials log in, without exposing either. |
| `search_playlists` | Search/list playlists via `/getplay`. `kind: "channel"` lists channels; `origin: "auto"` lists only the channels the filing job created. |
| `search_videos` | Search/list videos in a playlist via `/getsub`. Standalone videos live under `playlist_url: "None"`. Takes `view` and `filter`. |
| `list_individual_videos` | `/getsub` on the `None` playlist, with an optional Unlisted `view` (`inbox`, `bot`, `clips`, `archive`) and `filter`; returns `newest_item`. |
| `get_playlist` | A playlist's metadata row and its total video count in one call. |
| `library_summary` | Count the standalone videos in each Unlisted view. |
| `library_facets` | Count the filter options (sites, years, channels, lengths) under a view and filter. |
| `locate_video` | Find which playlist a video opens in, and its page in that list. |
| `get_file_link` | Mint a short-lived signed URL for one downloaded file. |

`filter` takes `saved`, `site`, `year`, `month` (needs `year`), `channel`, `length` (`clip`, `short`, `medium`, `long`, `unknown`) and `date_field` (`added` or `uploaded`).

### Adding Content

| Tool | Description |
| --- | --- |
| `add_playlist` | Index a playlist, channel, or profile URL via `/list`. |
| `add_video` | Index one video URL. URLs are normalized first (see Notes). |
| `add_videos` | Index several video URLs in one listing request. |

Indexing only records metadata. Call `download` to fetch files.

### Downloads and the queue

| Tool | Description |
| --- | --- |
| `download` | Queue downloads for one or more indexed video URLs via `/download`. |
| `queue_status` | The download and listing queues: each job's `id`, `url`, `state` (`queued`, `running`, `paused`), position and progress. |
| `wait_for_jobs` | Wait until the given URLs (or every job) have left the queues, or `timeout_seconds` pass (default 60, max 600). Paused jobs count as settled and are reported back. |
| `job_action` | `pause`, `resume`, `cancel`, `move-up`, `move-down`, `move-top` or `move-bottom` one job by its `id`; `pause-all` and `resume-all` take no id. |
| `cancel` | Stop a download by video URL (`kind: "download"`) or a listing by playlist URL (`kind: "list"`). |
| `sync_extras` | Fetch only the sidecars (subtitles, thumbnail, metadata) a previous download missed. |
| `keep_file` | Make a video's bot downloads permanent. |

### Managing Content

| Tool | Description |
| --- | --- |
| `set_playlist_monitoring` | Update a playlist's monitoring mode (`Start`, `End`, `Full`, `N/A`) via `/watch`. |
| `monitor_channel` | Start monitoring a channel the filing job created (an `auto:` key). |
| `delete_playlist` | Delete a playlist entry via `/delplay`. Flags control whether mappings, DB records, and disk files are removed. |
| `delete_videos` | Remove video entries from a playlist via `/delsub`. Accepts `mapping_ids` (preferred) or `video_urls`. |

### Maintenance

| Tool | Description |
| --- | --- |
| `reindex_all` | Trigger `/reindexall` to refresh metadata from yt-dlp. |
| `deduplicate` | Find videos and playlists stored under several URLs and optionally merge them. **Defaults to `dry_run: true`.** Accepts `site_filter` (e.g. `"iwara.tv"`) and `target` (`both`, `unlisted`, `playlists`). |
| `raw_post` | Advanced allow-listed POST escape hatch; the allowed paths are listed in the tool's schema. |

### Accounts

`check_sign_up_allowed`, `sign_up` and `login` exist for setting up an account. With `YT_DIFF_USERNAME` and `YT_DIFF_PASSWORD` set, none of them is needed: the server logs in by itself. `login` never returns the token.

## Configuration

Set these environment variables in your MCP client config:

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `YT_DIFF_BASE` | No | `http://localhost:8888/ytdiff` | yt-diff API base URL including the URL prefix. |
| `YT_DIFF_USERNAME` | Yes | empty | yt-diff username. |
| `YT_DIFF_PASSWORD` | Yes | empty | yt-diff password. |
| `YT_DIFF_TOKEN_CACHE` | No | `~/.cache/yt-diff-mcp/token.json` | Token cache path. |
| `YT_DIFF_TIMEOUT` | No | `90` | HTTP timeout in seconds. |
| `YT_DIFF_RETRY_WAIT` | No | `15` | Longest `Retry-After` (seconds) a rate-limited call waits out by itself before returning the 429. |

> Do not commit real credentials. Use environment variables or your MCP client's secret manager.

## Running headless

The server is meant to run under an agent with nobody watching (Hermes, duet, a scheduled job):

- **Transport**: standard MCP stdio, one JSON-RPC message per line (protocol versions `2025-06-18`, `2025-03-26` and `2024-11-05`). A client that still sends `Content-Length` headers is answered the same way. Batches are accepted. Nothing but protocol messages is written to stdout; logs go to stderr.
- **Auth**: credentials come from the environment only. The server logs in on first use, keeps the token in memory, caches it to `YT_DIFF_TOKEN_CACHE` when that path is writable (mode 600), and logs in again by itself after a `401`. It never prompts. Missing or wrong credentials come back as a tool error that says so.
- **Failures**: an error status, a refused connection or a bad argument is a tool result with `isError: true`, never a hang or a crash. A `429` with a short `Retry-After` is waited out once.
- **Waiting**: `download` returns as soon as the job is queued. Call `wait_for_jobs` with the same URLs to block until they finish, instead of a polling loop.

## Install from a local checkout

```bash
git clone https://github.com/YOUR_USERNAME/yt-diff-mcp.git
cd yt-diff-mcp
python3 -m pip install .
```

Then run:

```bash
yt-diff-mcp
```

## MCP client config examples

### Hermes Agent

```yaml
mcp_servers:
  yt_diff:
    command: "yt-diff-mcp"
    timeout: 120
    connect_timeout: 30
    env:
      YT_DIFF_BASE: "http://192.168.0.110:8888/ytdiff"
      YT_DIFF_USERNAME: "your_username"
      YT_DIFF_PASSWORD: "your_password"
```

If you do not install the package, run directly from the repo:

```yaml
mcp_servers:
  yt_diff:
    command: "python3"
    args: ["/path/to/yt-diff-mcp/src/yt_diff_mcp/server.py"]
    timeout: 120
    connect_timeout: 30
    env:
      YT_DIFF_BASE: "http://192.168.0.110:8888/ytdiff"
      YT_DIFF_USERNAME: "your_username"
      YT_DIFF_PASSWORD: "your_password"
```

### Claude Desktop-style config

```json
{
  "mcpServers": {
    "yt_diff": {
      "command": "yt-diff-mcp",
      "env": {
        "YT_DIFF_BASE": "http://192.168.0.110:8888/ytdiff",
        "YT_DIFF_USERNAME": "your_username",
        "YT_DIFF_PASSWORD": "your_password"
      }
    }
  }
}
```

## yt-diff data model

yt-diff has two related lists:

1. **Playlists list** — top-level entries created by listing playlist/profile/channel URLs.
2. **Sub list** — videos mapped inside a specific playlist. To fetch videos for a playlist, call `/getsub` with the playlist URL in the `url` field.

Standalone single-video URLs do not belong to a real playlist. yt-diff places them in a system playlist named `None`. To verify or browse individually added videos, use `list_individual_videos`, or call `search_videos` with `playlist_url: "None"`. When listing individual videos without a query, the newest standalone item should appear at the end of the returned rows.

## Quick protocol smoke test

```bash
python3 tests/smoke_protocol.py
```

This starts the server, sends `initialize` and `tools/list`, and verifies that tools are returned. It does not require a live yt-diff instance unless you pass `--health`.

## Tests

```bash
python3 -m pytest
```

The suite runs the real server as a child process against a stub yt-diff API on localhost, covering framing, auth, error results and each tool's payload. It needs only pytest.

## Notes

- `/list` requires `urlList` to be an array; this server handles that for `add_video` and `add_videos`.
- `raw_post` is restricted to known yt-diff API paths; it is not an arbitrary HTTP client.
- All video URLs submitted through `add_video`, `add_videos`, and `download` are normalized client-side before sending to the API:
  - YouTube video IDs are extracted from any URL form: `youtu.be/{id}`, `m.youtube.com/watch?v={id}`, `watch?v={id}&list=...&start_radio=1`, `shorts/{id}`, etc. All resolve to `https://www.youtube.com/watch?v={id}`.
  - iwara.tv title slugs are stripped: `/video/{id}/{slug}` → `/video/{id}`.
  - Tracking/noise parameters (`utm_*`, `fbclid`, `gclid`, `si`, `pp`) are removed from all URLs.
  - Protocol is forced to `https://`.
  - The yt-diff backend applies the same normalization independently — this is defense-in-depth.
- `deduplicate` should be run with `dry_run: true` first to preview changes. Once satisfied, re-run with `dry_run: false` to merge. Use `site_filter` to limit the scan to one site.
