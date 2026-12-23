"""AITA media downloads. Media URLs are used as supplied by AITA, without old-site signing."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import urljoin, urlsplit

import requests


class AitaDownloadError(RuntimeError):
    """A media source or local output could not be verified."""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def _source_id(url: str) -> str:
    return _digest(url.encode("utf-8"))


def _verified_record(path: Path) -> dict:
    meta = Path(str(path) + ".source.json")
    try:
        record = json.loads(meta.read_text())
    except (OSError, ValueError):
        raise AitaDownloadError(f"{path.name} 已存在但没有来源校验记录") from None
    if (not isinstance(record, dict) or record.get("size") != path.stat().st_size
            or record.get("sha256") != _file_digest(path)):
        raise AitaDownloadError(f"{path.name} 已有文件损坏，校验失败")
    return record


def _write_record(path: Path, **fields) -> None:
    meta = Path(str(path) + ".source.json")
    temporary = Path(str(meta) + ".part")
    temporary.write_text(json.dumps({"size": path.stat().st_size, "sha256": _file_digest(path), **fields}))
    os.replace(temporary, meta)


def _safe_name(value: object) -> str:
    text = re.sub(r"[\x00-\x1f/\\:*?\"<>|]+", "_", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip(" ._")
    return text[:80] or "unnamed"


def _clean_env() -> dict:
    """Drop proxy variables so ffmpeg/requests reach the signed media hosts directly."""
    return {key: value for key, value in os.environ.items()
            if key.lower() not in ("http_proxy", "https_proxy", "all_proxy", "ftp_proxy")}


def _ffmpeg_header_args(extra_headers: dict | None) -> list[str]:
    """Translate HTTP headers into ffmpeg -headers input options."""
    if not extra_headers:
        return []
    text = "".join(f"{name}: {value}\r\n" for name, value in extra_headers.items())
    return ["-headers", text]


def _run_ffmpeg(args: list[str], *, label: str, timeout: int = 3600) -> None:
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=timeout,
                       env=_clean_env())
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        # ffmpeg diagnostic text may contain signed media URLs or cookies.
        raise AitaDownloadError(f"{label}失败或播放地址暂不可用；请稍后重试") from None


def _run_hls(args: list[str], *, duration, progress_callback) -> None:
    # ffmpeg may skip a failed VOD segment and still exit 0. On some builds a
    # segment 404 is logged only at warning level. Keep diagnostics private:
    # they can contain signed media URLs.
    with tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
                                        "-progress", "pipe:1", *args], stdout=subprocess.PIPE,
                                       stderr=errors, env=_clean_env(), text=True)
        except OSError:
            raise AitaDownloadError("HLS 下载无法启动 ffmpeg") from None
        watchdog_fired = threading.Event()
        def stop():
            watchdog_fired.set()
            process.kill()
        watchdog = threading.Timer(7200, stop)
        watchdog.daemon = True
        watchdog.start()
        try:
            for line in process.stdout:
                if line.startswith("out_time_us=") and progress_callback:
                    try:
                        seconds = int(line.split("=", 1)[1]) / 1_000_000
                        fraction = min(0.99, seconds / float(duration)) if duration and float(duration) > 0 else 0
                        progress_callback(fraction, 1, 0)
                    except (ValueError, OverflowError):
                        pass
            try:
                code = process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # stdout closed but ffmpeg will not exit; treat it as a failed run.
                raise AitaDownloadError("HLS 下载未在期限内结束；请稍后重试") from None
            errors.seek(0)
            media_error = any(b"http error" in line.lower() or b"failed to open" in line.lower()
                              or b"server returned" in line.lower()
                              for line in errors)
            if watchdog_fired.is_set() or code != 0 or media_error:
                raise AitaDownloadError("HLS 片段下载失败或播放地址暂不可用；请稍后重试")
        except BaseException:
            if process.poll() is None:
                process.kill()
                process.wait()
            raise
        finally:
            watchdog.cancel()
            process.stdout.close()


def _check_hls_duration(path: Path, probed: dict, duration) -> None:
    """A stream-copied HLS with dropped segments can exit 0 with short output.

    Cross-check the probed duration against the lesson metadata when available;
    10% slack absorbs container/first-frame rounding.
    """
    try:
        expected = float(duration) if duration else 0.0
    except (TypeError, ValueError):
        return
    if expected <= 0:
        return
    try:
        actual = float(probed.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        raise AitaDownloadError(f"{path.name} 时长校验失败") from None
    if 0 < actual < expected * 0.9:
        raise AitaDownloadError(
            f"{path.name} 时长 {actual:.1f}s 明显短于课次元数据 {expected:.1f}s，疑似 HLS 分片缺失")


def _probe(path: Path, kind: str) -> dict:
    try:
        result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                                 "-of", "json", str(path)], capture_output=True, check=True, timeout=20)
        data = json.loads(result.stdout)
        streams = [s.get("codec_type") for s in data.get("streams", [])]
        duration = float(data.get("format", {}).get("duration", 0))
        if path.stat().st_size == 0 or duration <= 0 or kind not in streams:
            raise ValueError("missing stream")
        return data
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise AitaDownloadError(f"{path.name} 媒体校验失败或缺少{kind}轨道") from None


def download_file(url, destination, progress_callback=None, extra_headers=None, identity=None) -> str:
    """Download one HTTP media object, resuming a matching partial and atomically publishing it.

    identity pins the resume/source record to a stable URL (the unsigned media
    URL) even when url carries a per-request play signature.
    """
    destination = Path(destination)
    if urlsplit(url).scheme not in ("http", "https"):
        raise AitaDownloadError("媒体 URL 必须是 HTTP(S) 地址")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = _source_id(identity or url)
    if destination.exists():
        record = _verified_record(destination)
        if record.get("url_sha256") != source:
            raise AitaDownloadError(f"{destination.name} 已属于不同来源 URL")
        return str(destination)

    part = Path(str(destination) + ".part")
    part_source = Path(str(part) + ".source")
    if part.exists():
        if not part_source.exists() or part_source.read_text() != source:
            raise AitaDownloadError(f"{destination.name} 的续传文件属于不同来源 URL")
    else:
        part_source.write_text(source)

    with requests.Session() as session:
        session.trust_env = False  # no .netrc credentials, proxy or ambient auth
        failures = 0
        for _round in range(1024):
            offset = part.stat().st_size if part.exists() else 0
            headers = dict(extra_headers or {})
            if offset:
                headers["Range"] = f"bytes={offset}-"
            try:
                with session.get(url, headers=headers, stream=True, timeout=(10, 30)) as response:
                    response.raise_for_status()
                    if response.status_code not in (200, 206):
                        raise AitaDownloadError("媒体服务器返回意外状态")
                    mime = response.headers.get("Content-Type", "").lower()
                    if "html" in mime or "json" in mime:
                        raise AitaDownloadError("媒体地址返回网页或 API 错误，而非媒体")
                    if response.status_code == 206:
                        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                        if not match or int(match[1]) != offset or int(match[2]) < offset or int(match[3]) <= int(match[2]):
                            raise AitaDownloadError("续传 Content-Range 错位")
                        expected = int(match[3])
                        advertised = int(match[2]) - int(match[1]) + 1
                    else:
                        # A server may ignore Range. Starting afresh prevents duplicated bytes.
                        offset = 0
                        advertised = response.headers.get("Content-Length")
                        if advertised is None:
                            raise AitaDownloadError("媒体响应缺少 Content-Length，无法校验完整长度")
                        expected = int(advertised)
                    written = 0
                    first = b""
                    with part.open("ab" if offset else "wb") as stream:
                        for block in response.iter_content(256 * 1024):
                            if not block:
                                continue
                            if not first:
                                first = block[:256].lstrip().lower()
                                if first.startswith((b"<!doctype html", b"<html", b"{\"error\"")):
                                    raise AitaDownloadError("媒体地址返回网页或 API 错误，而非媒体")
                            stream.write(block)
                            written += len(block)
                            if progress_callback:
                                progress_callback(offset + written, expected or 0, 0)
                    if advertised is not None and written != int(advertised):
                        raise AitaDownloadError("媒体响应截断")
                    if expected is not None and part.stat().st_size < expected and response.status_code == 206:
                        continue
                    if expected is not None and part.stat().st_size != expected:
                        raise AitaDownloadError("媒体文件长度校验失败")
                    if part.stat().st_size == 0:
                        raise AitaDownloadError("媒体文件为空")
                    os.replace(part, destination)
                    _write_record(destination, url_sha256=source)
                    part_source.unlink(missing_ok=True)
                    return str(destination)
            except AitaDownloadError:
                raise
            except (requests.RequestException, OSError, ValueError):
                failures += 1
                if failures == 3:
                    raise AitaDownloadError("媒体下载失败或响应截断；续传文件已保留") from None
    raise AitaDownloadError("媒体服务器分段过多，下载未完成；续传文件已保留")


def _is_hls(url: str, extra_headers=None, session=None) -> bool:
    if urlsplit(url).scheme not in ("http", "https"):
        raise AitaDownloadError("媒体 URL 必须是 HTTP(S) 地址")
    own_session = session is None
    if own_session:
        session = requests.Session()
        session.trust_env = False
    try:
        # 响应在返回前关闭：边缘限制同一媒体 URL 的并发连接，
        # 探测连接未关就发下一个请求会被 403。
        with session.get(url, headers={"Range": "bytes=0-511", **(extra_headers or {})},
                         stream=True, timeout=(10, 30)) as response:
            if response.status_code not in (200, 206):
                raise AitaDownloadError(f"媒体播放地址暂不可用（HTTP {response.status_code}）")
            prefix = bytearray()
            for chunk in response.iter_content(512):
                prefix.extend(chunk)
                if len(prefix) >= 512:
                    break
            first = bytes(prefix).lstrip()
            if first.lower().startswith((b"<html", b"<!doctype html")):
                raise AitaDownloadError("媒体地址返回网页，而非媒体")
            return first.startswith(b"#EXTM3U")
    except requests.RequestException:
        raise AitaDownloadError("媒体地址探测失败；请稍后重试") from None
    finally:
        if own_session:
            session.close()


def _signed_hls_playlist(url: str, headers: dict) -> list[str]:
    """Fetch a VOD playlist and return absolute, still-unsigned segment URLs."""
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.get(url, headers=headers, timeout=(10, 30))
        except requests.RequestException:
            raise AitaDownloadError("播放清单获取失败；请稍后重试") from None
    if response.status_code != 200:
        raise AitaDownloadError(f"播放清单获取失败（HTTP {response.status_code}）")
    text = response.text
    if "#EXT-X-KEY" in text:
        raise AitaDownloadError("该 HLS 是加密流，暂不支持下载")
    segments = [line.strip() for line in text.splitlines()
                if line.strip() and not line.startswith("#")]
    if not segments:
        raise AitaDownloadError("播放清单没有可用分片")
    return [urljoin(url, segment) for segment in segments]


def _download_signed_hls(url: str, headers: dict, sign, destination: Path, kind: str,
                         progress_callback=None) -> list[Path]:
    """Download a signed VOD playlist segment by segment.

    Segment URLs inside a playlist are relative, so the play signature must be
    minted per segment request — the same way the web player's XHR interceptor
    does — and ffmpeg cannot do that. Each segment is a verified download_file
    part; concat happens later through _join.
    """
    segment_urls = _signed_hls_playlist(url, headers)
    segment_dir = destination.parent / (destination.name + ".hls")
    segment_dir.mkdir(parents=True, exist_ok=True)
    total = len(segment_urls)
    parts = []
    for index, segment in enumerate(segment_urls):
        signed_segment, segment_headers = sign(segment)
        target = segment_dir / f"seg-{index + 1:04d}.ts"
        done = index

        def segment_progress(current, length, _state, _done=done):
            if progress_callback and length:
                progress_callback((_done + current / length) / total, total, 0)

        parts.append(Path(download_file(signed_segment, target, segment_progress,
                                        extra_headers=segment_headers, identity=segment)))
    return parts


def _media_segment(url: str, destination: Path, kind: str, progress_callback=None,
                   duration=None, sign=None) -> Path:
    if sign:
        signed_url, extra_headers = sign(url)
    else:
        signed_url, extra_headers = url, None
    # 探测与下载必须串行且连接不重叠：边缘限制同一媒体 URL 的并发连接，
    # 重叠即 403。共用一个会话，探测的响应在 _is_hls 返回前关闭。
    shared = requests.Session()
    shared.trust_env = False
    if destination.exists():
        if kind == "audio" and not Path(str(destination) + ".source.json").exists():
            source = Path(str(destination) + ".source")
            # The old AAC remux path published its source record but omitted the
            # final record. Only identical, verified bytes can be adopted.
            if not source.is_file():
                raise AitaDownloadError(f"{destination.name} 已存在但缺少可验证的来源文件")
            download_file(signed_url, source, extra_headers=extra_headers, identity=url)
            _probe(destination, "audio")
            if source.stat().st_size != destination.stat().st_size or _file_digest(source) != _file_digest(destination):
                raise AitaDownloadError(f"{destination.name} 与已验证来源内容不同，无法补记校验记录")
            _write_record(destination, url_sha256=_source_id(url), inputs=[_file_digest(source)])
        download_file(signed_url, destination, extra_headers=extra_headers, identity=url)
        _probe(destination, kind)
        return destination
    try:
        is_hls = _is_hls(signed_url, extra_headers, session=shared)
    finally:
        # 探测连接必须先释放，下载（另一个会话）才能通过边缘的并发限制
        shared.close()
    if is_hls:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if sign:
            parts = _download_signed_hls(signed_url, extra_headers, sign, destination, kind, progress_callback)
            joined = _join(parts, destination, kind)
            if not destination.exists():
                # 单分片 HLS 时 _join 直接返回该分片，os.replace 会把它移走；
                # 必须在移动前取来源哈希，否则 _verified_record 找不到分片文件。
                inputs = [_verified_record(part)["sha256"] for part in parts]
                os.replace(joined, destination)
                _write_record(destination, url_sha256=_source_id(url), inputs=inputs, kind=kind)
            _check_hls_duration(destination, _probe(destination, kind), duration)
            shutil.rmtree(destination.parent / (destination.name + ".hls"), ignore_errors=True)
        else:
            temp = Path(str(destination) + (".part.mp4" if kind == "video" else ".part.aac"))
            maps = ["-map", "0:v:0", "-map", "0:a:0?"] if kind == "video" else ["-map", "0:a:0", "-f", "adts"]
            _run_hls(["-rw_timeout", "10000000", "-f", "hls", "-i", url, *maps,
                      "-c", "copy", str(temp)], duration=duration, progress_callback=progress_callback)
            _check_hls_duration(temp, _probe(temp, kind), duration)
            os.replace(temp, destination)
        _write_record(destination, url_sha256=_source_id(url))
    else:
        if kind == "audio":
            source = Path(str(destination) + ".source")
            download_file(signed_url, source, progress_callback=progress_callback,
                          extra_headers=extra_headers, identity=url)
            _probe(source, kind)
            _extract_audio(source, destination, url_sha256=_source_id(url))
        else:
            download_file(signed_url, destination, progress_callback=progress_callback,
                          extra_headers=extra_headers, identity=url)
            _probe(destination, kind)
    return destination


def _join(parts: list[Path], output: Path, kind: str) -> Path:
    if len(parts) == 1:
        return parts[0]
    inputs = [_verified_record(part)["sha256"] for part in parts]
    if output.exists():
        record = _verified_record(output)
        if record.get("inputs") != inputs or record.get("kind") != kind:
            raise AitaDownloadError(f"{output.name} 已有合成文件与当前分段来源不符")
        _probe(output, kind)
        return output
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".ffconcat", dir=output.parent, delete=False) as manifest:
        manifest_path = Path(manifest.name)
        for part in parts:
            manifest.write("file '" + str(part.absolute()).replace("'", "'\\''") + "'\n")
    temp = Path(str(output) + (".part.aac" if kind == "audio" else ".part.mp4"))
    try:
        format_args = ["-f", "adts"] if kind == "audio" else []
        _run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(manifest_path), "-c", "copy", *format_args, str(temp)], label="多段合并", timeout=3600)
        _probe(temp, kind)
        os.replace(temp, output)
        _write_record(output, inputs=inputs, kind=kind)
    finally:
        manifest_path.unlink(missing_ok=True)
    return output


def _extract_audio(source: Path, destination: Path, *, url_sha256=None) -> Path:
    inputs = [_verified_record(source)["sha256"]]
    if destination.exists():
        record = _verified_record(destination)
        if record.get("inputs") != inputs or (url_sha256 and record.get("url_sha256") != url_sha256):
            raise AitaDownloadError(f"{destination.name} 已有音频文件与当前来源不符")
        _probe(destination, "audio")
        return destination
    temp = Path(str(destination) + ".part.aac")
    _run_ffmpeg(["-i", str(source), "-map", "0:a:0", "-c:a", "copy", str(temp)], label="内嵌音频提取")
    _probe(temp, "audio")
    os.replace(temp, destination)
    fields = {"inputs": inputs}
    if url_sha256:
        fields["url_sha256"] = url_sha256
    _write_record(destination, **fields)
    return destination


def _clock(seconds) -> str:
    """Seconds → SRT clock HH:MM:SS,mmm."""
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def transcript_srt(segments: list[dict]) -> str:
    """Render transcript segments as standard SRT; empty-text and untimed rows are skipped."""
    blocks = []
    index = 0
    for segment in segments:
        text = str(segment.get("text") or "").strip()
        begin = segment.get("begin")
        if not text or begin is None:
            continue
        index += 1
        end = segment.get("end")
        end = begin if end is None else max(begin, end)
        blocks.append(f"{index}\n{_clock(begin)} --> {_clock(end)}\n{text}")
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def transcript_txt(segments: list[dict]) -> str:
    lines = [str(segment.get("text") or "").strip() for segment in segments]
    kept = [line for line in lines if line]
    return "\n".join(kept) + ("\n" if kept else "")


def transcript_json(sub_id, segments: list[dict]) -> str:
    payload = {"source": "search-trans-result", "sub_id": str(sub_id), "segments": segments}
    return json.dumps(payload, ensure_ascii=False, indent=1) + "\n"


def write_transcript(directory: Path, sub_id, segments: list[dict]) -> list[str]:
    """Write srt/txt/json views of one transcript; returns the three file paths."""
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        "transcript.srt": transcript_srt(segments),
        "transcript.txt": transcript_txt(segments),
        "transcript.json": transcript_json(sub_id, segments),
    }
    for name, content in files.items():
        (directory / name).write_text(content, encoding="utf-8")
    return [str(directory / name) for name in files]


def download_lesson(lesson, name, tracks, *, output_root="output", progress_callback=None, client=None) -> list[str]:
    """Fetch current lesson media, download selected tracks, and publish verified outputs.

    tracks additionally supports want_transcript: the platform ASR transcript
    (search-trans-result) is saved as transcript.srt/.txt/.json next to the media.
    """
    if client is None:
        from aita_client import AitaClient
        client = AitaClient()
    course_id = lesson.get("course_id")
    sub_id = lesson.get("id")
    if not course_id or not sub_id:
        raise AitaDownloadError("课次缺少 course_id 或 id")
    selected = {key: bool(tracks.get("want_" + key)) for key in ("main", "vga", "student")}
    bluetooth = bool(tracks.get("want_bluetooth"))
    main_audio = bool(tracks.get("want_main_audio"))
    vga_audio = bool(tracks.get("want_vga_audio"))
    want_transcript = bool(tracks.get("want_transcript"))
    want_media = any(selected.values()) or bluetooth or main_audio or vga_audio
    if not want_media and not want_transcript:
        raise AitaDownloadError("没有选中视频、音频或转录轨道")
    labels = {"main": "摄像头", "vga": "屏幕", "student": "学生", "audio": "蓝牙音频"}
    # Play-auth signing is client-provided so plain test doubles keep working.
    sign = client.signed_media if hasattr(client, "signed_media") else None
    media = None
    fallbacks = {}
    needed = []
    double_video = False
    if want_media:
        if hasattr(client, "get_lesson_media_with_fallbacks"):
            media, fallbacks = client.get_lesson_media_with_fallbacks(course_id, sub_id)
        else:
            media = client.get_lesson_media(course_id, sub_id)
        double_video = selected["main"] and selected["vga"]
        needed = [key for key, wanted in selected.items() if wanted]
        if bluetooth:
            needed.append("audio")
        if main_audio and not double_video:
            needed.append("main")
        if vga_audio and not double_video:
            needed.append("vga")
        for key in dict.fromkeys(needed):
            if not media.get(key) and not fallbacks.get(key):
                raise AitaDownloadError(f"所选{labels[key]}轨道在该课次没有可下载媒体")
    root = (Path(output_root) / f"{_safe_name(name)}-{_safe_name(course_id)}-{_source_id(str(course_id))[:8]}"
            / f"{_safe_name(lesson.get('title') or '课次')}-{_safe_name(sub_id)}-{_source_id(str(sub_id))[:8]}")
    root.mkdir(parents=True, exist_ok=True)
    total = sum(len(media.get(key) or fallbacks.get(key) or []) for key in dict.fromkeys(needed)) + 1 + (1 if want_transcript else 0)
    done = 0
    def progress(state=0):
        if progress_callback:
            progress_callback(done, total, state)
    outputs = []
    if want_transcript:
        # Fail fast: transcripts publish on their own schedule, and a missing one
        # should not surface only after gigabytes of media have been fetched.
        segments = client.get_lesson_transcript(sub_id)
        if not segments:
            raise AitaDownloadError("该课次的平台转录尚未发布；转录与录播是两条独立管线，请稍后重试")
        outputs.extend(write_transcript(root, sub_id, segments))
        done += 1
        progress()
    paths = {}
    def order(item):
        value = item.get("start_time")
        if isinstance(value, (int, float)):
            return (0, float(value))
        if value is None:
            return (2, "")
        try:
            return (0, float(value))
        except (TypeError, ValueError):
            pass
        return (1, str(value))
    for key in dict.fromkeys(needed):
        kind = "audio" if key == "audio" else "video"
        suffix = ".aac" if key == "audio" else ".mp4"
        attempts = [entries for entries in (media.get(key), fallbacks.get(key)) if entries]
        if not attempts:
            raise AitaDownloadError(f"所选{labels[key]}轨道在该课次没有可下载媒体")
        done_at_start = done
        last_error = None
        for attempt_index, entries in enumerate(attempts):
            if attempt_index:
                # 首选直链失败（如 frim_files MP4 404），回退同机位 HLS：
                # 重置本课次进度计数并清理失败尝试留下的分段/合并残留，避免来源校验冲突。
                done = done_at_start
                for pattern in (f"{key}-[0-9][0-9][0-9]*", f"{key}-all*"):
                    for stale in root.glob(pattern):
                        if stale.is_dir():
                            shutil.rmtree(stale, ignore_errors=True)
                        else:
                            stale.unlink(missing_ok=True)
            try:
                parts = []
                for index, item in enumerate(sorted(entries, key=order), 1):
                    url = item.get("url")
                    if not url:
                        raise AitaDownloadError(f"{labels[key]}第 {index} 段缺少播放地址")
                    target = root / f"{key}-{index:03d}{suffix}"
                    def byte_progress(current, length, _state):
                        if progress_callback and length:
                            progress_callback(done + current / length, total, 0)
                    parts.append(_media_segment(url, target, kind, byte_progress,
                                                item.get("duration"), sign=sign))
                    done += 1
                    progress()
                paths[key] = _join(parts, root / f"{key}-all{suffix}", kind)
                break
            except AitaDownloadError as exc:
                last_error = exc
                continue
        else:
            raise last_error
    if double_video:
        from m3u8dl import merge_to_mkv
        if main_audio and "audio" not in [s.get("codec_type") for s in _probe(paths["main"], "video").get("streams", [])]:
            raise AitaDownloadError("摄像头媒体缺少所选内嵌音轨")
        if vga_audio and "audio" not in [s.get("codec_type") for s in _probe(paths["vga"], "video").get("streams", [])]:
            raise AitaDownloadError("屏幕媒体缺少所选内嵌音轨")
        merged = root / "main-vga.mkv"
        temp = root / "main-vga.part.mkv"
        inputs = [_verified_record(paths[key])["sha256"] for key in (("main", "vga", "audio") if bluetooth else ("main", "vga"))]
        options = {"bluetooth": bluetooth, "main_audio": main_audio, "vga_audio": vga_audio, "vga_offset": 0}
        progress(1)
        if merged.exists():
            record = _verified_record(merged)
            if record.get("inputs") != inputs or record.get("options") != options:
                raise AitaDownloadError("已有双视频文件与当前来源或音轨选择不符")
        else:
            try:
                merge_to_mkv(str(paths["main"]), str(paths["vga"]), str(paths["audio"]) if bluetooth else None,
                             str(temp), keep_intermediate=True, vga_offset=0,
                             include_main_audio=main_audio, include_vga_audio=vga_audio)
            except (OSError, subprocess.SubprocessError):
                raise AitaDownloadError("双视频合并失败，可能缺少选中的内嵌音轨") from None
        checked = merged if merged.exists() else temp
        streams = [s.get("codec_type") for s in _probe(checked, "video").get("streams", [])]
        if streams.count("video") != 2 or streams.count("audio") != sum((bluetooth, main_audio, vga_audio)):
            raise AitaDownloadError("双视频合并输出轨道校验失败")
        if not merged.exists():
            os.replace(temp, merged)
            _write_record(merged, inputs=inputs, options=options)
        outputs.append(str(merged))
    else:
        outputs.extend(str(paths[key]) for key in ("main", "vga", "student") if selected[key])
        for key, wanted in (("main", main_audio), ("vga", vga_audio)):
            if not wanted:
                continue
            if "audio" not in [stream.get("codec_type") for stream in _probe(paths[key], "video").get("streams", [])]:
                raise AitaDownloadError(f"{labels[key]}媒体缺少所选内嵌音轨")
            if not selected[key]:
                outputs.append(str(_extract_audio(paths[key], root / f"{key}-audio.aac")))
    if selected["student"] and double_video:
        outputs.append(str(paths["student"]))
    if bluetooth and not double_video:
        outputs.append(str(paths["audio"]))
    done = total
    progress(2)
    return outputs
