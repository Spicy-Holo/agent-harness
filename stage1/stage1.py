#!/usr/bin/env python3
"""stage1.py — 给 agent 加第一个工具 read_file

📖 覆盖论文: §8.1 工具规模光谱 / §8.2 工具接口设计
🔑 本级新概念:
   1) 工具环诞生 —— 聊天循环内多了"模型提议工具 → harness 执行 → 结果回喂"的内环
   2) 模型提议、harness 执行 —— tool_call 只是"请求"，真正碰磁盘的是 harness
   3) schema 的 description 就是 prompt
   4) 流式 tool_call 是碎片，重装是 harness 的活

用法:
    python3 stage1.py                  # 新对话
    python3 stage1.py -c               # 续上历史
    python3 stage1.py --model ...      # 换模型
    python3 stage1.py --debug          # 打印输入 repr
启动前: set -a; source .env; set +a
"""
import argparse
import json
import os
import readline  # noqa: F401 — 激活 input() 行编辑（方向键/退格/CJK）；副作用 import 不可删
import sys

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, "history.jsonl")

SYSTEM_PROMPT = "你是一个乐于助人的助手，可以读取本地文件。需要查看文件时使用 read_file 工具，不要凭空猜测文件内容。"

# ── 工具 schema：description 就是 prompt，写得好不好直接决定模型用不用、怎么用 ──
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取本地文件的内容。当用户要求查看、总结或分析某个文件时必须使用本工具，禁止凭空编造文件内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件路径，相对于当前工作目录，例如 sample.txt",
                    }
                },
                "required": ["path"],
            },
        },
    }
]

MAX_CHARS = 20000  # 防御：单次读取上限，防止把上下文一次吃光（级2的ACI伏笔）


class Model:
    """模型 = 无状态函数。本级新增：接受 tools 参数，产出文本片段或 tool_call 请求。"""

    def __init__(self, model=None, base_url=None, api_key=None):
        self.model = model or os.environ.get("MIMO_MODEL", "mimo-v2.6-flash")
        self.client = OpenAI(
            base_url=base_url or os.environ["MIMO_BASE_URL"],
            api_key=api_key or os.environ["MIMO_API_KEY"],
        )

    def complete(self, messages, tools=None):
        """流式产出两类事件：("text", 片段) 或 ("tools", tool_call 列表)。

        真实世界的流式 tool_call 是按 index 分片到达的（id/name/arguments
        各在不同 chunk 里），必须重装后才能用 —— 这段累加器就是 harness 的活。
        """
        stream = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            tools=tools,
            stream=True,
        )
        slots = {}  # index -> {id, name, arguments}
        for chunk in stream:
            if not chunk.choices:  # 防御：空 choices 尾包
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                yield ("text", delta.content)
            for tc in (delta.tool_calls or []):
                slot = slots.setdefault(
                    tc.index, {"id": "", "name": "", "arguments": ""}
                )
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
        if slots:
            yield ("tools", [slots[i] for i in sorted(slots)])


# ── harness 侧的工具执行器：模型只"提议"，真正碰磁盘的是这里 ──
def tool_read_file(path):
    if not path:
        return "错误：缺少 path 参数"
    if not os.path.isfile(path):
        return f"错误：文件不存在 {path}"   # 错误作为结果回喂，模型可自行恢复
    with open(path, encoding="utf-8", errors="replace") as f:
        content = f.read(MAX_CHARS)
    if len(content) == MAX_CHARS:
        content += "\n…[已截断：超过 20000 字符]"
    return content


def run_tool(call):
    print(f"[tool] {call['name']}({call['arguments']})", file=sys.stderr)
    try:
        args = json.loads(call["arguments"] or "{}")  # 防御：模型给的 JSON 可能是畸形的
    except json.JSONDecodeError as e:
        return f"错误：arguments 不是合法 JSON: {e}"
    if call["name"] == "read_file":
        return tool_read_file(args.get("path", ""))
    return f"错误：未知工具 {call['name']}"


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def save_message(msg):
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(msg, ensure_ascii=False) + "\n")


def stats(messages):
    chars = sum(len(m.get("content") or "") for m in messages)
    print(f"[stats] messages={len(messages)} 历史字符={chars} ← 只涨不跌，级3的伏笔", file=sys.stderr)


def agent_turn(model, messages):
    """一轮完整的 agent 交互 = 工具环（级1的核心新结构）：

    模型回复 ──有 tool_calls──▶ harness 执行 ──结果回喂──▶ 模型再回复 ──…──▶ 无工具则结束
    """
    print("助手> ", end="", flush=True)
    while True:  # ← 工具环：只在"模型还想调工具"时继续
        text, tool_calls = "", None
        for kind, payload in model.complete(messages, tools=TOOLS):
            if kind == "text":
                print(payload, end="", flush=True)
                text += payload
            else:
                tool_calls = payload

        if tool_calls:
            messages.append({
                "role": "assistant",
                "content": text or None,
                "tool_calls": [
                    {"id": c["id"], "type": "function",
                     "function": {"name": c["name"], "arguments": c["arguments"]}}
                    for c in tool_calls
                ],
            })
            save_message(messages[-1])
            for c in tool_calls:
                result = run_tool(c)  # ← 模型提议，harness 执行
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
                save_message(messages[-1])
            continue  # 结果回喂，让模型继续

        print()
        if text:
            messages.append({"role": "assistant", "content": text})
            save_message(messages[-1])
        return


def main():
    parser = argparse.ArgumentParser(description="stage1 agent（级1：+read_file 工具）")
    parser.add_argument("-c", "--continue", dest="resume", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()

    model = Model(model=args.model)

    history = load_history() if args.resume else []
    if history:
        messages = history
        print(f"[stage1] 已续上 {len(messages)} 条历史 | model={model.model}")
    else:
        if args.resume:
            print("[stage1] 无历史可续，开新对话")
        open(HISTORY_FILE, "w").close()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        save_message(messages[0])
        print(f"[stage1] 新对话 | model={model.model} | 工具: read_file | Ctrl-D 退出")

    while True:  # 对话环（沿用 stage0 结构）
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[stage1] 再见")
            break
        if not user_input:
            continue
        if args.debug:
            print(f"[debug] repr={user_input!r}")

        messages.append({"role": "user", "content": user_input})
        save_message(messages[-1])

        try:
            agent_turn(model, messages)  # 一轮 = 0..N 次工具调用 + 最终文本
        except KeyboardInterrupt:
            print("\n[stage1] 已中断本轮（harness 决定终止）")
        stats(messages)


if __name__ == "__main__":
    sys.exit(main())
