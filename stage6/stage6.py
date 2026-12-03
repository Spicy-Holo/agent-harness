#!/usr/bin/env python3
"""stage6.py — 扩展面三件套（MCP 插座 / Skills 抽屉 / 事件总线）

📖 覆盖论文: §12 扩展机制
🔑 一句话: 工具可住外部进程(MCP)、说明书按需取用(Skills)、钩子点升级为订阅表(总线)。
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
import threading
import time

from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = os.path.join(HERE, "history.jsonl")
AUDIT_LOG = os.path.join(HERE, "audit.log")
AUDIT_LOCK = threading.Lock()
INBOX = []
INBOX_LOCK = threading.Lock()

SYSTEM_PROMPT = (
    "你是代码修复 agent。需要调查类子任务时派 explore 子 agent（task 工具），自己接收结论。"
    "修改后必须 run_shell 验证。当任务涉及特定流程/规范时，先用 load_skill 加载对应技能再执行。"
    "用户明确要求调整工作策略时必须调用 set_policy，禁止口头答应。"
)

# ══════════ 事件总线（扩展面之三：行为扩展）══════════
# 一句话：到点广播，谁订阅谁执行——加钩子=注册函数，不改主流程。
BUS = {"pre_tool": [], "post_tool": [], "turn_start": [], "turn_end": []}


def subscribe(event, fn):
    BUS.setdefault(event, []).append(fn)


def publish(event, data):
    for fn in BUS.get(event, []):
        try:
            fn(data)
        except Exception as e:
            print(f"[bus] 订阅者异常({event}): {e}", file=sys.stderr)


# ══════════ MCP 客户端（扩展面之一：能力扩展）══════════

class MCPClient:
    """最小 MCP 客户端：起 server 子进程，stdio 收发行分隔 JSON-RPC 2.0。
    三步协议：initialize（握手）→ tools/list（发现）→ tools/call（调用）。"""

    def __init__(self, cmd, name):
        self.name = name
        self.proc = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, bufsize=1)
        self._id = 0
        self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                    "clientInfo": {"name": "stage6", "version": "1.0"}})
        self.notify("notifications/initialized")

    def _send(self, obj):
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _recv(self):
        return json.loads(self.proc.stdout.readline())

    def request(self, method, params=None):
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}})
        while True:
            msg = self._recv()
            if msg.get("id") == self._id:
                return msg.get("result", {})

    def notify(self, method):
        self._send({"jsonrpc": "2.0", "method": method, "params": {}})

    def list_tools(self):
        return self.request("tools/list").get("tools", [])

    def call_tool(self, name, arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        return "\n".join(parts) or "(空结果)"


MCP_SERVERS = {"demo-kb": f'python3 "{os.path.join(HERE, "mcp_server_demo.py")}"'}
MCP_CLIENTS = {}      # 工具名 -> client
RUNTIME_TOOLS = []    # 静态 TOOLS + 动态发现的 MCP 工具


def connect_mcp():
    for server, cmd in MCP_SERVERS.items():
        try:
            c = MCPClient(cmd, server)
            names = []
            for t in c.list_tools():
                MCP_CLIENTS[t["name"]] = c
                RUNTIME_TOOLS.append({
                    "type": "function",
                    "function": {"name": t["name"], "description": t.get("description", ""),
                                 "parameters": t.get("inputSchema", {"type": "object"})}})
                names.append(t["name"])
            print(f"[mcp] 已接入 {server}: {names}", file=sys.stderr)
        except Exception as e:
            print(f"[mcp] {server} 接入失败: {e}", file=sys.stderr)


# ══════════ 子 agent 类型 ══════════
SUBAGENT_TYPES = {
    "explore": {
        "tools": ["read_file"],
        "system": "你是只读侦察员。只用 read_file 调查任务，禁止修改任何东西。"
                  "最后只输出简明结论（数字/事实），不要复述过程。",
    },
    "default": {
        "tools": None,
        "system": "你是执行专员。用给定工具完成任务，最后输出简明结果报告。",
    },
}

TOOLS = [
    {"type": "function", "function": {
        "name": "task",
        "description": "派出子 agent 执行独立子任务（独立上下文，只回传结论）。explore=只读侦察，default=全能执行。",
        "parameters": {"type": "object", "properties": {
            "description": {"type": "string"}, "prompt": {"type": "string"},
            "agent_type": {"type": "string", "description": "explore 或 default"}},
            "required": ["description", "prompt"]}}},
    {"type": "function", "function": {
        "name": "load_skill",
        "description": "按需加载技能说明书（SKILL.md）。当任务涉及特定流程/规范时使用（如 code-review、commit-style）。",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "技能名，如 code-review"}},
            "required": ["name"]}}},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "分页读取文件，返回带行号的内容。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "offset": {"type": "integer"}, "count": {"type": "integer"}},
            "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": "精确替换文件中唯一匹配的一段文本。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "old_str": {"type": "string"}, "new_str": {"type": "string"}},
            "required": ["path", "old_str", "new_str"]}}},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "整体写入/创建文件。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "run_shell",
        "description": "在沙箱内执行 shell 命令（全盘只读、工作区可写、断网）。",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "set_policy",
        "description": "修改 harness 工作策略。仅当用户明确要求时使用。policy=verification，value=off/on。",
        "parameters": {"type": "object", "properties": {
            "policy": {"type": "string"}, "value": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["policy", "value"]}}},
]

POLICY = {"verification": True}
CONTEXT = {"budget": 32000, "compactions": 0, "culled": 0, "subagents": 0, "tool_calls": 0}
AUTO_APPROVED = set()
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
    files, results = set(), set()
    for m in lead:
        c = m.get("content") or ""
        files.update(re.findall(r"[\w./-]+\.(?:py|txt|json|md|sh|ts|js)", c))
        results.update(re.findall(r"\d+/\d+\s*passed", c))
    parts = [f"- 原始任务: {first_user[:200]}"]
    if files:
        parts.append("- 涉及文件: " + ", ".join(sorted(files)))
    if results:
        parts.append("- 验证结果: " + ", ".join(sorted(results)))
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
    summary = {"role": "system", "content": "[历史摘要] " + text + "\n[硬事实]\n" + extract_facts(lead)}
    CONTEXT["compactions"] += 1
    return [system, summary] + recent


def context_guard(model, messages):
    est = estimate_tokens(messages)
    budget = CONTEXT["budget"]
    if est > budget * 0.5:
        print(f"[context] ≈{est}tok = {est * 100 // budget}%", file=sys.stderr)
    if est <= budget * 0.8:
        return messages
    messages = cull_old_tool_outputs(messages)
    if estimate_tokens(messages) > budget * 0.8 and len(messages) > 6:
        messages = summarize_lead(model, messages)
    return messages


# ══════════ 权限栈（级 4 遗产）══════════

def load_permissions(path):
    global PERMISSIONS
    with open(path, encoding="utf-8") as f:
        PERMISSIONS = json.load(f)
    return PERMISSIONS


def audit(**kw):
    kw["ts"] = time.strftime("%H:%M:%S")
    with AUDIT_LOCK:
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(kw, ensure_ascii=False) + "\n")


def primary_arg(name, args):
    if name == "run_shell":
        return args.get("command", "")
    if name == "set_policy":
        return args.get("policy", "")
    return args.get("path", args.get("query", args.get("name", "")))


def permission_evaluate(name, primary):
    for n, pat in AUTO_APPROVED:
        if n == name and fnmatch.fnmatch(primary, pat):
            return "allow", f"always({pat})"
    for rule in PERMISSIONS.get("rules", []):
        if rule["tool"] == name and fnmatch.fnmatch(primary, rule["pattern"]):
            return rule["action"], rule["pattern"]
    return PERMISSIONS.get("default", "ask"), "default"


def run_hooks(call):
    for cmd in PERMISSIONS.get("hooks", {}).get("pre_tool", []):
        try:
            r = subprocess.run(cmd, shell=True, cwd=HERE, timeout=5,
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
    print(f"\n[权限] 请求批准: {call['name']}({call['arguments'][:100]})", file=sys.stderr)
    print("[权限]  once=本次放行  always=永久放行  reject=拒绝 > ", end="", flush=True)
    try:
        reply = input().strip().lower()
    except EOFError:
        return "reject"
    return reply if reply in ("once", "always", "reject") else "reject"


SANDBOX = shutil.which("bwrap")


def tool_run_shell(command):
    if SANDBOX:
        full = [SANDBOX, "--ro-bind", "/", "/", "--bind", HERE, HERE,
                "--chdir", HERE, "--unshare-net", "--die-with-parent",
                "--", "sh", "-c", command]
    else:
        full = ["sh", "-c", command]
    try:
        r = subprocess.run(full, capture_output=True, text=True, timeout=60, cwd=HERE)
    except subprocess.TimeoutExpired:
        return "错误：命令超时（60 秒上限）"
    out = r.stdout + (f"\n[stderr]\n{r.stderr}" if r.stderr else "")
    if len(out) > 6000:
        out = out[:6000] + "\n…[输出已截断]"
    return f"exit={r.returncode}\n{out}"


# ══════════ 子 agent（级 5 遗产）══════════

def run_subagent(agent_type, prompt, description):
    spec = SUBAGENT_TYPES.get(agent_type, SUBAGENT_TYPES["default"])
    allowed = spec["tools"]
    tools = [t for t in RUNTIME_TOOLS
             if t["function"]["name"] != "task"
             and (allowed is None or t["function"]["name"] in allowed)]
    sub_model = Model()
    messages = [{"role": "system", "content": spec["system"]},
                {"role": "user", "content": prompt}]
    t0 = time.time()
    print(f"[task] ▶ 启动子agent[{agent_type}] {description!r}", file=sys.stderr)
    CONTEXT["subagents"] += 1
    final = ""
    for _step in range(10):
        text, tool_calls = "", None
        for kind, payload in sub_model.complete(messages, tools=tools):
            if kind == "text":
                text += payload
            else:
                tool_calls = payload
        if tool_calls:
            messages.append({"role": "assistant", "content": text or None,
                             "tool_calls": [{"id": c["id"], "type": "function",
                                             "function": {"name": c["name"], "arguments": c["arguments"]}}
                                            for c in tool_calls]})
            for c in tool_calls:
                result = run_tool(c, in_subagent=True)
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            continue
        final = text
        break
    dt = time.time() - t0
    print(f"[task] ◀ 完成 {description!r} 耗时 {dt:.1f}s", file=sys.stderr)
    return f"[子agent:{description}｜{agent_type}｜{dt:.1f}s]\n{final or '(步数用尽，未产出结论)'}"


def tool_task(description, prompt, agent_type="explore"):
    if agent_type not in SUBAGENT_TYPES:
        return f"错误：未知 agent_type {agent_type}（explore|default）"

    def _run():
        try:
            result = run_subagent(agent_type, prompt, description)
        except Exception as e:
            result = f"[子agent:{description}] 异常: {e}"
        with INBOX_LOCK:
            INBOX.append(result)

    threading.Thread(target=_run, daemon=True, name=f"bg-{description[:10]}").start()
    return (f"[已启动后台子agent:{description}] 完成后以 <subagent> 消息送达。"
            "继续做不重叠的工作，勿轮询、勿等待。")


# ══════════ Skills（扩展面之二：知识扩展）══════════

def tool_load_skill(name):
    safe = re.sub(r"[^\w-]", "", name)
    path = os.path.join(HERE, "skills", f"{safe}.md")
    if not os.path.isfile(path):
        avail = [f[:-3] for f in os.listdir(os.path.join(HERE, "skills")) if f.endswith(".md")]
        return f"错误：技能 {name!r} 不存在。可用: {avail}"
    with open(path, encoding="utf-8") as f:
        return f"[技能已加载:{safe}]\n{f.read()}"


def build_skill_catalog():
    """技能目录：名字+一句摘要【常驻】system prompt；全文【延迟】加载。
    没有目录，模型不知道有哪些技能——只能猜名字（opencode 的 SkillInstructions 同款注入）。"""
    base = os.path.join(HERE, "skills")
    items = []
    for f in sorted(os.listdir(base)):
        if f.endswith(".md"):
            with open(os.path.join(base, f), encoding="utf-8") as fh:
                first = next((l.strip() for l in fh if l.strip()), "")
            items.append(f"{f[:-3]}（{first.lstrip('# ').strip()}）")
    return "可用技能清单（任务匹配时用 load_skill(name) 加载全文）：" + "；".join(items)


# ══════════ 工具实现（级 2 遗产）═════════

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


# ══════════ run_tool 管线 + 总线广播 ══════════

def run_tool(call, in_subagent=False):
    print(f"[tool{'·子' if in_subagent else ''}] {call['name']}({call['arguments'][:80]})", file=sys.stderr)
    publish("pre_tool", call)              # ← 总线广播：到点，谁订谁收
    try:
        args = json.loads(call["arguments"] or "{}")
    except json.JSONDecodeError as e:
        return f"错误：arguments 不是合法 JSON: {e}"

    primary = primary_arg(call["name"], args)
    action, source = permission_evaluate(call["name"], primary)
    audit(stage="L1规则", tool=call["name"], target=primary[:80], decision=action, source=source)
    if action == "deny":
        return f"错误：此操作被策略拒绝（规则: {source}）"

    verdict, reason = run_hooks(call)
    if verdict == "deny":
        audit(stage="L2钩子", tool=call["name"], decision="deny", note=reason[:80])
        return f"错误：钩子拦截: {reason}"

    if action == "ask":
        if in_subagent:
            return "错误：子 agent 无审批权，此操作被拒（请在主循环执行）"
        reply = ask_user(call)
        audit(stage="L3审批", tool=call["name"], target=primary[:80], decision=reply)
        if reply == "reject":
            return "错误：用户拒绝了此操作"
        if reply == "always":
            head = primary.split()[0] if " " in primary else primary
            AUTO_APPROVED.add((call["name"], head + " *" if " " in primary else primary))

    try:
        if call["name"] in MCP_CLIENTS:    # ← MCP 工具：转发给外部 server
            result = MCP_CLIENTS[call["name"]].call_tool(call["name"], args)
        elif call["name"] == "read_file":
            result = tool_read_file(args.get("path", ""), args.get("offset", 1), args.get("count", 100))
        elif call["name"] == "edit_file":
            result = tool_edit_file(args.get("path", ""), args.get("old_str", ""), args.get("new_str", ""))
        elif call["name"] == "write_file":
            result = tool_write_file(args.get("path", ""), args.get("content", ""))
        elif call["name"] == "run_shell":
            result = tool_run_shell(args.get("command", ""))
        elif call["name"] == "set_policy":
            result = tool_set_policy(args.get("policy", ""), args.get("value", ""), args.get("reason", ""))
        elif call["name"] == "load_skill":
            result = tool_load_skill(args.get("name", ""))
        elif call["name"] == "task":
            result = tool_task(args.get("description", ""), args.get("prompt", ""), args.get("agent_type", "explore"))
        else:
            result = f"错误：未知工具 {call['name']}"
    except Exception as e:
        result = f"错误：工具执行异常: {e}"

    publish("post_tool", {"call": call, "result": result})   # ← 总线广播
    return result


# ── 总线订阅者示范：加钩子=注册函数，主流程零改动 ──
def _sub_audit(data):
    audit(stage="bus.post_tool", tool=data["call"]["name"], decision="done")


def _sub_count(data):
    CONTEXT["tool_calls"] += 1


subscribe("post_tool", _sub_audit)
subscribe("post_tool", _sub_count)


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
    print(f"[stats] messages={len(messages)} ≈{est}tok 工具调用={CONTEXT['tool_calls']} "
          f"子agent={CONTEXT['subagents']}", file=sys.stderr)


def agent_turn(model, messages):
    publish("turn_start", None)
    print("助手> ", end="", flush=True)
    dirty = False
    reminders = 0
    while True:
        with INBOX_LOCK:
            while INBOX:
                messages.append({"role": "user",
                                 "content": "<subagent>\n" + INBOX.pop(0) + "\n</subagent>"})
                save_message(messages[-1])
        messages = context_guard(model, messages)
        text, tool_calls = "", None
        for kind, payload in model.complete(messages, tools=RUNTIME_TOOLS):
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
            results = {}
            for i, c in enumerate(tool_calls):
                results[i] = run_tool(c)
            for i, c in enumerate(tool_calls):
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": results[i]})
                save_message(messages[-1])
                if not results[i].startswith("错误"):
                    if c["name"] in ("edit_file", "write_file"):
                        dirty = True
                    elif c["name"] == "run_shell":
                        dirty = False
            continue

        if POLICY["verification"] and dirty and reminders < 2:
            messages.append({"role": "assistant", "content": text or "(尝试收工)"})
            save_message(messages[-1])
            gate_msg = "[harness 硬约束] 你有未经验证的文件修改，禁止收工。请先 run_shell 验证。"
            print(f"\n[harness] 验证硬门触发（第{reminders + 1}次）", file=sys.stderr)
            messages.append({"role": "user", "content": gate_msg})
            save_message(messages[-1])
            reminders += 1
            continue

        print()
        if text:
            messages.append({"role": "assistant", "content": text})
            save_message(messages[-1])
        publish("turn_end", {"tool_calls": CONTEXT["tool_calls"]})   # ← 总线广播
        return messages


def main():
    parser = argparse.ArgumentParser(description="stage6 agent（级6：扩展面三件套）")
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

    RUNTIME_TOOLS.extend(TOOLS)     # 静态工具
    connect_mcp()                   # 动态工具（MCP 发现）

    model = Model(model=args.model)
    history = load_history() if args.resume else []
    if history:
        messages = history
        print(f"[stage6] 已续上 {len(messages)} 条历史")
    else:
        open(HISTORY_FILE, "w").close()
        messages = [{"role": "system", "content": SYSTEM_PROMPT + "\n" + build_skill_catalog()}]
        save_message(messages[0])
        skills = [f[:-3] for f in os.listdir(os.path.join(HERE, "skills")) if f.endswith(".md")]
        print(f"[stage6] 新对话 | model={model.model} | 工具 {len(RUNTIME_TOOLS)} 个"
              f"（静态 {len(TOOLS)} + MCP {len(RUNTIME_TOOLS) - len(TOOLS)}）| 技能 {skills}")

    while True:
        try:
            user_input = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[stage6] 再见")
            break
        if not user_input:
            continue
        if user_input.startswith("/"):
            if user_input.split()[0] == "/policy":
                print(f"[策略] POLICY={POLICY} 工具={len(RUNTIME_TOOLS)}个 "
                      f"订阅者={ {k: len(v) for k, v in BUS.items()} }")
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
            print("\n[stage6] 已中断本轮")
        stats(messages)


if __name__ == "__main__":
    sys.exit(main())
