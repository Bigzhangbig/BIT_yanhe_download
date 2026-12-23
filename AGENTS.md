# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Overview

This is a Python tool for downloading course videos from Beijing Institute of Technology's Yanhe Classroom. It supports two independent platforms selected explicitly via `--platform`: the classic site (`yanhekt.cn`, camera/screen/Bluetooth audio via signed m3u8 streams) and the new AITA system (`aita.yanhekt.cn`, teacher/screen/student tracks, HLS or MP4, plus the platform ASR transcript).

## Dependency Management

This project uses `uv` for Python dependency management, not pip.

- Install base dependencies: `uv sync`
- Install with optional subtitle generation (Whisper): `uv sync --extra whisper`
- Run any script: `uv run python <script>.py`

Requires Python >=3.14 (per `pyproject.toml`) and ffmpeg installed and available on PATH.

## Running the Application

There are two CLI entry points plus a Web GUI:

- **Unified CLI**: `uv run python main.py [courseID|--platform aita|--tracks main,vga]` — `main()` 分流：非 tty、或同时给了 `course` 与 `--tracks` 时走 `main_plain()`（stdin 文本交互；课程 ID 留空会列出“我的课程”按编号选择），否则走 `main_tui()`（Textual TUI，三阶段：选课 → 选节 → 选轨；Textual 异常自动降级 `main_plain`）。旧站下载模式三选一（摄像头 / 屏幕 / 双轨合并 `merge_to_mkv` vga_offset=-0.5）+ 蓝牙音频条件下载；AITA 轨道见 `platforms.TRACK_NAMES`（含 `transcript`）。
- **Thin redirect**: `uv run python gui.py` — 已重定向到 `main.main()`，保留兼容旧入口。
- **Web GUI**: `uv run python webui_interface.py` — starts a Flask server on `http://0.0.0.0:5001/`, auto-opens browser. Serves static files from `webui/` and templates from `templates/`.

Textual 交互层在 `tui.py`（`CourseApp` + 各 `ModalScreen`；`config_tui` 仅保留兼容性报错）。

Optional subtitle generation (after downloading videos):
- `uv run python gen_caption.py [media_path]` — uses OpenAI Whisper locally. Prompts for model selection if no path is given.

## Architecture

### Module Responsibilities

- `platforms.py` — 平台选择的单一 seam：`YANHE`/`AITA` 常量、`provider_for`（两个 provider 公开方法签名一致，`ensure_auth(courseID=None)`）、`parse_course_reference`（课程 ID/URL 解析，跨平台域名校验）、`TRACK_NAMES` + `parse_tracks`（want_* 轨道字典唯一来源）、`filter_lessons`（sub_id 课次过滤）。
- `utils.py` — 旧站 shared logic. Handles HTTP headers, Bearer auth (read/write `auth.txt`), Yanhe API communication (`cbiz.yanhekt.cn`), URL signing with MD5 timestamps, and audio URL fetching.
- `aita_client.py` — AITA 新站客户端（`AitaClient`，持久化为独立 cookie jar）。课程/学期/课次/媒体解析（媒体列表按实际响应形态兼容 dict 数组），全校课程搜索（`search_all_courses`，端点 `search-role-course-list`，按 `search_time` 日期取当日全校课堂并按 `course_id` 聚合；`search_courses` 仍是本人课程的本地过滤），ASR 转录读取（`get_lesson_transcript`，端点 `search-trans-result`，code 10002 = 未发布），CAS 登录与 cookie 校验（`ensure_auth`/`login`/`set_auth`）。
- `aita_download.py` — AITA 媒体下载：匿名 MP4/AAC 直链（206 续传、Content-Length 校验、原子发布）+ HLS via ffmpeg（stderr 信号 + 时长比对防“假完成”）、多段 concat、双视频合并 MKV（vga_offset=0）、转录 srt/txt/json 落盘（`write_transcript`）。不使用旧站签名函数。
- `auth_aita.py` — 人工 AITA 登录入口：patchright 浏览器登录、cookie 导入（LWP/Netscape/Patchright storage state）与校验；失败不覆盖有效旧 jar。
- `m3u8dl.py` — 旧站 core downloader. Downloads m3u8 streams in parallel (32 threads by default) with bounded queue, handles nested m3u8 playlists, AES key download, periodic signature refresh in a background thread, and merges `.ts` segments into `.mp4` via ffmpeg.
- `main.py` — 统一 CLI 入口。`main()` 按 `sys.stdout.isatty()` 与 `--tracks` 显式模式分流 `main_tui`（Textual）与 `main_plain`（stdin）。共享下载逻辑在 `_do_download` / `_download_one`（按 lesson 的 `provider` 分派 `aita_download.download_lesson` 或旧站 m3u8 流程）。
- `tui.py` — Textual 交互层（`CourseApp`：平台选择 → 选课方式（输入 ID / 搜索 / 我的课程）→ 课次多选 → 轨道多选，AITA 增加学生机位与转录轨）。
- `gui.py` — 5 行薄重定向，`from main import main`，保留兼容旧入口。
- `webui_interface.py` — Web GUI，Flask + 多进程 + 线程，独立于 CLI；平台字段贯穿登录/学期/搜索/课程/任务，每个排队任务携带自己的 platform/lesson/tracks。
- `gen_caption.py` — Standalone script. Extracts audio from `.mp4` with ffmpeg, transcribes with Whisper, and writes `.srt` subtitles (simplified Chinese via `zhconv`).

### Authentication Flow

旧站 (yanhe):
1. The user copies their Bearer token from Yanhe Classroom browser localStorage (`localStorage.auth`).
2. The token is saved to `auth.txt` and injected into the `Authorization` header in `utils.py`.
3. `utils.test_auth()` validates the token against the course session list API before proceeding.
4. `utils.getToken()` fetches a short-lived video token from `cbiz.yanhekt.cn/v1/auth/video/token`.
5. Every m3u8 URL and `.ts` segment URL is signed with the token and an MD5 timestamp/signature pair (`utils.add_signature_for_url()`).
6. `m3u8dl.py` spawns a background thread (`updateSignatureLoop`) to refresh the timestamp/signature every 10 seconds while downloading.

AITA 新站:
1. 会话是名为 `_token` 的 cookie（内嵌 JWT 会以 Bearer 发往 AITA API）；持久化在独立文件 `aita-cookies.lwp`（0600，原子替换），凭据域隔离——其他域的同名 `_token` 永远不会被采用。
2. 登录路径：`auth_aita.py`（浏览器登录 / cookie 导入 / `--check`）或 `AitaClient.login`（BIT-Login v4 CAS 表单，撞验证码时要求人工介入）。
3. 媒体下载本身不需要凭据；cookie 只用于发现（课程/课次/转录）类 API。

### WebUI Concurrency Model

`webui_interface.py` uses a multi-process + threading architecture:
- A Flask HTTP server handles UI requests on the main thread.
- A background `threading.Thread` consumes `task_queue`.
- Each download task is executed in a separate `multiprocessing.Process` so cancellation (`kill_task`) can terminate the worker forcefully.
- Progress updates are sent back from the child process to the parent via `multiprocessing.Queue`.

### URL Encryption

旧站 video stream URLs are not directly accessible. `utils.encryptURL()` inserts an MD5-derived path segment into the URL before requesting the m3u8 manifest. This magic string and signing scheme are hardcoded in `utils.py` based on the Yanhe frontend. AITA 媒体 URL 现取现用，无签名链。

## Packaging

Release executables are built with PyInstaller. See `README.md` for full details. Key points:
- `uv add --dev pyinstaller` to add the build tool.
- `webui_interface.py` requires `--add-data webui:webui --add-data templates:templates`.
- `gen_caption.py` may hit recursion depth during PyInstaller analysis; fix by adding `import sys; sys.setrecursionlimit(sys.getrecursionlimit() * 5)` to the generated `.spec` file.
- PyInstaller hook files in `hooks/` (`hook-whisper.py`, `hook-zhconv.py`) may need to be copied to PyInstaller's hooks directory.

## Important Notes

- Course IDs differ per platform: 旧站是 `yanhekt.cn/course/XXXXX` 的 5 位数字（播放页的 6 位是 session ID，不要混用）；AITA 是 6 位数字（如 README 示例 106238）。两个平台的完整 URL 都可以直接粘贴，`platforms.parse_course_reference` 会校验域名与平台匹配。
- AITA 的 `sub_status`、媒体列表形态、转录发布节奏都以实际响应为准；转录与录播是两条独立异步管线（未发布时 `search-trans-result` 返回 code 10002）。
- Proxies/VPN must be disabled or requests will fail with `check_hostname requires server_hostname`；ffmpeg 子进程会剥离代理环境变量。
- Downloaded files: 旧站 `output/<course_name>-video|-screen|-merged|-audio/`；AITA `output/<name>-<course_id>-<hash>/<lesson>-<sub_id>-<hash>/`（含 `*.source.json` 校验记录与 `transcript.srt/.txt/.json`）。
- `auth.txt` stores the old-site Bearer token in plaintext; `aita-cookies.lwp` stores the AITA session cookies (0600). Both are created automatically and reused until they expire.
- Windows 对 AITA 下载的子进程取消清理尚无与 POSIX 同等的保证（见 README）。
