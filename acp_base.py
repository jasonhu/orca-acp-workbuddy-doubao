# -*- coding: utf-8 -*-
"""acp_base.py — 两座 mac 桥共用的基础设施（与具体应用无关）。

这里只放「跟哪个应用无关」的东西：

  * CDP 连接（浏览器级 WebSocket + 按 id 配对）
  * 页面通用操作（求值、点击、插入文本、回车）
  * 把渲染后的 DOM 还原成 Markdown（各桥传入自己的正文选择器）
  * 本地回环的 HTTP 助手（务必绕过代理）

应用专属的东西——豆包的 `.ProseMirror`、模型菜单、窗口归属、WorkBuddy 的 Slate
编辑器与会话切换——都留在各自的桥里，通过继承/传参注入。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

# 端口由各桥在启动时设置（豆包 9222 / WorkBuddy 9223）
PORT = 9222

# 本地回环永远不该走代理：环境里一旦有 http_proxy，urllib 会把 127.0.0.1 的请求
# 也送进代理，表现为 502 Bad Gateway（豆包那条实测踩过）。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def set_port(port):
    global PORT
    PORT = int(port)
    return PORT


def http_json(path, timeout=5):
    with _OPENER.open("http://127.0.0.1:%d%s" % (PORT, path), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def port_open():
    try:
        http_json("/json/version", timeout=2)
        return True
    except Exception:
        return False


class Cdp:
    """浏览器级连接；一条 WebSocket，命令按 id 配对，事件忽略。"""

    def __init__(self):
        from ws_client import WS
        info = http_json("/json/version")
        self.ws = WS(info["webSocketDebuggerUrl"], timeout=60)
        self.lock = threading.Lock()
        self.seq = 0
        self.pending = {}
        self._stop = False
        self.dead = False
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def _read_loop(self):
        while not self._stop:
            try:
                msg = json.loads(self.ws.recv_text())
            except Exception:
                self.dead = True
                return
            rid = msg.get("id")
            if rid is not None and rid in self.pending:
                ev, box = self.pending.pop(rid)
                box.append(msg)
                ev.set()

    def call(self, method, params=None, session_id=None, timeout=30):
        if self.dead:
            raise RuntimeError("CDP 连接已断开（浏览器重启过？）")
        with self.lock:
            self.seq += 1
            rid = self.seq
            ev = threading.Event()
            box = []
            self.pending[rid] = (ev, box)
            payload = {"id": rid, "method": method, "params": params or {}}
            if session_id:
                payload["sessionId"] = session_id
            self.ws.send_text(json.dumps(payload))
        if not ev.wait(timeout):
            self.pending.pop(rid, None)
            raise TimeoutError("CDP 超时：%s" % method)
        msg = box[0]
        if "error" in msg:
            raise RuntimeError("%s 失败：%s" % (method, msg["error"]))
        return msg.get("result") or {}

    def close(self):
        self._stop = True
        try:
            self.ws.close()
        except Exception:
            pass


# 渲染后的 DOM → Markdown。选择器在调用时传入：豆包是 .md-box-root，
# WorkBuddy 是 .cr-markdown。直接读 innerText 会把标题/列表/表格压平。
_MD_JS = r"""(() => {
  const conv = node => {
    if (node.nodeType === 3) return node.nodeValue;
    if (node.nodeType !== 1) return '';
    const tag = node.tagName;
    const kids = () => Array.prototype.map.call(node.childNodes, conv).join('');
    switch (tag) {
      case 'H1': return '\n\n# ' + kids().trim() + '\n\n';
      case 'H2': return '\n\n## ' + kids().trim() + '\n\n';
      case 'H3': return '\n\n### ' + kids().trim() + '\n\n';
      case 'H4': return '\n\n#### ' + kids().trim() + '\n\n';
      case 'H5': return '\n\n##### ' + kids().trim() + '\n\n';
      case 'H6': return '\n\n###### ' + kids().trim() + '\n\n';
      case 'P': return '\n\n' + kids().trim() + '\n\n';
      case 'BR': return '  \n';
      case 'STRONG': case 'B': return '**' + kids() + '**';
      case 'EM': case 'I': return '*' + kids() + '*';
      case 'DEL': case 'S': case 'STRIKE': return '~~' + kids() + '~~';
      case 'CODE': return node.closest('pre') ? node.textContent : '`' + node.textContent + '`';
      case 'PRE': return '\n\n```\n' + (node.innerText || '').replace(/\n+$/, '') + '\n```\n\n';
      case 'A': {
        const href = node.getAttribute('href') || '';
        const label = kids().trim() || href;
        return href ? '[' + label + '](' + href + ')' : label;
      }
      case 'UL': case 'OL': {
        const items = Array.prototype.filter.call(node.children, c => c.tagName === 'LI');
        const lines = items.map((li, i) => {
          const marker = tag === 'OL' ? (i + 1) + '. ' : '- ';
          const body = conv(li).trim().replace(/\n{2,}/g, '\n')
                                .replace(/\n/g, '\n' + ' '.repeat(marker.length));
          return marker + body;
        });
        return '\n' + lines.join('\n') + '\n';
      }
      case 'LI': return kids();
      case 'BLOCKQUOTE': return '\n\n> ' + kids().trim().replace(/\n/g, '\n> ') + '\n\n';
      case 'HR': return '\n\n---\n\n';
      case 'TABLE': {
        const rows = Array.prototype.map.call(node.querySelectorAll('tr'), tr =>
          Array.prototype.map.call(tr.children, td => conv(td).replace(/\s+/g, ' ').trim()));
        if (!rows.length) return '';
        const head = rows[0];
        const line = a => '| ' + a.join(' | ') + ' |';
        return '\n\n' + line(head) + '\n' + line(head.map(() => '---')) + '\n'
             + rows.slice(1).map(line).join('\n') + '\n\n';
      }
      case 'IMG': return '![' + (node.alt || '') + '](' + (node.getAttribute('src') || '') + ')';
      default: return kids();
    }
  };
  const blocks = [...document.querySelectorAll(%(sel)r)];
  const el = blocks.length ? blocks[blocks.length - 1] : null;
  return JSON.stringify({
    md: el ? conv(el).replace(/\n{3,}/g, '\n\n').trim() : '',
    plain: el ? (el.innerText || '').trim() : ''
  });
})()"""


class Page:
    """一个页面 target 上的通用操作；应用专属动作由子类补。"""

    def __init__(self, cdp, target_id, session_id):
        self.cdp = cdp
        self.target_id = target_id
        self.session_id = session_id

    # ---- 求值 ----
    def js(self, expr, timeout=20):
        r = self.cdp.call("Runtime.evaluate",
                          {"expression": expr, "returnByValue": True, "awaitPromise": True},
                          session_id=self.session_id, timeout=timeout)
        if r.get("exceptionDetails"):
            ex = r["exceptionDetails"]
            raise RuntimeError("页面 JS 异常：%s" % (ex.get("exception") or ex.get("text")))
        return (r.get("result") or {}).get("value")

    def has(self, selector):
        return bool(self.js("!!document.querySelector(%r)" % selector))

    # ---- 鼠标/键盘 ----
    def _mouse(self, x, y, kind):
        self.cdp.call("Input.dispatchMouseEvent",
                      {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1},
                      session_id=self.session_id)

    def click_rect(self, expr, label=""):
        raw = self.js(expr)
        if not raw:
            return False
        d = json.loads(raw)
        self.cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True},
                      session_id=self.session_id)
        self._mouse(d["x"], d["y"], "mouseMoved")
        self._mouse(d["x"], d["y"], "mousePressed")
        self._mouse(d["x"], d["y"], "mouseReleased")
        return True

    def insert(self, text):
        self.cdp.call("Input.insertText", {"text": text}, session_id=self.session_id)

    def enter(self):
        for k in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": k, "key": "Enter", "code": "Enter",
                           "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13},
                          session_id=self.session_id)

    def escape(self):
        for k in ("keyDown", "keyUp"):
            self.cdp.call("Input.dispatchKeyEvent",
                          {"type": k, "key": "Escape", "code": "Escape",
                           "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27},
                          session_id=self.session_id)

    # ---- Markdown ----
    def convert_md(self, selector):
        """把最后一块正文渲染成 Markdown；返回 (md, plain)。"""
        raw = self.js(_MD_JS % {"sel": selector})
        if not raw:
            return "", ""
        d = json.loads(raw)
        return d.get("md") or "", d.get("plain") or ""
