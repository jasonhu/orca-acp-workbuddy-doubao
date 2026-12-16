# -*- coding: utf-8 -*-
"""doubao_mac_acp.py — 把 macOS 版豆包接成 Orca 原生 agent（ACP over stdio）。

macOS 上的豆包是「原生壳 + 内嵌 Chromium」：
  1. 壳会丢命令行参数，所以调试开关要传给内嵌的 `Doubao Browser`，
     并且必须带 --saman-from-chat=<活 pid> 它才会独立跑。
  2. 不带 URL 启动 → 不建窗口、不抢焦点；窗口由 CDP 建。
  3. 用**独立 profile**（~/Library/Application Support/doubao-bridge），
     和你正在用的豆包互不干扰；profile 里的运行时目录用符号链接指回真实 profile。
  4. 最小化会停渲染（输入落空），所以窗口要留着；headless 会丢登录态，不能用。

本版改成**单窗口 + 磁盘取答案**（实测依据见 README）：

  * 侧栏就是会话列表：`[data-conversation-id="<id>"]` 一行一个会话，
    `[data-conversation-active="true"]` 标当前。点哪条就切到哪条（实测消息确实落进目标会话）。
  * 新会话：真实鼠标点「新工作任务」→ 空白 /chat 页 → 发第一条 → 用会话 id 差集认领。
    （这些按钮要真实鼠标事件，JS .click() 无效。）
  * 答案在本地：`.../agent_mode/workspace/.sessions/<cid>/agents/*/system/trajectory.jsonl`，
    每轮追加 user+assistant（首轮只记 assistant）。读到就整段回给 Orca，
    读不到（普通对话、异常轮）再回退到 DOM。
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

import acp_base                       # 中立的 CDP/页面基座

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.environ.get("MAC_BRIDGE_LOG", os.path.join(HERE, "doubao_bridge.log"))
PORT = int(os.environ.get("MAC_BRIDGE_PORT", "9222"))

BIN = os.environ.get(
    "DOUBAO_BIN",
    "/Applications/Doubao.app/Contents/Helpers/Doubao Browser.app/Contents/MacOS/Doubao Browser",
)
PROFILE = os.environ.get(
    "DOUBAO_PROFILE",
    os.path.expanduser("~/Library/Application Support/doubao-bridge"),
)
# ---- 选择器（豆包 2.39.22 / Chromium 147 实测）----
SEL_EDITOR = ".ProseMirror"
SEL_SEND = '[data-testid="chat_input_send_button"]'
SEL_BREAK = '[data-testid="chat_input_local_break_button"]'
SEL_MODEL = '[data-testid="chat_input_action_model"]'
SEL_MD = ".md-box-root"
SEL_NEW_TASK = '[data-testid="create_office_task_button"]'
SEL_NEW_CHAT = '[data-testid="create_conversation_button"]'
SEL_CONV_ACTIVE = '[data-conversation-active="true"]'

FALLBACK_MODELS = [
    "自动", "DeepSeek V4.1 Flash", "豆包 2.2 Turbo", "豆包 2.1 Lite", "豆包 2.1 Pro",
    "GLM 5.4", "Qwen 4 Max", "Kimi K3.1 Pro", "Kimi K3.1 Pro 高速", "Kimi K3",
    "GLM 5.3", "GLM 5.3 Flash", "DeepSeek V4 Pro", "Qwen 3.8 Max", "Qwen 3.8 Flash",
    "MiniMax M4", "Step 5", "MiMo V2.6 Pro", "MiMo V2.6 Flash",
]
FALLBACK_EFFORTS = ["自动", "低", "中", "高"]

PROMPT_TIMEOUT = int(os.environ.get("MAC_PROMPT_TIMEOUT", "300"))
QUIET_SECONDS = float(os.environ.get("MAC_QUIET_SECONDS", "2.5"))
LAUNCH_WAIT = int(os.environ.get("MAC_LAUNCH_WAIT", "40"))


# Orca 用 `命令 --list-models` 探测模型（kind=command），输出格式是「名称 (id)」，
# id 不能带空格。所以这里统一用 slug 做 id，切模型时再映射回显示名。
def model_slug(name):
    s = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "-", (name or "").strip().lower()).strip("-")
    return s or "model"


def slug_to_name(models, mid):
    for m in models:
        if m == mid or model_slug(m) == mid:
            return m
    return mid


def print_models(models):
    for m in models:
        print("%s (%s)" % (m, model_slug(m)))


# ------------------------------------------------------------------ 基础工具
def log(msg):
    line = "%s pid=%d %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    try:
        sys.stderr.write("[mac-bridge] " + msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


# 本地回环永远不该走代理：环境里一旦有 http_proxy，urllib 会把 127.0.0.1 的请求
# 也送进代理，表现为 502 Bad Gateway（实测踩过）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(path, timeout=5):
    with _OPENER.open("http://127.0.0.1:%d%s" % (PORT, path), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def port_open():
    try:
        _http_json("/json/version", timeout=2)
        return True
    except Exception:
        return False


def app_running():
    try:
        out = subprocess.run(["/usr/bin/pgrep", "-f", "Doubao.app/Contents/MacOS/Doubao"],
                             capture_output=True, text=True, timeout=5)
        return bool((out.stdout or "").strip())
    except Exception:
        return False


# CDP 连接与页面通用操作来自 acp_base（两座桥共用，语义中立）
Cdp = acp_base.Cdp
acp_base.set_port(PORT)


# ------------------------------------------------------------------ 页面
class Page(acp_base.Page):
    """豆包的聊天页：在基座之上补豆包专属动作。"""

    def ready(self, timeout=25):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.has(SEL_EDITOR):
                    return True
            except Exception:
                pass
            time.sleep(0.4)
        return False

    # ---- 输入 ----
    def focus_editor(self):
        return self.click_rect(
            "(()=>{const e=document.querySelector('%s');if(!e)return '';"
            "const r=e.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});})()"
            % SEL_EDITOR, "输入框")

    def draft(self):
        return (self.js("(()=>{const e=document.querySelector('%s');"
                        "return e?(e.innerText||'').trim():'';})()" % SEL_EDITOR) or "")

    def clear_draft(self):
        if not self.draft():
            return
        self.focus_editor()
        self.js("""(()=>{const e=document.querySelector('%s');const s=window.getSelection(),
          r=document.createRange();r.selectNodeContents(e);s.removeAllRanges();s.addRange(r);return 1;})()"""
                % SEL_EDITOR)
        for k in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": k, "key": "Backspace", "code": "Backspace",
                           "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
                          session_id=self.session_id)
        time.sleep(0.3)

    # ---- 正文 ----
    def blocks(self):
        return int(self.js("document.querySelectorAll('%s').length" % SEL_MD) or 0)

    def last_text(self):
        return self.js("(()=>{const m=[...document.querySelectorAll('%s')];"
                       "return m.length?(m[m.length-1].innerText||''):'';})()" % SEL_MD) or ""

    def last_rich(self):
        """返回 (markdown, 纯文本)：每个消息一块，取最后一块就是这条回答的全文。"""
        return self.convert_md(SEL_MD)

    def generating(self):
        try:
            return bool(self.js(
                "(()=>{const b=document.querySelector('%s');"
                "return !!(b&&b.getBoundingClientRect().width>0);})()" % SEL_BREAK))
        except Exception:
            return False

    def stop(self):
        return self.click_rect(
            "(()=>{const b=document.querySelector('%s');if(!b)return '';"
            "const r=b.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});})()"
            % SEL_BREAK, "停止")

    # ---- 模型 / 强度 ----
    def model_button(self):
        try:
            raw = self.js("""(()=>{const b=document.querySelector('%s');if(!b)return '';
              const t=(b.innerText||'').split('\\n').map(s=>s.trim()).filter(Boolean);
              return JSON.stringify({model:t[0]||'', effort:t[1]||''});})()""" % SEL_MODEL)
            return json.loads(raw) if raw else None
        except Exception:
            return None

    def open_model_menu(self, timeout=5.0):
        if self.menu_items():
            return True
        # 实测：不先点一下输入框，模型按钮的点击不会打开菜单（窗口还没进入交互状态）
        try:
            self.focus_editor()
            time.sleep(0.5)
        except Exception:
            pass
        ok = self.click_rect(
            "(()=>{const b=document.querySelector('%s');if(!b)return '';"
            "const r=b.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});})()"
            % SEL_MODEL, "模型按钮")
        if not ok:
            return False
        end = time.time() + timeout
        while time.time() < end:
            if self.menu_items():
                return True
            time.sleep(0.3)
        return False

    def menu_items(self):
        try:
            raw = self.js("""JSON.stringify([...document.querySelectorAll(
              '[role="menuitem"],[role="option"],[role="menuitemradio"],[class*="menu-item"],[class*="MenuItem"]')]
              .filter(e=>{const r=e.getBoundingClientRect();return r.width>60&&r.height>12;})
              .map(e=>{const r=e.getBoundingClientRect();
                return {t:(e.innerText||'').trim().replace(/\\s+/g,' '),
                        x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)};}))""")
            return json.loads(raw or "[]")
        except Exception:
            return []

    def click_menu_item(self, name, tries=4):
        """按文本点菜单项。

        踩过：菜单开合有动画，坐标会漂移——在动画中途取坐标会点到**下面那一项**
        （实测因此从「自动」点成了「豆包 2.2 Turbo」）。所以点之前要求坐标稳定。
        """
        for _ in range(tries):
            raw = self.js("""(()=>{const els=[...document.querySelectorAll('[role="menuitem"]')];
              const e=els.find(x=>{const t=(x.innerText||'').trim().replace(/\\s+/g,' ');
                return t===%r || t.startsWith(%r + ' ');});
              if(!e)return '';const r=e.getBoundingClientRect();
              return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2),
                t:(e.innerText||'').trim().replace(/\\s+/g,' ').slice(0,24)});})()"""
                      % (name, name))
            if not raw:
                time.sleep(0.3)
                continue
            d = json.loads(raw)
            time.sleep(0.28)
            raw2 = self.js("""(()=>{const els=[...document.querySelectorAll('[role="menuitem"]')];
              const e=els.find(x=>{const t=(x.innerText||'').trim().replace(/\\s+/g,' ');
                return t===%r || t.startsWith(%r + ' ');});
              if(!e)return '';const r=e.getBoundingClientRect();
              const x=Math.round(r.x+r.width/2),y=Math.round(r.y+r.height/2);
              const at=document.elementFromPoint(x,y);
              return JSON.stringify({x:x,y:y,ok:!!(at&&(e===at||e.contains(at)))});})()"""
                             % (name, name))
            if not raw2:
                continue
            d2 = json.loads(raw2)
            if not d2.get("ok") or (d2["x"], d2["y"]) != (d["x"], d["y"]):
                continue                    # 还在动 / 命中的不是它，重来
            for k in ("mouseMoved", "mousePressed", "mouseReleased"):
                self.cdp.call("Input.dispatchMouseEvent",
                              {"type": k, "x": d2["x"], "y": d2["y"],
                               "button": "left", "clickCount": 1},
                              session_id=self.session_id)
                time.sleep(0.08)
            return True
        return False

    def dialog_open(self):
        """是否存在模态弹层（付费/开通确认等）。"""
        try:
            return int(self.js("""(()=>{const els=[...document.querySelectorAll(
              '[role="dialog"],[role="alertdialog"],[class*="modal"],[class*="Modal"]')]
              .filter(e=>{const r=e.getBoundingClientRect();return r.width>120&&r.height>80;});
              return els.length;})()""") or 0) > 0
        except Exception:
            return False

    def close_dialog(self):
        """只用 Esc 关弹窗，绝不点里面的任何按钮（防止误开通）。"""
        for k in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": k, "key": "Escape", "code": "Escape",
                           "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27},
                          session_id=self.session_id)
        time.sleep(0.5)

    def selected_model(self):
        try:
            return (self.js("""(()=>{const e=document.querySelector('[data-model-selected="true"]');
              return e?(e.innerText||'').trim().replace(/\\s+/g,' '):'';})()""") or "")
        except Exception:
            return ""

    def set_model(self, name):
        """切模型：点一下 → 0.6 秒内查有没有付费/开通弹窗 → 有就 Esc 取消。

        实测豆包对需要额度的模型会弹一个付费对话框（内容在 iframe 里），
        此时模型不会切换、界面还会抢一次焦点。所以这里必须"点了就跑，见框就撤"。
        """
        opened = False
        for _ in range(2):
            if not self.open_model_menu():
                time.sleep(0.6)
                continue
            opened = True
            if self.click_menu_item(str(name)):
                break
            self.close_dialog()
            time.sleep(0.4)
        if not opened:
            return False, "模型菜单打不开"
        time.sleep(0.8)
        if self.dialog_open():
            self.close_dialog()
            return False, "该模型需要开通或额度，已取消（没有做任何确认）"
        # 菜单点完会关掉，所以用输入框上的模型文字校验（比重新开菜单稳）
        b = self.model_button() or {}
        cur = (b.get("model") or "").strip()
        if cur == name or cur.startswith(name + " "):
            return True, ""
        return False, "菜单点了但没切过去（当前仍是 %r）" % (cur or "?")

    def set_effort(self, name):
        """切推理强度：同样见弹窗就撤。"""
        if not self.open_model_menu():
            return False, "模型菜单打不开"
        target = None
        for it in self.menu_items():
            if it["t"].startswith("推理强度"):
                target = it
                break
        if not target:
            self.close_dialog()
            return False, "找不到推理强度入口"
        self._mouse(target["x"], target["y"], "mouseMoved")
        time.sleep(0.9)
        hit = None
        for it in self.menu_items():
            if it["t"] == name:
                hit = it
                break
        if not hit:
            self.close_dialog()
            return False, "子菜单里没有这一档"
        self._mouse(hit["x"], hit["y"], "mouseMoved")
        time.sleep(0.2)
        self._mouse(hit["x"], hit["y"], "mousePressed")
        self._mouse(hit["x"], hit["y"], "mouseReleased")
        time.sleep(0.8)
        if self.dialog_open():
            self.close_dialog()
            return False, "该强度需要开通或额度，已取消"
        b = self.model_button() or {}
        # 子菜单选完往往还开着，挡住输入框，收掉
        if self.menu_items() or self.dialog_open():
            self.close_dialog()
        return (b.get("effort") == name), (b.get("effort") or "")

    # ---- 侧栏（自检用）----
    def conv_ids(self):
        try:
            raw = self.js("""JSON.stringify([...document.querySelectorAll('[data-conversation-id]')]
              .map(e=>e.getAttribute('data-conversation-id')))""")
            return set(json.loads(raw or "[]"))
        except Exception:
            return set()

    def active_conv(self):
        try:
            return self.js("""(()=>{const e=document.querySelector('[data-conversation-active="true"]');
              return e?e.getAttribute('data-conversation-id'):'';})()""") or ""
        except Exception:
            return ""


# ------------------------------------------------------------------ 浏览器管理
# 首次运行只复制「登录态」这一小撮文件：整份数据目录 1.8G，其中 1.7G 是
# sandbox_runtime / sdk_storage / gecko_cache 这类运行时与缓存，应用会自己重建。
PROFILE_ITEMS = [
    "Local State",
    "Default/Preferences",
    "Default/Cookies",
    "Default/Cookies-journal",
    "Default/Local Storage",
    "Default/IndexedDB",
    "Default/WebStorage",
    "Default/Service Worker",
    "Default/saman_shell_persistent_storage_v1",
    "Default/saman_shell_db_storage",
    "Default/Local Extension Settings",
    "Default/Extension State",
    "Default/Extension Rules",
    "Default/Extension Scripts",
]
# 运行时目录太大，首次不用复制，启动后软链回真实 profile（实测够用）
RUNTIME_LINKS = ["connector_runtime", "sandbox_envs_dir"]


def _cp(src, dst):
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)


def make_profile():
    real = os.path.expanduser("~/Library/Application Support/Doubao")
    for item in PROFILE_ITEMS:
        s, d = os.path.join(real, item), os.path.join(PROFILE, item)
        if not os.path.exists(s):
            continue
        try:
            os.makedirs(os.path.dirname(d), exist_ok=True)
            _cp(s, d)
        except Exception as e:
            log("复制 %s 失败：%r" % (item, e))
    link_runtime()


def link_runtime():
    real = os.path.expanduser("~/Library/Application Support/Doubao/Default")
    for name in RUNTIME_LINKS:
        s, d = os.path.join(real, name), os.path.join(PROFILE, "Default", name)
        try:
            if os.path.exists(s) and not os.path.lexists(d):
                os.makedirs(os.path.dirname(d), exist_ok=True)
                os.symlink(s, d)
        except Exception as e:
            log("链接 %s 失败：%r" % (name, e))


def close_windows():
    """关掉浏览器里所有可见窗口（清残留用；不动进程，下次用会重新建窗）。"""
    if not port_open():
        print("浏览器没在跑，无需清理。")
        return 0
    cdp = Cdp()
    n = 0
    for t in cdp.call("Target.getTargets").get("targetInfos", []):
        if t.get("type") != "page":
            continue
        try:
            cdp.call("Browser.getWindowForTarget", {"targetId": t["targetId"]})
        except Exception:
            continue
        try:
            cdp.call("Target.closeTarget", {"targetId": t["targetId"]})
            n += 1
            print("  关闭", t["targetId"][:6], (t.get("url") or "")[:42])
        except Exception as e:
            print("  关闭失败", t["targetId"][:6], e)
    print("共关闭 %d 个窗口（浏览器进程保留，下次用会重新建窗）" % n)
    return 0


def ensure_browser():
    """端口不通就静默拉起（不带 URL → 不建窗口 → 不抢焦点）。"""
    if port_open():
        return True
    lock_path = os.path.join(HERE, "doubao_launch.lock")
    try:
        lock_fh = open(lock_path, "w")
    except OSError:
        lock_fh = None
    try:
        if lock_fh is not None:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
        if port_open():
            return True
        return _launch_browser()
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
            except Exception:
                pass


def _launch_browser():
    if app_running():
        log("豆包桌面版正在运行；桥用独立 profile，与它并存（已实测）")
    if not os.path.exists(BIN):
        log("找不到内嵌浏览器：%s" % BIN)
        return False
    if not os.path.isdir(PROFILE):
        log("首次运行：生成登录态 profile 到 %s" % PROFILE)
        os.makedirs(os.path.dirname(PROFILE), exist_ok=True)
        make_profile()
    for pat in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        try:
            os.unlink(os.path.join(PROFILE, pat))
        except OSError:
            pass

    keeper = subprocess.Popen(["/bin/sleep", "86400"], start_new_session=True,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    args = [BIN, "--saman-from-chat=%d" % keeper.pid,
            "--remote-debugging-port=%d" % PORT, "--remote-allow-origins=*",
            "--user-data-dir=%s" % PROFILE, "--window-size=1280,900",
            "--no-startup-window",
            "--no-first-run",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble"]
    with open(os.path.join(HERE, "doubao_app.log"), "ab") as errf:
        subprocess.Popen(args, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=errf)
    end = time.time() + LAUNCH_WAIT
    while time.time() < end:
        if port_open():
            log("浏览器已启动（pid 父 %d），端口 %d" % (keeper.pid, PORT))
            return True
        time.sleep(0.5)
    log("浏览器没能在 %d 秒内起来，见 doubao_app.log" % LAUNCH_WAIT)
    return False


def open_chat_window(cdp):
    """建一个可见但后台的窗口，返回 (targetId, sessionId)。"""
    r = cdp.call("Target.createTarget", {
        "url": "doubao://doubao-chat/chat",
        "newWindow": True,
        "background": True,
        "width": 1200, "height": 850,
    }, timeout=30)
    tid = r["targetId"]
    att = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
    return tid, att["sessionId"]


# ------------------------------------------------------------------ 窗口归属
# 每个 Orca 会话一个独立窗口（后台页不渲染、收不到输入，所以不能共用）。
# 登记表记 targetId + 对话 URL：桥重启后复用同一个窗口，窗口丢了也能导航回原对话。
WIN_MAP = os.path.join(HERE, "doubao_windows.json")


def _load_win_map():
    try:
        with open(WIN_MAP, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_win_map(m):
    try:
        tmp = "%s.%d.tmp" % (WIN_MAP, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(m, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, WIN_MAP)
    except Exception as e:
        log("保存窗口表失败：%r" % (e,))


def _norm_url(u):
    return (u or "").split("?")[0].rstrip("/")


# ------------------------------------------------------------------ 会话
class Session:
    def __init__(self, sid):
        self.sid = sid
        self.page = None
        self.first = True
        self.system_prompt = ""
        self.cwd = ""
        self.cancelled = threading.Event()


class Bridge:
    def __init__(self):
        self.sessions = {}
        self.cdp = None
        self.cdp_lock = threading.Lock()
        self.out_lock = threading.Lock()
        self.win_map = _load_win_map()
        self.models = FALLBACK_MODELS
        self.efforts = FALLBACK_EFFORTS

    # ---- CDP ----
    def ensure_cdp(self):
        with self.cdp_lock:
            if self.cdp is not None and not getattr(self.cdp, "dead", False):
                return self.cdp
            if self.cdp is not None:
                try:
                    self.cdp.close()
                except Exception:
                    pass
                self.cdp = None
            if not ensure_browser():
                raise RuntimeError("浏览器没起来（端口 %d 不通）。见 %s/doubao_app.log" % (PORT, HERE))
            self.cdp = Cdp()
            return self.cdp

    # ---- 每会话一个窗口 ----
    def ensure_page(self, s):
        if s.page is not None:
            try:
                if s.page.js("1") == 1:
                    return s.page
            except Exception:
                log("会话 %s 的页面失效，重开窗口" % s.sid)
                s.page = None
        cdp = self.ensure_cdp()
        rec = self.win_map.get(s.sid) or {}
        tid = rec.get("targetId")
        if tid:
            try:
                att = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
                page = Page(cdp, tid, att["sessionId"])
                if page.ready(15):
                    s.page = page
                    log("会话 %s 复用窗口 %s" % (s.sid, tid[:8]))
                    return page
            except Exception:
                pass
        tid, session_id = open_chat_window(cdp)
        page = Page(cdp, tid, session_id)
        if not page.ready(60):
            raise RuntimeError("新窗口里没加载出输入框（浏览器可能没起来）")
        # 有记录就导航回原对话，保住上下文
        expected = rec.get("url")
        restored = False
        if expected:
            try:
                cdp.call("Page.navigate", {"url": expected}, session_id=page.session_id, timeout=30)
                restored = page.ready(30)
                log("会话 %s 新窗口已导航回原对话 %s" % (s.sid, _norm_url(expected).split("/chat/")[-1][:16]))
            except Exception as e:
                log("导航回原对话失败：%r" % (e,))
        if not restored:
            # 上下文没了，下一轮要把工作目录重新告诉它
            s.first = True
        s.page = page
        self.win_map[s.sid] = {"targetId": tid, "url": expected or ""}
        _save_win_map(self.win_map)
        log("会话 %s 新窗口 %s" % (s.sid, tid[:8]))
        return page

    def remember_url(self, s):
        try:
            href = s.page.js("location.href") or ""
        except Exception:
            return
        if "/chat/" in href and href.rstrip("/").split("/chat/")[-1]:
            self.win_map[s.sid] = {"targetId": s.page.target_id, "url": href}
            _save_win_map(self.win_map)

    # ---- 传输 ----
    def send(self, obj):
        with self.out_lock:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def reply(self, rid, result=None, error=None):
        if rid is None:
            return
        if error is not None:
            self.send({"jsonrpc": "2.0", "id": rid, "error": error})
        else:
            self.send({"jsonrpc": "2.0", "id": rid, "result": result or {}})

    def chunk(self, sid, text):
        if text:
            self.notify("session/update", {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk",
                           "content": {"type": "text", "text": text}},
            })

    # ---- 配置项 ----
    def read_config(self, page):
        b = page.model_button() if page else None
        if b:
            m, e = (b.get("model") or "").strip(), (b.get("effort") or "").strip()
            # 空白页上按钮可能只显示强度（实测出现过 model='低'），做过校验再采用
            if m in FALLBACK_MODELS:
                self.model = m
            elif not self.model:
                self.model = FALLBACK_MODELS[0]
            if e in FALLBACK_EFFORTS:
                self.effort = e
            elif not self.effort:
                self.effort = FALLBACK_EFFORTS[0]
        return b

    def config_options(self):
        return [
            {"id": "mode", "name": "权限模式", "type": "select", "category": "mode",
             "currentValue": "default",
             "options": [{"value": "default", "name": "按需确认"},
                         {"value": "fullAccess", "name": "完全访问"}]},
            {"id": "model", "name": "模型", "type": "select", "category": "model",
             "currentValue": getattr(self, "model", "") or FALLBACK_MODELS[0],
             "options": [{"value": m, "name": m} for m in FALLBACK_MODELS]},
            {"id": "effort", "name": "推理强度", "type": "select", "category": "thought_level",
             "currentValue": getattr(self, "effort", "") or FALLBACK_EFFORTS[0],
             "options": [{"value": e, "name": e} for e in FALLBACK_EFFORTS]},
        ]

    # ---- 发送 ----
    def build_question(self, s, text):
        if not s.first:
            return text
        pre = ""
        if s.cwd:
            pre = ("【工作目录】你当前的工作目录是 %s 。\n"
                   "读写文件、执行命令都以它为基准；用户说「当前目录 / 这里 / 这个项目」时指的就是它。\n"
                   "执行 shell 命令前先 cd 到该目录（例如 `cd <目录> && 你的命令`），不要用默认目录。\n"
                   "不要用豆包自己的聊天目录（~/Doubao/chats/...）当工作目录。\n\n" % s.cwd)
        head = (s.system_prompt or "").strip()
        if len(head) > 3000:
            head = head[:3000] + "\n……（其余设定已省略）"
        parts = []
        if pre:
            parts.append(pre.rstrip())
        if head:
            parts.append(head)
        parts.append("【用户消息】\n" + text)
        return "\n\n".join(parts)

    def send_prompt(self, s, page, text):
        # 切完模型/强度后菜单可能还挂着，挡住输入框；先清掉再写
        try:
            if page.dialog_open() or page.menu_items():
                page.close_dialog()
                time.sleep(0.2)
        except Exception:
            pass
        question = self.build_question(s, text)
        page.clear_draft()
        if not page.focus_editor():
            raise RuntimeError("点不到输入框")
        page.insert(question)
        time.sleep(0.4)
        if not page.draft():
            raise RuntimeError("文字没写进输入框（窗口可能被最小化）")
        if page.js("""(()=>{const b=document.querySelector('%s');
            if(!b)return 'no';b.click();return 'ok';})()""" % SEL_SEND) != "ok":
            page.enter()
        sent = False
        for _ in range(40):
            time.sleep(0.25)
            if not page.draft():
                sent = True
                break
        if not sent:
            raise RuntimeError("发送失败（草稿还留在输入框里）")
        s.first = False
        log("会话 %s 已发送（%d 字）" % (s.sid, len(question)))
        for _ in range(8):
            time.sleep(0.4)
            self.remember_url(s)
            if self.win_map.get(s.sid, {}).get("url"):
                break

    # ---- 等答案：纯 DOM ----
    def wait_dom(self, s, page, prev_md):
        """等到「生成结束 + 正文变了 + 静止 QUIET 秒」；取最后一个 .md-box-root 的整段。"""
        last, stable, t0 = None, None, time.time()
        while time.time() - t0 < PROMPT_TIMEOUT:
            if s.cancelled.is_set():
                try:
                    page.stop()
                except Exception:
                    pass
                return None
            time.sleep(0.7)
            try:
                md, plain = page.last_rich()
            except Exception:
                continue
            if not plain or md == prev_md:
                last, stable = None, None
                continue
            if page.generating():
                last, stable = md, None
                continue
            if md == last:
                if stable is None:
                    stable = time.time()
                elif time.time() - stable >= QUIET_SECONDS:
                    return md
            else:
                last, stable = md, None
        return None

    # ---- 一轮 ----
    def run_turn(self, sid, rid, text):
        s = self.sessions.get(sid)
        if not s:
            self.reply(rid, error={"code": -32602, "message": "unknown sessionId"})
            return
        try:
            page = self.ensure_page(s)
            try:
                prev_md = (page.last_rich() or ("", ""))[0]
            except Exception:
                prev_md = ""
            self.send_prompt(s, page, text)
            # 防误跳：万一页面跑到了付费/会员页，导航回我们的对话再继续
            try:
                href = page.js("location.href") or ""
                if any(k in href.lower() for k in ("pay", "vip", "member", "subscribe", "topup", "billing")):
                    log("WARN 页面跳到 %r，导航回聊天页" % href[:80])
                    want = (self.win_map.get(s.sid) or {}).get("url")
                    if want:
                        page.cdp.call("Page.navigate", {"url": want}, session_id=page.session_id, timeout=30)
                        page.ready(20)
            except Exception:
                pass
            ans = self.wait_dom(s, page, prev_md)
            if s.cancelled.is_set():
                self.reply(rid, {"stopReason": "cancelled"})
                return
            if ans:
                self.chunk(sid, ans)
            else:
                self.chunk(sid, "（等豆包回答超时，任务可能还在跑）")
            self.read_config(page)
            log("会话 %s 完成（%d 字）" % (sid, len(ans or "")))
            self.reply(rid, {"stopReason": "end_turn"})
        except Exception as e:
            log("本轮失败：%r" % (e,))
            try:
                self.chunk(sid, "（这一轮没办成：%s）" % e)
            except Exception:
                pass
            self.reply(rid, {"stopReason": "end_turn"})

    # ---- 主循环 ----
    def handle(self, msg):
        method, rid, p = msg.get("method"), msg.get("id"), (msg.get("params") or {})

        if method == "initialize":
            self.reply(rid, {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": True,
                                      "promptCapabilities": {"image": False, "audio": False,
                                                             "embeddedContext": True},
                                      "sessionCapabilities": {"delete": {}}},
                "authMethods": [],
            })
            return
        if method == "authenticate":
            self.reply(rid, {})
            return
        if method in ("session/new", "session/load"):
            sid = p.get("sessionId") or ("doubao-mac-%s" % uuid.uuid4().hex[:12])
            try:
                s = Session(sid)
                s.cwd = p.get("cwd") or ""
                meta = p.get("_meta") or {}
                s.system_prompt = (meta.get("systemPrompt") or meta.get("system_prompt") or "")
                page = self.ensure_page(s)
                self.read_config(page)
                self.sessions[sid] = s
                log("session/%s -> %s（窗口 %s，工作目录 %s）"
                    % ("new" if method == "session/new" else "load", sid,
                       page.target_id[:8], s.cwd or "-"))
                self.reply(rid, {"sessionId": sid, "configOptions": self.config_options()})
            except Exception as e:
                log("建会话失败：%r" % (e,))
                self.reply(rid, error={"code": -32603, "message": str(e)[:300]})
            return
        if method in ("session/delete", "session/close"):
            s = self.sessions.pop(p.get("sessionId"), None)
            if s and s.page:
                try:
                    self.ensure_cdp().call("Target.closeTarget", {"targetId": s.page.target_id})
                except Exception:
                    pass
                self.win_map.pop(s.sid, None)
                _save_win_map(self.win_map)
            self.reply(rid, {})
            return
        if method in ("session/set_config_option", "session/update_config", "session/set_mode"):
            cid, val = (p.get("configId") or "mode"), p.get("value")
            s = self.sessions.get(p.get("sessionId"))
            page = s.page if s else None
            try:
                if page and val and cid == "model":
                    ok, why = page.set_model(slug_to_name(FALLBACK_MODELS, str(val)))
                    log("切换模型 %r -> %s（%s）" % (val, ok, why or "ok"))
                    if not ok:
                        self.chunk(p.get("sessionId") or "", "（模型没切换：%s）" % why)
                elif page and val and cid == "effort":
                    ok, why = page.set_effort(slug_to_name(FALLBACK_EFFORTS, str(val)))
                    log("切换强度 %r -> %s（%s）" % (val, ok, why or "ok"))
                    if not ok:
                        self.chunk(p.get("sessionId") or "", "（强度没切换：%s）" % why)
                self.read_config(page)
            except Exception as e:
                log("切换配置失败：%r" % (e,))
            self.reply(rid, {"configOptions": self.config_options()})
            return
        if method == "session/cancel":
            s = self.sessions.get(p.get("sessionId"))
            if s:
                s.cancelled.set()
                try:
                    s.page and s.page.stop()
                except Exception:
                    pass
            self.reply(rid, {})
            return
        if method == "session/prompt":
            sid = p.get("sessionId")
            text = "\n".join(b.get("text") or "" for b in (p.get("prompt") or [])
                             if isinstance(b, dict) and b.get("type") == "text").strip()
            s = self.sessions.get(sid)
            if s:
                s.cancelled.clear()
            if not text:
                self.reply(rid, {"stopReason": "end_turn"})
                return
            threading.Thread(target=self.run_turn, args=(sid, rid, text), daemon=True).start()
            return
        if rid is not None:
            log("未知方法，回空：%s" % method)
            self.reply(rid, {})

    def serve(self):
        log("豆包 mac 桥启动（每会话独立窗口 + DOM 取答案），端口 %d" % PORT)
        while True:
            try:
                raw = sys.stdin.buffer.readline()
            except Exception:
                return
            if not raw:
                log("stdin EOF，退出（窗口保留，下次复用）")
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                log("非 JSON：%s" % line[:120])
                continue
            try:
                self.handle(msg)
            except Exception as e:
                log("处理消息出错：%r" % (e,))
                if msg.get("id") is not None:
                    self.reply(msg["id"], {"stopReason": "end_turn"})


# ------------------------------------------------------------------ 自检
def check():
    if not ensure_browser():
        print("浏览器没起来")
        return 2
    cdp = Cdp()
    target = None
    for t in cdp.call("Target.getTargets").get("targetInfos", []):
        if t.get("type") == "page" and "doubao-chat" in (t.get("url") or ""):
            target = t["targetId"]
            break
    if target:
        att = cdp.call("Target.attachToTarget", {"targetId": target, "flatten": True})
        page = Page(cdp, target, att["sessionId"])
    else:
        tid, sid = open_chat_window(cdp)
        page = Page(cdp, tid, sid)
    print("端口：通")
    print("窗口：%s，编辑器：%s" % (target[:8] if target else "新建", page.ready(30)))
    b = page.model_button()
    print("模型按钮：%s | %s" % ((b or {}).get("model"), (b or {}).get("effort")))
    print("当前会话：%s" % (page.active_conv() or "（空白页）"))
    print("侧栏会话数：%d" % len(page.conv_ids()))
    return 0


def main(argv):
    if "--version" in argv or "-v" in argv:
        print("2.0.0")
        return 0
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    if "--list-models" in argv or "models" in argv:
        print_models(FALLBACK_MODELS)
        return 0
    if "--check" in argv:
        return check()
    if "--close-windows" in argv:
        return close_windows()
    if "--acp" in argv or "acp" in argv or "--acp-transport" in argv:
        Bridge().serve()
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main(sys.argv[1:]))
