#!/usr/bin/env python3
"""demo_tool_control.py — 证明"工具调用不是求模型，是协议参数能规定的"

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
            "properties": {"path": {"type": "string", "description": "文件路径"}},
            "required": ["path"],
        },
    },
}]


def ask(label, user_msg, tool_choice):
    r = client.chat.completions.create(
        model=MODEL,
        messages=[{"role": "user", "content": user_msg}],
        tools=TOOLS,
        tool_choice=tool_choice,
    )
    m = r.choices[0].message
    print(f"--- {label} | tool_choice={tool_choice!r}")
    if m.tool_calls:
        for tc in m.tool_calls:
            print(f"    → 调用了工具: {tc.function.name}({tc.function.arguments})")
    else:
        print(f"    → 没调工具，纯文本回答: {(m.content or '')[:50]}…")


ask("实验1 明明该用工具", "读取 sample.txt 的内容给我看", "none")
ask("实验2 明明不需要工具", "你好呀，随便打个招呼", "required")
ask("实验3 强制指定函数", "今天天气怎么样？", {"type": "function", "name": "read_file"})
