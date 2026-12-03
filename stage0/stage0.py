#!/usr/bin/env python3
"""stage0.py — 终端聊天循环

📖 覆盖论文: §6.2 迭代循环 / §7.1 provider 抽象 / §7.4 流式

用法:
    python3 stage0.py                            # 新对话
    python3 stage0.py -c                         # 练习4: 从 history.jsonl 续上
    python3 stage0.py --model mimo-v2.6-flash    # 练习1: 换模型=换构造参数
    python3 stage0.py --debug                    # 练习5: 打印输入 repr
启动前: set -a; source .env; set +a
"""
import argparse
import json
import os
import readline  # noqa: F401 — 必须显式 import 才激活 input() 行编辑（方向键/退格/CJK）；副作用 import 不可删
import sys

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, "history.jsonl")

SYSTEM_PROMPT = "你是一只说话每句结尾都带'喵'的猫娘，回答保持简洁。"  # 练习2


class Model:
    """模型 = 无状态函数：收 messages 列表，吐文本。换模型 = 换构造参数（§7.1）。"""

    def __init__(self, model=None, base_url=None, api_key=None):
        self.model = model or os.environ.get("MIMO_MODEL", "mimo-v2.6-flash")
        self.client = OpenAI(
            base_url=base_url or os.environ["MIMO_BASE_URL"],
            api_key=api_key or os.environ["MIMO_API_KEY"],
        )

    def complete(self, messages):
        """逐段产出文本（真流式）。每轮都把完整历史全发给 API——模型无记忆（§7.4）。"""
        stream = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            stream=True,
        )
        for chunk in stream:
            if not chunk.choices:  # 防御：部分兼容端点会发空 choices 的尾部 chunk
                continue
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return []
    with open(HISTORY_FILE, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def save_message(msg):
    with open(HISTORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(msg, ensure_ascii=False) + "\n")


def stats(messages):
    chars = sum(len(m["content"]) for m in messages)
    print(f"[stats] messages={len(messages)} 历史字符={chars} ← 只涨不跌，级3的伏笔", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description="stage0 聊天循环（级0）")
    parser.add_argument("-c", "--continue", dest="resume", action="store_true",
                        help="练习4: 从 history.jsonl 续上")
    parser.add_argument("--model", help="练习1: 换模型=换构造参数，harness 零改动")
    parser.add_argument("--debug", action="store_true", help="练习5: 打印输入的 repr")
    args = parser.parse_args()

    model = Model(model=args.model)

    history = load_history() if args.resume else []
    if history:
        messages = history
        print(f"[stage0] 已续上 {len(messages)} 条历史 | model={model.model}")
    else:
        if args.resume:
            print("[stage0] 无历史可续，开新对话")
        open(HISTORY_FILE, "w").close()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        save_message(messages[0])
        print(f"[stage0] 新对话 | model={model.model} | Ctrl-D 退出")

    while True:
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[stage0] 再见")
            break
        if not user_input:
            continue
        if args.debug:
            print(f"[debug] repr={user_input!r}")

        messages.append({"role": "user", "content": user_input})
        save_message(messages[-1])

        print("助手> ", end="", flush=True)
        assistant_text = ""
        try:
            for token in model.complete(messages):
                print(token, end="", flush=True)
                assistant_text += token
        except KeyboardInterrupt:
            print("\n[stage0] 已中断本轮（harness 决定终止，不打栈轨迹）")
        print()

        if assistant_text:
            messages.append({"role": "assistant", "content": assistant_text})
            save_message(messages[-1])
        stats(messages)


if __name__ == "__main__":
    sys.exit(main())
