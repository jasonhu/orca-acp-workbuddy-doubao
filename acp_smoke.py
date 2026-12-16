#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""acp_smoke.py — 模拟 Orca 的 ACP 客户端，用来实测 mac 桥。

用法：
    python3 acp_smoke.py "问题1" ["问题2" ...]     # 同一会话里依次追问
    python3 acp_smoke.py --cancel-after 4 "长任务"   # 发出后 N 秒发 session/cancel
    python3 acp_smoke.py --json "问题"
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.environ.get("BRIDGE_PATH") or os.path.join(HERE, "doubao_mac_acp.py")
PY = sys.executable

# permission 自动回答的序号序列（环境 WB_SMOKE_PERM_PICK="1,0,2"），缺省全选第 0 项。
_PICK_SEQ = [int(x) for x in os.environ.get("WB_SMOKE_PERM_PICK", "").split(",") if x.strip()]
_PICK_POS = [0]

def _next_perm_pick(n_opts):
    """返回下一题要选的选项序号；超出序列则取第 0 项，越界则夹到末项。"""
    i = _PICK_POS[0]
    _PICK_POS[0] += 1
    if i < len(_PICK_SEQ):
        return min(_PICK_SEQ[i], n_opts - 1) if n_opts else 0
    return 0


class Client:
    def __init__(self):
        self.proc = subprocess.Popen([PY, BRIDGE, "--acp"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1,
                                     encoding="utf-8", errors="replace")
        self.seq = 0
        self.waits = {}
        self.chunks = []
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.permissions = []      # 收到的 session/request_permission 记录
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._err, daemon=True).start()

    def _err(self):
        for line in self.proc.stderr:
            sys.stderr.write("[bridge] " + line)

    def _read(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if "method" in msg:
                method = msg.get("method")
                # 桥转发来的提问：自动选一个选项回过去，模拟 Orca 用户作答。
                if method == "session/request_permission" and not os.environ.get("WB_SMOKE_PERM_IGNORE"):
                    rid = msg.get("id")
                    params = msg.get("params") or {}
                    opts = params.get("options") or []
                    with self.lock:
                        self.permissions.append({"id": rid, "options": opts})
                    # 默认选第 0 项；可用 WB_SMOKE_PERM_PICK 指定（逗号分隔的序号序列）
                    pick = _next_perm_pick(len(opts))
                    chosen = (opts[pick].get("optionId") if opts and 0 <= pick < len(opts) else "")
                    if not chosen:
                        self._write({"jsonrpc": "2.0", "id": rid,
                                     "result": {"outcome": {"outcome": "cancelled"}}})
                    else:
                        self._write({"jsonrpc": "2.0", "id": rid,
                                     "result": {"outcome": {"outcome": "selected",
                                                            "optionId": chosen}}})
                    continue
                upd = (msg.get("params") or {}).get("update") or {}
                if upd.get("sessionUpdate") == "agent_message_chunk":
                    text = (upd.get("content") or {}).get("text") or ""
                    with self.lock:
                        self.chunks.append(text)
                continue
            ev = self.waits.pop(msg.get("id"), None)
            if ev:
                ev[1].append(msg)
                ev[0].set()

    def _write(self, obj):
        with self.write_lock:
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def call(self, method, params, timeout=240):
        self.seq += 1
        rid = self.seq
        ev = threading.Event()
        box = []
        self.waits[rid] = (ev, box)
        self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if not ev.wait(timeout):
            raise TimeoutError(method)
        return rid, box[0]

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def take(self):
        with self.lock:
            out = "".join(self.chunks)
            self.chunks = []
            return out

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def _pop(argv, flag, cast=str, default=None):
    """从 argv 里取走 `--flag value`；没有就返回 default。"""
    if flag not in argv:
        return default
    i = argv.index(flag)
    if i + 1 >= len(argv):
        raise SystemExit("%s 缺少参数" % flag)
    val = cast(argv[i + 1])
    del argv[i:i + 2]
    return val


def _slug(name):
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "-", str(name).strip().lower()).strip("-")


def apply_config(c, sid, cfg, val, quiet):
    """切模型/强度，并用返回的 configOptions 校验是否真的生效。"""
    _, r = c.call("session/set_config_option",
                  {"sessionId": sid, "configId": cfg, "value": val})
    opts = (r.get("result") or {}).get("configOptions") or []
    cur = ""
    for o in opts:
        if o.get("id") == cfg:
            cur = o.get("currentValue") or ""
            break
    ok = cur == val or cur.startswith(str(val)) or _slug(cur) == _slug(val)
    if not quiet:
        print("  %s=%r -> %s（当前 %r）" % (cfg, val, "生效" if ok else "未生效", cur))
    return ok, cur


def run_single(questions, cancel_after, quiet, model, effort, load_after, timeout, cleanup=True):
    c = Client()
    results = []
    init = c.call("initialize", {"protocolVersion": 1,
                                 "clientCapabilities": {"fs": {"readTextFile": False}}})[1]
    if not quiet:
        print("initialize ->", json.dumps(init.get("result"), ensure_ascii=False)[:120])

    _, new = c.call("session/new", {
        "cwd": HERE,
        "_meta": {"doubao": {"systemPrompt": "你是测试机器人。回答尽量短，只给结论。"}},
    })
    sid = new["result"]["sessionId"]
    opts = new["result"].get("configOptions") or []
    if not quiet:
        print("session/new ->", sid)
        print("  configOptions:", ", ".join(
            "%s=%s(%d 项)" % (o["id"], o["currentValue"], len(o.get("options") or [])) for o in opts))

    # 先切模型/强度，再开问
    cfg_ok = True
    if model:
        ok, _ = apply_config(c, sid, "model", model, quiet)
        cfg_ok = cfg_ok and ok
    if effort:
        ok, _ = apply_config(c, sid, "effort", effort, quiet)
        cfg_ok = cfg_ok and ok

    for idx, q in enumerate(questions):
        # 指定的轮次前做一次 session/load，验证上下文能不能恢复
        if load_after is not None and idx == load_after:
            _, ld = c.call("session/load", {
                "sessionId": sid, "cwd": HERE, "mcpServers": [],
                "_meta": {"doubao": {"systemPrompt": "你是测试机器人。回答尽量短，只给结论。"}},
            })
            sid = (ld.get("result") or {}).get("sessionId") or sid
            if not quiet:
                print("\nsession/load -> %s（继续用这个会话追问）" % sid)

        c.take()
        t0 = time.time()
        if cancel_after is None:
            _, res = c.call("session/prompt", {"sessionId": sid,
                                               "prompt": [{"type": "text", "text": q}]},
                            timeout=timeout)
        else:
            c.seq += 1
            rid = c.seq
            ev = threading.Event()
            box = []
            c.waits[rid] = (ev, box)
            c._write({"jsonrpc": "2.0", "id": rid, "method": "session/prompt",
                      "params": {"sessionId": sid, "prompt": [{"type": "text", "text": q}]}})
            time.sleep(cancel_after)
            c.notify("session/cancel", {"sessionId": sid})
            if not ev.wait(120):
                raise TimeoutError("prompt after cancel")
            res = box[0]
        dt = time.time() - t0
        answer = c.take()
        perms = []
        with c.lock:
            perms = list(c.permissions)
            c.permissions = []
        results.append({"turn": idx + 1, "question": q, "seconds": round(dt, 1),
                        "stopReason": (res.get("result") or {}).get("stopReason"),
                        "chars": len(answer), "answer": answer, "permissions": perms})
        if perms and not quiet:
            print("\n  [permission] 本轮收到 %d 个提问：" % len(perms))
            for pem in perms:
                print("    - options: %s" % [o.get("name") for o in pem["options"]])
        if not quiet:
            print("\n===== 第 %d 轮（%.1fs，%s）=====" % (idx + 1, dt, results[-1]["stopReason"]))
            print(answer.strip()[:600] if answer.strip() else "（空）")
    # 收尾：通过 ACP 让桥关掉自己那个窗口（冒烟会开一堆窗口，不关会越积越多）
    if cleanup:
        try:
            c.call("session/delete", {"sessionId": sid}, timeout=20)
        except Exception as e:
            if not quiet:
                print("  （关窗口失败：%r）" % (e,))
    c.close()
    return results, cfg_ok


def run_parallel(n, questions, quiet, model, effort, timeout):
    """开 N 个独立桥进程同时问，验证互不干扰。"""
    out = [None] * n
    lock = threading.Lock()

    def worker(i):
        try:
            res, _ = run_single(list(questions), None, True, model, effort, None, timeout)
            with lock:
                out[i] = res
        except Exception as e:
            with lock:
                out[i] = [{"error": repr(e)}]

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    results = []
    if not quiet:
        print("并发 %d 个会话：" % n)
    for i, res in enumerate(out):
        ans = (res[-1].get("answer") if res and isinstance(res[-1], dict) else "") or ""
        secs = (res[-1].get("seconds") if res and isinstance(res[-1], dict) else None) or 0
        if not quiet:
            print("  #%d  %5.1fs  %s" % (i + 1, secs, (ans or res[-1].get("error", "（空）")).strip()[:60]))
        results.append({"worker": i + 1, "answer": ans, "seconds": secs})
    return results


def main(argv):
    global BRIDGE
    bridge = _pop(argv, "--bridge")
    if bridge:
        BRIDGE = os.path.abspath(bridge)
    cancel_after = _pop(argv, "--cancel-after", float)
    model = _pop(argv, "--model")
    effort = _pop(argv, "--effort")
    load_after = _pop(argv, "--load", int)
    parallel = _pop(argv, "--parallel", int, 1)
    timeout = _pop(argv, "--timeout", int, 300)
    keep_windows = "--keep-windows" in argv
    allow_empty = "--allow-empty" in argv
    allow_cfg_fail = "--allow-config-fail" in argv
    quiet = "--json" in argv
    argv = [a for a in argv if a not in ("--json", "--allow-empty", "--allow-config-fail", "--keep-windows")]
    questions = [a for a in argv if not a.startswith("-")] or ["1+1 等于几？只回答数字。"]

    if parallel and parallel > 1:
        results = run_parallel(parallel, questions, quiet, model, effort, timeout)
        ok = all(r.get("answer", "").strip() for r in results)
        if quiet:
            print(json.dumps(results, ensure_ascii=False))
        return 0 if ok else 3

    results, cfg_ok = run_single(questions, cancel_after, quiet, model, effort, load_after, timeout,
                                 cleanup=not keep_windows)
    if quiet:
        print(json.dumps(results, ensure_ascii=False))
    cancelled = any((r.get("stopReason") or "") == "cancelled" for r in results)
    ok = all(r["answer"].strip() for r in results) or allow_empty or cancelled
    ok = ok and (cfg_ok or allow_cfg_fail)
    return 0 if ok else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
