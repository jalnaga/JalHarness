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
    parser.add_argument("action", choices=("register", "verify", "status", "merge", "publish", "submit"))
    parser.add_argument("--request", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = portfolio.execute(args.central, args.action, json.loads(args.request.read_text("utf-8-sig")))
        print(json.dumps(result, ensure_ascii=True))
        return 1 if result.get("error") else 0
    except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
