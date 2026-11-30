# yt-diff MCP Server: AI Agent Onboarding Guide

Welcome to the `yt-diff` MCP Server! This guide will help you understand how to use the available tools to interact with the `yt-diff` video archiving system. 

## Overview

The `yt-diff` system allows users to track, download, and manage video playlists from various supported platforms (like YouTube, Iwara, X/Twitter). The MCP server exposes a JSON-RPC interface over standard input/output, enabling AI agents like you to perform operations on the backend without manually sending HTTP requests.

## Authentication

You do not need to log in. The server reads `YT_DIFF_USERNAME` and `YT_DIFF_PASSWORD` from its own environment, logs in on first use, and logs in again by itself when the token expires. Never ask the user for a password.

- **`health_check`**: verify that yt-diff is reachable and the configured credentials work. Run it first if anything fails.
- If a tool returns `isError: true` with a message about `YT_DIFF_USERNAME`/`YT_DIFF_PASSWORD` or a failed login, the server is misconfigured. Report that and stop; retrying will not help.
- `check_sign_up_allowed`, `sign_up` and `login` exist only for setting up an account by hand.

## Reading results

Every result is JSON text. API calls come back as `{"status_code": ..., "body": ...}`. When `isError` is true the call failed: read `status_code` and `body.message` (or `error`) and decide whether to retry, fix the arguments, or report. A `409` on `download` means the video is paused in the queue; resume it with `job_action` instead of downloading again.

## Core Workflows

### 1. Adding and Monitoring Content

When the user asks you to track a new playlist or video:
- Use **`add_playlist`** to submit a playlist, channel, or profile URL.
- Use **`add_video`** or **`add_videos`** for individual video URLs. 
- Use **`set_playlist_monitoring`** to change how a playlist is monitored (e.g., `Start`, `Full`).

### 2. Searching and Retrieving Data

To explore the database:
- Use **`search_playlists`** to list tracked playlists.
- Use **`get_playlist`** to fetch metadata and the total video count for a specific playlist. Use `playlist_url="None"` to inspect standalone videos.
- Use **`search_videos`** to browse videos inside a specific playlist.
- Use **`list_individual_videos`** to browse standalone videos that are not part of any tracked playlist.

### 3. Downloads and the Queue

Indexing and downloading are separate steps:
1. **`add_video`** / **`add_videos`** index the URL (metadata only).
2. **`download`** queues the files. It returns as soon as they are queued.
3. **`wait_for_jobs`** with the same URLs blocks until they leave the queue (default 60 s, max 600 s). If it returns `done: false`, call it again or check **`queue_status`**.

To manage the queue, read job ids from **`queue_status`** and use **`job_action`** (`pause`, `resume`, `cancel`, `move-up`, `move-down`, `move-top`, `move-bottom`, or `pause-all` / `resume-all` with no id). **`cancel`** stops a job by URL instead. **`sync_extras`** fetches missing subtitles or thumbnails for a downloaded video, and **`get_file_link`** returns a signed URL to a downloaded file.

Use **`reindex_all`** to force a metadata refresh across tracked playlists.

### Browsing Standalone Videos

Standalone videos are split into Unlisted views: `inbox`, `bot`, `clips` and `archive`. **`library_summary`** counts each; **`list_individual_videos`** with `view` and `filter` pages through one; **`library_facets`** lists the sites, years and channels to filter by; **`locate_video`** says where a video opens. Channels the filing job grouped automatically show in **`search_playlists`** with `origin: "auto"`, and **`monitor_channel`** starts watching one.

### 4. Database Maintenance

If the user wants to clean up data:
- Use **`deduplicate`** to scan for duplicate video or playlist records (usually caused by URL fragmentation). It defaults to `dry_run=True`. You can target `unlisted`, `playlists`, or `both`.
- Use **`delete_videos`** to remove videos from a playlist sublist, optionally cleaning up downloaded files from disk (`cleanup=True`) and hard-deleting the metadata (`delete_videos_in_db=True`).
- Use **`delete_playlist`** to remove a tracked playlist, optionally deleting all associated videos and files.

## Best Practices

1. **URL Normalization**: The backend strictly canonicalizes URLs (e.g., stripping tracking parameters, converting `youtu.be` to `youtube.com/watch?v=`). The URLs you submit will be cleaned before insertion.
2. **Dry Runs First**: Always run destructive operations like `deduplicate` with `dry_run=True` first, summarize the proposed changes to the user, and then proceed with `dry_run=False` only after explicit confirmation.
3. **Authentication Is Automatic**: Never ask for credentials. A login failure is a configuration problem for whoever runs the server.
4. **Use `get_playlist` for Validation**: To verify if a playlist exists and has videos, `get_playlist` is your best tool.
5. **Check `isError`**: Never treat a failed call's body as data.
