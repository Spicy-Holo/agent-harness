# Agent Harness（Python）

手写实现的轻量级 Agent Harness。核心思想「模型提议，harness 执行」：工具执行、上下文管理、权限安全全部收敛在 harness 层——权限与安全住在 harness，不住在 prompt 里。

架构参照《Harness Engineering: Anatomy, Architecture, and Evolution of Coding Agents》（arXiv:2609.00006，对 11 个生产 coding harness 的源码研究）。

## 能力

- **Agent Loop 工具循环**：function calling 循环、文件工具组（read/edit/write/run）、ACI 设计、反思环与验证硬门
- **workflow 编排**：子 Agent 上下文隔离与并行派发
- **上下文工程**：token 预算控制、双级压缩（工具输出裁剪 + 递归摘要）、prompt 缓存边界组装
- **安全与权限**：四层权限栈（规则 / 钩子 / 审批 / bwrap 沙箱）+ 审计留痕
- **扩展**：MCP 协议接入、Skills 延迟加载、事件总线
- **记忆**：跨会话持久记忆、事实账本、repo map / glob / grep 确定性检索

## 目录

| 目录 | 内容 |
|---|---|
| `stage7/` | **当前完整版 harness（主入口）** |
| `stage8/` | 评测考台：固定任务 × N trial、轨迹归档、代码判分 |
| `stage0-6/` | 各子系统的早期迭代版本 |

## 快速开始

```bash
pip install openai
cp .env.example .env   # 填入你的 API key / base_url / model
source .env
python stage7/stage7.py
```

运行评测考台：

```bash
cd stage8
python eval_runner.py --trials 2
```

## 设计思想

Agent = Model + Harness。模型只负责提议（文本与 tool call）；真正执行什么、拒绝什么、裁多少上下文，全部由 harness 决定。同一模型在不同 harness 下表现天差地别——harness 才是 agent 工程的主体。
