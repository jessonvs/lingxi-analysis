# -*- coding: utf-8 -*-
"""
dsh_bridge.py — 灵犀 AI (中国移动 App) → OpenAI 兼容反代
=========================================================

上游接口（run #147 实锤，全链路见 analysis/ws-protocol-run147.md）:
    POST https://h.app.coc.10086.cn/lingxi/api/v1/chat
    Headers:
        authToken: <由 vaildAuthCode 签发, CI 从抓包提取>
        sdkAppkey: zgydAppSDK
        accept: text/event-stream
        Content-Type: application/json
        Origin/Referer: https://wx.10086.cn
    Body: {"sessionId": <32位随机串>, "msg": <用户消息>, "type": 2,
           "requestId": <16位随机串>, "tokenId": "", "extInfo": {...}, ...}
    Response: SSE  data:{"data":{"type":"Txt","content":<回复文本>},...}
              其他事件: Bubble(快捷菜单) / ModelSign(AI声明) / Video(TTS PCM音频)

用法:
    export LINGXI_TOKEN="OEFd8cz..."        # 必填, authToken
    export LINGXI_PROXY="http://127.0.0.1:7897"  # 可选, 出口代理
    export BRIDGE_KEY="sk-xxx"              # 可选, 保护本代理的 bearer
    python scripts/dsh_bridge.py --port 8090

OpenAI 端点:
    POST /v1/chat/completions   (stream=true/false)
    GET  /v1/models

curl 示例:
    curl http://127.0.0.1:8090/v1/chat/completions -H "Content-Type: application/json" -d '{
      "model": "lingxi",
      "messages": [{"role":"user","content":"查一下我的话费"}],
      "stream": false
    }'

token 刷新: CI(workflow lingxi-redroid) 每轮 run 会从 mitm 抓包提取最新
authToken(artifact: lingxi-diag 内 lingxi-auth.json), 失效时重跑一轮 CI 即可。
"""

import argparse
import json
import os
import random
import string
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.stdout.reconfigure(encoding="utf-8")

CHAT_URL = "https://h.app.coc.10086.cn/lingxi/api/v1/chat"
DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 13; 2201123G Build/TQ3A.230805.001.S1; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/125.0.6422.113 Mobile Safari/537.36"
)

CONFIG = {
    "token": os.environ.get("LINGXI_TOKEN", ""),
    "proxy": os.environ.get("LINGXI_PROXY", ""),
    "key": os.environ.get("BRIDGE_KEY", ""),
    "sdk_appkey": os.environ.get("LINGXI_SDK_APPKEY", "zgydAppSDK"),
    "session": os.environ.get("LINGXI_SESSION", ""),  # 固定会话(留空=按对话分离)
    "timeout": int(os.environ.get("LINGXI_TIMEOUT", "60")),
}

_lock = threading.Lock()


def log(*a):
    print(time.strftime("[%H:%M:%S] "), *a, flush=True)


def rand(n):
    return "".join(random.choices(string.ascii_letters + string.digits, k=n))


def lingxi_chat(msg, session_id=None, on_delta=None):
    """调用灵犀聊天接口, 返回完整回复文本; on_delta(chunk) 用于流式转发。"""
    token = CONFIG["token"]
    if not token:
        raise RuntimeError("LINGXI_TOKEN 未设置")
    sid = session_id or CONFIG["session"] or rand(32)
    rid = rand(16)
    body = {
        "sessionId": sid,
        "msg": msg,
        "type": 2,
        "requestId": rid,
        "tokenId": "",
        "extInfo": {
            "callId": "lingxi" + rand(28),
            "device": {
                "netType": "以太网",
                "osType": "android",
                "appVersion": "11.9.5",
                "phoneBrand": "Xiaomi",
            },
            "scene": {
                "brand": "01",
                "initPageUrl": "CT00033,CT00033",
                "latestPageUrl": "CT00033,CT00033",
                "pageTitle": "原生化首页",
                "pageType": "4",
                "ext": {
                    "entranceType": "前置触点",
                    "ext": 'ext={"scene":"中国移动APP-首页（灵犀C位tab）-FW-固定型入口"}',
                    "pCode": "P00000103077",
                    "screenState": "0",
                },
                "appKey": "zgydapp_h5#HE73835544813",
            },
            "productExplain": [],
            "orderExplain": [],
            "location": {},
            "uiState": "HalfScreen",
        },
        "videoEnabled": False,  # 不用 TTS 音频流
        "inputType": "TextInput",
    }
    headers = {
        "authToken": token,
        "sdkAppkey": CONFIG["sdk_appkey"],
        "accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_UA,
        "Origin": "https://wx.10086.cn",
        "Referer": "https://wx.10086.cn/",
        "X-Requested-With": "com.greenpoint.android.mc10086.activity",
    }
    req = urllib.request.Request(CHAT_URL, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    openers = []
    if CONFIG["proxy"]:
        openers.append(urllib.request.ProxyHandler(
            {"https": CONFIG["proxy"], "http": CONFIG["proxy"]}))
    opener = urllib.request.build_opener(*openers)
    resp = opener.open(req, timeout=CONFIG["timeout"])

    full = []
    buf = ""
    while True:
        chunk = resp.read(4096)
        if not chunk:
            break
        buf += chunk.decode("utf-8", "replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            try:
                evt = json.loads(line[5:])
            except ValueError:
                continue
            data = evt.get("data") or {}
            if evt.get("code") != 0:
                continue
            if data.get("type") == "Txt":
                piece = data.get("content") or ""
                if piece:
                    full.append(piece)
                    if on_delta:
                        on_delta(piece)
    text = "".join(full)
    if not text:
        raise RuntimeError("灵犀返回为空（token 可能过期，重跑 CI 刷新）")
    return text


def openai_error(handler, code, message):
    payload = json.dumps({"error": {"message": message, "type": "invalid_request_error",
                                    "code": str(code)}}).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def check_auth(handler):
    if not CONFIG["key"]:
        return True
    auth = handler.headers.get("Authorization", "")
    return auth == "Bearer " + CONFIG["key"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        payload = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/v1/models":
            if not check_auth(self):
                return openai_error(self, 401, "invalid api key")
            self._json({
                "object": "list",
                "data": [{"id": "lingxi", "object": "model", "owned_by": "china-mobile"},
                         {"id": "lingxi-dsh", "object": "model", "owned_by": "china-mobile"}],
            })
        elif self.path == "/health":
            self._json({"ok": True, "has_token": bool(CONFIG["token"]),
                        "ts": int(time.time())})
        else:
            openai_error(self, 404, "not found")

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return openai_error(self, 404, "not found")
        if not check_auth(self):
            return openai_error(self, 401, "invalid api key")
        try:
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            return openai_error(self, 400, f"bad request: {e}")

        messages = req.get("messages") or []
        user_msgs = [m.get("content", "") for m in messages if m.get("role") == "user"]
        if not user_msgs:
            return openai_error(self, 400, "no user message")
        # 灵犀无多轮上下文：把非 user 消息摘要进 prompt 以便模型看到（尽力而为）
        msg = user_msgs[-1]
        pre = [m for m in messages if m.get("role") == "system"]
        if pre:
            msg = str(pre[-1].get("content", "")) + "\n" + msg
        stream = bool(req.get("stream"))
        chat_id = "chatcmpl-" + rand(24)
        model = req.get("model") or "lingxi"
        created = int(time.time())

        def base_chunk(delta):
            return {
                "id": chat_id, "object": "chat.completion.chunk",
                "created": created, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }

        try:
            if stream:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                first = base_chunk({"role": "assistant"})

                def emit(obj):
                    self.wfile.write(b"data: " + json.dumps(obj, ensure_ascii=False).encode() + b"\n\n")
                    self.wfile.flush()

                with _lock:
                    emit(first)
                    text = lingxi_chat(msg, on_delta=lambda p: emit(base_chunk({"content": p})))
                    emit(base_chunk({}))
                    emit(base_chunk({"content": ""}))
                    final = dict(base_chunk({}))
                    final["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                    emit(final)
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                log(f"chat stream ok: {msg[:30]!r} -> {len(text)} chars")
            else:
                with _lock:
                    text = lingxi_chat(msg)
                log(f"chat ok: {msg[:30]!r} -> {len(text)} chars")
                self._json({
                    "id": chat_id, "object": "chat.completion",
                    "created": created, "model": model,
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": len(msg), "completion_tokens": len(text),
                              "total_tokens": len(msg) + len(text)},
                })
        except BrokenPipeError:
            pass
        except Exception as e:
            if not stream:
                openai_error(self, 502, f"upstream error: {e}")
            else:
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                except Exception:
                    pass
            log("chat FAILED:", repr(e)[:200])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--probe", action="store_true", help="发一条测试消息验证 token")
    args = ap.parse_args()

    if args.probe:
        t0 = time.time()
        reply = lingxi_chat("你好")
        print("PROBE OK (%.1fs):" % (time.time() - t0), reply)
        return

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"dsh_bridge listening on http://{args.host}:{args.port}  token={'set' if CONFIG['token'] else 'MISSING'}  proxy={CONFIG['proxy'] or 'off'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
