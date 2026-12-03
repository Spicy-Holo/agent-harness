#!/usr/bin/env python3
"""demo_repair_loop.py — 回答：模型不用工具，harness 就没辙了吗？

实验A: 明令禁用工具 → 模型仍调用（工具先验之强的证据）
实验B: 不注册工具（必然"该用没用"）→ harness 检测 → 修复消息 → 模型照做
"""
import os

from openai import OpenAI

client = OpenAI(
    base_url=os.environ["MIMO_BASE_URL"],
    api_key=os.environ["MIMO_API_KEY"],
)
MODEL = os.environ.get("MIMO_MODEL", "mimo-v2.6-flash")
TOOLS = [{
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "读取本地文件内容",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}]


def call(messages, tools=None):
    r = client.chat.completions.create(
        model=MODEL, messages=messages, tools=tools if tools is not None else TOOLS
    )
    return r.choices[0].message


print("实验A：system 明令『不要使用任何工具』——看工具先验有多强")
m = call([
    {"role": "system", "content": "直接回答用户问题，不要使用任何工具。"},
    {"role": "user", "content": "sample.txt 的第四行是什么？"},
])
if m.tool_calls:
    print("  → 无视禁令仍调用了工具:", m.tool_calls[0].function.name, m.tool_calls[0].function.arguments)
else:
    print("  → 服从禁令，没调工具 =", (m.content or "")[:60])

print("\n实验B：不注册工具（模拟工具缺失），必然制造『该用没用』")
messages = [
    {"role": "user", "content": "sample.txt 的第四行是什么？"},
]
m = call(messages, tools=[])   # ← 工具根本不在场
print("  第1轮（无工具可用）：回答 =", (m.content or "")[:80])
print("  → harness 检测：问题指向文件 + 零工具调用 = 判定『该用没用』")
messages.append({"role": "assistant", "content": m.content})
messages.append({"role": "user",
                 "content": "你必须使用 read_file 工具读取 sample.txt 后再回答第四行，禁止凭记忆编造。"})
m = call(messages)             # ← 修复轮：工具注册回来 + 修复消息
if m.tool_calls:
    tc = m.tool_calls[0]
    print("  第2轮（修复后）：调用了工具 =", tc.function.name, tc.function.arguments)
else:
    print("  第2轮（修复后）：仍不调用 =", (m.content or "")[:80])
