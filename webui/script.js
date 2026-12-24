const byId = (id) => document.getElementById(id);
const platform = () => byId("platform").value;
let currentSearchPage = 1;

function showAppToast(message, type = "info") {
  const kind = ["info", "success", "error"].includes(type) ? type : "info";
  let container = byId("app-toast-container");
  if (!container) {
    container = document.createElement("div");
    container.id = "app-toast-container";
    container.className = "app-toast-container";
    document.body.append(container);
  }
  const toast = document.createElement("div");
  toast.className = `app-toast app-toast-${kind}`;
  toast.setAttribute("role", kind === "error" ? "alert" : "status");

  const text = document.createElement("span");
  text.className = "app-toast-message";
  text.textContent = message == null ? "" : String(message);
  const close = document.createElement("button");
  close.type = "button";
  close.className = "app-toast-close";
  close.setAttribute("aria-label", "关闭提示");
  close.textContent = "×";
  toast.append(text, close);

  let removed = false;
  let timer = null;
  const dismiss = () => {
    if (removed) return;
    removed = true;
    clearTimeout(timer);
    toast.remove();
  };
  toast.addEventListener("click", dismiss);
  close.addEventListener("click", dismiss);
  container.append(toast);
  timer = setTimeout(dismiss, kind === "error" ? 5000 : 4000);
  return toast;
}

byId("newTaskButton").onclick = () => { byId("taskPopup").style.display = "block"; loadSemesters(); };
document.querySelector(".close").onclick = () => { byId("taskPopup").style.display = "none"; };

function setupSchoolSearchControls() {
  const container = document.createElement("div");
  container.id = "aitaSchoolOptions";
  container.style.display = "none";
  container.style.margin = "4px 0";

  const scopeLabel = document.createElement("label");
  scopeLabel.style.marginRight = "14px";
  const scopeCheckbox = document.createElement("input");
  scopeCheckbox.type = "checkbox";
  scopeCheckbox.id = "schoolScopeAll";
  scopeLabel.append(scopeCheckbox, document.createTextNode("全校课程"));

  const dateLabel = document.createElement("label");
  dateLabel.style.marginRight = "14px";
  const dateInput = document.createElement("input");
  dateInput.type = "date";
  dateInput.id = "schoolSearchDate";
  dateInput.title = "全校搜索按日期过滤（留空默认今天）；学期筛选对全校搜索不生效";
  dateLabel.append(document.createTextNode("日期 "), dateInput);

  const readyLabel = document.createElement("label");
  const readyCheckbox = document.createElement("input");
  readyCheckbox.type = "checkbox";
  readyCheckbox.id = "schoolReadyOnly";
  readyCheckbox.checked = true;
  readyLabel.append(readyCheckbox, document.createTextNode("仅看有回放"));

  scopeCheckbox.onchange = () => {
    // 日期与"仅看有回放"只对全校搜索生效，未勾选时禁用避免误导
    dateInput.disabled = !scopeCheckbox.checked;
    readyCheckbox.disabled = !scopeCheckbox.checked;
    showResult(scopeCheckbox.checked
      ? "搜索全校课程（按日期，默认今天；学期筛选不适用）后点击选择"
      : "仅搜索当前账号的课程");
  };
  dateInput.disabled = true;
  readyCheckbox.disabled = true;
  container.append(scopeLabel, dateLabel, readyLabel);
  byId("searchPanel").append(container);
}
setupSchoolSearchControls();

function showResult(message) {
  const box = byId("searchResults");
  box.replaceChildren();
  const p = document.createElement("p");
  p.className = "search-hint";
  p.textContent = message;
  box.append(p);
}

function changePlatform() {
  const aita = platform() === "aita";
  byId("aitaSchoolOptions").style.display = aita ? "block" : "none";
  byId("aitaTracks").style.display = aita ? "block" : "none";
  byId("downloadType").closest(".form-group").style.display = aita ? "none" : "block";
  byId("downloadAudio").closest(".form-group").style.display = aita ? "none" : "block";
  document.querySelector('.tab[data-tab="search"]').textContent = aita ? "搜索我的课程" : "搜索课程";
  byId("auth_prompt").textContent = aita ? "AITA 使用独立 cookie；可在此导入，或运行 auth_aita.py" : "旧延河使用独立 Bearer token";
  byId("courseList").replaceChildren();
  showResult(aita ? "仅搜索当前账号的课程" : "搜索课程后点击选择");
  byId("pagination").replaceChildren();
  loadSemesters();
}

function switchTab(tab) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === tab));
  byId("searchPanel").style.display = tab === "search" ? "block" : "none";
  byId("myPanel").style.display = tab === "my" ? "block" : "none";
  showResult("");
  byId("pagination").replaceChildren();
}

async function loadSemesters() {
  const select = byId("semesterFilter");
  select.replaceChildren(new Option("全部学期", ""));
  try {
    const data = await (await fetch(`/semesters?platform=${platform()}`)).json();
    if (data.code === 0) (data.data || []).forEach((s) => select.add(new Option(s.name, s.id)));
  } catch (error) { showResult(`学期读取失败: ${error}`); }
}

async function loadCourses(kind, page = 1) {
  currentSearchPage = page;
  const params = new URLSearchParams({ platform: platform(), page: String(page), page_size: "16" });
  if (kind === "search") {
    params.set("keyword", byId("searchKeyword").value.trim());
    if (platform() === "aita") {
      params.set("scope", byId("schoolScopeAll").checked ? "all" : "mine");
      params.set("date", byId("schoolSearchDate").value || "");
      params.set("ready_only", byId("schoolReadyOnly").checked ? "1" : "0");
    }
    if (byId("semesterFilter").value) params.set("semesters", byId("semesterFilter").value);
  }
  showResult("加载中...");
  try {
    const data = await (await fetch(`/${kind === "my" ? "my_courses" : "search_courses"}?${params}`)).json();
    if (data.code !== 0) { showResult(data.msg || "课程读取失败"); return; }
    renderCourseResults(data.data);
  } catch (error) { showResult(`课程读取失败: ${error}`); }
}
function doSearch(page) { loadCourses("search", page || 1); }
function loadMyCourses(page) { loadCourses("my", page || 1); }
function navigatePage(page) { loadCourses(document.querySelector(".tab.active").dataset.tab, page); }

function renderCourseResults(result) {
  const courses = Array.isArray(result) ? result : result.data || [];
  const box = byId("searchResults");
  box.replaceChildren();
  if (!courses.length) { showResult("未找到相关课程"); byId("pagination").replaceChildren(); return; }
  courses.forEach((course) => {
    const item = document.createElement("div");
    item.className = "course-item";
    const title = document.createElement("div");
    title.className = "course-name";
    title.textContent = course.name_zh || course.name || "未知";
    const meta = document.createElement("div");
    meta.className = "course-meta";
    const professors = (course.professors || []).map((p) => typeof p === "string" ? p : p.name || "").join(", ");
    meta.textContent = [professors, course.college_name, course.school_year, course.semester].filter(Boolean).join(" | ");
    item.append(title, meta);
    item.onclick = () => selectCourse(course.id);
    box.append(item);
  });
  const pagination = byId("pagination");
  pagination.replaceChildren();
  const current = Number(result.current_page || currentSearchPage);
  const last = Number(result.last_page || current);
  if (current > 1) addPageButton("上一页", current - 1);
  const info = document.createElement("span");
  info.className = "page-info";
  info.textContent = `第 ${current} / ${last} 页`;
  pagination.append(info);
  if (current < last) addPageButton("下一页", current + 1);
}
function addPageButton(label, page) {
  const button = document.createElement("button");
  button.className = "page-btn";
  button.textContent = label;
  button.onclick = () => navigatePage(page);
  byId("pagination").append(button);
}
function selectCourse(courseId) {
  byId("courseId").value = String(courseId);
  showResult(`已选择课程 ID: ${courseId}`);
  byId("pagination").replaceChildren();
  fetchCourseNumber();
}

async function fetchCourseNumber() {
  const courseList = byId("courseList");
  courseList.replaceChildren();
  try {
    const response = await fetch("/get_course", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: platform(), course_id: byId("courseId").value,
                             auth: byId("auth").value }),
    });
    byId("auth").value = "";
    const data = await response.json();
    if (!response.ok || data.code !== 0) { byId("auth_prompt").textContent = data.msg || "课程读取失败"; return; }
    byId("courseName11").textContent = `课程名: ${data.courseName || "未知"}`;
    byId("professor11").textContent = `老师: ${data.professor || "未知"}`;
    (data.videoList || []).forEach((lesson, index) => {
      const item = document.createElement("li");
      item.dataset.value = String(index);
      item.textContent = `${lesson.title || "未命名课次"}${lesson.status_label ? ` (${lesson.status_label})` : ""}`;
      item.onclick = () => item.classList.toggle("selected");
      courseList.append(item);
    });
  } catch (error) { byId("auth_prompt").textContent = `课程读取失败: ${error}`; }
}

byId("taskForm").onsubmit = async (event) => {
  event.preventDefault();
  const courseId = byId("courseId").value.trim();
  const selected = Array.from(byId("courseList").querySelectorAll("li.selected"), (li) => li.dataset.value);
  const tracks = Array.from(byId("aitaTracks").querySelectorAll("input:checked"), (input) => input.value);
  if (!courseId || !selected.length || (platform() === "aita" && !tracks.length)) {
    showAppToast("请选择课程、课次及至少一个下载轨道", "error"); return;
  }
  try {
    const response = await fetch("/new_task", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: platform(), course_id: courseId, course_number: selected.join(","),
        tracks: tracks.join(","), download_version: byId("downloadType").value,
        download_audio: byId("downloadAudio").value }) });
    const data = await response.json();
    if (!response.ok || data.status !== "success") { showAppToast(data.msg || "创建任务失败", "error"); return; }
    byId("taskPopup").style.display = "none";
  } catch (error) { showAppToast(`创建任务失败: ${error}`, "error"); }
};

function getDownloadStatusText(task) {
  if (task.canceled) return "已取消";
  if (task.merge_status === -1) return `失败：${task.error || "下载进程失败"}`;
  if (task.merge_status === 2) return "已完成";
  if (task.merge_status === 1) return "合并视频中...";
  return task.cur && task.tot ? `下载中...(${(100 * task.cur / task.tot).toFixed(1)}%)` : "等待中...";
}
async function cancelTask(button) {
  const id = button.dataset.taskUuid;
  await fetch(`/kill_task?uuid=${encodeURIComponent(id)}`);
}
async function refreshTasks() {
  try {
    const tasks = await (await fetch("/get_status")).json();
    const list = byId("taskList");
    const seen = new Set();
    tasks.forEach((task) => {
      seen.add(task.uuid);
      let row = document.getElementById(`${task.uuid}-task`);
      if (!row) {
        row = document.createElement("div");
        row.className = "task";
        row.id = `${task.uuid}-task`;
        const title = document.createElement("span"); title.className = "task-title";
        const status = document.createElement("span"); status.className = "status";
        const button = document.createElement("button"); button.textContent = "×";
        button.className = "cancel-btn"; button.dataset.taskUuid = task.uuid;
        button.onclick = () => cancelTask(button);
        const bar = document.createElement("div"); bar.className = "progress-bar";
        const progress = document.createElement("div"); progress.className = "progress";
        bar.append(progress); row.append(title, status, button, bar); list.prepend(row);
      }
      row.querySelector(".task-title").textContent = `${task.name}（${task.provider === "aita" ? "AITA" : "旧延河"}）`;
      row.querySelector(".status").textContent = getDownloadStatusText(task);
      row.querySelector(".progress").style.width = task.tot ? `${Math.min(100, 100 * task.cur / task.tot)}%` : "0%";
    });
    list.querySelectorAll(".task").forEach((row) => {
      if (!seen.has(row.id.replace(/-task$/, ""))) row.remove();
    });
  } catch (error) { console.error("任务状态读取失败", error); }
}
setInterval(refreshTasks, 1000);
function selectAll(select) { byId("courseList").querySelectorAll("li").forEach((li) => li.classList.toggle("selected", select)); }

async function ssoLogin() {
  const button = document.activeElement;
  button.disabled = true;
  button.textContent = "通行密钥登录中...";
  try {
    const response = await fetch("/sso_login", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ platform: platform(), course_id: byId("courseId").value,
                             auth: byId("auth").value }) });
    byId("auth").value = "";
    const data = await response.json();
    if (response.ok && data.code === 0) { showAppToast(data.msg || "登录完成", "success"); }
    else { showAppToast(data.msg || "登录失败", "error"); }
  } catch (error) { showAppToast(`登录失败: ${error}`, "error"); }
  finally { button.disabled = false; button.textContent = "通行密钥登录"; }
}
byId("searchKeyword").addEventListener("keydown", (event) => {
  if (event.key === "Enter") { event.preventDefault(); doSearch(); }
});
