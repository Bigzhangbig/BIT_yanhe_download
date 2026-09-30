# AITA 新延河课堂接入实现计划

**目标：** 在本下载器 CLI、Textual TUI 与 WebUI 中选择 AITA，完成认证、课程发现、课次选择与媒体下载，同时保留旧延河入口。

**架构：** 新平台独立客户端与媒体下载模块，入口显式传递平台，绝不根据数字课程号猜系统。新平台媒体现取现用，不经过旧站签名和路径混淆。实现任务按文件责任拆分，由 Sol 子代理完成，主线程负责整合和真实验收。

**技术栈：** Python 3.14 / requests / stdlib unittest / Flask / Textual / ffmpeg；uv 管理依赖。

## 依据与边界

- 来源：用户提供的 `yanhe-pipeline/research/06-aita-new-system.md`，以 §16.2b、§17.5、§18.18 的后续更正为准。
- 接入范围是现有下载器的完整流程；图谱、工作台通知、AI 总结、跨机器流水线不属于本下载器的既有职责。
- 凭据隔离，cookie 使用独立 0600 文件。错误/日志/API 响应不回传秘密；媒体请求不附带 API 凭据。
- AITA ID 与旧站 ID 分开。sub_list 递归解析，支持字符串/整数状态；状态就绪不等于有可下载媒体。
- 多段、多机位保持来源和顺序，不静默只保留第一段。网页错误或截断文件不得被标成成功。
- 不引用另一仓库的绝对路径作为运行依赖，不改另一仓库。未提交/推送的交付状态明确报告。

## 固定模块契约

`aita_client.py`: `AitaError`, `AitaAuthError`, `AitaClient(cookie_file=None, session=None)`。

```python
client.has_auth() -> bool
client.set_auth(value: str) -> None  # cookie header / _token 原值 / 内嵌 JWT；不接受旧 32hex
client.ensure_auth() -> bool        # 先校验 cookie，必要时一次登录；失败有安全诊断
client.login(username=None, password=None) -> None
client.get_my_courses(page=1, page_size=16) -> list[dict]
client.search_courses(keyword='', page=1, page_size=16, semesters=None) -> list[dict]
client.get_semesters() -> list[dict]  # id/name，字符串 ID
client.get_course_info(courseID) -> tuple[list[dict], str, str]
client.get_lesson_media(course_id, sub_id) -> dict[str, list[dict]]
```

课程项兼容现有显示：`id/name_zh/professors`(字符串数组)/`school_year/semester`。课次：`provider='aita', course_id, id, title, started_at, location, sub_status, status_label`；不预取全课媒体。媒体字典键 `main/vga/student/audio`，每项 `url, duration, start_time`；保留全部有效分段，按 start_time 稳定排序。播放源优先同机位 MP4，兼容服务端返回的 HLS；URL 只从实际字段取得，不编造路径。媒体不可用时明确失败。

`aita_download.py`:

```python
download_file(url, destination, progress_callback=None) -> str
download_lesson(lesson, name, tracks, *, output_root='output', progress_callback=None, client=None) -> list[str]
# tracks 与 CLI 既有 want_main/want_vga/want_bluetooth/want_main_audio/want_vga_audio 对齐，新增 want_student。
# download_lesson 临执行取 client.get_lesson_media；callback(cur, total, merge_status)，2 仅全部成功。
```

### Task 1: AITA 会话与课程客户端

文件：创建 `aita_client.py`, `auth_aita.py`, `tests/test_aita_client.py`；必要的 auth 依赖交主线程审定。

- [x] 用实际形态的脱敏 fixture 测四种信封、深度不定目录、分页、三机位多段、空数据、403 与 body 鉴权码、凭据域隔离。
- [x] 实现上面的客户端契约。API 请求只到 AITA origin，限制重试，异常区分鉴权/协议/无产物。
- [x] 独立 cookie 文件，支持已有 LWP/Netscape jar；CAS 使用精确 service 顺序与同 session 预热。可选 BIT-Login v4 表单登录；本仓不强依赖另一个 checkout。`auth_aita.py` 提供浏览器登录与 cookie 导入/验证作为可移植入口，沿用已有 patchright 可选依赖。失败不覆盖有效旧 jar。
- [x] 我的课程、搜索/学期、课次目录与轨道解析符合调研事实；不硬编码样本课程 ID。认证与 course detail 的空目录是不同状态。
- [x] `uv run python -m unittest discover -s tests -p test_aita_client.py -v`，记录红绿证据与边界。

### Task 2: AITA 媒体下载

文件：创建 `aita_download.py`, `tests/test_aita_download.py`。

- [x] 本地 HTTP 服务测试实际下载字节、206 续传、服务器忽略 Range、错位 Content-Range、截断、HTML、已有文件验证与不同 URL 同名保护。
- [x] 实现匿名 MP4/AAC 下载，临时文件 + 校验 + 原子完成，有限重试。旧站签名函数不得参与。
- [x] HLS 通过 ffmpeg 正常取流（有限超时），404/临时播放态失败给明确错误，不猜 URL、不绕过访问控制。
- [x] 多段保持顺序并组合；所选机位输出教师/屏幕/学生轨，双视频合并 MKV 时偏移 0，沿用选音频语义。请求缺失轨道明确报错；产物全部成功才 callback state=2。
- [x] `uv run python -m unittest discover -s tests -p test_aita_download.py -v`；用 ffmpeg/ffprobe 检查真实本地样本。

### Task 3: CLI / TUI / WebUI 接入与交付

文件：`main.py`, `tui.py`, `webui_interface.py`, `templates/index.html`, `webui/script.js`, `README.md`, `.gitignore`；必要时新增 `platforms.py` 封装入口选择，新增 `tests/test_aita_entrypoints.py`。

- [x] CLI 支持 `--platform aita` 及 AITA URL，默认旧站；TUI 可选新/旧平台，新站搜索/我的课程/课次/轨道可达。
- [x] WebUI 平台字段贯穿登录、学期、搜索、课程、任务；每个排队任务保存自己的平台和课次，不依赖全局切换。新站 cookie 不渲染到网页，不在 URL query 传秘密。
- [x] AITA 下载分派调用 `download_lesson`，旧下载保持原行为。失败任务有明确失败状态，不能停留伪完成。
- [x] 以 Flask 测试客户端与 Textual pilot 验证实际路由和选择行为；运行全量 unittest 与 git diff --check。
- [x] 真实 AITA API 读取本人课程与课次；至少一条真实可用媒体完成下载并 ffprobe 验证，受限轨道明确报告。浏览器检查实际 WebUI。
- [x] README 说明新旧平台、认证入口、输出和不可用媒体的真实边界。

## 完成核对

代码与每个子任务的测试由主线程核对；再做一次独立整合审查。结果区分单测、真实 API、真实媒体和界面验证；任何缺口继续作为未完成项。

## 本次验收结果（2026-09-27，macOS）

- 全仓 105 项 unittest 通过，JavaScript 语法检查与 `git diff --check` 通过。
- 实际 CAS 登录、cookie 导入与 JWT 使用成功；52 门本人课程、6 个学期；TUI 展示全部 52 门课程。
- 完整屏幕录像 713,788,433 字节，ffprobe 确认 H.264 1920×1080 与 AAC、8934.337333 秒；真实 WebUI 独立音频 47,516,114 字节、5924.794838 秒。
- CLI 与 WebUI 重复音频下载成功；源站不可用轨道明确失败；POSIX 取消清理子进程与 HLS 缺分片不误报完成有实际子进程/本地 HTTP 测试。
- 独立审查的五项问题已修复，定向复审未发现新阻断项。Windows 子进程取消没有同等保证，已在 README 标明；人工浏览器登录使用模拟上下文测试，实际认证验收走 CAS 和 cookie 导入。
- 工作保留于 `codex/aita-integration`，未提交、未推送、未部署。临时验收服务器已停止；代码、会话文件及下载结果保留在本工作树。
