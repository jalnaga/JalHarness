---
name: jal-harness-dashboard
description: Open the read-only JalHarness dashboard for existing goals when the user asks to view the current project's goals or dashboard.
---

# JalHarness 대시보드

이 SKILL.md의 실제 경로에서 skills/jal-harness-dashboard/SKILL.md를 제외한 디렉터리가 플러그인 루트다. 현재 작업 디렉터리에서 다음 명령을 독립 실행 세션으로 시작한다. 서버는 계속 실행되므로 첫 출력 줄의 URL을 사용자에게 전달하면 된다.

```text
python -B "<plugin-root>/scripts/goal-dashboard.py" --project "current=." --port 0 --open
```

Windows에서는 독립 PowerShell 터미널, macOS·Linux에서는 독립 터미널 또는 지속되는 백그라운드 작업을 사용한다. Python 실행 파일은 설치 환경에 맞게 python3 또는 py -3으로 대체할 수 있다. 브라우저 열기가 실패하면 출력한 URL로 접속한다. 서버 세션에서 Ctrl+C로 종료한다.
