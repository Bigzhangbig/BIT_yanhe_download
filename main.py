"""BIT 延河课堂下载 CLI — 统一入口 (Textual TUI 优先，stdin 降级)。"""
import os
import sys
import argparse

import m3u8dl
import utils
from platforms import (
    AITA,
    YANHE,
    TRACK_NAMES,
    filter_lessons,
    parse_course_reference,
    parse_tracks,
    provider_for,
)

# 选择结果在 main_plain / main_tui → _do_download 间传递 (无 tty 走 plain，tty 走 TUI)。
# 保留模块级状态而非 threading.local，单进程单用户 CLI 够用，且调用顺序固定。
_VIDEO_LIST: list = []
_COURSE_NAME: str = ""
_PROFESSOR: str = ""
_SELECTED_VIDEOS: list = []
_TRACKS: dict = {}  # parse_tracks 生成的 want_* 字典（含 want_student / want_transcript）
_PROVIDER = None


def cli_args(argv=None):
    parser = argparse.ArgumentParser(description="BIT 延河课堂下载器")
    parser.add_argument("course", nargs="?", help="课程 ID 或完整课程 URL")
    parser.add_argument("--platform", choices=(YANHE, AITA), default=None)
    parser.add_argument("--tracks", help="逗号分隔：" + ",".join(TRACK_NAMES))
    return parser.parse_args(argv)


def main_tui(args=None):
    """Textual TUI 入口。"""
    import tui

    global _VIDEO_LIST, _COURSE_NAME, _PROFESSOR
    global _SELECTED_VIDEOS, _TRACKS, _PROVIDER

    args = args or cli_args()
    app = tui.CourseApp(platform=args.platform, course_reference=args.course,
                        provider=provider_for(args.platform) if args.platform else None)
    app.run()
    if app.result is None:
        # 用户取消 / 流程未完成 — 静默退出，与 curses 旧行为对齐
        return
    (
        _VIDEO_LIST,
        _COURSE_NAME,
        _PROFESSOR,
        _SELECTED_VIDEOS,
        _TRACKS,
    ) = app.result
    _PROVIDER = app.provider
    if args.tracks:
        _TRACKS = parse_tracks(args.tracks)
    if _do_download():
        raise SystemExit(1)


def _pick_from_my_courses(provider) -> str:
    """空课程引用时的降级路径：列出我的课程，按编号选一门。"""
    print("获取我的课程…")
    courses = []
    for page in range(1, 8):
        rows = provider.get_my_courses(page=page, page_size=16)
        if not rows:
            break
        courses.extend(rows)
        if len(rows) < 16:
            break
    if not courses:
        raise ValueError("我的课程为空")
    for index, course in enumerate(courses):
        term = f"{course.get('school_year', '')} 第{course.get('semester')}学期"
        print(f"[{index}] {course.get('name_zh', '?')} "
              f"{'/'.join(course.get('professors') or [])} {term}")
    pick = input(f"选 择 课 程 编 号 (0-{len(courses) - 1}): ").strip()
    index = int(pick) if pick.isdigit() else -1
    if not 0 <= index < len(courses):
        raise ValueError("课程编号无效")
    return str(courses[index]["id"])


def main_plain(args=None):
    """stdin 文本交互 (无 tty 时降级用) — 简化为全选模式。"""
    global _VIDEO_LIST, _COURSE_NAME, _PROFESSOR
    global _SELECTED_VIDEOS, _TRACKS, _PROVIDER

    args = args or cli_args()
    platform = args.platform or YANHE
    reference = (args.course or input("输 入 课 程 ID 或 URL (直接回车 = 列出我的课程): ")).strip()
    _PROVIDER = provider_for(platform)

    if reference:
        courseID, sub_id = parse_course_reference(reference, platform)
    else:
        courseID, sub_id = "", None

    if platform == AITA:
        if not _PROVIDER.ensure_auth(courseID=courseID or None):
            raise RuntimeError("AITA 认证失败；可运行 auth_aita.py 登录或导入 cookie")
    else:
        if not utils.ensure_auth(courseID=courseID or None):
            auth = input("。".join(utils.auth_prompt()))
            utils.write_auth(auth)
            if not utils.test_auth(courseID=courseID or "0"):
                raise RuntimeError("身份验证失败")

    if not courseID:
        if platform == AITA:
            try:
                keyword = input("输 入 全 校 搜 索 关 键 词 (只 搜 今 天 有 课 的 课 程, 直 接 回 车 = 列 出 我 的 课 程): ").strip()
            except EOFError:
                keyword = ""
            if keyword:
                # 全校搜索按 search_time 单日过滤（默认今天），逐页收齐
                courses = []
                for page in range(1, 101):
                    rows = _PROVIDER.search_all_courses(keyword=keyword, page=page, page_size=100)
                    courses.extend(rows)
                    if len(rows) < 100:
                        break
                if not courses:
                    raise ValueError("全校搜索未找到课程（只搜索今天有课的课程；"
                                     "其他日期请用 TUI 或 WebUI 指定日期）")
                for index, course in enumerate(courses):
                    term = f"{course.get('school_year', '')} 第{course.get('semester')}学期"
                    print(f"[{index}] {course.get('name_zh', '?')} "
                          f"{'/'.join(course.get('professors') or [])} {term}")
                pick = input(f"选 择 课 程 编 号 (0-{len(courses) - 1}): ").strip()
                index = int(pick) if pick.isdigit() else -1
                if not 0 <= index < len(courses):
                    raise ValueError("课程编号无效")
                courseID = str(courses[index]["id"])
        if not courseID:
            courseID = _pick_from_my_courses(_PROVIDER)
    _VIDEO_LIST, _COURSE_NAME, _PROFESSOR = _PROVIDER.get_course_info(courseID=courseID)
    _VIDEO_LIST = filter_lessons(_VIDEO_LIST, sub_id)
    if sub_id and not _VIDEO_LIST:
        raise ValueError(f"课程中没有课次 {sub_id}")
    print(f"课 程 名: {_COURSE_NAME} ({len(_VIDEO_LIST)} 节)")
    for i, c in enumerate(_VIDEO_LIST):
        print(f"[{i}]: ", c["title"])

    # stdin 降级: 默认全选视频 + 全选轨 (双轨合并)
    sel = "" if args.tracks else input(
        "选 择 课 程 编 号 (默 认 全 选, 用 逗 号 分 隔, 例 如: 0,2,4): "
    ).strip()
    if sel:
        _SELECTED_VIDEOS = [int(x) for x in sel.split(",") if x.strip()]
    else:
        _SELECTED_VIDEOS = list(range(len(_VIDEO_LIST)))
    _TRACKS = parse_tracks(args.tracks) if args.tracks else (
        parse_tracks("main") if platform == AITA else
        parse_tracks("main,vga,bluetooth,main_audio,vga_audio"))
    if _do_download():
        raise SystemExit(1)


def _do_download():
    """共享下载逻辑：根据 _SELECTED_VIDEOS / _TRACKS 执行。"""
    if not os.path.exists("output/"):
        os.mkdir("output/")

    fail = []
    for i in _SELECTED_VIDEOS:
        c = _VIDEO_LIST[i]
        name = f"{_COURSE_NAME}-{_PROFESSOR}-{c['title']}"
        print(name)
        try:
            _download_one(c, name, tracks=_TRACKS, client=_PROVIDER)
        except Exception as e:
            print(e)
            fail.append(name)
            if sys.stdin.isatty():
                input(f"下载 {name} 失败，按回车键开始下一个")

    if fail:
        print("以下视频下载失败:")
        for f in fail:
            print(f)
    else:
        print("下载结束")
    return fail


def _download_one(c, name, tracks=None, client=None):
    """单条视频下载 — 自由组合 want_main/want_vga/want_bluetooth/want_main_audio/want_vga_audio。

    - 0 视频 (want_main=want_vga=False) → 只下音频到 output/<课程名>-audio/，每路 .aac 独立
    - 双视频 (want_main and want_vga) → 合并 mkv 到 output/<课程名>-merged/
    - 单视频 (仅 main 或仅 vga) → 不合并，mp4 独立
      - 仅 main → output/<课程名>-video/
      - 仅 vga → output/<课程名>-screen/
    - 蓝牙 .aac 跟随: 合并时用 name+"-main" 命名 (与历史兼容)，单视频时用 name 命名
    - 音频轨 want_main_audio / want_vga_audio 只在合并 mkv 时或 0 视频时生效
    """
    name = utils.sanitize_filename(name)
    tracks = tracks or _TRACKS
    if c.get("provider") == AITA:
        from aita_download import download_lesson
        return download_lesson(c, name, tracks, client=client or provider_for(AITA))
    if tracks.get("want_transcript"):
        print("旧延河没有平台转录；字幕可在下载后用 gen_caption.py 本地生成")
    want_main = tracks["want_main"]
    want_vga = tracks["want_vga"]
    want_bluetooth = tracks["want_bluetooth"]
    want_main_audio = tracks["want_main_audio"]
    want_vga_audio = tracks["want_vga_audio"]

    # 0 视频分支: 只下音频, 选几路就几个独立 .aac 文件
    if not (want_main or want_vga):
        path = f"output/{_COURSE_NAME}-audio"
        os.makedirs(path, exist_ok=True)
        if want_bluetooth and c["video_ids"]:
            audio_url = utils.get_audio_url(c["video_ids"][0])
            if audio_url:
                print("Downloading bluetooth audio...")
                utils.download_audio(audio_url, path, name + "-bluetooth")
        if want_main_audio:
            print("Downloading main for audio extraction...")
            m3u8dl.M3u8Download(c["videos"][0]["main"], path, name + "-main")
            m3u8dl.extract_audio(
                os.path.join(path, name + "-main.mp4"),
                os.path.join(path, name + "-main-audio.aac"),
            )
            os.remove(os.path.join(path, name + "-main.mp4"))
        if want_vga_audio:
            print("Downloading vga for audio extraction...")
            m3u8dl.M3u8Download(c["videos"][0]["vga"], path, name + "-vga")
            m3u8dl.extract_audio(
                os.path.join(path, name + "-vga.mp4"),
                os.path.join(path, name + "-vga-audio.aac"),
            )
            os.remove(os.path.join(path, name + "-vga.mp4"))
        return

    if want_main and want_vga:
        # 双轨 → 合并 mkv
        path = f"output/{_COURSE_NAME}-merged"
        os.makedirs(path, exist_ok=True)
        main_mp4 = vga_mp4 = audio_aac = None
        if want_main:
            print("Downloading camera (main)...")
            m3u8dl.M3u8Download(c["videos"][0]["main"], path, name + "-main")
            main_mp4 = os.path.join(path, name + "-main.mp4")
        if want_vga:
            print("Downloading screen (vga)...")
            m3u8dl.M3u8Download(c["videos"][0]["vga"], path, name + "-vga")
            vga_mp4 = os.path.join(path, name + "-vga.mp4")
        if want_bluetooth and c["video_ids"]:
            audio_url = utils.get_audio_url(c["video_ids"][0])
            if audio_url:
                print("Downloading bluetooth audio...")
                utils.download_audio(audio_url, path, name + "-main")
                audio_aac = os.path.join(path, name + "-main.aac")
        mkv_path = os.path.join(path, name + ".mkv")
        print("Merging to mkv...")
        m3u8dl.merge_to_mkv(
            main_mp4,
            vga_mp4,
            audio_aac,
            mkv_path,
            vga_offset=-0.5,
            include_main_audio=want_main_audio,
            include_vga_audio=want_vga_audio,
        )
        print(f"Merged: {mkv_path}")
        return

    # 单路视频: 不合并
    if want_vga:
        path = f"output/{_COURSE_NAME}-screen"
        print("Downloading screen...")
        m3u8dl.M3u8Download(c["videos"][0]["vga"], path, name)
    else:
        path = f"output/{_COURSE_NAME}-video"
        print("Downloading video...")
        m3u8dl.M3u8Download(c["videos"][0]["main"], path, name)

    if want_bluetooth and c["video_ids"]:
        audio_url = utils.get_audio_url(c["video_ids"][0])
        if audio_url:
            print("Downloading audio...")
            utils.download_audio(audio_url, path, name)
            print("Download audio successfully.")


def main():
    """统一入口：优先 Textual TUI，非 tty 降级到 stdin 交互。"""
    args = cli_args()
    if not sys.stdout.isatty() or (args.course and args.tracks):
        main_plain(args)
        return
    try:
        main_tui(args)
    except (ImportError, RuntimeError) as exc:
        # Textual 在无终端 / 渲染失败 / 任何异常时降级到 stdin
        print(f"TUI 不可用，切换文本模式: {exc}", file=sys.stderr)
        main_plain(args)


if __name__ == "__main__":
    main()
