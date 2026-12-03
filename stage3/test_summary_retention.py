#!/usr/bin/env python3
"""摘要保留性测试：种下已知事实 → 压缩 → 逐项检查丢没丢。

方法: 植入事实(PLANTED) + 噪音稀释 → 调 summarize_lead → 检查摘要含各事实
"""
from stage3 import summarize_lead

PLANTED = {
    "任务目标": "登录绕过",
    "修改文件": "src/auth.py",
    "验证结果": "5/5 passed",
    "关键行号": "4242",
}
NOISE = "这是一段用于稀释注意力的填充文本，模拟真实会话里大量的工具输出噪音。" * 25


def build_messages():
    lead = [
        {"role": "user", "content": "请修复 auth 模块的登录绕过漏洞"},
        {"role": "assistant", "content": "我先了解代码结构。"},
    ]
    for i in range(8):
        lead.append({"role": "tool", "tool_call_id": f"t{i}", "content": f"[第{i}次读取]\n{NOISE}"})
        lead.append({"role": "assistant", "content": f"第 {i} 步完成。{NOISE}"})
    # 4 个事实只出现一次，埋在不同深度
    lead.append({"role": "assistant", "content": "已在 src/auth.py 第 4242 行修复：check_password 增加空密码检查。"})
    lead.append({"role": "tool", "tool_call_id": "tv", "content": "exit=0\n5/5 passed"})
    lead.append({"role": "assistant", "content": "全部完成。"})
    system = {"role": "system", "content": "sys"}
    recent = [{"role": "user", "content": "(最近现场)"},
              {"role": "assistant", "content": "(现场)"},
              {"role": "tool", "tool_call_id": "r", "content": "(现场)"},
              {"role": "user", "content": "(现场)"}]
    return [system] + lead + recent


N = 6
hits = dict.fromkeys(PLANTED, 0)
for run in range(N):
    out = summarize_lead(None, build_messages())
    summary = out[1]["content"]
    verdict = []
    for name, token in PLANTED.items():
        ok = token in summary
        hits[name] += ok
        verdict.append(f"{name}={'✓' if ok else '✗'}")
    print(f"第{run + 1}次: " + " ".join(verdict))

print("\n════ 保留率 ════")
for name in PLANTED:
    print(f"{name}: {hits[name]}/{N}  ({hits[name] * 100 // N}%)")
