#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orca_agent_command.py — 安全地读写 Orca 的「按 agent 覆盖启动命令」。

Orca 的设置存在 profile-state.db 的 profile_state_documents 表里，
每行带 revision 和 content_hash（= sha256(payload)），写错会被判定为损坏。
这个脚本按同样的规则读写，只动 agentCmdOverrides 一个键。

用法：
    python3 orca_agent_command.py --check
    python3 orca_agent_command.py --set            # 默认把 qoder-cn 指向本目录的入口
    python3 orca_agent_command.py --set qoder-cn /abs/path/doubao-mac-acp
    python3 orca_agent_command.py --clear          # 清掉 qoder-cn 的覆盖
    python3 orca_agent_command.py --db <其它 profile-state.db>

建议在 Orca 关闭时执行 --set / --clear：运行时 Orca 内存里有一份设置，
它保存时会把你的改动覆盖掉（不会损坏，只是白改）。
"""
import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = os.path.expanduser(
    "~/Library/Application Support/orca/profiles/local-default/profile-state.db")
AGENT = "qoder-cn"
WRAPPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "doubao-mac-acp")


def orca_running():
    try:
        r = subprocess.run(["/usr/bin/pgrep", "-f", "/Applications/Orca.app/Contents/MacOS/Orca"],
                           capture_output=True, text=True, timeout=5)
        return bool((r.stdout or "").strip())
    except Exception:
        return False


def load(con):
    row = con.execute("select payload, revision from profile_state_documents where domain='settings'").fetchone()
    if not row:
        raise SystemExit("这个库里没有 settings 文档，路径对吗？")
    return json.loads(row[0]), row[1]


def save(con, data, revision):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    h = hashlib.sha256(payload.encode()).hexdigest()
    con.execute("""update profile_state_documents
                   set payload=?, content_hash=?, revision=?, updated_at=?
                   where domain='settings'""",
                (payload, h, revision + 1, int(time.time() * 1000)))
    con.commit()
    return revision + 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--set", nargs="*")
    ap.add_argument("--clear", action="store_true")
    ap.add_argument("--force", action="store_true", help="Orca 正在运行时也强行写入")
    a = ap.parse_args()

    if not os.path.exists(a.db):
        raise SystemExit("找不到数据库：%s" % a.db)
    con = sqlite3.connect(a.db, timeout=15)

    if a.check or (not a.set and not a.clear):
        data, rev = load(con)
        ov = data.get("agentCmdOverrides") or {}
        print("数据库:", a.db)
        print("revision:", rev)
        print("agentCmdOverrides:", json.dumps(ov, ensure_ascii=False, indent=2) or "{}")
        if AGENT in ov:
            p = ov[AGENT]
            print("\n%s → %s\n  文件存在: %s  可执行: %s"
                  % (AGENT, p, os.path.exists(p), os.access(p, os.X_OK)))
        return 0

    if orca_running() and not a.force:
        print("Orca 正在运行。它内存里有设置副本，保存时会覆盖这次写入。")
        print("请先退出 Orca 再执行，或加 --force 接受可能被覆盖。")
        return 2

    data, rev = load(con)
    if a.clear:
        data.setdefault("agentCmdOverrides", {}).pop(AGENT, None)
        print("已清除覆盖")
    else:
        args = a.set or []
        agent = args[0] if len(args) > 0 else AGENT
        path = args[1] if len(args) > 1 else WRAPPER
        if not os.path.isabs(path):
            raise SystemExit("路径必须是绝对路径：%s" % path)
        if not (os.path.exists(path) and os.access(path, os.X_OK)):
            raise SystemExit("这个文件不可执行：%s（chmod +x 一下）" % path)
        data.setdefault("agentCmdOverrides", {})[agent] = path
        print("已设置 %s → %s" % (agent, path))
    print("新 revision:", save(con, data, rev))
    print("重启 Orca 后生效。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
