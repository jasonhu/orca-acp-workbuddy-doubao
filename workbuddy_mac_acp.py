# -*- coding: utf-8 -*-
"""workbuddy_mac_acp.py — 把 macOS 版 WorkBuddy 接成 Orca 原生 agent（ACP over stdio）。

设计要点（全部来自实测）：

  1. **不抢焦点**：全程不调用 activate。切会话/输入/发送都用页面内 JS 或 CDP 事件，
     实测在 Orca 前台时同样生效。唯一前提：WorkBuddy 窗口别最小化（最小化后停渲染）。
  2. **会话身份**用 `data-conversation-id`，与 `workbuddy.db` 的 `sessions.id` 一致。
     注意 `localStorage['claw.activeConversationId']` 是**过期**的，不能用来判断当前会话。
  3. **发送**：JS 点「新建任务」→ JS 聚焦编辑器 → Input.insertText → JS 点「发送」。
     会话是发出第一条消息才创建的，所以用「发送前后 DB 的 id 差集」认领新会话。
  4. **等答案**：不碰界面，轮询 `sessions.status`：working → completed。
  5. **取答案**：读 `~/.workbuddy/projects/*/<cid>.jsonl` 里最后一条
     `type=message, role=assistant` 的 `content[].text`（Markdown 原文）。
     所以切走之后照样能拿到，不需要把界面切回去。
  6. 没有逐字流式：transcript 是回合级写入，正文整段回给 Orca。
  7. **语义事件**：逐行读 transcript 的 reasoning / function_call /
     function_call_result，分别发 agent_thought_chunk / tool_call /
     tool_call_update，让 Orca 把思考与工具调用折叠进统一区域（对齐原生
     agent 的显示）；正文 message/assistant 仍走 agent_message_chunk，不重复。
     靠 seen_ids 逐行去重，多轮/并发不重放。

用法：
    python3 workbuddy_mac_acp.py --check
    python3 workbuddy_mac_acp.py --acp
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import acp_base as base               # 中立的 CDP/ACP 基座

PORT = int(os.environ.get("WB_MAC_PORT", "9223"))
HERE = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.environ.get("WB_MAC_LOG", os.path.join(HERE, "workbuddy_bridge.log"))
APP = "/Applications/WorkBuddy.app/Contents/MacOS/Electron"
DATA = os.path.expanduser("~/.workbuddy")
DB = os.path.join(DATA, "workbuddy.db")
PROJECTS = os.path.join(DATA, "projects")

SEL_NEW = 'button[aria-label="新建任务"]'
SEL_EDITOR = '[contenteditable="true"]'
# 优先取对话输入区里的那个编辑器：页面上还有搜索框等 contenteditable
JS_ED = ("(document.querySelector('[data-testid=\"conversation-input\"] [contenteditable=\"true\"]')"
         "||document.querySelector('[contenteditable=\"true\"]'))")
SEL_SEND = 'button[aria-label="发送"]'
SEL_MD = ".cr-markdown"
SEL_CARD = ".cb-agent-card"

# AskUserQuestion 确认框（CDP 实测 DOM，WorkBuddy 5.13.1 / Electron 37）：
#   根容器 ._questionFloating_*（浮层，class 带哈希后缀，用前缀匹配）
#   标题 ._title_* / 分页 ._pageInfo_*（文本形如 "2/3"）/ 上一题下一题 button[aria-label]
#   选项文本 span[data-opt-key="q_0-opt-1"]（按 DOM 顺序 = 选项序号），
#     点击落在父级 [role=button] 的 optionItem 上；单击后前端 120ms 自动翻下一题。
#   全部跳过 button._skipAllBtn_*[aria-label="全部跳过"]
# 源码证实：optKey=`${题目id}-opt-${n}`；题目 id 不固定，故点击按序号不按文本/前缀。
SEL_QUESTION = '[class*="_questionFloating_"]'
SEL_Q_PAGEINFO = '[class*="_pageInfo_"]'
SEL_Q_OPTKEY = '[data-opt-key]'          # 选项文本 span，按 DOM 顺序 = 选项序号
SEL_Q_SKIPALL = '[class*="_skipAllBtn_"]' # 「全部跳过」按钮

# AskUserQuestion 转发总开关：默认开；Orca 不支持 form 时可用 WB_MAC_PERM=0 关掉。
# 环境变量沿用历史名 WB_MAC_PERM / WB_MAC_PERM_TIMEOUT，保证已有配置兼容。
ASK_FORM_ENABLED = os.environ.get("WB_MAC_PERM", "1") not in ("0", "false", "False")
# AskUserQuestion 是「人在回路」交互：用户可能切走、思考几分钟才在 Orca 点选项。
# 旧默认 120s 太短——现场实测用户点击抵达时等待窗口已关闭，回复被当未知方法丢弃，
# WorkBuddy 端没人回填点击 → 问题框一直挂着。放宽到 30 分钟，并保留迟到回填兜底。
ASK_FORM_TIMEOUT = int(os.environ.get("WB_MAC_PERM_TIMEOUT", "1800"))  # 主等待秒数
ELICIT_GRACE = int(os.environ.get("WB_MAC_ELICIT_GRACE", "600"))       # 超时后仍接受迟到回填的秒数
ASK_ID_BASE = 1_000_000         # 桥发给 client 的 form 请求 id 起点，避开 client 自己的 1,2,3…

UI_LOCK_FILE = os.path.join(HERE, "workbuddy_ui.lock")
SESSIONS_FILE = os.path.join(HERE, "workbuddy_sessions.json")
# 持久化推送游标：cid -> {"pushed": [已推给 Orca 的 transcript 行 id]}。
# 关键：kill 掉桥进程后内存 seen_ids 全丢，但 WorkBuddy 还在继续写那一轮；
# 靠这份文件，重启后能把"已产出但没推过"的行接着推给 Orca（带备注）。
PUSH_FILE = os.path.join(HERE, "workbuddy_push_state.json")
# 简单模式：发送新消息前先等 WorkBuddy 空闲（status != working），
# 避免新问题在 WorkBuddy 里排队、与上一轮串在一起。超时仍继续发，不卡死。
IDLE_WAIT = int(os.environ.get("WB_MAC_IDLE_WAIT", "300"))
CATCHUP_NOTE = "【续推】上一轮在中断后 WorkBuddy 已完成、但尚未送达的内容：\n\n"
CANCEL_NOTE = "【已取消】以下是取消前 WorkBuddy 已完成的内容：\n\n"
# 实测读到的完整清单（探测 --list-models 时用；运行时仍以界面为准）
FALLBACK_MODELS = [
    "快速", "均衡", "极致", "Hy4", "Hy4 flash",
    "MiniMax-M4", "MiniMax-M4-Highspeed", "DeepSeek-V4.1-Flash",
    "GLM-5.4", "GLM-5.3", "GLM-5.3-Flash", "GLM-5.3-FlashX", "GLM-5.2",
    "Space-Bunny", "MiniMax-M3.1-Flash", "MiniMax-M3",
    "Kimi-K3.1-Pro-Highspeed", "Kimi-K3.1-Pro", "Kimi-K3", "Kimi-K2.8-Preview",
    "DeepSeek-V4-Pro", "Step-5", "Xiaomi MiMo-V2.6-Pro",
    "deepseek-v4.1-flash", "deepseek-v4-pro",
]

TIMEOUT = int(os.environ.get("WB_MAC_TIMEOUT", "600"))
POLL = float(os.environ.get("WB_MAC_POLL", "1.5"))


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


def log(msg):
    line = "%s pid=%d %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass
    try:
        sys.stderr.write("[wb-mac] " + msg + "\n")
        sys.stderr.flush()
    except Exception:
        pass


# ------------------------------------------------------------------ 本地库
def db_ids():
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=3)
    try:
        return {r[0] for r in con.execute("select id from sessions")}
    finally:
        con.close()


def db_row(cid):
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=3)
    try:
        r = con.execute("select status,title from sessions where id=?", (cid,)).fetchone()
        return (r[0], r[1]) if r else (None, None)
    finally:
        con.close()


def load_cid_map():
    try:
        with open(SESSIONS_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_cid_map(m):
    try:
        tmp = "%s.%d.tmp" % (SESSIONS_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(m, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, SESSIONS_FILE)
    except Exception as e:
        log("保存会话表失败：%r" % (e,))


def load_push_state():
    """读持久化推送游标：cid -> {"pushed": [行 id, ...]}。"""
    try:
        with open(PUSH_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_push_state(st):
    """原子落盘推送游标（每个 cid 只留去重后的 id 列表）。"""
    try:
        clean = {}
        for cid, rec in st.items():
            if isinstance(rec, dict):
                clean[cid] = {"pushed": list(dict.fromkeys(rec.get("pushed") or []))}
        tmp = "%s.%d.tmp" % (PUSH_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False)
        os.replace(tmp, PUSH_FILE)
    except Exception as e:
        log("保存推送游标失败：%r" % (e,))


def transcript_file(cid):
    if not cid:
        return None
    fs = glob.glob(os.path.join(PROJECTS, "*", "%s.jsonl" % cid))
    return fs[0] if fs else None


def transcript_answer(cid):
    """读该会话最后一条助手消息的纯文本（Markdown 原文）。"""
    f = transcript_file(cid)
    if not f:
        return ""
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except Exception:
        return ""
    for ln in reversed(lines):
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if d.get("type") != "message" or d.get("role") != "assistant":
            continue
        c = d.get("content") or []
        blocks = c if isinstance(c, list) else (json.loads(c) if isinstance(c, str) else [])
        return "".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
    return ""


def read_rows(cid):
    """读原始 transcript 行（dict），用于按步骤流式回吐。"""
    f = transcript_file(cid)
    if not f:
        return []
    rows = []
    try:
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    except OSError:
        return []
    return rows


def row_text(r):
    """assistant 消息的正文（没有就返回空）。"""
    if r.get("type") != "message" or r.get("role") != "assistant":
        return ""
    c = r.get("content")
    if isinstance(c, list):
        return "".join(b.get("text", "") for b in c if isinstance(b, dict)).strip()
    return str(c or "").strip()


# ---- 语义事件辅助：把 reasoning/tool 记录翻成 ACP 语义事件 ----
_KIND_BY_NAME = [
    (("bash", "shell", "execute", "terminal", "run"), "execute"),
    (("read", "cat", "view", "get", "open"), "read"),
    (("write", "edit", "patch", "replace", "modify"), "edit"),
    (("grep", "glob", "search", "find", "list"), "search"),
    (("webfetch", "websearch", "fetch", "http", "browse"), "fetch"),
    (("delete", "remove", "rm"), "delete"),
    (("move", "rename", "mv"), "move"),
    (("think", "plan"), "think"),
]


def infer_kind(name):
    n = (name or "").lower()
    for keys, kind in _KIND_BY_NAME:
        if any(k in n for k in keys):
            return kind
    return "other"


def reasoning_text(r):
    """reasoning 记录的思考正文：rawContent / content 两处都找。"""
    out = []
    for key in ("rawContent", "content"):
        for b in (r.get(key) or []):
            if isinstance(b, dict) and b.get("type") in ("reasoning_text", "text", "output_text"):
                t = b.get("text")
                if t:
                    out.append(t)
    return "".join(out).strip()


def result_text(r):
    out = r.get("output")
    if isinstance(out, dict):
        return (out.get("text") or "").strip()
    return str(out).strip() if out else ""


# ------------------------------------------------------------------ 应用
def port_open():
    try:
        base.set_port(PORT)
        base.http_json("/json/version", timeout=2)
        return True
    except Exception:
        return False


def ensure_app():
    if port_open():
        return True
    for n in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        try:
            os.unlink(os.path.join(DATA, "app", n))
        except OSError:
            pass
    if not os.path.exists(APP):
        log("找不到 WorkBuddy")
        return False
    log("启动 WorkBuddy（带调试端口，不激活窗口）")
    with open(os.path.join(HERE, "workbuddy_app.log"), "ab") as errf:
        subprocess.Popen([APP, "--remote-debugging-port=%d" % PORT,
                          "--remote-allow-origins=*",
                          # 窗口被别的应用挡住时也继续渲染，否则输入会落空
                          "--disable-backgrounding-occluded-windows",
                          "--disable-renderer-backgrounding"],
                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=errf)
    end = time.time() + 60
    while time.time() < end:
        if port_open():
            return True
        time.sleep(0.5)
    return False


def app_page(cdp):
    pages = [t for t in cdp.call("Target.getTargets").get("targetInfos", [])
             if t.get("type") == "page"]
    for t in pages:
        if "index.html" in (t.get("url") or ""):
            return t["targetId"]
    return pages[0]["targetId"] if pages else None


# ------------------------------------------------------------------ 页面
class WBPage(base.Page):
    # ---- 基础 ----
    def ready(self, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.has(SEL_EDITOR):
                    return True
            except Exception:
                pass
            time.sleep(0.4)
        return False

    def titlebar(self):
        try:
            return self.js("""(()=>{const e=[...document.querySelectorAll('[data-testid*="titlebar"] *')]
              .map(x=>(x.innerText||'').trim()).filter(t=>t.length>1&&t.length<40);
              return e.length?e[0]:'';})()""") or ""
        except Exception:
            return ""

    def cards(self):
        try:
            raw = self.js("""JSON.stringify([...document.querySelectorAll('%s')]
              .map(c=>({id:c.getAttribute('data-conversation-id')||'',
                        text:(c.innerText||'').trim().replace(/\\s+/g,' ')})))""" % SEL_CARD)
            return json.loads(raw) if raw else []
        except Exception:
            return []

    # ---- 不激活窗口的动作 ----
    def focus_editor(self):
        try:
            return bool(self.js("(()=>{const e=%s;if(!e)return 0;e.focus();return 1;})()" % JS_ED))
        except Exception:
            return False

    def insert(self, text):
        self.cdp.call("Input.insertText", {"text": text}, session_id=self.session_id)

    def editor_empty(self):
        """Slate 的空态标记；比 innerText 长度可靠（占位符也算 innerText）。"""
        try:
            return bool(self.js("""(()=>{const e=%s;return !!(e&&e.querySelector('[data-cb-empty-leaf="true"]'));})()""" % JS_ED))
        except Exception:
            return True

    def draft_len(self):
        try:
            return int(self.js("(()=>{const e=%s;return e?(e.innerText||'').trim().length:0;})()" % JS_ED) or 0)
        except Exception:
            return 0

    def clear_draft(self):
        if self.editor_empty():
            return
        self.focus_editor()
        self.js("""(()=>{const e=%s;const s=window.getSelection(),
          r=document.createRange();r.selectNodeContents(e);s.removeAllRanges();s.addRange(r);return 1;})()"""
                % JS_ED)
        for k in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": k, "key": "Backspace", "code": "Backspace",
                           "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
                          session_id=self.session_id)
        time.sleep(0.3)

    def click_js(self, selector):
        """页面内点击：不需要窗口焦点，实测比坐标点击可靠。"""
        try:
            return self.js("(()=>{const b=document.querySelector('%s');"
                           "if(!b)return 'no';b.click();return 'ok';})()" % selector) == "ok"
        except Exception:
            return False

    # ---- AskUserQuestion 确认框 ----
    def question_present(self):
        """当前是否弹着确认框。"""
        try:
            return bool(int(self.js("document.querySelectorAll('%s').length" % SEL_QUESTION) or 0))
        except Exception:
            return False

    def question_snapshot(self):
        """读当前弹框：返回 {page:'1/3', q:题目文本, options:[选项文本...]} 或 None。

        data-opt-key 的 span 按 DOM 顺序渲染（源码 ye.map((t,n)=>...)），
        第 n 个即第 n 个选项；这里只读文本，点击靠序号，不靠文本匹配。
        """
        js = r"""(()=>{const r=document.querySelector('%s');if(!r)return null;
          const pi=r.querySelector('%s'),ti=r.querySelector('[class*="_title_"]');
          const opts=[...r.querySelectorAll('%s')].map(s=>(s.innerText||'').trim());
          return JSON.stringify({page:pi?(pi.innerText||'').trim():'',
                                 q:ti?(ti.innerText||'').trim():'',options:opts});})()""" % (
            SEL_QUESTION, SEL_Q_PAGEINFO, SEL_Q_OPTKEY)
        try:
            raw = self.js(js)
            return json.loads(raw) if raw and raw != "null" else None
        except Exception:
            return None

    def click_question_option(self, idx):
        """按选项序号点击（0-based）。点 optionItem 的 [role=button]，不是 span。

        源码：onClick 挂在 optionItem(role=button) 上，data-opt-key 在其子 span。
        """
        js = r"""(()=>{const r=document.querySelector('%s');if(!r)return 'no-dialog';
          const spans=[...r.querySelectorAll('%s')];const s=spans[%d];
          if(!s)return 'no-opt';const b=s.closest('[role="button"]')||s.parentElement;
          if(!b)return 'no-btn';b.click();return 'ok';})()""" % (SEL_QUESTION, SEL_Q_OPTKEY, idx)
        try:
            return self.js(js) == "ok"
        except Exception:
            return False

    def skip_question_all(self):
        """点「全部跳过」——Orca 不回答/超时时的降级，复现原生「未回答继续」。"""
        return self.click_js(SEL_Q_SKIPALL)

    def switch_to(self, cid, timeout=8):
        """只在当前侧栏清单里找这条会话；找不到就返回 False（调用方会新开）。

        按约定：当前清单里没有就算找不到，不做「查看更多 / 滚动 / 搜索」。
        """
        end = time.time() + timeout
        while time.time() < end:
            ok = self.js("""(()=>{const c=document.querySelector('[data-conversation-id="%s"]');
              if(!c)return 'no';c.click();return 'ok';})()""" % cid) == "ok"
            if ok:
                for _ in range(5):
                    time.sleep(0.4)
                    if self.selected_cid() == cid:
                        return True
            time.sleep(0.5)
        return False

    def new_task(self):
        if not self.click_js(SEL_NEW):
            return False
        time.sleep(1.8)
        return self.ready(20)

    def send_js(self):
        return self.click_js(SEL_SEND)

    def done(self):
        try:
            return int(self.js("document.querySelectorAll('.conversation-finished-footer').length") or 0) > 0
        except Exception:
            return False

    def stop_js(self):
        """点「停止」。注意不能用 offsetParent 判可见：这个按钮在 fixed 容器里，
        offsetParent 恒为 null（实测因此一直点不到），改用尺寸判断。"""
        try:
            return self.js("""(()=>{const s=[...document.querySelectorAll('[aria-label*="停止"]')]
              .filter(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0;})[0];
              if(!s)return 'no';s.click();return 'ok';})()""") == "ok"
        except Exception:
            return False

    def current_model(self):
        try:
            aria = self.js("""(()=>{const b=document.querySelector('[aria-label^="Select model"]');
              return b?b.getAttribute('aria-label'):'';})()""") or ""
            return aria.split(":", 1)[1].strip() if ":" in aria else aria.strip()
        except Exception:
            return ""

    def menu_open(self):
        try:
            n = self.js("document.querySelectorAll('[role=\"option\"].cr-model-selector__item').length")
            return int(n or 0) > 0
        except Exception:
            return False

    def close_menu(self):
        """把模型菜单关掉。

        踩过：菜单开着时再点触发器反而是「关闭」，随后读选项就是空的（切模型因此失败）。
        """
        if not self.menu_open():
            return
        for k in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": k, "key": "Escape", "code": "Escape",
                           "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27},
                          session_id=self.session_id)
        time.sleep(0.4)
        if self.menu_open():
            self.click_js('[aria-label^="Select model"]')
            time.sleep(0.4)

    def open_menu(self, timeout=4.0):
        self.close_menu()
        if not self.click_js('[aria-label^="Select model"]'):
            return False
        end = time.time() + timeout
        while time.time() < end:
            if self.menu_open():
                return True
            time.sleep(0.25)
        return False

    def models(self):
        """点开模型菜单，读出 [{name, credits, selected}]；读完关掉。"""
        try:
            if not self.open_menu():
                return []
            raw = self.js("""JSON.stringify([...document.querySelectorAll('[role="option"].cr-model-selector__item')]
              .map(e=>{const n=e.querySelector('.cr-model-selector__item-name');
                const c=e.querySelector('.cr-model-selector__item-credits');
                return {name:(n?n.innerText:'').trim(), credits:(c?c.innerText:'').trim(),
                        selected:e.getAttribute('aria-selected')==='true'};}))""")
            out = json.loads(raw) if raw else []
        except Exception:
            out = []
        self.close_menu()
        return [x for x in out if x.get("name")]

    def set_model(self, name):
        try:
            if not self.open_menu():
                return False, "打不开模型菜单"

            ok = self.js("""(()=>{const it=[...document.querySelectorAll('[role="option"].cr-model-selector__item')]
              .find(e=>{const n=e.querySelector('.cr-model-selector__item-name');
                        return n&&n.innerText.trim()===%r;});
              if(!it)return 'no';it.click();return 'ok';})()""" % name) == "ok"
            time.sleep(1.5)
            cur = self.current_model()
            return (ok and cur == name), cur
        except Exception as e:
            return False, repr(e)

    def selected_cid(self):
        """当前显示的会话 id（卡片带 _selected_ 类）。比 localStorage 那个键可靠。"""
        try:
            return self.js("""(()=>{const c=document.querySelector('.cb-agent-card[class*="_selected_"]');
              return c?c.getAttribute('data-conversation-id'):'';})()""") or ""
        except Exception:
            return ""


# ------------------------------------------------------------------ ACP
class WBridge:
    def __init__(self):
        self.sessions = {}          # sid -> {cid, new_task, cancelled}
        self.page = None
        self.page_lock = threading.Lock()
        self.ui_lock = threading.RLock()  # 可重入：send_prompt 持锁时会再进 get_page()
        self.out_lock = threading.Lock()
        self.model = ""
        self.mode = "default"
        self.catalog = []          # [{name, credits}]
        self.cid_map = load_cid_map()
        self.pending = {}          # 桥 → 客户端 的请求（比如问题框）的等待表
        self.ask_seq = 0
        self.ask_form_seq = ASK_ID_BASE  # elicitation/create 的请求 id 自增计数
        self.elicit_wait = {}      # req_id -> Event，等待 client 回答 elicitation/create（AskUserQuestion 用）
        self.elicit_ans = {}       # req_id -> 原始回复 msg（含 result / error）
        self.push_state = load_push_state()   # cid -> {pushed:[行id]}，跨进程续推用

    # ---- 传输 ----
    def send(self, obj):
        line = json.dumps(obj, ensure_ascii=False)
        with self.out_lock:
            sys.stdout.write(line + "\n")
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

    def ask(self, sid, title, options, timeout=600):
        """向 Orca 弹一个「问题框」。

        Orca 的约定：`session/request_permission` 且 toolCallId 以 `interaction_` 开头，
        就会渲染成问题（标题 + 选项），回复是 {outcome:{outcome:"selected", optionId}}。
        返回选中的 optionId；取消/超时返回 None。
        """
        self.ask_seq += 1
        rid = "ask-%d-%d" % (os.getpid(), self.ask_seq)
        ev = threading.Event()
        box = []
        self.pending[rid] = (ev, box)
        self.send({
            "jsonrpc": "2.0", "id": rid, "method": "session/request_permission",
            "params": {
                "sessionId": sid,
                "toolCall": {"toolCallId": "interaction_" + rid, "title": title,
                             "kind": "other", "status": "pending"},
                "options": [{"optionId": oid, "name": name, "kind": "allow_once"}
                            for oid, name in options],
            },
        })
        if not ev.wait(timeout):
            self.pending.pop(rid, None)
            return None
        msg = box[0]
        outcome = ((msg.get("result") or {}).get("outcome") or {})
        if outcome.get("outcome") == "selected":
            return outcome.get("optionId")
        return None

    def chunk(self, sid, text):
        if text:
            self.notify("session/update", {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk",
                           "content": {"type": "text", "text": text}},
            })

    # ---- ACP 语义事件：思考 / 工具调用（对应 Orca 的折叠区）----
    def thought(self, sid, text):
        """内部思考 → agent_thought_chunk，Orca 折叠进「思考」区。"""
        if not text:
            return
        self.notify("session/update", {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_thought_chunk",
                       "content": {"type": "text", "text": text}},
        })

    def tool_call(self, sid, r):
        """function_call → tool_call（in_progress）。"""
        cid = r.get("callId") or uuid.uuid4().hex[:12]
        name = r.get("name") or "tool"
        raw = r.get("arguments")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                pass
        self.notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": cid,
                "title": name,
                "name": name,
                "kind": infer_kind(name),
                "status": "in_progress",
                "rawInput": raw,
            },
        })

    def tool_result(self, sid, r):
        """function_call_result → tool_call_update（completed / failed）。"""
        cid = r.get("callId")
        if not cid:
            return
        status = "completed" if r.get("status") == "completed" else "failed"
        self.notify("session/update", {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": cid,
                "status": status,
                "content": [{"type": "content",
                             "content": {"type": "text", "text": result_text(r)}}],
            },
        })

    # ---- 回吐：把 transcript 行推给 Orca，并记入持久化游标 ----
    def emit_rows(self, sid, cid, rows):
        """推一批行（正文/思考/工具），去重靠持久化游标，返回本次推送的事件数。

        与 wait_answer 用同一套推送 + 记账逻辑；区别仅在于这里不判定"本轮完成"。
        kill 重启续推、cancel 补推都走这里，保证推过的行不会再推第二遍。
        """
        rec = self.push_state.setdefault(cid, {"pushed": []})
        pushed = set(rec.get("pushed") or [])
        n = 0
        for r in rows:
            rid = r.get("id")
            if not rid or rid in pushed:
                continue
            pushed.add(rid)
            t = r.get("type")
            txt = row_text(r)
            if txt:
                self.chunk(sid, txt + "\n\n")
                n += 1
                continue
            if t == "reasoning":
                self.thought(sid, reasoning_text(r))
                n += 1
                continue
            if t == "function_call":
                self.tool_call(sid, r)
                n += 1
                continue
            if t == "function_call_result":
                self.tool_result(sid, r)
                n += 1
                continue
            # acp-terminal-state / meta / snapshot 不推内容，但越过即可
        rec["pushed"] = list(pushed)
        if n:
            save_push_state(self.push_state)
        return n

    def catch_up(self, sid, sess):
        """本轮发送前：把"上一轮已落盘但没推过"的行补推给 Orca（带备注）。

        典型场景：kill 桥后 WorkBuddy 把上一轮尾巴继续写完，新桥起来时那些行
        既不在新进程的 seen_ids 里、也从未发给 Orca。靠持久化游标识别：
          - 游标不存在（本桥第一次见这个会话）→ 只建基线，不倒整段历史；
          - 游标存在 → 以"游标最后一行"为锚，向后找到第一条 acp-terminal-state，
            只补这段（游标所在那一轮）的输出行；后面更晚的轮次一律不碰。
        """
        cid = sess.get("cid")
        if not cid:
            return 0
        rows = read_rows(cid)
        if not rows:
            return 0
        OUT = ("reasoning", "function_call", "function_call_result")
        is_out = lambda r: bool(row_text(r) or r.get("type") in OUT)
        terms = [i for i, r in enumerate(rows) if r.get("type") == "acp-terminal-state"]

        rec = self.push_state.get(cid)
        if not rec:
            # 迁移首次：本桥从没有这个会话的游标。把历史全标已推，不倒整段；
            # 若至少两轮，把"最后一完整轮"（terms[-2] 与 terms[-1] 之间）留作待补——
            # kill 常发生在轮尾写完却没送达时，宁可多补一轮也不漏。
            if len(terms) < 2:
                done = [r.get("id") for r in rows if r.get("id") and is_out(r)]
                self.push_state[cid] = {"pushed": done}
                save_push_state(self.push_state)
                return 0
            cut = terms[-2] + 1                       # 倒数第二个结束信号（含）之前的历史
            done = [r.get("id") for r in rows[:cut] if r.get("id") and is_out(r)]
            self.push_state[cid] = {"pushed": done}
            save_push_state(self.push_state)
            # 直接补最后一完整轮：terms[-2]+1 .. terms[-1]
            fresh = [r for r in rows[cut:terms[-1]] if r.get("id") and is_out(r)]
        else:
            # 正常续推：以游标最后一行为锚，补它之后、下一条结束信号之前的输出行。
            pushed = set(rec.get("pushed") or [])
            anchor = -1
            for i, r in enumerate(rows):
                if r.get("id") in pushed:
                    anchor = i
            if anchor < 0:
                return 0
            end = -1
            for i in range(anchor + 1, len(rows)):
                if rows[i].get("type") == "acp-terminal-state":
                    end = i
                    break
            if end < 0:
                return 0          # 这一轮 WorkBuddy 还在写，留给 wait_answer
            fresh = [r for r in rows[anchor + 1:end]
                     if r.get("id") and r.get("id") not in pushed and is_out(r)]

        if not fresh:
            return 0
        log("会话 %s 续推：补发 %d 行未推送内容" % (sid, len(fresh)))
        self.chunk(sid, CATCHUP_NOTE)
        return self.emit_rows(sid, cid, fresh)

    def wait_idle(self, cid, sid):
        """简单模式：发送前等 WorkBuddy 跑完上一轮（status != working）。

        从源头避免新问题在 WorkBuddy 里排队、与上一轮串到同一份 transcript——
        这样 wait_answer 不再需要 conversationRequestId 归属过滤那一大套。
        超时只记日志、继续发送，不把用户卡在这里。
        """
        if not cid:
            return
        deadline = time.time() + IDLE_WAIT
        st = None
        while time.time() < deadline:
            st, _ = db_row(cid)
            if st != "working":
                return
            time.sleep(0.5)
        log("会话 %s 等 WorkBuddy 空闲超时（status=%s），继续发送" % (sid, st))

    # ---- AskUserQuestion：向 client 发 form elicitation 并等回答 ----
    def ask_form(self, sid, questions):
        """把 AskUserQuestion 的全部题目一次性转成 ACP elicitation/create（form 模式）发给 Orca。

        Orca 实测支持 form（回 result:{action,content}），能渲染 enum 选项按钮 +
        string 输入框 + accept/cancel。用 form 替代旧的 request_permission，
        换来「选项 + 取消不选」的原生体验。

        返回 [{"index":..., "text":...}, ...]（handle_question 按此结构点击回填）：
        - content 里每题的值按选项 label 反查 index（WorkBuddy 弹框只能按序点击）；
        - action != accept / 超时 / 报错 / 无法解析 → 返回 None，由 handle_question 点「全部跳过」。
        """
        if not ASK_FORM_ENABLED or not questions:
            return None
        props = {}
        field_map = []  # (field key, [option labels])，供回包按 label 反查 index
        for qi, q in enumerate(questions):
            qtext = q.get("question") or ""
            options = q.get("options") or []
            labels = [(o.get("label") or "") for o in options]
            key = "q%d" % (qi + 1)
            props[key] = {
                "type": "string",
                "title": ("%d. " % (qi + 1)) + qtext[:120],
                "enum": labels,
            }
            field_map.append((key, labels))
        eid = "ask-form-%d" % self.ask_form_seq
        with self.out_lock:
            self.ask_form_seq += 1
            ev = threading.Event()
            self.elicit_wait[eid] = ev
            self.elicit_ans.pop(eid, None)
        self.send({
            "jsonrpc": "2.0", "id": eid, "method": "elicitation/create",
            "params": {
                "sessionId": sid,
                "mode": "form",
                "message": "请选择（共 %d 题）" % len(questions),
                "requestedSchema": {"type": "object", "properties": props},
            },
        })
        log("发 form elicitation #%s：%d 题，等 %ds（迟到宽限 %ds）"
            % (eid, len(questions), ASK_FORM_TIMEOUT, ELICIT_GRACE))
        got = ev.wait(ASK_FORM_TIMEOUT)
        # 主等待超时不立即拆等待表：用户在 Orca 的点击可能正在路上（切窗口/思考慢）。
        # 关键——此刻绝不能点「全部跳过」关掉 WorkBuddy 弹框，否则迟到的点击无处回填。
        # 再给一段宽限期，期间 handle() 仍能把回复投进 elicit_ans 并 set 同一个 ev。
        if not got and ELICIT_GRACE > 0:
            log("elicitation #%s 主等待 %ds 到点，进入 %ds 迟到宽限（保持弹框，不跳过）"
                % (eid, ASK_FORM_TIMEOUT, ELICIT_GRACE))
            got = ev.wait(ELICIT_GRACE)
        msg = self.elicit_ans.pop(eid, {})
        self.elicit_wait.pop(eid, None)
        if not got or not msg:
            log("elicitation #%s 超时/无回复（含宽限）→ 全部跳过" % eid)
            return None
        if msg.get("error"):
            log("elicitation #%s 报错 %r → 全部跳过" % (eid, msg.get("error")))
            return None
        result = msg.get("result") or {}
        action = result.get("action")
        content = result.get("content") or {}
        if action != "accept":
            log("elicitation #%s 用户动作=%r → 全部跳过" % (eid, action))
            return None
        answers = []
        for key, labels in field_map:
            val = content.get(key)
            if val is None or val not in labels:
                log("elicitation #%s 第 %s 题答案 %r 无法匹配 → 全部跳过" % (eid, key, val))
                return None
            answers.append({"index": labels.index(val), "text": val})
        log("elicitation #%s 收到 %d 题答案" % (eid, len(answers)))
        return answers

    def handle_question(self, sid, r):
        """检测到 AskUserQuestion 的 function_call：转发给 Orca → 收到答案 → 点击弹框。

        时序：此刻 WorkBuddy 弹框正停在第 1 题等待（function_call_result 还没写）。
        先把所有题的答案从 Orca 收齐，再回到页面逐题点——点一题 WorkBuddy 自动翻下一题。
        """
        raw = r.get("arguments")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                raw = {}
        questions = (raw or {}).get("questions") or []
        if not questions:
            return

        answers = self.ask_form(sid, questions)
        page = self.page
        if not page:
            return
        with self.ui_lock:
            if answers is None:
                log("elicitation 无答案/取消 → 点「全部跳过」")
                if page.question_present():
                    page.skip_question_all()
                return
            for n, qans in enumerate(answers):
                idx = qans["index"]
                # 等弹框出现并稳定；用 pageInfo 确认是第 n+1 题
                deadline = time.time() + 15
                snap = None
                while time.time() < deadline:
                    if page.question_present():
                        snap = page.question_snapshot()
                        info = (snap or {}).get("page", "")
                        # info 形如 "2/3"；核对当前题号，防止点到残留的上一题
                        m = re.match(r"(\d+)\s*/\s*(\d+)", info)
                        if m and int(m.group(1)) == n + 1:
                            break
                        if not m:            # 读不到分页就不强校验，按序点
                            break
                    time.sleep(0.3)
                if not snap or not (snap.get("options") or []):
                    log("第 %d 题弹框没出现，放弃剩余点击" % (n + 1))
                    return
                if idx >= len(snap["options"]):
                    log("第 %d 题选项 %d 越界（共 %d 项），跳过"
                        % (n + 1, idx, len(snap["options"])))
                    continue
                if not page.click_question_option(idx):
                    log("第 %d 题点选项 %d 失败" % (n + 1, idx))
                    return
                log("第 %d/%d 题点了选项 %d=%s"
                    % (n + 1, len(answers), idx, qans["text"]))
                time.sleep(0.6)   # 等 120ms 自动翻页 + UI 稳定

    # ---- 页面 ----
    def ensure_cdp(self):
        """拿到一条活着的 CDP 连接；页面/连接失效就重连。"""
        page = self.page
        if page is not None and not getattr(page.cdp, "dead", False):
            return page.cdp
        if page is not None:
            log("CDP 连接已失效，重新连接")
            try:
                page.cdp.close()
            except Exception:
                pass
            self.page = None
        if not ensure_app():
            raise RuntimeError("WorkBuddy 没起来（端口 %d）" % PORT)
        base.set_port(PORT)
        self.cdp = base.Cdp()
        return self.cdp

    def get_page(self):
        with self.page_lock:
            if self.page is not None:
                try:
                    if not getattr(self.page.cdp, "dead", False) and self.page.js("1") == 1:
                        return self.page
                except Exception:
                    pass
                log("缓存的页面不可用，重新选")
                self.page = None
            cdp = self.ensure_cdp()
            # 逐个页面试：WorkBuddy 会额外开「搜索浮层」等同源页面，
            # 只看 URL 或只查一次 DOM 都会选错，所以这里要求「真的能就绪」。
            tid = None
            chosen = None
            for t in cdp.call("Target.getTargets").get("targetInfos", []):
                if t.get("type") != "page":
                    continue
                try:
                    att = cdp.call("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})
                    probe = Page(cdp, t["targetId"], att["sessionId"])
                    if probe.ready(6):
                        tid, chosen = t["targetId"], probe
                        break
                except Exception:
                    continue
            if chosen is not None:
                self.page = chosen
                return chosen
            if not tid:
                tid = app_page(cdp)
            if not tid:
                # 端口在、但没有窗口（比如用户把窗口关了）：重启应用让它自己开一个
                log("WorkBuddy 没有可用窗口，重启应用")
                import subprocess as _sp
                _sp.run(["/usr/bin/pkill", "-9", "-f", APP], capture_output=True)
                time.sleep(2)
                for name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
                    try:
                        os.unlink(os.path.join(DATA, "app", name))
                    except OSError:
                        pass
                if not ensure_app():
                    raise RuntimeError("WorkBuddy 重启失败")
                try:
                    cdp.close()
                except Exception:
                    pass
                self.page = None
                base.set_port(PORT)
                cdp = base.Cdp()
                self.cdp = cdp
                tid = app_page(cdp)
                if not tid:
                    raise RuntimeError("WorkBuddy 重启后仍然没有页面")
            page = WBPage(cdp, tid, cdp.call("Target.attachToTarget",
                                             {"targetId": tid, "flatten": True})["sessionId"])
            if not page.ready(60):
                raise RuntimeError("WorkBuddy 界面没加载出输入框（窗口是不是被最小化了？）")
            self.page = page
            self.model = page.current_model() or self.model
            if not self.catalog:
                for attempt in (1, 2, 3):
                    try:
                        with self.ui_lock:
                            self.catalog = page.models()
                    except Exception as e:
                        log("读模型清单失败（第 %d 次）：%r" % (attempt, e))
                    if self.catalog:
                        break
                    time.sleep(1.0)
                if self.catalog:
                    log("读到 %d 个模型，当前 %r" % (len(self.catalog), self.model))
                else:
                    log("模型清单读不到，先只上报当前模型 %r" % (self.model,))
            return page

    def config_options(self):
        models = [m["name"] for m in self.catalog] if self.catalog else []
        if not models:
            models = [self.model] if self.model else ["Hy4 flash"]
        cur = self.model if self.model in models else models[0]
        return [
            {"id": "mode", "name": "权限模式", "type": "select", "category": "mode",
             "currentValue": self.mode,
             "options": [{"value": "default", "name": "每次询问"},
                         {"value": "fullAccess", "name": "完全访问"}]},
            {"id": "model", "name": "模型", "type": "select", "category": "model",
             "currentValue": model_slug(cur),
             "options": [{"value": model_slug(m), "name": m} for m in models]},
        ]

    # ---- 发送（占界面，尽量短）----
    def build_question(self, sess, text):
        """首轮把 Orca 的工作目录告诉 WorkBuddy。

        实测它默认在自己的临时工作区（~/WorkBuddy/<时间戳>）里干活，
        不说明的话问「当前目录/这个项目」它会答那边、文件也读不到。
        """
        if not sess.get("first"):
            return text
        parts = []
        cwd = (sess.get("cwd") or "").strip()
        if cwd:
            parts.append(
                "【工作目录】你当前的工作目录是 %s 。\n"
                "读写文件、执行命令都以它为基准；用户说「当前目录 / 这里 / 这个项目」时指的就是它。\n"
                   "执行 shell 命令前先 cd 到该目录（例如 `cd <目录> && 你的命令`），不要用默认目录。\n"
                "不要用 WorkBuddy 自己的临时工作区（~/WorkBuddy/...）当工作目录。" % cwd)
        head = (sess.get("system_prompt") or "").strip()
        if head:
            parts.append(head[:3000])
        parts.append("【用户消息】\n" + text)
        return "\n\n".join(parts)

    def send_prompt(self, sid, sess, text):
        page = self.get_page()
        # 两个 bot = 两个桥进程，都点同一个窗口；进程内锁不够，再加一把文件锁。
        with self.ui_lock, open(UI_LOCK_FILE, "a+") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
            if not page.ready(20):
                page = self.get_page()
            # 切到本会话的对话
            if sess.get("cid"):
                if not page.switch_to(sess["cid"]):
                    log("会话 %s 的对话 %s 找不到，改开新任务" % (sid, str(sess["cid"])[:8]))
                    sess["cid"] = None
                    sess["first"] = True
                    self.cid_map.pop(sid, None)
                    try:
                        save_cid_map(self.cid_map)
                    except Exception:
                        pass
                    if not page.new_task():
                        raise RuntimeError("旧对话找不到，新任务也开不了")
                    self.chunk(sid, "（原对话在侧栏里找不到了，已新开一个）")
            elif sess.get("new_task"):
                if not page.new_task():
                    raise RuntimeError("点不到「新建任务」")
                sess["new_task"] = False

            # 简单模式：先等 WorkBuddy 跑完上一轮，再把上一轮遗留的未推送内容
            # 补推给 Orca（带备注）。这样新问题不会排队，也不用再按 req 归属过滤。
            self.wait_idle(sess.get("cid"), sid)
            self.catch_up(sid, sess)
            # 发送前记下已有行 id：这一轮新增的才回吐（发送后再记会吞掉第一步）
            sess["seen_ids"] = {r.get("id") for r in read_rows(sess.get("cid")) if r.get("id")}
            text = self.build_question(sess, text)
            before = db_ids()
            # 防串轮：记下发送前的记录大小与上一轮答案，完成判定必须"变大且不同"
            page.clear_draft()
            if not page.focus_editor():
                raise RuntimeError("聚焦不到输入框")
            page.insert(text)
            time.sleep(0.6)
            digest = re.sub(r"\s+", "", text)[:10]
            got = re.sub(r"\s+", "", page.js(
                "(()=>{const e=%s;return e?e.innerText:'';})()" % JS_ED) or "")
            if page.editor_empty() or (digest and digest not in got):
                raise RuntimeError("文字没进输入框（窗口可能被最小化/被挡住）")

            if not page.send_js():
                raise RuntimeError("点不到发送键")

            sess["sent"] = True
            sess["first"] = False          # 前言只发首轮
            log("会话 %s 已发送（%d 字，工作目录 %s）"
                % (sid, len(text), sess.get("cwd") or "-"))

            # 认领会话：新任务会新建会话；老会话状态变 working
            deadline = time.time() + 20
            while time.time() < deadline:
                time.sleep(0.5)
                if sess.get("cid"):
                    st, _ = db_row(sess["cid"])
                    f = transcript_file(sess["cid"])
                    grew = bool(f) and os.path.getsize(f) > int(sess.get("baseline_size") or 0)
                    if st == "working" or grew:
                        return
                new = db_ids() - before
                if new:
                    cid = sorted(new)[0]
                    sess["cid"] = cid
                    self.cid_map[sid] = cid
                    save_cid_map(self.cid_map)
                    log("会话 %s 认领到 WorkBuddy 对话 %s" % (sid, cid[:8]))
                    return
            raise RuntimeError("发送后没看到新会话/状态变化")

    # ---- 等答案（不碰界面）----
    def wait_answer(self, sid, sess):
        """按 transcript 的行逐条回吐（简单模式）。

        一轮里是 reasoning → function_call → function_call_result → assistant 文本
        反复多轮，最后 acp-terminal-state 收尾；逐行推才能保住思考/工具/正文的顺序。

        简单模式的关键前置：send_prompt 里已经 wait_idle 等上一轮跑完、catch_up 把
        上一轮残留补推干净，再记 seen_ids 基线。所以基线之后的行必然都属于本轮，
        不必再按 conversationRequestId 做归属过滤——基线后的第一个 acp-terminal-state
        就是本轮结束信号。

        去重有两层：本轮 seen_ids（基线快照）+ 跨进程持久化游标 push_state。
        取消（cancelled）时不再丢弃已落盘内容：把还没推过的行带备注补推给 Orca。
        """
        cid = sess.get("cid")
        if not cid:
            raise RuntimeError("没有认领到 WorkBuddy 会话，拿不到答案")
        seen = set(sess.get("seen_ids") or ())
        emitted = 0
        t0 = time.time()
        last_size, last_change = 0, time.time()

        def emit_new(rows):
            """推基线之后、游标之后的新行（正文/思考/工具）；返回 (是否结束, 事件数)。"""
            nonlocal emitted
            finished = False
            todo = []
            for r in rows:
                rid = r.get("id")
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                if r.get("type") == "acp-terminal-state":
                    finished = True
                    continue
                # AskUserQuestion 要即时弹框，不能攒到 emit_rows 批量里
                if (r.get("type") == "function_call"
                        and (r.get("name") or "") == "AskUserQuestion"
                        and ASK_FORM_ENABLED):
                    try:
                        self.handle_question(sid, r)
                    except Exception as e:
                        log("处理 AskUserQuestion 失败：%r" % (e,))
                todo.append(r)
            if todo:
                emitted += self.emit_rows(sid, cid, todo)
            return finished

        while time.time() - t0 < TIMEOUT:
            if sess["cancelled"].is_set():
                # 取消：先把已落盘但没推过的行补推（带备注），再停 WorkBuddy。
                # 旧实现在这里直接 return，用户看到的"做了很多工作却一条没收到"就是这么来的。
                try:
                    rows = read_rows(cid)
                    rec = self.push_state.setdefault(cid, {"pushed": []})
                    pushed = set(rec.get("pushed") or [])
                    fresh = [r for r in rows
                             if r.get("id") and r.get("id") not in pushed
                             and (row_text(r) or r.get("type") in
                                  ("reasoning", "function_call", "function_call_result"))]
                    if fresh:
                        log("会话 %s 取消：补推 %d 行已完成内容" % (sid, len(fresh)))
                        self.chunk(sid, CANCEL_NOTE)
                        emitted += self.emit_rows(sid, cid, fresh)
                except Exception as e:
                    log("会话 %s 取消补推失败：%r" % (sid, e))
                try:
                    with self.ui_lock:
                        self.page and self.page.stop_js()
                except Exception:
                    pass
                sess["seen_ids"] = seen
                save_push_state(self.push_state)
                return None, emitted
            rows = read_rows(cid)
            finished = emit_new(rows)
            sess["seen_ids"] = seen
            if finished:
                log("会话 %s 完成（%d 个语义事件）" % (sid, emitted))
                save_push_state(self.push_state)
                return True, emitted

            f = transcript_file(cid)
            if f:
                try:
                    sz = os.path.getsize(f)
                    if sz != last_size:
                        last_size, last_change = sz, time.time()
                except OSError:
                    pass
            st, _ = db_row(cid)
            if st == "working" and time.time() - last_change > 240:
                log("会话 %s 疑似卡住（4 分钟无产出），按停" % sid)
                try:
                    with self.ui_lock:
                        self.page and self.page.switch_to(cid)
                        self.page and self.page.stop_js()
                except Exception:
                    pass
                save_push_state(self.push_state)
                return False, emitted
            time.sleep(1.0)
        save_push_state(self.push_state)
        return False, emitted

    def wait_dom(self, sess, timeout=90):
        """transcript 没写出东西时的兜底：读界面上最后一块正文，等它稳定。"""
        page = self.page
        if not page:
            return ""
        last, stable, t0 = None, None, time.time()
        while time.time() - t0 < timeout:
            try:
                md, _plain = page.convert_md(SEL_MD)
            except Exception:
                time.sleep(0.7)
                continue
            if md:
                if md == last:
                    if stable is None:
                        stable = time.time()
                    elif time.time() - stable >= 2.5:
                        return md
                else:
                    last, stable = md, None
            time.sleep(0.7)
        return last or ""

    def run_turn(self, sid, rid, text):
        sess = self.sessions.get(sid)
        if not sess:
            self.reply(rid, error={"code": -32602, "message": "unknown sessionId"})
            return
        try:
            try:
                sess["sent"] = False
                self.send_prompt(sid, sess, text)
            except Exception as e:
                if "CDP" in str(e) and not sess.get("sent"):
                    log("发送前连接断了，重连后重试一次")
                    self.page = None
                    self.cdp = None
                    time.sleep(1.0)
                    sess["sent"] = False
                    self.send_prompt(sid, sess, text)
                else:
                    raise
            # seen_ids 在 send_prompt 里、发送之前就记好了
            done, emitted = self.wait_answer(sid, sess)
            if sess["cancelled"].is_set():
                self.reply(rid, {"stopReason": "cancelled"})
                return
            if emitted == 0:
                log("会话 %s transcript 无新内容，回退 DOM" % sid)
                ans = self.wait_dom(sess)
                if ans:
                    self.chunk(sid, ans)
            self.reply(rid, {"stopReason": "end_turn"})
        except Exception as e:
            log("本轮失败：%r" % (e,))
            try:
                self.chunk(sid, "（这一轮没办成：%s）" % e)
            except Exception:
                pass
            self.reply(rid, {"stopReason": "end_turn"})
            # 连接类错误且重试无效：直接退出，让 Orca 下次拉起一个新桥进程，
            # 避免像之前那样一直复用内存里的坏连接。
            msg = str(e)
            if "CDP" in msg or "没起来" in msg or "没有页面" in msg:
                log("连接不可恢复，退出进程（Orca 下次会重新拉起）")
                time.sleep(0.3)
                os._exit(1)

    # ---- 主循环 ----
    def handle(self, msg):
        method, rid, p = msg.get("method"), msg.get("id"), (msg.get("params") or {})

        # elicitation/create 的回复（result 或 error 都收），命中 elicit_wait。
        if method is None and rid in self.elicit_wait:
            self.elicit_ans[rid] = msg
            self.elicit_wait[rid].set()
            log("收到 elicitation 回复 #%s：%r" % (rid, msg))
            return

        if method == "initialize":
            # 探测日志：记录 Orca 这个 Client 实际声明的能力，判断能否走 elicitation/create。
            # 只打印，不改握手回包，不影响现有逻辑。
            log("initialize 握手：protocolVersion=%r clientCapabilities=%r"
                % (p.get("protocolVersion"), p.get("clientCapabilities")))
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
            sid = p.get("sessionId") or ("wb-mac-%s" % uuid.uuid4().hex[:12])
            try:
                self.get_page()
                known = self.cid_map.get(sid)
                meta = p.get("_meta") or {}
                self.sessions[sid] = {
                    "cid": known, "new_task": not known,
                    "cancelled": threading.Event(),
                    "cwd": p.get("cwd") or "",
                    "system_prompt": (meta.get("systemPrompt") or meta.get("system_prompt") or ""),
                    "first": not known,
                }
                if known:
                    log("会话 %s 恢复对话 %s" % (sid, known[:8]))
                log("session/%s -> %s" % ("new" if method == "session/new" else "load", sid))
                self.reply(rid, {"sessionId": sid, "configOptions": self.config_options()})
                # kill 后重启：Orca 往往先 load 再发消息。趁握手补推上一轮遗留内容，
                # 用户不提新问题也能看到中断前 WorkBuddy 已完成的部分。
                if known:
                    try:
                        self.catch_up(sid, self.sessions[sid])
                    except Exception as e:
                        log("会话 %s load 续推失败：%r" % (sid, e))
            except Exception as e:
                log("建会话失败：%r" % (e,))
                self.reply(rid, error={"code": -32603, "message": str(e)[:300]})
            return
        if method in ("session/delete", "session/close"):
            sid = p.get("sessionId")
            s = self.sessions.pop(sid, None)
            # 注意：WorkBuddy 是「单窗口共享」，这里不能关窗口——关了之后没有可用页面，
            # 下一个会话再进来就得重建整个应用。保留窗口给后续会话复用。
            if sid:
                self.cid_map.pop(sid, None)
                save_cid_map(self.cid_map)
            self.reply(rid, {})
            return
        if method in ("session/set_config_option", "session/update_config", "session/set_mode"):
            cid = p.get("configId") or "mode"
            val = p.get("value")
            if cid == "mode" and val:
                self.mode = val
            elif cid == "model" and val:
                try:
                    names = [m["name"] for m in self.catalog] or FALLBACK_MODELS
                    with self.ui_lock:
                        ok, cur = self.get_page().set_model(slug_to_name(names, str(val)))
                    log("切换模型 %r -> %s（当前 %r）" % (val, ok, cur))
                    if cur:
                        self.model = cur
                except Exception as e:
                    log("切换模型失败：%r" % (e,))
            self.reply(rid, {"configOptions": self.config_options()})
            return
        if method == "session/cancel":
            s = self.sessions.get(p.get("sessionId"))
            if s:
                s["cancelled"].set()
            self.reply(rid, {})
            return
        if method == "session/prompt":
            sid = p.get("sessionId")
            _t = "\n".join(b.get("text") or "" for b in (p.get("prompt") or [])
                            if isinstance(b, dict) and b.get("type") == "text").strip()
            if _t in ("/ask", "#ask", "#askdemo"):
                threading.Thread(target=self.run_ask_demo, args=(sid, rid), daemon=True).start()
                return
            text = "\n".join(b.get("text") or "" for b in (p.get("prompt") or [])
                             if isinstance(b, dict) and b.get("type") == "text").strip()
            s = self.sessions.get(sid)
            if s:
                s["cancelled"].clear()
            if not text:
                self.reply(rid, {"stopReason": "end_turn"})
                return
            threading.Thread(target=self.run_turn, args=(sid, rid, text), daemon=True).start()
            return
        if rid is not None:
            if method is None:
                # 无 method 的 {id,result/error} 是「回复」，不是请求。走到这里说明对应请求
                # 已超时/已处理（等待表被拆），典型就是用户迟到点击。只需记录，绝不能再
                # reply(rid,{}) —— 对一条回复再回回复会让 Orca 侧困惑根本原因。
                log("迟到的回复（请求已结束，忽略）：id=%s result=%r"
                    % (rid, (msg.get("result") or msg.get("error"))))
                return
            log("未知方法，回空：%s" % method)
            self.reply(rid, {})

    def run_ask_demo(self, sid, rid):
        """发两个问题框（各 4 个选项），把用户的选择回给对方。"""
        qs = [
            ("这个 bot 主要用来做什么？",
             [("A", "写代码"), ("B", "查资料"), ("C", "跑自动化"), ("D", "都试试")]),
            ("速度和严谨，你更看重哪个？",
             [("A", "速度优先"), ("B", "严谨优先"), ("C", "看任务"), ("D", "无所谓")]),
        ]
        lines = []
        for title, opts in qs:
            pick = self.ask(sid, title, opts)
            name = dict(opts).get(pick) if pick else None
            lines.append("- %s → %s" % (title, ("%s (%s)" % (name, pick)) if name else "（已取消）"))
            if not pick:
                break
        self.chunk(sid, "你的选择：\n\n" + "\n".join(lines))
        self.reply(rid, {"stopReason": "end_turn"})

    def serve(self):
        log("WorkBuddy mac 桥启动，端口 %d（不抢焦点模式）" % PORT)
        while True:
            try:
                raw = sys.stdin.buffer.readline()
            except Exception:
                return
            if not raw:
                log("stdin EOF，退出")
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                log("非 JSON：%s" % line[:120])
                continue
            # 客户端对我们发起的请求（问题框/权限）的回复
            if "method" not in msg and msg.get("id") in getattr(self, "pending", {}):
                ev, box = self.pending.pop(msg["id"])
                box.append(msg)
                ev.set()
                continue
            try:
                self.handle(msg)
            except Exception as e:
                log("处理消息出错：%r" % (e,))
                if msg.get("id") is not None:
                    self.reply(msg["id"], {"stopReason": "end_turn"})


def check():
    ok = ensure_app()
    print("应用:", "就绪" if ok else "起不来")
    if not ok:
        return 2
    base.set_port(PORT)
    cdp = base.Cdp()
    tid = app_page(cdp)
    page = WBPage(cdp, tid, cdp.call("Target.attachToTarget",
                                     {"targetId": tid, "flatten": True})["sessionId"])
    print("页面:", (tid or "")[:8], "| 编辑器:", page.ready(40))
    print("标题栏:", page.titlebar() or "（空/新任务）")
    print("会话卡片:", len(page.cards()), "张")
    print("编辑器可用:", page.focus_editor(), "| 空态:", page.editor_empty())
    return 0


def main(argv):
    if "--version" in argv or "-v" in argv:
        print("1.0.0")
        return 0
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    if "--list-models" in argv or "models" in argv:
        print_models(FALLBACK_MODELS)
        return 0
    if "--check" in argv:
        return check()
    if "--acp" in argv or "acp" in argv or "--acp-transport" in argv:
        WBridge().serve()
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
