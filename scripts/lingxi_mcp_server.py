# -*- coding: utf-8 -*-
"""
lingxi_mcp_server.py — 灵犀 AI 客服 MCP 服务器（stdio JSON-RPC 2.0）
====================================================================

把灵犀聊天 API（/lingxi/api/v1/chat，见 scripts/dsh_bridge.py 头注）包装成
MCP 工具，供 DeepSeek Harness（DSH）/ pi 等支持 MCP 的 Agent 调用：
Agent 主脑继续用 DeepSeek，需要查话费/办业务/问套餐时调用本工具。

注册到 DSH（cordis.patch.yml 插桩示例）:
    - id: mcp-lingxi
      inserts:
        - module: "@deepseek-ai/dsh-mcp-client"
          config:
            serverName: lingxi
            transport: stdio
            command: python
            args: ["D:/Zcodexx项目/移动/scripts/lingxi_mcp_server.py"]
（具体 schema 以 dsh-mcp-manager 为准；也可在任何 MCP 客户端手动验证）

环境变量:
    LINGXI_TOKEN   必填，authToken（CI 抓包提取，失效重跑 CI）
    LINGXI_PROXY   可选，如 http://127.0.0.1:7897

本机手动验证:
    echo {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}} | python lingxi_mcp_server.py
"""

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# 复用 dsh_bridge 的 lingxi_chat()
os.environ.setdefault("LINGXI_TOKEN", os.environ.get("LINGXI_TOKEN", ""))
import dsh_bridge  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "lingxi", "version": "1.0.0"}

TOOLS = [
    {
        "name": "lingxi_chat",
        "description": (
            "中国移动 App 内置 AI 客服「灵犀」。可查询本机号码的话费余额/套餐/流量、"
            "办理业务、咨询移动业务问题。注意：单轮对话（无上下文），只答移动业务相关。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "发给灵犀的问题，如「查一下话费余额」「怎么开国际漫游」",
                },
                "session_id": {
                    "type": "string",
                    "description": "可选会话 ID（默认每调用独立会话）",
                },
            },
            "required": ["message"],
        },
    }
]


def handle(req):
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    if method == "initialize":
        return ok({
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        })
    if method == "notifications/initialized":
        return None  # 通知无需响应
    if method in ("tools/list",):
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name != "lingxi_chat":
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": f"unknown tool: {name}"}}
        msg = str(args.get("message", "")).strip()
        if not msg:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32602, "message": "message is required"}}
        try:
            t0 = time.time()
            text = dsh_bridge.lingxi_chat(msg, session_id=args.get("session_id"))
            return ok({
                "content": [{"type": "text", "text": text}],
                "meta": {"latency_s": round(time.time() - t0, 1)},
            })
        except Exception as e:
            return ok({
                "content": [{"type": "text", "text": f"lingxi 调用失败: {e}（token 可能过期，重跑 CI 刷新）"}],
                "isError": True,
            })
    if method == "ping":
        return ok({})
    if rid is None:
        return None
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": f"method not found: {method}"}}


def main():
    dsh_bridge.CONFIG["token"] = os.environ.get("LINGXI_TOKEN", "")
    dsh_bridge.CONFIG["proxy"] = os.environ.get("LINGXI_PROXY", "")
    if not dsh_bridge.CONFIG["token"]:
        print("LINGXI_TOKEN not set", file=sys.stderr)
        sys.exit(2)
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except ValueError:
            continue
        resp = handle(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
