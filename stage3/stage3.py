#!/usr/bin/env python3
"""stage3.py — 上下文工程（预算镣铐 + 双级压缩 + 缓存边界组装）

📖 覆盖论文: §7.2 缓存边界组装 / §7.5 成本 / §9.1-9.5 压缩策略
🔑 本级新概念:
   1) 预算镣铐 —— 1M 窗口人为压到 --budget（默认 32k），制造疼痛学 compaction
   2) 双级压缩 —— 先裁旧工具输出（便宜、保结构）再摘要压缩（Aider 递归摘要家族）
   3) 模块化组装+缓存边界 —— system 永不动、摘要锚定、尾部只追加；压缩=受控 cache miss
   4) 摘要用小模型（flash）—— 模型分层使用，成本工程起步

用法: python3 stage3.py [--budget N] [-c] [--model X] [--debug]
启动前: set -a; source .env; set +a
"""
import argparse
import json
import os
import readline  # noqa: F401 — 激活 input() 行编辑；副作用 import 不可删
import re
import subprocess
import sys

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, "history.jsonl")

SYSTEM_PROMPT = (
    "你是代码修复 agent。严格遵循流程："
    "1) 先用 read_file 读懂相关代码和测试；"
    "2) 用 edit_file 做最小精确修复（新建文件才用 write_file）；"
    "3) 用 run_shell 运行测试验证；"
    "4) 测试失败则继续修复，重复验证直到通过；"
    "5) 最后总结修改内容。禁止不做验证就宣称修复完成。"
    "注意：当用户明确要求调整工作策略时（例如'不用跑测试验证了'），"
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
            "description": "执行 shell 命令并返回 exit 码和输出。用于运行测试验证修改。有 60 秒超时。",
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
            "description": "修改 harness 工作策略。仅当用户明确要求改变工作方式时使用。policy 目前只支持 'verification'，value 为 'off' 或 'on'。",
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

POLICY = {"verification": True}
PERMISSION_RULES = [("run_shell", "rm *", "ask")]
AUTO_APPROVED = set()
CONTEXT = {"budget": 32000, "compactions": 0, "culled": 0}


class Model:
    """模型 = 无状态函数（同级 1-2）。"""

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


# ══════════ 上下文工程（本级核心）══════════

def estimate_tokens(messages):
    """粗估 token：约 3 字符 ≈ 1 token，另计消息结构固定开销。真值看 API usage。"""
    chars = 0
    for m in messages:
        chars += len(m.get("content") or "")
        if m.get("tool_calls"):
            chars += len(json.dumps(m["tool_calls"], ensure_ascii=False))
    return chars // 3 + 40 * len(messages) + 120


def cull_old_tool_outputs(messages, keep_recent=2, max_len=300):
    """压缩第一级：裁旧工具输出。结构保真、代价最低——工具输出是空间大头
    且长期价值最低（旧 read 输出没人回头看）。只裁非最近的 role:tool 消息。"""
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    for i in (tool_idx[:-keep_recent] if keep_recent else tool_idx):
        c = messages[i].get("content") or ""
        if len(c) > max_len:
            messages[i] = {**messages[i],
                           "content": c[:max_len] + f"\n…[已裁剪: 原 {len(c)} 字符]"}
            CONTEXT["culled"] += 1
    return messages


def extract_facts(lead):
    """机械钉扎硬事实：正则从原文提取，不经过模型——拼进摘要后保留率 100%（按构造）。
    这是对'提示词强制保留'的机制升级：软提示管叙述，硬事实靠钉扎。"""
    first_user = next((m.get("content") or "" for m in lead if m.get("role") == "user"), "")
    files, results, lines = set(), set(), set()
    for m in lead:
        c = m.get("content") or ""
        files.update(re.findall(r"[\w./-]+\.(?:py|txt|json|md|sh|ts|js|yaml|yml)", c))
        results.update(re.findall(r"\d+/\d+\s*passed", c))
        lines.update(re.findall(r"第\s*(\d+)\s*行", c))
    parts = [f"- 原始任务: {first_user[:200]}"]
    if files:
        parts.append("- 涉及文件: " + ", ".join(sorted(files)))
    if results:
        parts.append("- 验证结果: " + ", ".join(sorted(results)))
    if lines:
        parts.append("- 关键行号: " + ", ".join(sorted(lines)))
    return "\n".join(parts)


def summarize_lead(model, messages, keep_tail=4):
    """压缩第二级：递归摘要（Aider 家族）。把 [system+前导] 之外的旧历史压成一条摘要，
    只保留最近 keep_tail 条原文。缓存边界设计：system(messages[0]) 永不改写；
    摘要条锚定在 messages[1]，只在压缩事件时更新——平时尾部 append 完全缓存友好。"""
    if len(messages) <= keep_tail + 2:
        return messages
    system, lead, recent = messages[0], messages[1:-keep_tail], messages[-keep_tail:]
    if not lead:
        return messages
    dump = json.dumps(lead, ensure_ascii=False)
    summarizer = Model(model="mimo-v2.6-flash")  # 摘要用小模型：质量要求低，成本减半
    resp = summarizer.client.chat.completions.create(
        model=summarizer.model,
        messages=[{"role": "user", "content":
            "把以下 agent 工作历史压缩成中文摘要，必须保留：任务目标、已做的修改（哪个文件改了什么）、"
            "已执行的验证及结果、未解决的问题、关键数字（行数/行号）。直接输出摘要正文，不要寒暄。\n\n" + dump}],
        stream=False,
    )
    text = resp.choices[0].message.content or "(空)"
    hard = extract_facts(lead)  # ← 机制级"强制保留"：硬事实与模型输出无关
    summary = {"role": "system",
               "content": "[历史摘要] " + text + "\n[硬事实]\n" + hard}
    CONTEXT["compactions"] += 1
    print(f"[context] 摘要压缩完成：前导 {len(lead)} 条 → 1 条摘要（cache miss 只发生在此刻）", file=sys.stderr)
    return [system, summary] + recent


def context_guard(model, messages):
    """上下文守门人：平时零打扰，越线才动手术（保护缓存前缀）。"""
    est = estimate_tokens(messages)
    budget = CONTEXT["budget"]
    if est > budget * 0.5:
        print(f"[context] 估算 {est} tokens ≈ 预算 {budget} 的 {est * 100 // budget}%", file=sys.stderr)
    if est <= budget * 0.8:
        return messages
    messages = cull_old_tool_outputs(messages)
    if estimate_tokens(messages) > budget * 0.8 and len(messages) > 6:
        messages = summarize_lead(model, messages)
    print(f"[context] 处理后 ≈ {estimate_tokens(messages)} tokens", file=sys.stderr)
    return messages


# ══════════ 工具执行（同级 2）══════════

def permission_gate(call):
    if call["name"] != "run_shell":
        return "allow"
    try:
        cmd = json.loads(call["arguments"] or "{}").get("command", "")
    except json.JSONDecodeError:
        return "allow"
    for perm, pattern, action in PERMISSION_RULES:
        if perm == call["name"] and fnmatch_match(cmd, pattern):
            return "allow" if pattern in AUTO_APPROVED else action
    return "allow"


def fnmatch_match(cmd, pattern):
    import fnmatch
    return fnmatch.fnmatch(cmd, pattern)


def ask_user(call):
    print(f"\n[权限] 请求批准: {call['name']}({call['arguments'][:100]})", file=sys.stderr)
    print("[权限]  once=本次放行  always=永久放行  reject=拒绝 > ", end="", flush=True)
    try:
        reply = input().strip().lower()
    except EOFError:
        return "reject"
    return reply if reply in ("once", "always", "reject") else "reject"


def tool_read_file(path, offset=1, count=100):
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
    try:
        r = subprocess.run(command, shell=True, capture_output=True, text=True,
                           timeout=60, cwd=HERE)
    except subprocess.TimeoutExpired:
        return "错误：命令超时（60 秒上限）"
    out = r.stdout + (f"\n[stderr]\n{r.stderr}" if r.stderr else "")
    if len(out) > 6000:
        out = out[:6000] + "\n…[输出已截断]"
    return f"exit={r.returncode}\n{out}"


def tool_set_policy(policy, value, reason=""):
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
    verdict = permission_gate(call)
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
    except Exception as e:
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
    est = estimate_tokens(messages)
    print(f"[stats] messages={len(messages)} 估算tokens={est} "
          f"预算={CONTEXT['budget']} 压缩次数={CONTEXT['compactions']} 裁剪次数={CONTEXT['culled']}",
          file=sys.stderr)


def agent_turn(model, messages):
    """工具环 + 反思环 + 验证硬门 + 上下文守门人。"""
    print("助手> ", end="", flush=True)
    dirty = False
    reminders = 0
    while True:
        messages = context_guard(model, messages)  # ← 本级新增：每轮循环先看预算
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
        return messages


def main():
    parser = argparse.ArgumentParser(description="stage3 agent（级3：上下文工程）")
    parser.add_argument("-c", "--continue", dest="resume", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--no-verify", action="store_true")
    parser.add_argument("--budget", type=int, default=32000,
                        help="上下文预算（tokens），默认 32000——1M 窗口的镣铐")
    args = parser.parse_args()

    CONTEXT["budget"] = args.budget
    if args.no_verify:
        POLICY["verification"] = False

    model = Model(model=args.model)
    history = load_history() if args.resume else []
    if history:
        messages = history
        print(f"[stage3] 已续上 {len(messages)} 条历史 | model={model.model}")
    else:
        if args.resume:
            print("[stage3] 无历史可续，开新对话")
        open(HISTORY_FILE, "w").close()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        save_message(messages[0])
        print(f"[stage3] 新对话 | model={model.model} | 预算={CONTEXT['budget']} tokens | Ctrl-D 退出")

    while True:
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[stage3] 再见")
            break
        if not user_input:
            continue
        if user_input.startswith("/"):
            parts = user_input.split()
            if parts[0] == "/policy":
                print(f"[策略] POLICY={POLICY} 预算={CONTEXT['budget']} "
                      f"压缩={CONTEXT['compactions']} 裁剪={CONTEXT['culled']}")
            else:
                print(f"[策略] 未知命令（可用: /policy）")
            continue
        if args.debug:
            print(f"[debug] repr={user_input!r}")
        messages.append({"role": "user", "content": user_input})
        save_message(messages[-1])
        try:
            messages = agent_turn(model, messages)
        except KeyboardInterrupt:
            print("\n[stage3] 已中断本轮（harness 决定终止）")
        stats(messages)


if __name__ == "__main__":
    sys.exit(main())
