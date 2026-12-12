---
name: jal-harness-dashboard
description: Look up progress and next actions for existing JalHarness work, or open the read-only dashboard, when a user asks where work stands.
---

# JalHarness 대시보드

이 SKILL.md의 실제 경로에서 skills/jal-harness-dashboard/SKILL.md를 제외한 디렉터리가 플러그인 루트다. 현재 작업 디렉터리에서 다음 명령을 독립 실행 세션으로 시작한다. 서버는 계속 실행되므로 첫 출력 줄의 URL을 사용자에게 전달하면 된다.

```text
python -B "<plugin-root>/scripts/goal-dashboard.py" --project "current=." --port 0 --open
```

Windows에서는 독립 PowerShell 터미널, macOS·Linux에서는 독립 터미널 또는 지속되는 백그라운드 작업을 사용한다. Python 실행 파일은 설치 환경에 맞게 python3 또는 py -3으로 대체할 수 있다. 브라우저 열기가 실패하면 출력한 URL로 접속한다. 서버 세션에서 Ctrl+C로 종료한다.

시작 프로젝트 하나를 지정하면 연결된 중앙의 로컬 등록 프로젝트도 조회한다. 중앙을 직접 선택하려면 `--central 중앙ID` 또는 `--central 중앙경로`를 지정한다. 프로젝트와 목표 목록은 열린 화면에서 주기적으로 갱신된다.

“어디까지 됐어?” 같은 진행 조회에는 창을 열기 전에 다음 명령으로 현재 기록을 읽는다. 작업이 특정되면 `--task 기존ID`를 덧붙인다.

```text
python -B "<plugin-root>/scripts/goal-dashboard.py" --project "current=." --status
```

프로젝트별 작업 ID·담당자·마지막 관측·다음 행동을 보고한다. 기록된 워커나 리드 세션은 호스트에서 대조할 참조다. 제품 반영 SHA와 독립 검증 SHA를 구분하고, `submission_pending`은 남은 지식 제출로 표시한다. 상세 근거는 해당 프로젝트의 목표 이력과 `task-status`, 상위 조합의 기존 `lead-portfolio.py … status`에서 확인한다. 로컬 목록이 오래됐거나 Git 관측이 일치하지 않으면 확인할 프로젝트·ref·담당자를 표시한다. 조회 중 원격을 새로 동기화하거나 기존 작업을 실행하지 않는다.

목표 화면과 `goal-workflow.py <checkout> goal.resume`의 `progress`에서 같은 계획 차수, 전체·완료·진행·대기·보류 건수, 현재 작업, 대기 이유, 다음 담당과 마지막 사건 시각을 확인한다. 화면이나 실행이 종료된 뒤에도 같은 체크아웃과 목표 ID를 사용한다. `--status --task <목표 ID>`도 영속 기록의 `progress`를 반환한다.

## 상위 기능 조회

중앙 목록은 discovery가 확인한 시각과 캐시 상태를 표시한다. 프로젝트의 목표·노트·병합 SHA는 해당 PC에서 접근할 수 있는 실행 DB의 관측값이다. 목록의 **프로젝트와 상위 기능**에서 프로젝트별 보기와 상위 기능별 보기를 전환한다. 단계가 중단되면 프로젝트 ID, 역할 세션과 마지막 오류를 확인한다.

조합 CLI는 다음 형식의 요청 파일을 읽는다.

```text
python -B "<plugin-root>/scripts/lead-portfolio.py" CENTRAL_ID_OR_PATH register|verify|status|merge|publish|submit --request request.json
```

- 모든 요청에는 `feature_id`와 `actor`를 넣는다. `register`에는 `contract`, `criteria`, `members`, 선행·후행 프로젝트 ID 쌍의 `dependencies`를 넣는다. 각 member는 프로젝트·목표·작업 ID, 리드, head ref와 SHA, 제품 버전, 패키지 발행 필요 여부와 해당 프로젝트의 기존 `change.merge` 요청을 가리킨다.
- `owner_project_id`와 `owner_goal_id`는 조합 검증자가 리드인 별도 목표를 가리킨다. 생략하면 프로젝트 ID 사전순 첫 프로젝트와 `feature_id`를 사용한다. 이전한 작업은 `storage_project_id`에서 활성 조합 DB를 확인한다. 실행 근거와 승인 영수증은 원래 프로젝트의 목표 이력에 있다.
- `verify`에는 실행 파일과 인자를 문자열 배열 `verify_command`로 전달한다. 명령은 첫 선행 제품의 worktree에서 실행하며 다른 제품 경로는 명시적으로 전달한다. `status`에서 검증자의 SHA·base·종료 코드와 현재 일치 여부를 확인한다.
- `merge`는 각 프로젝트가 기록한 PR과 승인 범위에서 인수, PR 병합, 실제 병합 SHA 검증과 게시·정리를 의존 순서대로 실행한다. 일반 터미널에서 상위 기능 소유 리드가 한 번 실행한다. 중단되면 프로젝트, 역할, 오류를 확인하고 같은 요청을 재실행한다.
- `publish`는 발행을 확인한 `project_id`, `version`, 실제 병합 `sha`, 패키지의 Git 태그 `evidence_ref`를 받는다. `submit`은 조합 검증자의 `note`를 로컬에 확정한다. 연결된 조합 목표에서 완료 노트와 중앙 제출을 수행하고 같은 요청으로 보류된 제출을 재개할 수 있다.
- 합성 인수에서는 저장소의 `tests/fixtures/lead_portfolio/uat.md`에 따라 격리한 로컬 원격과 실행 DB를 사용한다. 페이지를 연 채 새 목표를 등록하고 이전 사건 선택, 목록 반영 시각, 검증 SHA, 재개 세션, 제품·중앙 PR을 각각 기록한다.

기존 수동 배정에서 단계 담당자는 `merges[project_id].resume_request`로 같은 중앙의 `merge --request`를 실행할 수 있다. 최초 인수의 `verify_command`에는 프로젝트에서 승인한 argv 배열을 넣는다. `status`의 products는 각 제품의 검증자와 후속 archive 단계를 표시한다. 제품 정리가 끝나고 필요한 패키지 발행을 기록하면 `complete`가 참이 된다. 조합 검증 명령·출력은 소유 DB에 보존되며 화면에는 노트의 공개 본문과 조건, 한계, 검증 구분, 시각, 원본 버전과 PR 대응을 표시한다.
