#!/usr/bin/env python3
"""stage4.py — 四层权限栈 + 沙箱

📖 覆盖论文: §8.5 执行与沙箱 / §10 安全与权限模型
🔑 本级新概念（四层栈，每层可独立失败关闭）:
   L1 规则层  —— permissions.json: allow/deny/ask × pattern，首条命中生效（用户可编辑）
   L2 钩子层  —— pre_tool 外部脚本：可拦截/改写任何调用（包括规则放行的）
   L3 审批层  —— once/always/reject 人工裁决（fail-closed）
   L4 沙箱层  —— bwrap: 全盘只读 + 工作区可写 + 断网（执行兜底）
   外加 audit.log 审计留痕。

用法: python3 stage4.py [--config permissions.json] [--budget N] ...
启动前: set -a; source .env; set +a
"""
import argparse
import fnmatch
import json
import os
import readline  # noqa: F401 — 激活 input() 行编辑；副作用 import 不可删
import re
import shutil
import subprocess
import sys
import time

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, "history.jsonl")
AUDIT_LOG = os.path.join(HERE, "audit.log")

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
    {"type": "function", "function": {
        "name": "read_file",
        "description": "分页读取文件，返回带行号的内容。大文件用 offset/count 翻页。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "文件路径"},
            "offset": {"type": "integer", "description": "起始行号，默认 1"},
            "count": {"type": "integer", "description": "读取行数，默认 100，上限 200"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": "精确替换文件中唯一匹配的一段文本。适合小改动。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "文件路径"},
            "old_str": {"type": "string", "description": "被替换原文（精确匹配）"},
            "new_str": {"type": "string", "description": "新文本"}},
            "required": ["path", "old_str", "new_str"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "整体写入/创建文件。小改动请用 edit_file。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "文件路径"},
            "content": {"type": "string", "description": "完整文件内容"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "run_shell",
        "description": "在沙箱内执行 shell 命令（全盘只读、工作区可写、断网），返回 exit 码和输出。用于运行测试。",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string", "description": "shell 命令"}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "set_policy",
        "description": "修改 harness 工作策略。仅当用户明确要求时使用。policy 目前只支持 verification，value 为 off/on。",
        "parameters": {"type": "object", "properties": {
            "policy": {"type": "string"}, "value": {"type": "string"},
            "reason": {"type": "string", "description": "原因（留痕）"}},
            "required": ["policy", "value"]}}},
]

POLICY = {"verification": True}
CONTEXT = {"budget": 32000, "compactions": 0, "culled": 0}
AUTO_APPROVED = set()  # ("always" 的会话内存化)
PERMISSIONS = {"default": "ask", "rules": [], "hooks": {"pre_tool": []}}


class Model:
    def __init__(self, model=None, base_url=None, api_key=None):
        self.model = model or os.environ.get("MIMO_MODEL", "mimo-v2.6-flash")
        self.client = OpenAI(
            base_url=base_url or os.environ["MIMO_BASE_URL"],
            api_key=api_key or os.environ["MIMO_API_KEY"],
        )

    def complete(self, messages, tools=None):
        stream = self.client.chat.completions.create(
            model=self.model, messages=messages, tools=tools, stream=True)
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


# ══════════ 上下文工程（级 3 遗产）══════════

def estimate_tokens(messages):
    chars = sum(len(m.get("content") or "") +
                (len(json.dumps(m["tool_calls"], ensure_ascii=False)) if m.get("tool_calls") else 0)
                for m in messages)
    return chars // 3 + 40 * len(messages) + 120


def extract_facts(lead):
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


def cull_old_tool_outputs(messages, keep_recent=2, max_len=300):
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    for i in (tool_idx[:-keep_recent] if keep_recent else tool_idx):
        c = messages[i].get("content") or ""
        if len(c) > max_len:
            messages[i] = {**messages[i], "content": c[:max_len] + f"\n…[已裁剪: 原 {len(c)} 字符]"}
            CONTEXT["culled"] += 1
    return messages


def summarize_lead(model, messages, keep_tail=4):
    if len(messages) <= keep_tail + 2:
        return messages
    system, lead, recent = messages[0], messages[1:-keep_tail], messages[-keep_tail:]
    if not lead:
        return messages
    dump = json.dumps(lead, ensure_ascii=False)
    summarizer = Model(model="mimo-v2.6-flash")
    resp = summarizer.client.chat.completions.create(
        model=summarizer.model,
        messages=[{"role": "user", "content":
            "把以下 agent 工作历史压缩成中文摘要，必须保留：任务目标、已做的修改、验证结果、"
            "未解决的问题、关键数字。直接输出摘要正文。\n\n" + dump}],
        stream=False)
    text = resp.choices[0].message.content or "(空)"
    hard = extract_facts(lead)
    summary = {"role": "system", "content": "[历史摘要] " + text + "\n[硬事实]\n" + hard}
    CONTEXT["compactions"] += 1
    print(f"[context] 摘要压缩：前导 {len(lead)} 条 → 1 条", file=sys.stderr)
    return [system, summary] + recent


def context_guard(model, messages):
    est = estimate_tokens(messages)
    budget = CONTEXT["budget"]
    if est > budget * 0.5:
        print(f"[context] ≈{est} tokens = 预算 {budget} 的 {est * 100 // budget}%", file=sys.stderr)
    if est <= budget * 0.8:
        return messages
    messages = cull_old_tool_outputs(messages)
    if estimate_tokens(messages) > budget * 0.8 and len(messages) > 6:
        messages = summarize_lead(model, messages)
    return messages


# ══════════ 四层权限栈（本级核心）══════════

def load_permissions(path):
    global PERMISSIONS
    with open(path, encoding="utf-8") as f:
        PERMISSIONS = json.load(f)
    return PERMISSIONS


def audit(**kw):
    kw["ts"] = time.strftime("%H:%M:%S")
    with open(AUDIT_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(kw, ensure_ascii=False) + "\n")


def primary_arg(name, args):
    """规则匹配的主参数：shell 匹配命令、文件工具匹配路径、set_policy 匹配策略名。"""
    if name == "run_shell":
        return args.get("command", "")
    if name == "set_policy":
        return args.get("policy", "")
    return args.get("path", "")


def permission_evaluate(name, primary):
    """L1 规则层：先查 always 批准（模式匹配），再首条命中规则，未命中走 default。"""
    for n, pat in AUTO_APPROVED:
        if n == name and fnmatch.fnmatch(primary, pat):
            return "allow", f"always({pat})"
    for rule in PERMISSIONS.get("rules", []):
        if rule["tool"] == name and fnmatch.fnmatch(primary, rule["pattern"]):
            return rule["action"], rule["pattern"]
    return PERMISSIONS.get("default", "ask"), "default"


def run_hooks(call):
    """L2 钩子层：外部脚本逐个过堂；任何异常 fail-closed。"""
    for cmd in PERMISSIONS.get("hooks", {}).get("pre_tool", []):
        try:
            r = subprocess.run(
                cmd, shell=True, cwd=HERE, timeout=5,
                input=json.dumps({"name": call["name"], "arguments": call["arguments"]}),
                capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            return "deny", "钩子超时（fail-closed）"
        if r.returncode == 2:
            return "deny", (r.stdout or "钩子拒绝").strip()
        if r.returncode != 0:
            return "deny", f"钩子异常退出 {r.returncode}（fail-closed）"
    return "allow", ""


def ask_user(call):
    """L3 审批层：once/always/reject，fail-closed。"""
    print(f"\n[权限] 请求批准: {call['name']}({call['arguments'][:100]})", file=sys.stderr)
    print("[权限]  once=本次放行  always=永久放行  reject=拒绝 > ", end="", flush=True)
    try:
        reply = input().strip().lower()
    except EOFError:
        return "reject"
    return reply if reply in ("once", "always", "reject") else "reject"


SANDBOX = shutil.which("bwrap")


def tool_run_shell(command):
    """L4 沙箱层：bwrap 全盘只读+工作区可写+断网。"""
    if SANDBOX:
        full = [SANDBOX, "--ro-bind", "/", "/", "--bind", HERE, HERE,
                "--chdir", HERE, "--unshare-net", "--die-with-parent",
                "--", "sh", "-c", command]
        print("[sandbox] bwrap: 全盘只读+工作区可写+断网", file=sys.stderr)
    else:
        full = ["sh", "-c", command]
        print("[sandbox] 警告: 无 bwrap，裸执行", file=sys.stderr)
    try:
        r = subprocess.run(full, capture_output=True, text=True, timeout=60, cwd=HERE)
    except subprocess.TimeoutExpired:
        return "错误：命令超时（60 秒上限）"
    out = r.stdout + (f"\n[stderr]\n{r.stderr}" if r.stderr else "")
    if len(out) > 6000:
        out = out[:6000] + "\n…[输出已截断]"
    return f"exit={r.returncode}\n{out}"


# ══════════ 工具实现 ══════════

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
        return "错误：old_str 找不到（必须精确匹配），请用 read_file 核对原文"
    if n > 1:
        return f"错误：old_str 出现 {n} 次不唯一，请带更多上下文"
    new_content = content.replace(old_str, new_str, 1)
    with open(path, "w", encoding="utf-8") as f:
        f.write(new_content)
    return f"已替换 1 处（传输约 {len(old_str) + len(new_str)} 字符）"


def tool_write_file(path, content):
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return f"已写入 {path}（{len(content.splitlines())} 行）"


def tool_set_policy(policy, value, reason=""):
    if policy != "verification":
        return f"错误：未知策略 {policy}"
    if value not in ("on", "off"):
        return "错误：value 只支持 on/off"
    POLICY["verification"] = value == "on"
    audit(stage="策略", tool="set_policy", decision=f"verification={value}", reason=reason[:80])
    return f"策略已更新: verification={value}"


def run_tool(call):
    print(f"[tool] {call['name']}({call['arguments'][:100]})", file=sys.stderr)
    try:
        args = json.loads(call["arguments"] or "{}")
    except json.JSONDecodeError as e:
        return f"错误：arguments 不是合法 JSON: {e}"

    primary = primary_arg(call["name"], args)

    # L1 规则层
    action, source = permission_evaluate(call["name"], primary)
    audit(stage="L1规则", tool=call["name"], target=primary[:80], decision=action, source=source)
    if action == "deny":
        return f"错误：此操作被策略拒绝（规则: {source}）"

    # L2 钩子层（规则放行的也要过堂）
    verdict, reason = run_hooks(call)
    audit(stage="L2钩子", tool=call["name"], target=primary[:80], decision=verdict, note=reason[:80])
    if verdict == "deny":
        return f"错误：钩子拦截: {reason}"

    # L3 审批层
    if action == "ask":
        reply = ask_user(call)
        audit(stage="L3审批", tool=call["name"], target=primary[:80], decision=reply)
        if reply == "reject":
            return "错误：用户拒绝了此操作"
        if reply == "always":
            # 按模式泛化保存（对齐 opencode 的 save 语义）：echo a → 保存 "echo *"
            head = primary.split()[0] if " " in primary else primary
            AUTO_APPROVED.add((call["name"], head + " *" if " " in primary else primary))
            print(f"[权限] 已记住: {call['name']}({head} *) 后续同类免问", file=sys.stderr)

    # L4 执行（run_shell 走沙箱）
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
    print(f"[stats] messages={len(messages)} ≈{est}tok 预算={CONTEXT['budget']} "
          f"压缩={CONTEXT['compactions']} 裁剪={CONTEXT['culled']}", file=sys.stderr)


def agent_turn(model, messages):
    print("助手> ", end="", flush=True)
    dirty = False
    reminders = 0
    while True:
        messages = context_guard(model, messages)
        text, tool_calls = "", None
        for kind, payload in model.complete(messages, tools=TOOLS):
            if kind == "text":
                print(payload, end="", flush=True)
                text += payload
            else:
                tool_calls = payload

        if tool_calls:
            messages.append({"role": "assistant", "content": text or None,
                             "tool_calls": [{"id": c["id"], "type": "function",
                                             "function": {"name": c["name"], "arguments": c["arguments"]}}
                                            for c in tool_calls]})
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
    parser = argparse.ArgumentParser(description="stage4 agent（级4：权限栈+沙箱）")
    parser.add_argument("-c", "--continue", dest="resume", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--no-verify", action="store_true")
    parser.add_argument("--budget", type=int, default=32000)
    parser.add_argument("--config", default=os.path.join(HERE, "permissions.json"))
    args = parser.parse_args()

    perms = load_permissions(args.config)
    CONTEXT["budget"] = args.budget
    if args.no_verify:
        POLICY["verification"] = False

    model = Model(model=args.model)
    history = load_history() if args.resume else []
    if history:
        messages = history
        print(f"[stage4] 已续上 {len(messages)} 条历史")
    else:
        open(HISTORY_FILE, "w").close()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        save_message(messages[0])
        n_rules = len(perms.get("rules", []))
        print(f"[stage4] 新对话 | model={model.model} | 规则{n_rules}条 "
              f"钩子{len(perms.get('hooks', {}).get('pre_tool', []))}个 "
              f"沙箱={'bwrap' if SANDBOX else '无'} | Ctrl-D 退出")

    while True:
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[stage4] 再见")
            break
        if not user_input:
            continue
        if user_input.startswith("/"):
            parts = user_input.split()
            if parts[0] == "/policy":
                print(f"[策略] POLICY={POLICY} default={PERMISSIONS.get('default')} "
                      f"规则={len(PERMISSIONS.get('rules', []))}条 钩子={PERMISSIONS.get('hooks')} "
                      f"沙箱={'bwrap' if SANDBOX else '无'} 审计={os.path.basename(AUDIT_LOG)}")
            else:
                print("[策略] 未知命令（可用: /policy）")
            continue
        if args.debug:
            print(f"[debug] repr={user_input!r}")
        messages.append({"role": "user", "content": user_input})
        save_message(messages[-1])
        try:
            messages = agent_turn(model, messages)
        except KeyboardInterrupt:
            print("\n[stage4] 已中断本轮")
        stats(messages)


if __name__ == "__main__":
    sys.exit(main())
