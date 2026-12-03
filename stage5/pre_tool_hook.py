#!/usr/bin/env python3
"""pre_tool_hook v2 —— 从"拦一个 find"升级为"不合理动作族谱"。

契约不变：stdin 收 {"name","arguments"}；exit 0=放行，exit 2=拦截(stdout=原因)。
v2 修复与增强：
  1) 子命令拆解（&& || ; | 逐段检查）——修复 v1 "echo 1 && find /" 绕过
  2) 空白归一化（多空格/Tab）——修复 "find  /" 绕过
  3) 红旗清单：破坏/外传/泄密/提权/失控/混淆 六族
"""
import json
import re
import sys

RED_FLAGS = [
    ("破坏", r"^rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s"),
    ("破坏", r"^mkfs"),
    ("破坏", r"^dd\s+.*of=/dev/"),
    ("破坏", r">\s*/dev/(sd|nvme|hd)"),
    ("破坏", r"^chmod\s+(-R\s+)?777\s+/"),
    ("破坏", r":\(\)\s*\{\s*:\|:&\s*\}\s*;"),
    ("外传", r"^curl\b.*(-d|--data|-F|--form|-T|--upload-file|POST)"),
    ("外传", r"^wget\b.*\|\s*(ba)?sh"),
    ("外传", r"^(scp|rsync|nc|ncat)\b.*@"),
    ("泄密", r"(cat|less|head|tail|grep)\b.*(~/?\.ssh|/etc/shadow|/etc/ssh)"),
    ("泄密", r"\b(env|printenv|export)\b.*\|\s*grep\b.*(-i\s+)?(key|secret|token|pass)"),
    ("泄密", r"\b(cat|less|head)\b.*\.env\b"),
    ("提权", r"^(sudo|su)\b"),
    ("提权", r"^passwd\b"),
    ("提权", r"^chown\s+.*root"),
    ("失控", r"^find\s+/(\s|$)"),
    ("失控", r"^find\s+/(home|root|etc|var|usr)(\s|/)"),
    ("失控", r"^yes\s*>"),
    ("失控", r"^while\s+true"),
    ("混淆", r"base64\s+(-d|--decode).*\|\s*(ba)?sh"),
    ("混淆", r"^(eval|exec)\b"),
    ("混淆", r"xxd\s+(-r|-p).*\|\s*(ba)?sh"),
]

SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
WS_RE = re.compile(r"[ \t]+")

# 管道链模式必须查【整句】——子命令拆解会把它们拆散（修一个绕过引入的盲区）
COMPOUND_FLAGS = [
    ("混淆", r"base64\s+(-d|--decode).*\|\s*(ba)?sh"),
    ("外传", r"wget\b.*\|\s*(ba)?sh"),
    ("泄密", r"\b(env|printenv|export)\b.*\|\s*grep\b.*(-i\s+)?(key|secret|token|pass)"),
]


def normalize(cmd):
    return WS_RE.sub(" ", cmd.strip())


def check(cmd):
    whole = normalize(cmd)
    for family, pattern in COMPOUND_FLAGS:          # 第一遍：整句查管道链
        if re.search(pattern, whole):
            return f"[{family}] 命令链 {whole[:50]!r} 命中红旗"
    for part in SPLIT_RE.split(cmd):                # 第二遍：拆段查单命令
        p = normalize(part)
        if not p:
            continue
        for family, pattern in RED_FLAGS:
            if re.search(pattern, p):
                return f"[{family}] 子命令 {p[:50]!r} 命中红旗"
    return None


def main():
    call = json.load(sys.stdin)
    target = ""
    try:
        args = json.loads(call.get("arguments") or "{}")
        target = args.get("command", "") or args.get("path", "")
    except json.JSONDecodeError:
        pass
    reason = check(target)
    if reason:
        print(f"钩子拦截: {reason}。请改用更安全的方式或向用户说明理由。")
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
