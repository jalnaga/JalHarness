"""상위 기능의 등록·검증·병합·발행·노트 상태를 관리한다."""
import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from goal_runtime import portfolio


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("central")
    parser.add_argument("action", choices=(*portfolio.COORDINATION_ACTIONS,
                                           "register", "verify", "status", "final-approval", "merge", "publish", "submit", "move"))
    parser.add_argument("--request", type=Path)
    parser.add_argument("--checkout", type=Path, help="move의 세션 프로젝트 기준 checkout")
    parser.add_argument("--feature", help="이전할 기존 상위 기능 ID")
    parser.add_argument("--actor", help="상위 기능의 현재 코디네이터")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expect-plan")
    args = parser.parse_args()
    try:
        if args.action == "move":
            if args.request or not (args.checkout and args.feature and args.actor) or args.apply != bool(args.expect_plan):
                parser.error("move에는 --checkout, --feature, --actor가 필요하며 적용에는 --apply와 --expect-plan을 함께 사용하세요.")
            from goal_runtime.portfolio_migration import move
            result = move(args.central, args.feature, args.actor, args.checkout,
                          apply=args.apply, expect_plan=args.expect_plan)
        else:
            if not args.request or any((args.checkout, args.feature, args.actor, args.apply, args.expect_plan)):
                parser.error("기존 조합 명령에는 --request가 필요합니다.")
            result = portfolio.execute(args.central, args.action, json.loads(args.request.read_text("utf-8-sig")))
        print(json.dumps(result, ensure_ascii=True))
        return 1 if result.get("error") else 0
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired,
            portfolio.discovery.workflow_api().WorkflowError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
