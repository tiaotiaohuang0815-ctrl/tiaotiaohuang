"""CLI entry point for WeCom Autopilot.

Examples:
    python -m src.main --mode check
    python -m src.main --mode simulate --session "VIP客户群" --session-type group --text "帮忙查一下单号 A10086"
    python -m src.main --mode shadow
    python -m src.main --mode run
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from src.brain.models import IncomingMessage, SessionType
from src.config import load_settings
from src.listener.message_types import detect_carrier_type
from src.pipeline import AutopilotPipeline


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / "autopilot.log", encoding="utf-8"),
        ],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="WeCom Autopilot CLI")
    parser.add_argument(
        "--mode",
        choices=["check", "simulate", "shadow", "run", "ui"],
        default="check",
        help="check=打印配置状态, simulate=模拟单条消息, shadow=影子模式监听, run=正式监听回复, ui=启动可视化控制台",
    )
    parser.add_argument("--host", default="127.0.0.1", help="UI server bind host")
    parser.add_argument("--port", type=int, default=8765, help="UI server port")
    parser.add_argument("--session", default="测试外部群", help="Simulated session name")
    parser.add_argument("--session-type", choices=["direct", "group"], default="group")
    parser.add_argument("--sender", default="客户A")
    parser.add_argument("--text", default="")
    args = parser.parse_args()

    settings = load_settings()
    setup_logging(settings.project_root / settings.app.log_dir)

    if args.mode == "ui":
        from src.web_ui.server import run_server

        run_server(host=args.host, port=args.port, project_root=settings.project_root)
        return 0

    if args.mode == "shadow":
        settings.app.shadow_mode = True
    elif args.mode == "run":
        settings.app.shadow_mode = False

    pipeline = AutopilotPipeline(settings)

    if args.mode == "check":
        summary = {
            "shadow_mode": settings.app.shadow_mode,
            "wecom_strategy": settings.uia_selectors.get("strategy", "visual_roi"),
            "detected_wecom_version": settings.uia_selectors.get("detected_version"),
            "group_require_at_me": settings.group_policy.require_at_me,
            "llm_providers": pipeline.llm_router.list_provider_status(),
            "registered_actions": pipeline.action_executor.list_action_specs(),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        pipeline.store.close()
        return 0

    if args.mode == "simulate":
        settings.app.shadow_mode = True
        msg = IncomingMessage(
            session_name=args.session,
            session_type=SessionType(args.session_type),
            sender_name=args.sender,
            carrier_type=detect_carrier_type(args.text),
            text=args.text,
            is_at_me="@" in args.text,
        )
        outcome = pipeline.handle_message(msg)
        print(json.dumps(outcome.model_dump(), ensure_ascii=False, indent=2))
        pipeline.action_executor.close()
        pipeline.store.close()
        return 0

    pipeline.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
