"""运行本地月历或启用的可选助手。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import runpy
import sys

from network_routing import configure_direct_hosts, effective_proxies
from project_config import ROOT, load_config

TARGETS = {
    "calendar": "desktop_calendar/main.py",
    "chat": "agent_chat_assist/chat_agent.py",
    "email": "agent_email_assist/mail_agent.py",
}


def configure_network(hosts: list[str] | None = None) -> None:
    direct = configure_direct_hosts(hosts or [])
    for scheme, value in effective_proxies().items():
        name = scheme + "_proxy"
        if scheme in ("http", "https", "ftp") and name not in os.environ and name.upper() not in os.environ:
            os.environ[name] = value
    existing = {host.strip() for name in ("NO_PROXY", "no_proxy")
                for host in os.environ.get(name, "").split(",") if host.strip()}
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(sorted(direct | existing))


def execute_target(target: Path, args: list[str]) -> None:
    sys.argv = [str(target), *args]
    sys.path.insert(0, str(target.parent))
    runpy.run_path(str(target), run_name="__main__")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="calendar、chat、email 或相应的脚本路径")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    target = (ROOT / TARGETS.get(args.target, args.target)).resolve()
    if target not in {ROOT / path for path in TARGETS.values()}:
        parser.error("目标应为本项目月历、聊天或邮件的启动脚本。")
    configure_network(load_config().get("network", {}).get("direct_hosts", []))
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    if sys.stdout is None:
        log_dir = ROOT / "logs"
        log_dir.mkdir(exist_ok=True)
        log_path = log_dir / (target.stem + ".log")
        if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
            log_path.replace(log_dir / (target.stem + ".previous.log"))
        with log_path.open("a", encoding="utf-8", buffering=1) as output:
            sys.stdout = sys.stderr = output
            execute_target(target, args.arguments)
    else:
        execute_target(target, args.arguments)


if __name__ == "__main__":
    main()
