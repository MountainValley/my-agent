"""在本机 Docker PostgreSQL 专用库首次安装 Workspace。已有对象发生冲突时整批回滚。"""

import argparse
import os
import secrets
import subprocess
from pathlib import Path

from dotenv import dotenv_values

root = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--container", default="postgres_18")
    parser.add_argument("--database", default="my_agent")
    parser.add_argument("--admin", default="postgres")
    parser.add_argument("--port", type=int, default=5432)
    args = parser.parse_args()
    env = root / ".env"
    config = {**dotenv_values(env), **os.environ}
    if config.get("DATABASE_DSN"):
        raise SystemExit("已有数据库连接串，不覆盖。")
    if not args.database.isidentifier():
        raise SystemExit("数据库名应为简单标识符。")
    password = secrets.token_hex(32)
    scripts = Path(__file__).parent
    ddl = (scripts / "workspace.sql").read_text() + "\n"
    ddl += (scripts / "init_core.sql").read_text().replace(
        r"\ir core.sql", (scripts / "core.sql").read_text()
    )
    # 口令通过标准输入发送，避免出现在命令参数、输出或仓库里。
    command = [
        "docker",
        "exec",
        "-i",
        args.container,
        "psql",
        "-Xq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        args.admin,
        "-d",
        args.database,
    ]
    subprocess.run(
        command,
        check=True,
        text=True,
        input=f"BEGIN;\n{ddl}\nALTER ROLE ma_service PASSWORD '{password}';\nCOMMIT;\n",
    )
    env.touch(mode=0o600, exist_ok=True)
    env.chmod(0o600)
    with env.open("a") as out:
        out.write(
            f"\nDATABASE_DSN=postgresql://ma_service:{password}@127.0.0.1:{args.port}/{args.database}\n"
        )
    print("已初始化 core 和 platform。服务账号连接串已写入本地 .env。")


if __name__ == "__main__":
    main()
