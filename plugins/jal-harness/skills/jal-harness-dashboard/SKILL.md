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

연결된 중앙의 프로젝트를 함께 조회하려면 `--central 중앙ID` 또는 `--central 중앙경로`를 지정한다. `--project`와 `--demo`도 함께 사용할 수 있다. 프로젝트와 목표 목록은 열린 화면에서 주기적으로 갱신된다.

## 상위 기능 조회

중앙 목록은 discovery가 확인한 시각과 캐시 상태를 표시한다. 프로젝트의 목표·노트·병합 SHA는 해당 PC에서 접근할 수 있는 실행 DB의 관측값이다. 목록의 **프로젝트와 상위 기능**에서 프로젝트별 보기와 상위 기능별 보기를 전환한다. 단계가 중단되면 프로젝트 ID, 역할 세션과 마지막 오류를 확인한다.

조합 CLI는 다음 형식의 요청 파일을 읽는다.

```text
python -B "<plugin-root>/scripts/lead-portfolio.py" CENTRAL_ID_OR_PATH register|verify|status|merge|publish|submit --request request.json
```

- 모든 요청에는 `feature_id`와 `actor`를 넣는다. `register`에는 `contract`, `criteria`, `members`, 선행·후행 프로젝트 ID 쌍의 `dependencies`를 넣는다. 각 member는 프로젝트·목표·작업 ID, 리드, head ref와 SHA, 제품 버전, 패키지 발행 필요 여부와 해당 프로젝트의 기존 `change.merge` 요청을 가리킨다.
- `owner_project_id`와 `owner_goal_id`는 조합 검증자가 리드인 별도 목표다. 생략하면 프로젝트 ID 사전순 첫 프로젝트와 `feature_id`를 사용한다. 조합 기록은 소유 프로젝트의 기존 목표 DB에서 관리한다.
- `verify`에는 실행 파일과 인자를 문자열 배열 `verify_command`로 전달한다. 명령은 첫 선행 제품의 worktree에서 실행하며 다른 제품 경로는 명시적으로 전달한다. `status`에서 검증자의 SHA·base·종료 코드와 현재 일치 여부를 확인한다.
- `merge`는 각 프로젝트가 기록한 PR과 승인 범위에서 인수, PR 병합, 실제 병합 SHA 검증과 게시·정리를 의존 순서대로 실행한다. 일반 터미널에서 상위 기능 소유 리드가 한 번 실행한다. 중단되면 프로젝트, 역할, 오류를 확인하고 같은 요청을 재실행한다.
- `publish`는 발행을 확인한 `project_id`, `version`, 실제 병합 `sha`, 패키지의 Git 태그 `evidence_ref`를 받는다. `submit`은 조합 검증자의 `note`를 로컬에 확정한다. 연결된 조합 목표에서 완료 노트와 중앙 제출을 수행하고 같은 요청으로 보류된 제출을 재개할 수 있다.
- 합성 인수에서는 저장소의 `tests/fixtures/lead_portfolio/uat.md`에 따라 격리한 로컬 원격과 실행 DB를 사용한다. 페이지를 연 채 새 목표를 등록하고 이전 사건 선택, 목록 반영 시각, 검증 SHA, 재개 세션, 제품·중앙 PR을 각각 기록한다.

기존 수동 배정에서 단계 담당자는 `merges[project_id].resume_request`로 같은 중앙의 `merge --request`를 실행할 수 있다. 최초 인수의 `verify_command`에는 프로젝트에서 승인한 argv 배열을 넣는다. `status`의 products는 각 제품의 검증자와 후속 archive 단계를 표시한다. 제품 정리가 끝나고 필요한 패키지 발행을 기록하면 `complete`가 참이 된다. 조합 검증 명령·출력은 소유 DB에 보존되며 화면에는 노트의 공개 본문과 조건, 한계, 검증 구분, 시각, 원본 버전과 PR 대응을 표시한다.
