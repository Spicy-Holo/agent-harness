#!/usr/bin/env python3
"""demo_live_state.py —— 证明"脚本提前写好，但每次执行都在读实时世界"。

模拟需求3（自然语言）："本会话第 3 次 shell 之后要拦下来审批"（50 缩成 3 演示）
脚本是提前写死的，但计数器文件是活的 —— 这就是代码和静态规则表的区别。
"""
import json
import os
import sys

COUNTER = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".demo_count")

call = json.load(sys.stdin)
count = int(open(COUNTER).read()) if os.path.exists(COUNTER) else 0
count += 1
open(COUNTER, "w").write(str(count))

print(f"[脚本第{count}次执行] 这段代码早已写好，但 count={count} 是此刻才读出来的")
if count > 3:
    print(f"钩子拦截: 本会话第 {count} 次 shell 超出预算（>3），请先向用户申请")
    sys.exit(2)
sys.exit(0)
