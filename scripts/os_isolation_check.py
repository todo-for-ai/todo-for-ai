#!/usr/bin/env python3
"""OS 隔离真机检查（BUDGET_CONTROL_DESIGN §3.5.2 enforced）

需要 root（Docker 容器内或以 sudo 运行）。验证三件事：
  1. 降权子进程的真实 UID/GID 变为目标用户（不是 daemon 自己）；
  2. 目标用户**不能写**闸门目录与闸门文件（enforced 的 hook 防篡改基础）；
  3. 未配置/未 root 时 status 如实报告「未启用」，不假装。

用法：
  sudo docker run ... python3 scripts/os_isolation_check.py
  或 sudo python3 scripts/os_isolation_check.py --user todo4ai-agent
退出码：0 全过；1 有失败；跳过（非 root）时 exit 0 并打印 SKIP。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import pwd
import sys
import tempfile
from pathlib import Path

def _load_privileges():
    """按文件路径加载 privileges 模块，不依赖 src/ 的包结构。

    这个脚本可能在 runtime 仓内、主仓根或任意挂载目录运行；用 importlib 直接
    从文件加载最稳（sandbox 目录没有 __init__.py，靠 sys.path 时有时无）。
    """
    import importlib.util

    here = Path(__file__).resolve().parent
    candidates = [
        here.parent / "src" / "sandbox" / "privileges.py",            # runtime 仓根
        here.parent / "agent-runtime" / "src" / "sandbox" / "privileges.py",
        here / "src" / "sandbox" / "privileges.py",                   # 脚本旁挂载
        here / "agent-runtime" / "src" / "sandbox" / "privileges.py",
    ]
    for cand in candidates:
        if cand and cand.exists():
            spec = importlib.util.spec_from_file_location("_rt_privileges", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise SystemExit(f"找不到 sandbox/privileges.py，候选：{candidates}")


FAILS: list[str] = []
PASSES: list[str] = []


def ok(name: str, detail: str = "") -> None:
    PASSES.append(f"{name}{(' — ' + detail) if detail else ''}")


def fail(name: str, detail: str) -> None:
    FAILS.append(f"{name} — {detail}")


def ensure_user(user: str) -> None:
    """确保目标用户存在（仅 root 可建）。"""
    try:
        pwd.getpwnam(user)
        return
    except KeyError:
        pass
    import subprocess
    subprocess.run(["useradd", "-r", "-s", "/usr/sbin/nologin", user], check=True)


async def run_as(script: str) -> tuple:
    """以目标用户运行一段 shell，返回 (rc, stdout)。"""
    kwargs = _load_privileges().subprocess_privilege_kwargs()
    proc = await asyncio.create_subprocess_exec(
        "/bin/sh", "-c", script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **kwargs,
    )
    out, err = await proc.communicate()
    return proc.returncode, out.decode(errors="replace") + err.decode(errors="replace")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default="todo4ai-agent")
    args = ap.parse_args()

    if os.geteuid() != 0:
        print("SKIP：需要 root 才能验证降权（当前 euid=%s）" % os.geteuid())
        return 0

    os.environ["SANDBOX_RUN_USER"] = args.user
    ensure_user(args.user)

    privileges = _load_privileges()

    status = privileges.status()
    if not status["enabled"]:
        fail("privileges.status", f"应启用却为 {status}")
    else:
        ok("privileges.status", f"enabled，目标用户 {status['target_user']}")

    # 1) 真实 UID/GID
    rc, out = asyncio.run(run_as("id -u; id -g; id -un"))
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    try:
        uid = int(lines[0])
        gid = int(lines[1])
    except (IndexError, ValueError):
        fail("privileges.uid", f"无法解析 id 输出: {out!r}")
        uid = gid = -1
    if uid >= 0 and uid != 0:
        ok("privileges.uid", f"子进程 uid={uid} gid={gid}（不是 root）")
    else:
        fail("privileges.uid", f"子进程仍为 root（uid={uid}）")
    entry = pwd.getpwnam(args.user)
    if uid == entry.pw_uid:
        ok("privileges.target", f"uid 与 {args.user} 一致")
    else:
        fail("privileges.target", f"uid={uid} 期望 {entry.pw_uid}")

    # 2) 闸门目录不可写
    gate_dir = Path(tempfile.gettempdir()) / "agent-runtime-budget-gates"
    gate_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(gate_dir, 0o755)
    gate_file = gate_dir / "probe-gate.json"
    gate_file.write_text('{"tokens_max": 100}')
    os.chmod(gate_file, 0o644)

    rc, out = asyncio.run(run_as(
        f"cat {gate_file} >/dev/null && echo READ_OK; "
        f"echo x >> {gate_file} 2>/dev/null && echo WRITE_OK || echo WRITE_DENIED"
    ))
    if "READ_OK" in out:
        ok("gate.readable", "Agent 用户可读闸门（仍能看到预算）")
    else:
        fail("gate.readable", f"Agent 用户读不到闸门: {out!r}")
    if "WRITE_OK" in out:
        fail("gate.writable", "Agent 用户能写闸门文件（隔离失效）")
    else:
        ok("gate.readonly", "Agent 用户不可写闸门文件")

    rc, out = asyncio.run(run_as(
        f"touch {gate_dir}/new-gate.json 2>/dev/null && echo DIR_WRITE_OK || echo DIR_WRITE_DENIED"
    ))
    if "DIR_WRITE_OK" in out:
        fail("gate.dir_writable", "Agent 用户能在闸门目录建新文件（隔离失效）")
    else:
        ok("gate.dir_readonly", "Agent 用户不可在闸门目录新建文件")

    # 3) 未配置时如实报告
    os.environ.pop("SANDBOX_RUN_USER", None)
    if privileges.status()["enabled"] is False:
        ok("privileges.honest", "未配置时如实报告未启用")
    else:
        fail("privileges.honest", "未配置却报告已启用")

    for line in PASSES:
        print(f"  ✅ {line}")
    for line in FAILS:
        print(f"  ❌ {line}")
    print()
    print(f"通过 {len(PASSES)} 项，失败 {len(FAILS)} 项")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
