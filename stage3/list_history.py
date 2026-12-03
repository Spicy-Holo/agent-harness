#!/usr/bin/env python3
"""list_history.py — 从 history.jsonl 生成工作清单。

分段规则：每个 user 消息 = 一段工作；动作/结果从 tool_calls 与 tool 回执里确定性提取。
"""
import json

HISTORY = "history.jsonl"


def load():
    with open(HISTORY, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main():
    msgs = load()
    segments = []
    cur = None
    for m in msgs:
        role = m.get("role")
        if role == "user" and not str(m.get("content") or "").startswith("[harness"):
            cur = {"task": (m.get("content") or "")[:42], "actions": [], "results": []}
            segments.append(cur)
        elif cur is not None:
            if role == "assistant" and m.get("tool_calls"):
                for tc in m["tool_calls"]:
                    name = tc["function"]["name"]
                    try:
                        args = json.loads(tc["function"]["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    if name in ("edit_file", "write_file"):
                        cur["actions"].append(f"{name} → {args.get('path', '?')}")
                    elif name == "run_shell":
                        cur["actions"].append(f"run → {args.get('command', '')[:36]}")
            elif role == "tool":
                c = m.get("content") or ""
                for line in c.splitlines():
                    if "passed" in line or line.startswith("exit="):
                        cur["results"].append(line[:36])

    for i, s in enumerate(segments, 1):
        print(f"段{i}: {s['task']}")
        for a in dict.fromkeys(s["actions"]):
            print(f"    动作 {a}")
        for r in dict.fromkeys(s["results"]):
            print(f"    结果 {r}")
    print(f"\n共 {len(segments)} 段（纯账本解析，0 次模型调用）"
          f"——勾选保留/总结/丢弃的手术 = 级 7")


if __name__ == "__main__":
    main()
