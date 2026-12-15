#!/usr/bin/env python3
"""预算保证门禁（BUDGET_CONTROL_DESIGN.md §5 P5）

把「预算保证」做成可执行的门禁，而不是文档承诺。逐项对应设计文档 P5 表格：

  1. 引擎参数不回归
     - runtime `_claude_argv` 在剩余 turns/cost 时必带 `--max-turns` / `--max-budget-usd`
     - 时长预算对所有策略钳制为硬超时（report 不再无限跑）
  2. hook 包完整性
     - 预算闸门脚本存在；若配置了 BUDGET_HOOK_DIGEST 则比对 SHA-256
  3. 强制等级不静默
     - 声称 metered/enforced 而执行面不具备条件时必须降级并给出原因
     - 未设置预算的任务必须是 unverified
  4. 超支不静默
     - `done_gate` 在 stop/ask 超支时返回 requires_ack；report 只记事件
     - 关键路径源码里必须存在完成门/派发门调用（防止被删掉）
  5. 用量口径一致
     - `build_record` 的 total_tokens 必须是 input+output（不含 cache_read）
     - 网关 `apply_usage` 同口径
  6. 网关可用性
     - 未配置上游时 `enabled()` 为 False（不假装 metered）
     - 熔断函数存在且阈值合理

本脚本只读代码/配置，不跑网络、不改库；适合在 CI 中作为独立 job。
用法：python scripts/budget_guarantee_gate.py [--root ..] [--json]
退出码：0 全部通过；1 有 FAIL。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import sys
from pathlib import Path

FAILS: list[str] = []
PASSES: list[str] = []


def ok(name: str, detail: str = "") -> None:
    PASSES.append(f"{name}{(' — ' + detail) if detail else ''}")


def fail(name: str, detail: str) -> None:
    FAILS.append(f"{name} — {detail}")


def _read(path: Path) -> str:
    return path.read_text(errors="ignore") if path.exists() else ""


def _find_func(path: Path, func_name: str):
    """在模块里找函数定义节点（支持 async）。"""
    try:
        tree = ast.parse(_read(path))
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return node
    return None


def _func_source(path: Path, func_name: str) -> str:
    src = _read(path)
    try:
        tree = ast.parse(src)
        lines = src.splitlines()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
                return "\n".join(lines[node.lineno - 1: (node.end_lineno or node.lineno)])
    except SyntaxError:
        pass
    return ""


def _has_call(path: Path, needle: str) -> bool:
    """必须是对 `needle(` 的**调用**，不是 import 或注释（字符串匹配会被
    「只留 import 不留调用」绕过）。"""
    try:
        tree = ast.parse(_read(path))
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name == needle:
                return True
    return False


# ── 1. 引擎参数不回归 ─────────────────────────────────────────────

def _load_runtime_module(runtime_root: Path):
    """把 runtime src 加进 sys.path 并导入模块（门禁要**执行**真实代码）。

    只 import 纯逻辑模块；不启动 daemon、不连平台。
    """
    src_dir = str(runtime_root / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    import importlib

    return importlib


def check_engine_flags(runtime_root: Path) -> None:
    """执行真实函数断言行为，而不是搜字符串（字符串匹配会被「删掉生长行但保留
    字面量」绕过，反向验证已证实）。"""
    cli = runtime_root / "src" / "runtime" / "cli_engines.py"
    execu = runtime_root / "src" / "runtime" / "task_executor.py"
    if not cli.exists() or not execu.exists():
        fail("engine.flags", f"找不到 {cli} 或 {execu}")
        return
    try:
        importlib = _load_runtime_module(runtime_root)
        cli_mod = importlib.import_module("runtime.cli_engines")
    except Exception as exc:  # noqa: BLE001
        fail("engine.flags.import", f"导入 cli_engines 失败: {exc}")
        return

    # --max-turns：剩余回合 > 0 时必须出现
    try:
        argv = cli_mod._claude_argv("p", {"BUDGET_MAX_TURNS": "5"})
        has_turns = "--max-turns" in argv and argv[argv.index("--max-turns") + 1] == "5"
    except Exception as exc:  # noqa: BLE001
        has_turns = False
    if has_turns:
        ok("engine.flags.max_turns", "剩余 5 回合 → argv 含 --max-turns 5")
    else:
        fail("engine.flags.max_turns", "剩余回合未转成 --max-turns（回归）")

    # --max-budget-usd：剩余成本 > 0 时必须出现
    try:
        argv = cli_mod._claude_argv("p", {"BUDGET_MAX_COST_USD": "3.5"})
        has_cost = "--max-budget-usd" in argv
    except Exception:  # noqa: BLE001
        has_cost = False
    if has_cost:
        ok("engine.flags.max_budget_usd", "剩余成本 → argv 含 --max-budget-usd")
    else:
        fail("engine.flags.max_budget_usd", "剩余成本未转成 --max-budget-usd（回归）")

    # --max-turns 为 0 / 缺失时不得出现（防止凭空加限制）
    try:
        argv0 = cli_mod._claude_argv("p", {"BUDGET_MAX_TURNS": "0"})
        if "--max-turns" in argv0:
            fail("engine.flags.max_turns_zero", "0 回合仍追加 --max-turns")
        else:
            ok("engine.flags.max_turns_zero", "无剩余回合时不追加")
    except Exception:  # noqa: BLE001
        fail("engine.flags.max_turns_zero", "调用 _claude_argv 失败")

    timeout_src = _func_source(execu, "_effective_timeout")
    timeout_src = _func_source(execu, "_effective_timeout")
    if not timeout_src:
        fail("engine.timeout", "找不到 _effective_timeout")
        return
    # 真实执行：report 策略下剩余 600s、全局 3600s → 必须钳到 600
    try:
        execu_mod = importlib.import_module("runtime.task_executor")
        inst = execu_mod.TaskExecutor.__new__(execu_mod.TaskExecutor)
        inst.cli_timeout_seconds = 3600
        ctx = execu_mod.TaskContext(task_id=1, attempt_id="a", lease_id="l",
                                    payload={"budget": {"time_seconds": 600, "on_overrun": "report"}})
        effective = execu_mod.TaskExecutor._effective_timeout(inst, ctx)
        if effective is not None and int(effective) <= 600:
            ok("engine.timeout", f"report 策略仍钳制（3600 → {effective}）")
        else:
            fail("engine.timeout", f"report 策略未钳制（返回 {effective}）")
    except Exception as exc:  # noqa: BLE001
        fail("engine.timeout", f"执行 _effective_timeout 失败: {exc}")


# ── 2. hook 包完整性 ──────────────────────────────────────────────

def check_hook_integrity(runtime_root: Path) -> None:
    gate = runtime_root / "src" / "runtime" / "budget_gate.py"
    if not gate.exists():
        fail("hook.exists", "预算闸门脚本 budget_gate.py 缺失")
        return
    ok("hook.exists", "budget_gate.py 存在")
    if "verify_integrity" not in _read(gate):
        fail("hook.integrity", "budget_gate 未实现 verify_integrity")
        return
    ok("hook.integrity", "verify_integrity 已实现")
    # 随包发布的清单必须与当前文件一致（防止「改了 hook 没更新清单」）
    manifest = runtime_root / "src" / "runtime" / "hooks.manifest.json"
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text())
            listed = (data.get("files") or {}).get("src/runtime/budget_gate.py")
        except (ValueError, OSError):
            listed = None
        actual = hashlib.sha256(gate.read_bytes()).hexdigest()
        if listed == actual:
            ok("hook.manifest", "hooks.manifest.json 与当前 hook 一致")
        else:
            fail("hook.manifest",
                 "hooks.manifest.json 与当前 hook 不一致（改了 hook 需重跑 "
                 "scripts/hook_digest.py --write）")
    else:
        fail("hook.manifest", "缺少 src/runtime/hooks.manifest.json（用 scripts/hook_digest.py --write 生成）")

    expected = (os.environ.get("BUDGET_HOOK_DIGEST") or "").strip()
    if not expected:
        ok("hook.digest", "未配置 BUDGET_HOOK_DIGEST（校验未启用，非 enforced 部署属正常）")
        return
    actual = hashlib.sha256(gate.read_bytes()).hexdigest()
    if actual == expected.lower():
        ok("hook.digest", "摘要一致")
    else:
        fail("hook.digest", f"摘要不一致 actual={actual[:12]}… expected={expected[:12]}…")


# ── 3. 强制等级不静默 ────────────────────────────────────────────

def check_enforcement_not_silent(api_root: Path) -> None:
    compiler = api_root / "services" / "task_budget_compiler.py"
    src = _read(compiler)
    if not src:
        fail("enforcement.compiler", "task_budget_compiler.py 缺失")
        return
    resolve = _func_source(compiler, "resolve_enforcement")
    if not resolve:
        fail("enforcement.resolve", "resolve_enforcement 缺失")
    else:
        if "degraded" in resolve or "降级" in resolve:
            ok("enforcement.degraded", "metered/enforced 不具备条件时降级并给出原因")
        else:
            fail("enforcement.degraded", "resolve_enforcement 未表达降级原因")
    if "'unverified'" in src or '"unverified"' in src:
        ok("enforcement.unverified", "无预算任务回 unverified")
    else:
        fail("enforcement.unverified", "缺少 unverified 语义")


# ── 4. 超支不静默 ────────────────────────────────────────────────

def check_overrun_not_silent(api_root: Path) -> None:
    enf = api_root / "services" / "task_budget_enforcement.py"
    src = _read(enf)
    if not src:
        fail("overrun.enforcement", "task_budget_enforcement.py 缺失")
        return
    if "requires_ack" in src and "done_gate" in src:
        ok("overrun.done_gate", "完成门在 stop/ask 超支时要求 ack")
    else:
        fail("overrun.done_gate", "done_gate / requires_ack 缺失")
    commit = api_root / "api" / "agent_runtime_commit.py"
    if _has_call(commit, "done_gate"):
        ok("overrun.commit_gate", "runtime commit succeeded 实际调用完成门")
    else:
        fail("overrun.commit_gate", "commit 路径未调用 done_gate（静默超支风险）")
    mcp = api_root / "api" / "mcp" / "handlers" / "task_tools.py"
    if _has_call(mcp, "done_gate"):
        ok("overrun.mcp_gate", "MCP update_task_status(done) 实际调用完成门")
    else:
        fail("overrun.mcp_gate", "MCP done 路径未调用 done_gate")
    pull = api_root / "api" / "agent_runtime_pull.py"
    if "_task_budget_exhausted" in _read(pull):
        ok("overrun.dispatch_gate", "超支 stop/ask 任务不再重派")
    else:
        fail("overrun.dispatch_gate", "派发门缺失（超支会无限重派）")


# ── 5. 用量口径一致 ──────────────────────────────────────────────

def check_usage_consistency(runtime_root: Path, api_root: Path) -> None:
    tele = runtime_root / "src" / "runtime" / "llm_telemetry.py"
    src = _func_source(tele, "build_record")
    if not src:
        fail("usage.build_record", "build_record 缺失")
    elif "input_tokens + output_tokens" in src.replace("\n", " ").replace("  ", " "):
        ok("usage.build_record", "total_tokens = input+output（不含 cache）")
    else:
        fail("usage.build_record", "build_record 未按 input+output 计算 total_tokens")
    gw = api_root / "services" / "llm_gateway.py"
    gw_src = _func_source(gw, "apply_usage")
    if gw_src and "input_tokens + output_tokens" in gw_src.replace("\n", " ").replace("  ", " "):
        ok("usage.gateway", "网关记账同为 input+output")
    else:
        fail("usage.gateway", "网关 apply_usage 口径与平台不一致")


# ── 6. 网关可用性 ────────────────────────────────────────────────

def check_gateway(api_root: Path) -> None:
    gw = api_root / "services" / "llm_gateway.py"
    src = _read(gw)
    if not src:
        fail("gateway.module", "llm_gateway.py 缺失")
        return
    enabled_src = _func_source(gw, "enabled")
    if enabled_src and "UPSTREAM_BASE_URL" in enabled_src:
        ok("gateway.enabled", "未配置上游时不启用（不假装 metered）")
    else:
        fail("gateway.enabled", "enabled() 未按上游配置判定")
    if "breaker_open" in src and "breaker_record_failure" in src:
        ok("gateway.breaker", "熔断已实现")
    else:
        fail("gateway.breaker", "熔断缺失")
    if "budget_exceeded" in src and "402" in _read(api_root / "api" / "llm_gateway.py"):
        ok("gateway.402", "超限 402 切断")
    else:
        fail("gateway.402", "缺少 402 切断")


# ── 6b. OS 隔离（§3.5.2）────────────────────────────────────────

def check_os_isolation(runtime_root: Path) -> None:
    """降权层必须存在且被接入：privileges 模块 + CLI/沙箱执行点调用 + chown。"""
    priv = runtime_root / "src" / "sandbox" / "privileges.py"
    if not priv.exists():
        fail("isolation.module", "sandbox/privileges.py 缺失")
        return
    src = _read(priv)
    for needle in ("subprocess_privilege_kwargs", "prepare_tree_for_target_user",
                   "prepare_path_for_target_user"):
        if needle not in src:
            fail(f"isolation.{needle}", f"privileges 缺少 {needle}")
            return
    ok("isolation.module", "privileges 提供降权与目录归属")

    cli = runtime_root / "src" / "runtime" / "cli_engines.py"
    # 必须是**调用**（`subprocess_privilege_kwargs()`），不是仅仅 import
    if _has_call(cli, "subprocess_privilege_kwargs"):
        ok("isolation.cli", "CLI 引擎子进程降权已接入（实际调用）")
    else:
        fail("isolation.cli", "CLI 引擎未实际调用降权（Agent 会以 daemon 权限运行）")

    executor = runtime_root / "src" / "sandbox" / "executor.py"
    if "_privilege_kwargs()" in _read(executor):
        ok("isolation.sandbox", "沙箱 DoD 命令降权已接入")
    else:
        fail("isolation.sandbox", "沙箱 DoD 命令未接降权")

    workspace = runtime_root / "src" / "runtime" / "workspace.py"
    if "prepare_path_for_target_user" in _read(workspace):
        ok("isolation.workspace", "工作区归属随降权调整")
    else:
        fail("isolation.workspace", "工作区未 chown（降权后 CLI 会 PermissionError）")


# ── 7. 文档存在 ──────────────────────────────────────────────────

def check_doc(root: Path) -> None:
    doc = root / "docs" / "BUDGET_CONTROL_DESIGN.md"
    if doc.exists():
        ok("doc.exists", "设计文档存在")
    else:
        fail("doc.exists", "docs/BUDGET_CONTROL_DESIGN.md 缺失")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=None,
                    help="主仓根目录（默认脚本所在仓的上一级）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    root = Path(args.root).resolve() if args.root else here.parent
    api_root = root / "todo-for-ai-api-server"
    runtime_root = root / "agent-runtime"

    check_doc(root)
    check_engine_flags(runtime_root)
    check_hook_integrity(runtime_root)
    check_enforcement_not_silent(api_root)
    check_overrun_not_silent(api_root)
    check_usage_consistency(runtime_root, api_root)
    check_gateway(api_root)
    check_os_isolation(runtime_root)

    if args.json:
        print(json.dumps({"ok": not FAILS, "passes": PASSES, "fails": FAILS},
                         ensure_ascii=False, indent=2))
    else:
        for line in PASSES:
            print(f"  ✅ {line}")
        for line in FAILS:
            print(f"  ❌ {line}")
        print()
        print(f"通过 {len(PASSES)} 项，失败 {len(FAILS)} 项")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
