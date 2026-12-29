"""可信本机管理入口。由共享工作区所有者授权或移除成员。"""

import argparse
import os
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from my_agent.workspace.store import WorkspaceStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", type=UUID)
    parser.add_argument("owner")
    parser.add_argument("user")
    parser.add_argument("role", choices=("admin", "member", "viewer", "remove"))
    args = parser.parse_args()
    env = Path(__file__).resolve().parents[1] / ".env"
    config = {**dotenv_values(env), **os.environ}
    dsn = config.get("DATABASE_DSN")
    if not dsn:
        raise SystemExit("未配置 DATABASE_DSN")
    store = WorkspaceStore(dsn)
    try:
        store.member(args.owner, args.workspace, args.user, args.role)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        store.pool.close()
    print("成员权限已更新")


if __name__ == "__main__":
    main()
