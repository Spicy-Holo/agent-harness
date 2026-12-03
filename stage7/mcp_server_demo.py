#!/usr/bin/env python3
"""mcp_server_demo.py —— 最小 MCP server（stdio + JSON-RPC 2.0，逐行一条消息）。

   initialize（握手）→ tools/list（发现）→ tools/call（调用）
"""
import json
import sys

KB = {
    "sandbox": "沙箱 = 受限执行环境：全盘只读+工作区可写+断网。拦截发生在系统调用层，效果不可伪装。",
    "mcp": "MCP = Model Context Protocol，工具插座标准：server 提供工具，agent 作为客户端发现并调用。",
    "hook": "钩子 = 事件点上自动执行的用户脚本；规则比形状，钩子做判断。",
}

TOOLS = [
    {"name": "search_kb",
     "description": "查询内置知识库（模拟 RAG 检索工具）。按关键词返回相关资料条目。",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "关键词"}},
                     "required": ["query"]}},
    {"name": "word_stats",
     "description": "统计文本的字符数和词数。",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}},
                     "required": ["text"]}},
]


def call_tool(name, args):
    if name == "search_kb":
        q = args.get("query", "").lower()
        hits = [f"[{k}] {v}" for k, v in KB.items() if q in k or q in v.lower()]
        return "\n".join(hits) or f"知识库中没有 {args.get('query')!r} 的条目"
    if name == "word_stats":
        text = args.get("text", "")
        return f"字符 {len(text)}，词 {len(text.split())}"
    return f"未知工具 {name}"


def handle(req):
    method, rid = req.get("method"), req.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid,
                "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                           "serverInfo": {"name": "demo-kb-server", "version": "1.0"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        p = req["params"]
        text = call_tool(p.get("name", ""), p.get("arguments", {}))
        return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": text}]}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"未知方法 {method}"}}


for line in sys.stdin:                      # 行分隔 JSON：一行请求，一行应答
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("id") is None:               # 通知类消息（无 id）不回包
        continue
    sys.stdout.write(json.dumps(handle(req), ensure_ascii=False) + "\n")
    sys.stdout.flush()
