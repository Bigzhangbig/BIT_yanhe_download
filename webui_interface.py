import multiprocessing
import os
import signal
import threading
import time
import uuid
import webbrowser
from queue import Empty, Queue

from dotenv import load_dotenv
from flask import (
    Flask,
    jsonify,
    render_template,
    request,
    send_from_directory,
)

import m3u8dl
import utils
from platforms import AITA, PLATFORMS, YANHE, filter_lessons, parse_course_reference, parse_tracks, provider_for

load_dotenv()

app = Flask(__name__, static_folder="webui")

"""
    {
        "url":
        "output":
        "name":
        "cur":
        "tot":
        "uuid":
        "canceled":
        "merge_status": 
        "download_type":
        "download_audio": bool
        "audio_url":
    }
"""
all_task_status = []


"""
    {
        "uuid"
    }
"""
task_queue = Queue()


def find_all_task_by_uuid(uuid):
    for id, task in enumerate(all_task_status):
        if task["uuid"] == uuid:
            return task, id
    return None


g_father_queue = None
current_task_uuid = ""


def executor_progress_callback(cur, tot, merge_status):
    global g_father_queue, current_task_uuid
    g_father_queue.put(
        {
            "uuid": current_task_uuid,
            "cur": cur,
            "tot": tot,
            # A track completion is not a task completion.
            "merge_status": min(merge_status, 1),
        }
    )
    # print({
    #     "uuid": current_task_uuid,
    #     "cur": cur,
    #     "tot": tot,
    #     "merge_status": merge_status
    # })
    return False


def _require_output(path):
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        raise RuntimeError("下载未生成完整产物")


def _legacy_mp4(output, name):
    return os.path.join(output, utils.sanitize_filename(name) + ".mp4")


def _cancel_aita_worker(signum, _frame):
    # Unwind the media layer so its subprocess cleanup can kill and reap ffmpeg.
    raise SystemExit(128 + signum)


def execute_one_download_task_worker(task_dict, father_queue):
    global current_task_uuid, g_father_queue
    print("Starting queued download")
    current_task_uuid = task_dict["uuid"]
    output = task_dict["output"]
    name = utils.sanitize_filename(task_dict["name"])
    g_father_queue = father_queue
    if task_dict.get("provider") == AITA:
        previous_handler = (signal.signal(signal.SIGTERM, _cancel_aita_worker)
                            if os.name == "posix" else None)
        try:
            from aita_download import download_lesson
            client = provider_for(AITA)
            try:
                download_lesson(task_dict["lesson"], name, task_dict["tracks"],
                                progress_callback=executor_progress_callback, client=client)
            except Exception:
                selected = ", ".join(k.removeprefix("want_") for k, v in task_dict["tracks"].items() if v)
                father_queue.put({"uuid": current_task_uuid, "error": f"所选轨道 {selected} 下载失败，请检查该课次媒体是否可用"})
                raise RuntimeError("AITA 下载失败") from None
        finally:
            if previous_handler is not None:
                signal.signal(signal.SIGTERM, previous_handler)
        return
    if task_dict.get("download_type") == "3":
        # 双轨合并: main + vga + 蓝牙 -> mkv
        os.makedirs(output, exist_ok=True)
        print("Downloading camera (main)...")
        m3u8dl.M3u8Download(task_dict["main_url"], output, name + "-main", progress_callback=executor_progress_callback)
        _require_output(_legacy_mp4(output, name + "-main"))
        print("Downloading screen (vga)...")
        m3u8dl.M3u8Download(task_dict["vga_url"], output, name + "-vga", progress_callback=executor_progress_callback)
        _require_output(_legacy_mp4(output, name + "-vga"))
        audio_aac = None
        audio_url = task_dict.get("audio_url", "")
        if audio_url:
            print("Downloading bluetooth audio...")
            utils.download_audio(audio_url, output, name + "-main")
            audio_aac = os.path.join(output, utils.sanitize_filename(name + "-main") + ".aac")
            _require_output(audio_aac)
        mkv_path = os.path.join(output, name + ".mkv")
        print("Merging to mkv...")
        m3u8dl.merge_to_mkv(
            _legacy_mp4(output, name + "-main"),
            _legacy_mp4(output, name + "-vga"),
            audio_aac,
            mkv_path,
            vga_offset=-0.5,
        )
        _require_output(mkv_path)
        print(f"Merged: {mkv_path}")
        return
    url = task_dict["url"]
    m3u8dl.M3u8Download(url, output, name, progress_callback=executor_progress_callback)
    _require_output(_legacy_mp4(output, name))
    if task_dict["download_audio"]:
        audio_url = task_dict["audio_url"]
        if audio_url:
            print("Downloading audio...")
            utils.download_audio(audio_url, output, name)
            _require_output(os.path.join(output, utils.sanitize_filename(name) + ".aac"))
            print("Download audio successfully.")
    return


def run_queued_task(task):
    """Only the parent may publish a terminal state, after all tracks and muxing."""
    queue = multiprocessing.Queue()
    process = multiprocessing.Process(target=execute_one_download_task_worker, args=(task, queue))
    try:
        process.start()
        try:
            while process.is_alive():
                if task["canceled"]:
                    process.terminate()
                    break
                try:
                    message = queue.get(timeout=0.1)
                except Empty:
                    continue
                if message["uuid"] == task["uuid"]:
                    if "error" in message:
                        task["error"] = message["error"]
                        continue
                    task.update({key: message[key] for key in ("cur", "tot", "merge_status")})
        finally:
            if process.is_alive():
                process.terminate()
            process.join(timeout=3)
            while True:
                try:
                    message = queue.get_nowait()
                except Empty:
                    break
                if isinstance(message, dict) and message.get("uuid") == task["uuid"] and "error" in message:
                    task["error"] = message["error"]
        if not task["canceled"]:
            task["merge_status"] = 2 if process.exitcode == 0 else -1
            if process.exitcode == 0:
                task["cur"] = task["tot"] = max(1, task["tot"])
            else:
                task.setdefault("error", "下载进程失败；请查看本地服务端日志")
    finally:
        queue.close()


def execute_tasks():
    while True:
        task_uuid = task_queue.get()["uuid"]
        try:
            found = find_all_task_by_uuid(task_uuid)
            if not found:
                continue
            task, _ = found
            if not task["canceled"]:
                try:
                    run_queued_task(task)
                except (OSError, EOFError, RuntimeError, ValueError):
                    task["merge_status"] = -1
                    task.setdefault("error", "任务执行器异常，请查看本地服务端日志")
            if task["canceled"] and task in all_task_status:
                all_task_status.remove(task)
        finally:
            task_queue.task_done()


@app.route("/")
def index():
    auth = utils.read_auth()
    return render_template(
        "index.html",
        auth_prompt="" if auth else "。".join(utils.auth_prompt()),
    )


def _request_platform(data):
    platform = data.get("platform", YANHE)
    if platform not in PLATFORMS:
        raise ValueError("未知平台")
    return platform


def _error_response(exc, platform, status=500):
    # API messages can contain signed URLs or authentication material.
    from aita_client import AitaAuthError
    if isinstance(exc, AitaAuthError):
        return jsonify({"code": 403, "msg": "AITA 认证失败，请重新登录或导入 cookie"}), 403
    msg = "AITA 读取失败，请查看本地服务端日志" if platform == AITA else "旧延河请求失败，请查看本地服务端日志"
    return jsonify({"code": status, "msg": msg}), status


@app.route("/get_course", methods=["POST"])
def get_course():
    data = request.get_json(silent=True) or {}
    try:
        platform = _request_platform(data)
        course_id, sub_id = parse_course_reference(data.get("course_id"), platform)
        provider = provider_for(platform)
        auth = data.get("auth", "")
        if auth:
            if platform == AITA:
                provider.set_auth(auth)
            else:
                utils.write_auth(auth)
        authenticated = provider.ensure_auth(courseID=course_id)
        if not authenticated:
            return jsonify({"code": 403, "msg": "认证失败，请重新登录"}), 403
        videoList, courseName, professor = provider.get_course_info(courseID=course_id)
        if sub_id:
            videoList = filter_lessons(videoList, sub_id)
            if not videoList:
                raise ValueError("课程中没有指定课次")
    except ValueError as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception as exc:
        return _error_response(exc, data.get("platform", YANHE))
    return jsonify(
        {"code": 0, "videoList": videoList, "courseName": courseName, "professor": professor}
    )


@app.route("/new_task", methods=["POST"])
def new_task():
    global task_queue, all_task_status
    data = request.get_json(silent=True) or {}
    try:
        platform = _request_platform(data)
        course_id, sub_id = parse_course_reference(data.get("course_id"), platform)
        provider = provider_for(platform)
        videoList, courseName, professor = provider.get_course_info(courseID=course_id)
        videoList = filter_lessons(videoList, sub_id)
        selected = [int(s) for s in str(data.get("course_number", "")).split(",") if s.strip()]
        if not selected or any(i < 0 or i >= len(videoList) for i in selected):
            raise ValueError("请至少选择一个有效课次")
        if platform == AITA:
            tracks = parse_tracks(data.get("tracks", "main"))
    except (ValueError, TypeError, KeyError) as exc:
        return jsonify({"code": 400, "msg": str(exc)}), 400
    except Exception as exc:
        return _error_response(exc, data.get("platform", YANHE))
    download_version = data.get("download_version", "1")
    download_audio = data.get("download_audio", "2")
    ret_id = []
    for courseNumT in selected:
        c = videoList[courseNumT]
        name = courseName + "-" + professor + "-" + c["title"]

        cur_uuid = str(uuid.uuid4())
        ret_id.append(cur_uuid)
        task_status = {
            "url": "",
            "output": "",
            "name": name,
            "cur": 0,
            "tot": 0,
            "uuid": cur_uuid,
            "canceled": False,
            "merge_status": 0,
            "download_type": download_version,
            "download_audio": download_audio == "1",
            "audio_url": "",
            "provider": platform,
        }

        if platform == AITA:
            task_status["lesson"] = {
                "provider": AITA, "course_id": c.get("course_id", course_id),
                "id": c["id"], "title": c["title"],
            }
            task_status["tracks"] = tracks.copy()
            all_task_status.append(task_status)
            task_queue.put({"uuid": cur_uuid})
            continue

        task_status["audio_url"] = utils.get_audio_url(c["video_ids"][0])
        if download_version == "3":
            # 双轨合并: main + vga + 蓝牙 -> mkv
            task_status["main_url"] = c["videos"][0]["main"]
            task_status["vga_url"] = c["videos"][0]["vga"]
            task_status["url"] = c["videos"][0]["main"]
            task_status["output"] = "output/" + courseName + "-merged"
        elif download_version == "2":
            print("Downloading screen...")
            task_status["url"] = c["videos"][0]["vga"]
            task_status["output"] = "output/" + courseName + "-screen"
        else:
            print("Downloading video...")
            task_status["url"] = c["videos"][0]["main"]
            task_status["output"] = "output/" + courseName + "-video"
        all_task_status.append(task_status)
        task_queue.put({"uuid": cur_uuid})

    return jsonify({"status": "success", "task_id": ret_id})


@app.route("/get_status")
def get_status():
    global all_task_status
    safe_keys = ("uuid", "name", "cur", "tot", "canceled", "merge_status",
                 "download_type", "provider", "error")
    return jsonify([{k: task[k] for k in safe_keys if k in task}
                    for task in all_task_status])


@app.route("/kill_task")
def kill_task():
    global all_task_status
    uuid = request.args.get("uuid")
    found = find_all_task_by_uuid(uuid)
    if not found:
        return jsonify({"code": 404, "msg": "任务不存在"}), 404
    task, _ = found
    if task["merge_status"] in (2, -1):
        all_task_status.remove(task)
    else:
        task["canceled"] = True
    return jsonify({"status": "ok"})


@app.route("/sso_login", methods=["POST"])
def sso_login():
    """通过 BIT SSO 登录（默认优先通行密钥: passkey -> requests -> headless -> 有头自动启动）。
    完整处理所有登录场景, 撞 captcha 时自动启动有头浏览器弹窗,
    用户在弹窗中完成登录, 无需终端跑任何脚本。
    注意: Tier 3 有头浏览器会弹窗, 可能耗时几分钟, threaded 模式下不阻塞其他请求。
    """
    data = request.json or {}
    platform = data.get("platform", YANHE)
    if platform == AITA:
        try:
            client = provider_for(AITA)
            if data.get("auth"):
                client.set_auth(data["auth"])
            elif data.get("student_id") and data.get("password"):
                client.login(data["student_id"], data["password"])
            if not client.ensure_auth():
                return jsonify({"code": 403, "msg": "AITA 认证失败，请重新登录或导入 cookie"}), 403
            return jsonify({"code": 0, "msg": "AITA 登录成功"})
        except Exception as exc:
            return _error_response(exc, AITA)
    if platform != YANHE:
        return jsonify({"code": 400, "msg": "未知平台"}), 400
    student_id = data.get("student_id", "") or None
    password = data.get("password", "") or None
    course_id = data.get("course_id", "")
    try:
        from login_sso_unified import run_unified_login, EXIT_OK, EXIT_PASSWORD_WRONG
        rc = run_unified_login(
            username=student_id,
            password=password,
            quiet=False,
            auth_file="auth.txt",
        )
        if rc == EXIT_OK and utils.read_auth():
            if course_id and not utils.test_auth(courseID=course_id):
                return jsonify({"code": 403, "msg": "登录成功，但课程验证失败"})
            return jsonify({"code": 0, "msg": "登录成功"})
        if rc == EXIT_PASSWORD_WRONG:
            return jsonify({"code": 401, "msg": "账号或密码错误, 请检查 .env 中的 STUDENT_ID/PASSWORD"})
        return jsonify({"code": 401, "msg": f"通行密钥/SSO 登录失败 (exit={rc}), 请检查 bit-virtual-passkey.json 或凭据"})
    except Exception as e:
        return jsonify({"code": 401, "msg": "SSO 登录失败，请查看本地服务端日志"})


@app.route("/sso_config")
def sso_config():
    """检查默认通行密钥文件与 .env 中的学号密码配置"""
    load_dotenv()
    from passkey_login import resolve_passkey_path

    pk_path = resolve_passkey_path()
    has_passkey = pk_path.is_file()
    has_student_id = bool(os.getenv("STUDENT_ID"))
    has_password = bool(os.getenv("PASSWORD"))
    return jsonify({
        "has_passkey": has_passkey,
        "passkey_file": str(pk_path),
        "default_method": "passkey" if has_passkey else "password",
        "has_student_id": has_student_id,
        "has_password": has_password,
        "configured": has_passkey or (has_student_id and has_password),
    })


@app.route("/search_courses")
def search_courses():
    """搜索录播课程"""
    keyword = request.args.get("keyword", "")
    page = int(request.args.get("page", 1))
    page_size = int(request.args.get("page_size", 16))
    semesters_str = request.args.get("semesters", "")
    platform = request.args.get("platform", YANHE)
    scope = request.args.get("scope", "mine")
    semesters = [s for s in semesters_str.split(",") if s.strip()] if semesters_str else None
    try:
        provider = provider_for(platform)
        if not provider.ensure_auth():
            return jsonify({"code": 403, "msg": "请先登录"})
        if platform == AITA and scope == "all":
            # page_size=0 取聚合后的全量，本地切片并返回真实总门数，
            # 避免"本页满了就加一页"的假翻页
            all_courses = provider.search_all_courses(
                keyword=keyword,
                search_date=request.args.get("date") or None,
                ready_only=request.args.get("ready_only") == "1",
                page=1, page_size=0,
            )
            total = len(all_courses)
            offset = (page - 1) * page_size
            result = all_courses[offset:offset + page_size]
            last_page = max(1, -(-total // page_size))
        else:
            result = provider.search_courses(keyword=keyword, page=page, page_size=page_size, semesters=semesters)
            total = None
            last_page = page + (1 if len(result) == page_size else 0)
        payload = {"data": result, "current_page": page, "last_page": last_page}
        if total is not None:
            payload["total"] = total
        return jsonify({"code": 0, "data": payload})
    except Exception as e:
        return _error_response(e, platform)


@app.route("/my_courses")
def my_courses():
    """获取个人录播课程"""
    page = int(request.args.get("page", 1))
    page_size = int(request.args.get("page_size", 16))
    platform = request.args.get("platform", YANHE)
    try:
        provider = provider_for(platform)
        if not provider.ensure_auth():
            return jsonify({"code": 403, "msg": "请先登录"})
        result = provider.get_my_courses(page=page, page_size=page_size)
        return jsonify({"code": 0, "data": {"data": result, "current_page": page,
                                            "last_page": page + (1 if len(result) == page_size else 0)}})
    except Exception as e:
        return _error_response(e, platform)


@app.route("/semesters")
def semesters():
    """获取学期标签列表"""
    platform = request.args.get("platform", YANHE)
    try:
        result = provider_for(platform).get_semesters()
        return jsonify({"code": 0, "data": result})
    except Exception as e:
        return _error_response(e, platform)


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(app.static_folder, path)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    t = threading.Thread(target=execute_tasks)
    t.start()
    webbrowser.open("http://127.0.0.1:5001/")
    app.run(debug=False, host="0.0.0.0", use_reloader=False, port=5001, threaded=True)
