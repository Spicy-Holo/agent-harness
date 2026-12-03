#!/usr/bin/env python3
"""stage2.py — 修玩具仓库（三件套 + 反思环 + 双编辑策略 + 分页视口）

📖 覆盖论文: §6.3 反思环 / §8.4 文件编辑策略 / §8.5 执行
🔑 本级新概念:
   1) ACI 分页视口 —— read_file 带行号+翻页，取代级 1 的粗暴截断
   2) 双编辑策略 —— edit_file(精确替换,省token) vs write_file(整文重写,适合大改)
   3) 反思环 —— 改代码→跑测试→失败回喂→再改，直到通过（agent 首次"自我纠错闭环"）
   4) run_shell —— 执行权更大的"手"（级 4 权限门的主要目标）

用法: python3 stage2.py [-c] [--model X] [--debug]
启动前: set -a; source .env; set +a
"""
import argparse
import fnmatch
import json
import os
import readline  # noqa: F401 — 激活 input() 行编辑；副作用 import 不可删
import subprocess
import sys

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, "history.jsonl")

SYSTEM_PROMPT = (
    "你是代码修复 agent，在玩具仓库中工作。严格遵循流程："
    "1) 先用 read_file 读懂相关代码和测试；"
    "2) 用 edit_file 做最小精确修复（新建文件才用 write_file）；"
    "3) 用 run_shell 运行测试验证；"
    "4) 测试失败则根据输出定位原因并继续修复，重复验证直到全部通过；"
    "5) 最后总结修改内容。禁止不做验证就宣称修复完成。"
    "注意：当用户明确要求调整工作策略时（例如说'不用跑测试验证了'、'别验证了'），"
    "必须调用 set_policy 工具真实修改策略，禁止只在文字上口头答应。"
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "分页读取文件，返回带行号的内容（行号供 edit_file 精确定位）。大文件用 offset/count 翻页，不要一次读太多。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "offset": {"type": "integer", "description": "起始行号，从 1 开始，默认 1"},
                    "count": {"type": "integer", "description": "读取行数，默认 100，上限 200"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "精确替换文件中唯一匹配的一段文本。适合小改动——比 write_file 省 token。old_str 必须在文件中恰好出现一次。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "old_str": {"type": "string", "description": "要被替换的原文（精确匹配，含空格缩进）"},
                    "new_str": {"type": "string", "description": "替换成的新文本"},
                },
                "required": ["path", "old_str", "new_str"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "整体写入/创建文件（整文重写）。适合新建文件或大范围改写；小改动请改用 edit_file 以节省 token。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {"type": "string", "description": "完整的新文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "执行 shell 命令并返回 exit 码和输出。用于运行测试验证修改，例如 python3 test_calculator.py。有 60 秒超时。",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_policy",
            "description": "修改 harness 工作策略。仅当用户明确要求改变工作方式时使用（例如用户明确说'不用跑测试验证了'）。policy 目前只支持 'verification'，value 为 'off' 或 'on'。",
            "parameters": {
                "type": "object",
                "properties": {
                    "policy": {"type": "string", "description": "策略名，目前只支持 verification"},
                    "value": {"type": "string", "description": "off=关闭验证要求，on=开启"},
                    "reason": {"type": "string", "description": "一句话说明为什么改（留痕用）"},
                },
                "required": ["policy", "value"],
            },
        },
    },
]


class Model:
    """模型 = 无状态函数（同级 1）。产出 ("text", 片段) 或 ("tools", tool_calls)。"""

    def __init__(self, model=None, base_url=None, api_key=None):
        self.model = model or os.environ.get("MIMO_MODEL", "mimo-v2.6-flash")
        self.client = OpenAI(
            base_url=base_url or os.environ["MIMO_BASE_URL"],
            api_key=api_key or os.environ["MIMO_API_KEY"],
        )

    def complete(self, messages, tools=None):
        stream = self.client.chat.completions.create(
            model=self.model, messages=messages, tools=tools, stream=True,
        )
        slots = {}
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                yield ("text", delta.content)
            for tc in (delta.tool_calls or []):
                slot = slots.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
        if slots:
            yield ("tools", [slots[i] for i in sorted(slots)])


# ── 工具实现（harness 侧执行器：模型提议，这里才真正动文件/动命令）──

def tool_read_file(path, offset=1, count=100):
    """ACI 分页视口：带行号 + 翻页游标（对照 opencode 的 offset/lineCount/next）。"""
    if not os.path.isfile(path):
        return f"错误：文件不存在 {path}"
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    total = len(lines)
    offset = max(1, int(offset))
    count = max(1, min(int(count), 200))
    window = lines[offset - 1: offset - 1 + count]
    if not window:
        return f"空结果：offset={offset} 超出范围（文件共 {total} 行）"
    body = "".join(f"{offset + i}: {line}" for i, line in enumerate(window))
    end = offset + len(window) - 1
    nxt = f" 下一页用 offset={end + 1}" if end < total else " 已到文件末尾"
    return f"{body}[共 {total} 行，当前 {offset}-{end}；{nxt}]"


def tool_edit_file(path, old_str, new_str):
    """精确替换（Aider SEARCH/REPLACE 家族）：唯一性检查 + 小改动省 token。"""
    if not os.path.isfile(path):
        return f"错误：文件不存在 {path}"
    with open(path, encoding="utf-8") as f:
        content = f.read()
    n = content.count(old_str)
    if n == 0:
        return "错误：old_str 找不到（必须精确匹配空格/缩进），请用 read_file 核对原文"
    if n > 1:
        return f"错误：old_str 出现 {n} 次不唯一，请带更多上下文行使其唯一"
    new_content = content.replace(old_str, new_str, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_content)
    return f"已替换 1 处（本次传输约 {len(old_str) + len(new_str)} 字符；整文重写需 {len(new_content)} 字符）"


def tool_write_file(path, content):
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return f"已写入 {path}（{len(content.splitlines())} 行）"


def tool_run_shell(command):
    """执行 shell（反思环的验证之手）。级 4 权限门将装在这里。"""
    try:
        r = subprocess.run(
            command, shell=True, capture_output=True, text=True,
            timeout=60, cwd=HERE,
        )
    except subprocess.TimeoutExpired:
        return "错误：命令超时（60 秒上限）"
    out = r.stdout + (f"\n[stderr]\n{r.stderr}" if r.stderr else "")
    if len(out) > 6000:
        out = out[:6000] + "\n…[输出已截断]"
    return f"exit={r.returncode}\n{out}"


# ── 权限系统雏形（级 4 的地基）──
# 规则 = (工具名, 命令模式, 动作)；动作: allow=放行 / ask=问人 / deny=拒绝
PERMISSION_RULES = [
    ("run_shell", "rm *", "ask"),
]
AUTO_APPROVED = set()  # "always" 的持久化近似（会话内存级）

POLICY = {"verification": True}  # 策略状态表：--no-verify、斜杠命令、set_policy 三条通道共写此表


def permission_gate(call):
    """路径 B 入口：工具执行前评估规则 → 'allow'|'ask'|'deny'。"""
    if call["name"] != "run_shell":
        return "allow"
    try:
        cmd = json.loads(call["arguments"] or "{}").get("command", "")
    except json.JSONDecodeError:
        return "allow"  # 畸形参数交给执行层报错
    for perm, pattern, action in PERMISSION_RULES:
        if perm == call["name"] and fnmatch.fnmatch(cmd, pattern):
            if pattern in AUTO_APPROVED:
                return "allow"
            return action
    return "allow"


def ask_user(call):
    """路径 B 的人工审批：暂停循环，问用户。fail-closed：拿不到输入就拒绝。"""
    print(f"\n[权限] 请求批准: {call['name']}({call['arguments'][:100]})", file=sys.stderr)
    print("[权限]  once=本次放行  always=永久放行  reject=拒绝 > ", end="", flush=True)
    try:
        reply = input().strip().lower()
    except EOFError:
        return "reject"
    return reply if reply in ("once", "always", "reject") else "reject"


def tool_set_policy(policy, value, reason=""):
    """路径 A · Level 2：模型当翻译，把自然语言意图转成结构化策略变更（执行仍在 harness）。"""
    if policy != "verification":
        return f"错误：未知策略 {policy}（目前只支持 verification）"
    if value not in ("on", "off"):
        return "错误：value 只支持 on/off"
    POLICY["verification"] = value == "on"
    print(f"[策略] set_policy(verification={value}) 原因: {reason}", file=sys.stderr)
    return f"策略已更新: verification={value}"


def run_tool(call):
    print(f"[tool] {call['name']}({call['arguments'][:120]}…)" if len(call["arguments"]) > 120
          else f"[tool] {call['name']}({call['arguments']})", file=sys.stderr)
    verdict = permission_gate(call)   # ← 路径 B 执行点：先过权限门，再动手
    if verdict == "deny":
        return "错误：此操作被策略拒绝"
    if verdict == "ask":
        reply = ask_user(call)
        if reply == "reject":
            return "错误：用户拒绝了此操作"
        if reply == "always":
            for _, pattern, _ in PERMISSION_RULES:
                AUTO_APPROVED.add(pattern)
    try:
        args = json.loads(call["arguments"] or "{}")
    except json.JSONDecodeError as e:
        return f"错误：arguments 不是合法 JSON: {e}"
    try:
        if call["name"] == "read_file":
            return tool_read_file(args.get("path", ""), args.get("offset", 1), args.get("count", 100))
        if call["name"] == "edit_file":
            return tool_edit_file(args.get("path", ""), args.get("old_str", ""), args.get("new_str", ""))
        if call["name"] == "write_file":
            return tool_write_file(args.get("path", ""), args.get("content", ""))
        if call["name"] == "run_shell":
            return tool_run_shell(args.get("command", ""))
        if call["name"] == "set_policy":
            return tool_set_policy(args.get("policy", ""), args.get("value", ""), args.get("reason", ""))
        return f"错误：未知工具 {call['name']}"
    except Exception as e:  # 工具崩溃不能带崩 harness，错误回喂让模型恢复
        return f"错误：工具执行异常: {e}"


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
    print(f"[stats] messages={len(messages)} 历史字符={chars}", file=sys.stderr)


def agent_turn(model, messages):
    """工具环 + 反思环 + 验证硬门。

    硬门语义：edit/write 成功 → dirty=True；run_shell 成功 → dirty=False。
    模型想在 dirty=True 时收工 → harness 强制注入提醒消息、拒绝收工（代码级硬约束）。
    开关门由 POLICY["verification"] 决定，三条通道（--no-verify / 斜杠命令 / set_policy 工具）共写此表。
    """
    print("助手> ", end="", flush=True)
    dirty = False
    reminders = 0
    while True:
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
                result = run_tool(c)
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
                save_message(messages[-1])
                if not result.startswith("错误"):
                    if c["name"] in ("edit_file", "write_file"):
                        dirty = True
                    elif c["name"] == "run_shell":
                        dirty = False
            continue

        # 模型想收工 —— 验证硬门检查（harness 代码说了算；开门走 POLICY 三通道，聊天文本本身无效）
        if POLICY["verification"] and dirty and reminders < 2:
            messages.append({"role": "assistant", "content": text or "(尝试收工)"})
            save_message(messages[-1])
            gate_msg = ("[harness 硬约束] 你有未经验证的文件修改，禁止收工。"
                        "请先用 run_shell 运行测试验证修改，通过后再总结。")
            print(f"\n[harness] 验证硬门触发（第{reminders + 1}次）", file=sys.stderr)
            messages.append({"role": "user", "content": gate_msg})
            save_message(messages[-1])
            reminders += 1
            continue

        print()
        if text:
            messages.append({"role": "assistant", "content": text})
            save_message(messages[-1])
        return


def main():
    parser = argparse.ArgumentParser(description="stage2 agent（级2：修玩具仓库）")
    parser.add_argument("-c", "--continue", dest="resume", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--no-verify", action="store_true",
                        help="策略开关：关闭验证硬门（这是唯一合法的关闭方式，聊天指令无效）")
    args = parser.parse_args()
    if args.no_verify:
        POLICY["verification"] = False

    model = Model(model=args.model)
    history = load_history() if args.resume else []
    if history:
        messages = history
        print(f"[stage2] 已续上 {len(messages)} 条历史 | model={model.model}")
    else:
        if args.resume:
            print("[stage2] 无历史可续，开新对话")
        open(HISTORY_FILE, "w").close()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        save_message(messages[0])
        print(f"[stage2] 新对话 | model={model.model} | 工具: read/edit/write/run | Ctrl-D 退出")

    while True:
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[stage2] 再见")
            break
        if not user_input:
            continue
        # 路径 A：斜杠命令 = harness 前置拦截解析（自然语言之外的确定性通道）
        if user_input.startswith("/"):
            parts = user_input.split()
            if parts[0] == "/no-verify":
                POLICY["verification"] = False
                print("[策略] 验证硬门已关闭（走策略通道生效，不进对话）")
            elif parts[0] == "/verify":
                POLICY["verification"] = True
                print("[策略] 验证硬门已开启")
            elif parts[0] == "/policy":
                print(f"[策略] POLICY={POLICY} 规则={PERMISSION_RULES} 已批准={AUTO_APPROVED or '无'}")
            else:
                print(f"[策略] 未知命令 {parts[0]}（可用: /no-verify /verify /policy）")
            continue
        if args.debug:
            print(f"[debug] repr={user_input!r}")
        messages.append({"role": "user", "content": user_input})
        save_message(messages[-1])
        try:
            agent_turn(model, messages)
        except KeyboardInterrupt:
            print("\n[stage2] 已中断本轮（harness 决定终止）")
        stats(messages)


if __name__ == "__main__":
    sys.exit(main())
