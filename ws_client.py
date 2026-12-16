# -*- coding: utf-8 -*-
"""ws_client.py — 极简 WebSocket 客户端（只够 CDP 用，零第三方依赖）。

为什么自己写：这台机器上没有 websocket-client，而桥只用到「发一条 JSON 文本、
收一条 JSON 文本」这一种能力。CDP 的每条消息都是一个完整文本帧，偶发分片按
continuation 拼回去即可。

不支持的：二进制帧（CDP 用不到）、扩展协商、代理。
"""
import base64
import os
import socket
import struct
import urllib.parse


class WebSocketError(Exception):
    pass


class WS:
    def __init__(self, url, timeout=30.0):
        u = urllib.parse.urlparse(url)
        host = u.hostname
        port = u.port or 80
        path = u.path or "/"
        if u.query:
            path += "?" + u.query

        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET %s HTTP/1.1\r\n"
            "Host: %s:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n" % (path, host, port, key)
        )
        self.sock.sendall(req.encode())

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WebSocketError("握手期间连接被关闭")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0]
        if b" 101 " not in status:
            raise WebSocketError("握手失败：%s" % status.decode("latin1", "replace"))
        self._buf = rest
        self._frag = b""

    # ---------------- 底层 ----------------
    def _read(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise WebSocketError("连接已关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    # ---------------- 对外 ----------------
    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self):
        """返回下一条文本消息（跳过 ping/pong）。"""
        while True:
            b1, b2 = self._read(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if masked else None
            payload = self._read(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

            if opcode == 0x8:
                raise WebSocketError("对端关闭了连接")
            if opcode == 0x9:            # ping → 回 pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:            # pong
                continue
            if opcode == 0x0:            # continuation
                self._frag += payload
                if fin:
                    out, self._frag = self._frag, b""
                    return out.decode("utf-8", "replace")
                continue
            if opcode == 0x1:            # text
                if fin:
                    return payload.decode("utf-8", "replace")
                self._frag = payload
                continue
            # 二进制帧用不到，直接丢弃

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass
