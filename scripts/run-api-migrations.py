#!/usr/bin/env python3
"""在 api-server 目录下批量执行 migrations/ 里的脚本（部署脚本调用，也可手工跑）。

用法（必须在 api-server 根目录、用它自己的 venv 执行）：
    /data/todo-for-ai/venv/bin/python3 scripts/run-api-migrations.py add_xxx add_yyy

兼容三种写法：
  1. upgrade(connection)  —— 本仓库手写迁移的主流写法（带存在性检查，可重复执行）
  2. migrate()            —— 早期脚本（内部自己开会话）
  3. alembic op.* 风格     —— 需要 alembic 上下文，本脚本跳过并明确报出来，请用 alembic 命令
"""

import importlib
import inspect
import sys
import traceback

sys.path.insert(0, __import__("os").getcwd())

from app import app  # noqa: E402
from models import db  # noqa: E402

ALEMBIC_MARKERS = ("import alembic", "from alembic")


def main(names):
    if not names:
        print("用法: run-api-migrations.py <migration_module> [...]")
        return 2

    failed = []
    with app.app_context():
        for name in names:
            try:
                mod = importlib.import_module(f"migrations.{name}")
            except Exception as exc:  # noqa: BLE001
                print(f"MIGRATION_IMPORT_FAIL {name}: {exc}")
                failed.append(name)
                continue

            src = inspect.getsource(mod)
            if any(m in src for m in ALEMBIC_MARKERS):
                print(f"MIGRATION_SKIP {name}: alembic 风格，请用 alembic upgrade 执行")
                failed.append(name)
                continue

            fn = getattr(mod, "upgrade", None) or getattr(mod, "migrate", None)
            if fn is None:
                print(f"MIGRATION_NO_ENTRY {name}: 既无 upgrade(conn) 也无 migrate()")
                failed.append(name)
                continue

            try:
                if len(inspect.signature(fn).parameters) >= 1:
                    with db.engine.begin() as conn:
                        fn(conn)
                else:
                    fn()
                print(f"MIGRATION_OK {name}")
            except Exception as exc:  # noqa: BLE001
                print(f"MIGRATION_FAIL {name}: {exc}")
                traceback.print_exc()
                failed.append(name)

    if failed:
        print(f"MIGRATION_FAILED_TOTAL {len(failed)}: {', '.join(failed)}")
        return 1
    print("MIGRATION_ALL_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
