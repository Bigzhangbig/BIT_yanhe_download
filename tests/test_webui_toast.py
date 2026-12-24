import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

NODE_HARNESS = r"""
const vm = require("node:vm");
const scriptSource = __SCRIPT_SOURCE__;
const scenarioSource = __SCENARIO_SOURCE__;

const alertMessages = [];
const fetchCalls = [];
const timers = new Map();
let nextTimerId = 1;

function runAllTimers() {
  const pending = Array.from(timers.values());
  timers.clear();
  for (const t of pending) t.fn(...t.args);
}

function matchesSimple(el, selector) {
  if (!el || el.nodeType !== 1) return false;
  selector = selector.trim();
  const tagMatch = selector.match(/^(\*|[a-zA-Z][\w-]*)/);
  let rest = selector;
  if (tagMatch) {
    if (tagMatch[0] !== "*" && el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = selector.slice(tagMatch[0].length);
  }
  const tokenRe = /\.([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]|:([\w-]+)/g;
  let m;
  let consumed = 0;
  while ((m = tokenRe.exec(rest))) {
    if (m.index !== consumed) return false;
    consumed = tokenRe.lastIndex;
    if (m[1]) {
      if (!el.classList.contains(m[1])) return false;
    } else if (m[2]) {
      const attrVal = m[2].startsWith("data-")
        ? el.dataset[m[2].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())]
        : el.getAttribute(m[2]);
      if (m[3] !== undefined) {
        if (String(attrVal) !== m[3]) return false;
      } else if (attrVal === undefined || attrVal === null) {
        return false;
      }
    } else if (m[4] === "checked" && !el.checked) {
      return false;
    }
  }
  return consumed === rest.length;
}

function matchesSelector(el, selector) {
  return selector.split(",").some((part) => matchesSimple(el, part));
}

class Element {
  constructor(tagName, doc) {
    this.nodeType = 1;
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = doc;
    this.parentNode = null;
    this.childNodes = [];
    this.className = "";
    this.dataset = {};
    this.style = {};
    this._attrs = {};
    this._listeners = {};
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.type = "";
    this.title = "";
    this.onclick = null;
    this.onchange = null;
    this.onsubmit = null;
    this.id = "";
    const self = this;
    this.classList = {
      _tokens() { return self.className.split(/\s+/).filter(Boolean); },
      _write(tokens) { self.className = tokens.join(" "); },
      contains(token) { return this._tokens().includes(token); },
      add(...tokens) {
        const list = this._tokens();
        for (const t of tokens) if (!list.includes(t)) list.push(t);
        this._write(list);
      },
      remove(...tokens) { this._write(this._tokens().filter((t) => !tokens.includes(t))); },
      toggle(token, force) {
        const has = this.contains(token);
        const next = force === undefined ? !has : Boolean(force);
        if (next) this.add(token); else this.remove(token);
        return next;
      },
    };
  }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get firstChild() { return this.childNodes[0] || null; }
  get textContent() { return this.childNodes.map((n) => n.textContent || "").join(""); }
  set textContent(value) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    const text = value === undefined || value === null ? "" : String(value);
    if (text) {
      const node = this.ownerDocument.createTextNode(text);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }
  append(...nodes) {
    for (let n of nodes) {
      if (n === null || n === undefined) continue;
      if (typeof n !== "object") n = this.ownerDocument.createTextNode(String(n));
      if (n.parentNode) n.parentNode.removeChild(n);
      n.parentNode = this;
      this.childNodes.push(n);
    }
  }
  appendChild(node) { this.append(node); return node; }
  prepend(...nodes) {
    const created = nodes.map((n) => (typeof n !== "object" ? this.ownerDocument.createTextNode(String(n)) : n));
    for (const n of created) if (n.parentNode) n.parentNode.removeChild(n);
    for (const n of created) n.parentNode = this;
    this.childNodes = [...created, ...this.childNodes];
  }
  removeChild(node) {
    const i = this.childNodes.indexOf(node);
    if (i !== -1) this.childNodes.splice(i, 1);
    node.parentNode = null;
    return node;
  }
  replaceChildren(...nodes) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    this.append(...nodes);
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(node) {
    for (let cur = node; cur; cur = cur.parentNode) if (cur === this) return true;
    return false;
  }
  closest(selector) {
    for (let cur = this; cur && cur.nodeType === 1; cur = cur.parentNode) {
      if (matchesSelector(cur, selector)) return cur;
    }
    return null;
  }
  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType === 1) {
          if (matchesSelector(child, selector)) out.push(child);
          walk(child);
        }
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  setAttribute(name, value) {
    const str = String(value);
    this._attrs[name] = str;
    if (name === "class") this.className = str;
    if (name === "id") this.id = str;
    if (name.startsWith("data-")) {
      this.dataset[name.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = str;
    }
  }
  getAttribute(name) {
    if (name === "class") return this.className || null;
    if (name === "id") return this.id || null;
    return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
  }
  removeAttribute(name) { delete this._attrs[name]; }
  add(option) { this.append(option); }
  addEventListener(type, fn) { (this._listeners[type] || (this._listeners[type] = [])).push(fn); }
  removeEventListener(type, fn) {
    this._listeners[type] = (this._listeners[type] || []).filter((f) => f !== fn);
  }
  dispatchEvent(event) {
    event.target = event.target || this;
    for (const fn of this._listeners[event.type] || []) fn(event);
    const handler = this["on" + event.type];
    if (typeof handler === "function") handler(event);
    return true;
  }
  click() {
    this.dispatchEvent({
      type: "click",
      target: this,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() {},
    });
  }
  focus() { this.ownerDocument.activeElement = this; }
}

const document = {
  activeElement: null,
  createElement(tag) { return new Element(tag, document); },
  createTextNode(text) {
    return { nodeType: 3, textContent: String(text), parentNode: null };
  },
  getElementById(id) {
    const all = document.documentElement.querySelectorAll("*");
    for (const el of all) if (el.id === id) return el;
    return null;
  },
  querySelectorAll(selector) {
    if (matchesSelector(document.documentElement, selector)) return [document.documentElement];
    return document.documentElement.querySelectorAll(selector);
  },
  querySelector(selector) { return document.querySelectorAll(selector)[0] || null; },
  addEventListener() {},
};

document.documentElement = new Element("html", document);
document.head = new Element("head", document);
document.body = new Element("body", document);
document.documentElement.append(document.head, document.body);
document.activeElement = document.body;

function addEl(parent, tag, id, props = {}) {
  const e = document.createElement(tag);
  if (id) e.id = id;
  Object.assign(e, props);
  parent.append(e);
  return e;
}

const pageContainer = addEl(document.body, "div", null, { className: "container" });
addEl(pageContainer, "button", "newTaskButton", { className: "btn blue" });
addEl(pageContainer, "div", "taskList");
const popup = addEl(document.body, "div", "taskPopup", { className: "popup" });
popup.style.display = "none";
const popupContent = addEl(popup, "div", null, { className: "popup-content" });
addEl(popupContent, "span", null, { className: "close" });
const platformSelect = addEl(popupContent, "select", "platform");
platformSelect.value = "yanhe";
const tabBar = addEl(popupContent, "div", null, { className: "tab-bar" });
addEl(tabBar, "button", null, { className: "tab active", dataset: { tab: "search" } });
addEl(tabBar, "button", null, { className: "tab", dataset: { tab: "my" } });
addEl(popupContent, "div", "searchPanel");
addEl(popupContent, "div", "searchResults");
addEl(popupContent, "div", "pagination");
const form = addEl(popupContent, "form", "taskForm");
addEl(form, "input", "courseId", { value: "" });
addEl(form, "p", "auth_prompt");
addEl(form, "input", "auth", { value: "" });
const tracksBox = addEl(form, "div", "aitaTracks");
tracksBox.style.display = "none";
addEl(tracksBox, "input", null, { type: "checkbox", value: "main", checked: true });
addEl(tracksBox, "input", null, { type: "checkbox", value: "vga", checked: false });
const typeGroup = addEl(form, "div", null, { className: "form-group" });
addEl(typeGroup, "select", "downloadType", { value: "1" });
const audioGroup = addEl(form, "div", null, { className: "form-group" });
addEl(audioGroup, "select", "downloadAudio", { value: "2" });
addEl(form, "div", "courseName11");
addEl(form, "div", "professor11");
const courseList = addEl(form, "ul", "courseList");
addEl(courseList, "li", null, { dataset: { value: "1" }, textContent: "请获取课程信息" });
addEl(popupContent, "select", "semesterFilter");
addEl(popupContent, "input", "searchKeyword");

function assert(cond, message) {
  if (!cond) throw new Error(message);
}

const sandbox = {
  console,
  URLSearchParams,
  Option: function Option(text, value) {
    const opt = document.createElement("option");
    opt.textContent = text;
    opt.value = value === undefined ? "" : String(value);
    return opt;
  },
  document,
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn, ms, ...args) => {
    const id = nextTimerId++;
    timers.set(id, { fn, args, ms });
    return id;
  },
  clearTimeout: (id) => { timers.delete(id); },
  fetch: async (url, opts) => {
    fetchCalls.push({ url: String(url), method: opts && opts.method ? opts.method : "GET" });
    const u = String(url);
    if (u.startsWith("/get_status")) return { ok: true, status: 200, json: async () => [] };
    if (u.startsWith("/semesters")) return { ok: true, status: 200, json: async () => ({ code: 0, data: [] }) };
    throw new Error("Unexpected fetch in test: " + u);
  },
};
sandbox.window = sandbox;
sandbox.self = sandbox;
sandbox.alert = (...args) => { alertMessages.push(args.map(String).join(" ")); };
sandbox.__alertMessages = alertMessages;
sandbox.__fetchCalls = fetchCalls;
sandbox.__runAllTimers = runAllTimers;
sandbox.__pendingTimerMs = () => Array.from(timers.values()).map(t => t.ms).sort((a, b) => a - b);
sandbox.assert = assert;

vm.createContext(sandbox);
vm.runInContext(scriptSource, sandbox, { filename: "webui/script.js" });

(async () => {
  try {
    await vm.runInContext("(async () => {\n" + scenarioSource + "\n})()", sandbox, { filename: "scenario.js" });
    if (alertMessages.length !== 0) {
      throw new Error("window.alert was called: " + JSON.stringify(alertMessages));
    }
    console.log(JSON.stringify({ ok: true, alertCalls: alertMessages.length }));
  } catch (err) {
    console.error(JSON.stringify({
      ok: false,
      error: String((err && err.stack) || err),
      alertCalls: alertMessages.length,
      alertMessages,
      toastCount: document.querySelectorAll(".app-toast").length,
    }));
    process.exitCode = 1;
  }
})();
"""

EMPTY_FORM_SCENARIO = r"""
let prevented = false;
await document.getElementById("taskForm").onsubmit({ preventDefault() { prevented = true; } });
assert(prevented, "onsubmit should call preventDefault");
const toasts = document.querySelectorAll(".app-toast");
assert(toasts.length === 1, `expected 1 error toast, got ${toasts.length}`);
const t = toasts[0];
assert(t.classList.contains("app-toast-error"), `expected error class, got class="${t.className}"`);
assert(t.getAttribute("role") === "alert", `expected role=alert, got ${t.getAttribute("role")}`);
assert(t.textContent.includes("请选择课程、课次及至少一个下载轨道"), `unexpected text: ${t.textContent}`);
assert(document.body.contains(t), "toast should be attached under document.body");
assert(t.parentNode && t.parentNode !== document.body, "toast should live inside a lazy container");
assert(window.__fetchCalls.length === 0, `fetch should not fire on validation error: ${JSON.stringify(window.__fetchCalls)}`);

t.remove();
document.getElementById("courseId").value = "123456";
document.getElementById("platform").value = "aita";
document.getElementById("courseList").querySelector("li").classList.add("selected");
document.getElementById("aitaTracks").querySelectorAll("input").forEach((input) => { input.checked = false; });
await document.getElementById("taskForm").onsubmit({ preventDefault() {} });
const aitaToasts = document.querySelectorAll(".app-toast");
assert(aitaToasts.length === 1 && aitaToasts[0].classList.contains("app-toast-error"),
  `expected AITA missing-track error toast, got ${aitaToasts.length}`);
assert(window.__fetchCalls.length === 0, "fetch must not fire when AITA tracks are empty");
"""

NEW_TASK_FAILURE_SCENARIO = r"""
document.getElementById("courseId").value = "12345";
document.getElementById("courseList").querySelector("li").classList.add("selected");
document.getElementById("taskPopup").style.display = "block";
fetch = async (url, opts) => {
  window.__fetchCalls.push({ url: String(url), method: opts && opts.method });
  return { ok: false, status: 400, json: async () => ({ code: 400, msg: "请至少选择一个有效课次" }) };
};
await document.getElementById("taskForm").onsubmit({ preventDefault() {} });
let toasts = document.querySelectorAll(".app-toast");
assert(toasts.length === 1, `expected 1 error toast on non-200, got ${toasts.length}`);
assert(toasts[0].classList.contains("app-toast-error"), `expected error class, got ${toasts[0].className}`);
assert(toasts[0].getAttribute("role") === "alert", "expected role=alert");
assert(toasts[0].textContent.includes("请至少选择一个有效课次"), `expected server msg, got ${toasts[0].textContent}`);
assert(document.getElementById("taskPopup").style.display === "block", "popup must stay open on failure");
assert(window.__fetchCalls.length === 1 && window.__fetchCalls[0].url === "/new_task", "expected one /new_task call");

fetch = async (url, opts) => {
  window.__fetchCalls.push({ url: String(url), method: opts && opts.method });
  return { ok: true, status: 200, json: async () => ({ code: 500, msg: "排队失败" }) };
};
await document.getElementById("taskForm").onsubmit({ preventDefault() {} });
toasts = document.querySelectorAll(".app-toast");
assert(toasts.length === 2, `expected second error toast for status!=success, got ${toasts.length}`);
assert(toasts[1].classList.contains("app-toast-error") && toasts[1].textContent.includes("排队失败"),
  `unexpected second toast: ${toasts[1].className} / ${toasts[1].textContent}`);

fetch = async () => ({ ok: true, status: 200, json: async () => ({ status: "success", task_id: ["u1"] }) });
await document.getElementById("taskForm").onsubmit({ preventDefault() {} });
assert(document.getElementById("taskPopup").style.display === "none", "popup should close on success");
assert(document.querySelectorAll(".app-toast-error").length === 2, "success should not add an error toast");
"""

NEW_TASK_EXCEPTION_SCENARIO = r"""
document.getElementById("courseId").value = "12345";
document.getElementById("courseList").querySelector("li").classList.add("selected");
fetch = async () => { throw new Error("network down"); };
await document.getElementById("taskForm").onsubmit({ preventDefault() {} });
const toasts = document.querySelectorAll(".app-toast");
assert(toasts.length === 1, `expected 1 toast on fetch throw, got ${toasts.length}`);
assert(toasts[0].classList.contains("app-toast-error"), `expected error class, got ${toasts[0].className}`);
assert(toasts[0].getAttribute("role") === "alert", "expected role=alert");
assert(toasts[0].textContent.includes("创建任务失败") && toasts[0].textContent.includes("network down"),
  `unexpected text: ${toasts[0].textContent}`);
assert(document.body.contains(toasts[0]), "toast should be in document");

fetch = async () => ({
  ok: false,
  status: 500,
  json: async () => ({ code: 500, msg: '<img src=x onerror="alert(1)">服务器异常' }),
});
await document.getElementById("taskForm").onsubmit({ preventDefault() {} });
const afterXss = document.querySelectorAll(".app-toast");
const last = afterXss[afterXss.length - 1];
assert(last.textContent.includes('<img src=x onerror="alert(1)">'), "server msg must be kept as literal text");
assert(last.querySelector("img") === null, "toast must not render HTML tags from msg");
"""

SSO_LOGIN_SCENARIO = r"""
function makeLoginButton() {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = "通行密钥登录";
  document.body.append(b);
  return b;
}

async function runCase(platformValue, fetchImpl, expectedKind, expectedPart, checkAuthCleared) {
  document.getElementById("platform").value = platformValue;
  document.getElementById("auth").value = "temporary-credential";
  const button = makeLoginButton();
  document.activeElement = button;
  fetch = fetchImpl;
  await ssoLogin();
  assert(button.disabled === false, `button.disabled not restored for ${expectedKind}/${expectedPart}`);
  assert(button.textContent === "通行密钥登录", `button text not restored: ${button.textContent}`);
  if (checkAuthCleared) {
    assert(document.getElementById("auth").value === "", "auth input should be cleared after response");
  }
  const toasts = document.querySelectorAll(".app-toast");
  assert(toasts.length === 1, `expected 1 toast for ${expectedKind}/${expectedPart}, got ${toasts.length}`);
  const t = toasts[0];
  assert(t.classList.contains(`app-toast-${expectedKind}`),
    `expected app-toast-${expectedKind}, got class="${t.className}" text="${t.textContent}"`);
  const expectedRole = expectedKind === "error" ? "alert" : "status";
  assert(t.getAttribute("role") === expectedRole, `expected role=${expectedRole}, got ${t.getAttribute("role")}`);
  assert(t.textContent.includes(expectedPart), `expected text containing "${expectedPart}", got "${t.textContent}"`);
  document.querySelectorAll(".app-toast").forEach((el) => el.remove());
}

await runCase("yanhe", async () => ({
  ok: true, status: 200, json: async () => ({ code: 0, msg: "登录成功" }),
}), "success", "登录成功", true);

await runCase("yanhe", async () => ({
  ok: true, status: 200, json: async () => ({ code: 403, msg: "登录成功，但课程验证失败" }),
}), "error", "课程验证失败", true);

await runCase("aita", async () => ({
  ok: false, status: 403, json: async () => ({ code: 403, msg: "AITA 认证失败，请重新登录或导入 cookie" }),
}), "error", "AITA 认证失败", true);

await runCase("yanhe", async () => {
  throw new Error("sso network error");
}, "error", "登录失败", false);
"""

TOAST_BEHAVIOR_SCENARIO = r"""
assert(typeof showAppToast === "function", "showAppToast function should exist");
const info = showAppToast("普通提示信息", "info");
assert(document.body.contains(info), "toast must be appended under body");
assert(info.classList.contains("app-toast-info"), `expected info class, got ${info.className}`);
assert(info.getAttribute("role") === "status", `info should use role=status, got ${info.getAttribute("role")}`);
assert(info.textContent.includes("普通提示信息"), "toast message text mismatch");

const closeButton = info.querySelector(".app-toast-close");
assert(closeButton, "toast should expose a .app-toast-close button");
closeButton.click();
assert(!document.body.contains(info), "clicking close button should remove the toast");

const timed = showAppToast("稍后自动消失", "error");
assert(document.body.contains(timed), "timed toast should start attached");
assert(window.__pendingTimerMs().length === 1 && window.__pendingTimerMs()[0] === 5000, `error toast timeout must be 5000ms, got ${JSON.stringify(window.__pendingTimerMs())}`);
window.__runAllTimers();
assert(!document.body.contains(timed), "toast should be removed after its timeout");

const infoTimed = showAppToast("普通信息自动消失", "info");
assert(window.__pendingTimerMs().length === 1 && window.__pendingTimerMs()[0] === 4000, `info toast timeout must be 4000ms, got ${JSON.stringify(window.__pendingTimerMs())}`);
window.__runAllTimers();
assert(!document.body.contains(infoTimed), "info toast should auto close");

const clicked = showAppToast("点击关闭", "success");
assert(clicked.classList.contains("app-toast-success"), "expected success class");
assert(clicked.getAttribute("role") === "status", "success should use role=status");
clicked.click();
assert(!document.body.contains(clicked), "clicking toast should dismiss it");
"""


class WebUiToastTests(unittest.TestCase):
    @classmethod
    def _run_node(cls, scenario):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not available")
        script_source = (ROOT / "webui" / "script.js").read_text(encoding="utf-8")
        js = (
            NODE_HARNESS
            .replace("__SCRIPT_SOURCE__", json.dumps(script_source, ensure_ascii=False))
            .replace("__SCENARIO_SOURCE__", json.dumps(scenario, ensure_ascii=False))
        )
        proc = subprocess.run(
            [node, "-e", js],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        detail = (proc.stderr or proc.stdout).strip()
        if proc.returncode != 0:
            raise AssertionError(f"Node toast scenario failed (exit={proc.returncode}):\n{detail}")
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as exc:
            raise AssertionError(f"Unexpected Node output: {proc.stdout!r} {proc.stderr!r}") from exc
        if payload.get("alertCalls") != 0:
            raise AssertionError(f"window.alert was called: {payload}")

    def test_01_empty_selection_shows_error_toast_without_fetch(self):
        self._run_node(EMPTY_FORM_SCENARIO)

    def test_02_new_task_failure_response_shows_error_toast(self):
        self._run_node(NEW_TASK_FAILURE_SCENARIO)

    def test_03_new_task_exception_shows_error_toast_and_escapes_html(self):
        self._run_node(NEW_TASK_EXCEPTION_SCENARIO)

    def test_04_sso_login_success_and_failure_toasts_and_finally_restore(self):
        self._run_node(SSO_LOGIN_SCENARIO)

    def test_05_toast_dismiss_auto_close_and_info_type(self):
        self._run_node(TOAST_BEHAVIOR_SCENARIO)

    def test_06_no_native_alert_and_css_layers_above_popup(self):
        script_text = (ROOT / "webui" / "script.js").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r"\balert\s*\(", script_text),
            "webui/script.js must not call native alert()",
        )

        css = (ROOT / "webui" / "styles.css").read_text(encoding="utf-8")

        def rule_block(selector):
            match = re.search(
                r"(?<![\w-])" + re.escape(selector) + r"\s*\{([^}]*)\}",
                css,
            )
            self.assertIsNotNone(match, f"missing CSS rule for {selector}")
            return match.group(1)

        def z_index(block):
            m = re.search(r"z-index\s*:\s*(-?\d+)", block)
            self.assertIsNotNone(m, f"missing z-index in block: {block}")
            return int(m.group(1))

        popup_block = rule_block(".popup")
        container_block = rule_block(".app-toast-container")
        toast_block = rule_block(".app-toast")

        self.assertGreater(z_index(container_block), z_index(popup_block))
        self.assertRegex(container_block, r"position\s*:\s*fixed")
        self.assertRegex(container_block, r"pointer-events\s*:\s*none")
        self.assertRegex(container_block, r"bottom\s*:\s*\d+")
        self.assertRegex(container_block, r"left\s*:\s*50%")
        self.assertRegex(toast_block, r"pointer-events\s*:\s*auto")

        backgrounds = []
        for selector in (".app-toast-info", ".app-toast-success", ".app-toast-error"):
            block = rule_block(selector)
            m = re.search(r"background(?:-color)?\s*:\s*([^;]+);", block)
            self.assertIsNotNone(m, f"missing background in {selector}")
            backgrounds.append(m.group(1).strip())
        self.assertEqual(len(set(backgrounds)), 3, f"toast types need distinct colors: {backgrounds}")


if __name__ == "__main__":
    unittest.main()
