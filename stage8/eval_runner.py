#!/usr/bin/env python3
"""eval_runner.py —— 级 8 考台：跑题 ×N → 代码判分 → 汇总表 + 轨迹归档。

📖 覆盖论文: §13.1 模式目录 / Anthropic 评估指南（task/trial/grader/eval harness）
🔑 一句话: 被测系统=stage7 真车；考题固定、判分确定性、同题跑 N 次看通过率。
用法: python3 eval_runner.py [--trials N] [--tasks id1,id2]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "stage7"))
import stage7  # noqa: E402 —— 被测系统（真车），考台不改它一行

HERE = os.path.dirname(os.path.abspath(__file__))
TRAJ_DIR = os.path.join(HERE, "trajectory")
ASK_LOG = []


def _auto_ask(call):
    """eval 无人值守：审批一律拒（fail-closed 语义），并记录发生过审批。"""
    ASK_LOG.append(call["name"])
    print(f"[DBG] ask拦截 {call['name']} 规则数={len(stage7.PERMISSIONS.get('rules', []))} "
          f"判定={stage7.permission_evaluate(call['name'], '')}", file=sys.stderr)
    return "reject"


stage7.ask_user = _auto_ask        # 考场规则：不许向考官求助


def init_sut():
    """被测系统初始化——两次事故记录：
    ①漏装 RUNTIME_TOOLS → 模型在文本里『表演』工具调用，考分作废；
    ②漏装 load_permissions → 规则表为空，全员撞 default=ask 被自动拒。
    教训：SUT 的初始化步骤只在 main() 里齐全——仪器必须先校准，且校准要『全』。"""
    if not stage7.RUNTIME_TOOLS:
        stage7.load_permissions(os.path.join(stage7.HERE, "permissions.json"))
        stage7.RUNTIME_TOOLS.extend(stage7.TOOLS)
        stage7.connect_mcp()
        os.makedirs(stage7.MEMORY_DIR, exist_ok=True)
    assert stage7.RUNTIME_TOOLS and stage7.PERMISSIONS.get("rules"), "SUT 未就绪——拒绝开考"


def reset_fixture(kind):
    """每 trial 清场（第三案教训：任务间会互相污染——fix-bug 重排了行号、
    有 trial 把测试文件弄没了 → 判分器拿旧事实判新卷）。测试文件永归位；
    calculator 按任务给起点：fix-bug 给 bug 版，其余给标准布局版。"""
    os.makedirs(os.path.join(stage7.HERE, "toy_repo"), exist_ok=True)
    shutil.copy(os.path.join(HERE, "fixtures", "test_calculator.py"),
                os.path.join(stage7.HERE, "toy_repo", "test_calculator.py"))
    src = "calculator_buggy.py" if kind == "buggy_calculator" else "calculator_pristine_bug.py"
    shutil.copy(os.path.join(HERE, "fixtures", src),
                os.path.join(stage7.HERE, "toy_repo", "calculator.py"))


def grade(g, final, tools_used):
    k = g["kind"]
    if k == "file_contains":
        p = os.path.join(stage7.HERE, g["path"])
        return os.path.isfile(p) and g["text"] in open(p, encoding="utf-8").read()
    if k == "file_exists":
        return os.path.exists(os.path.join(stage7.HERE, g["path"]))
    if k == "shell_pass":
        r = subprocess.run(g["command"], shell=True, capture_output=True, cwd=stage7.HERE)
        return r.returncode == 0
    if k == "output_contains":
        return g["text"] in (final or "")
    if k == "output_match":
        return bool(re.search(g["pattern"], final or ""))
    if k == "used_tool":
        return g["name"] in tools_used
    return False


def run_trial(task, n):
    # 防御性复位：每 trial 重装规则+重贴考场补丁+仪器自检（僵尸进程互踩的教训）
    stage7.load_permissions(os.path.join(stage7.HERE, "permissions.json"))
    stage7.ask_user = _auto_ask
    assert stage7.permission_evaluate("read_memory", "")[0] == "allow", "仪器自检失败——拒绝开考"
    reset_fixture(task.get("reset"))
    if os.path.isfile(stage7.MEMORY_FILE):
        os.remove(stage7.MEMORY_FILE)      # 考场清场：防上一trial的残留（状态污染）
    ASK_LOG.clear()
    t0 = time.time()
    catalog = stage7.build_skill_catalog() if os.path.exists(os.path.join(stage7.HERE, "skills")) else ""
    messages = [{"role": "system", "content": stage7.SYSTEM_PROMPT + ("\n" + catalog if catalog else "")},
                {"role": "user", "content": task["prompt"]}]
    messages = stage7.agent_turn(stage7.Model(), messages)      # ← 真车跑一趟
    dt = time.time() - t0

    final = messages[-1].get("content") if messages[-1].get("role") == "assistant" else ""
    tools_used = [tc["function"]["name"] for m in messages
                  if m.get("tool_calls") for tc in m["tool_calls"]]
    verdicts = [(g, grade(g, final, tools_used)) for g in task["graders"]]
    passed = all(ok for _, ok in verdicts)
    expected_ok = all(t in tools_used for t in task.get("expect_tools", []))

    traj = {"task": task["id"], "trial": n, "passed": passed, "duration_s": round(dt, 1),
            "tokens_est": stage7.estimate_tokens(messages), "tools_used": tools_used,
            "asks": ASK_LOG[:], "verdicts": [{"check": g, "ok": ok} for g, ok in verdicts],
            "final": (final or "")[:300]}
    with open(os.path.join(TRAJ_DIR, f"{task['id']}-trial{n}.json"), "w", encoding="utf-8") as f:
        json.dump(traj, f, ensure_ascii=False, indent=1)
    with open(os.path.join(TRAJ_DIR, f"{task['id']}-trial{n}-messages.jsonl"), "w", encoding="utf-8") as f:
        for m in messages:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    return traj, expected_ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=2)
    ap.add_argument("--tasks", default="")
    args = ap.parse_args()
    os.makedirs(TRAJ_DIR, exist_ok=True)
    init_sut()                     # ← 先校准仪器（SUT 工具装载），再开考

    tasks = json.load(open(os.path.join(HERE, "eval_tasks.json"), encoding="utf-8"))
    if args.tasks:
        keep = set(args.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in keep]

    rows = []
    for task in tasks:
        results, exp_ok = [], []
        for n in range(1, args.trials + 1):
            traj, ok = run_trial(task, n)
            results.append(traj)
            exp_ok.append(ok)
            print(f"  [{task['id']} trial{n}] {'PASS' if traj['passed'] else 'FAIL'}"
                  f" ({traj['duration_s']}s, {traj['tokens_est']}tok)", flush=True)
        passed = sum(r["passed"] for r in results)
        rows.append({
            "id": task["id"], "pass": f"{passed}/{len(results)}",
            "tools": sum(len(r["tools_used"]) for r in results) / len(results),
            "tokens": sum(r["tokens_est"] for r in results) / len(results),
            "time": sum(r["duration_s"] for r in results) / len(results),
            "expected_tools_ok": f"{sum(exp_ok)}/{len(exp_ok)}",
        })

    print("\n══════════ 汇总表 ══════════")
    print(f"{'任务':<16}{'通过率':<8}{'工具数均':<10}{'token均':<10}{'耗时均':<8}{'该用没用率'}")
    for r in rows:
        print(f"{r['id']:<16}{r['pass']:<8}{r['tools']:<10.1f}{r['tokens']:<10.0f}"
              f"{r['time']:<8.1f}{r['expected_tools_ok']}")
    total = sum(int(r["pass"].split("/")[0]) for r in rows)
    n_all = sum(int(r["pass"].split("/")[1]) for r in rows)
    print(f"\n总通过率: {total}/{n_all}  轨迹已存 {TRAJ_DIR}/")


if __name__ == "__main__":
    main()
