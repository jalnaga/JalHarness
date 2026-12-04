---
name: jal-harness-run
description: Complete an ordinary project task through goal.run when a lead in a JalHarness project is asked to produce a verified deliverable, including reconciling records with files, completing a result table, or implementing and checking a change. Apply even when the user does not name JalHarness. Skip dispatched workers, general questions, and requests limited to advice or planning.
---

# JalHarness 프로젝트 작업 실행

현재 Git 루트에 `.jal-harness/project.json`이 있고 사용자가 리드에게 프로젝트 산출물을 맡긴 경우 사용한다. Orca 배정 메시지, 작업 지시서 또는 기존 목표의 시도 ID를 받은 워커는 자신의 배정을 수행한다. 초기화·진단·설정·게시 등 별도 절차가 있는 요청에는 해당 절차를 따른다.

자료 대조나 구현에 착수하기 전에 설치된 이 스킬로 목표 실행기를 호출한다. 이 SKILL.md의 실제 파일 경로(링크는 해석)의 상위 `skills/jal-harness-run`을 제외한 디렉터리가 플러그인 루트다.

```text
python -B <plugin-root>/scripts/goal-workflow.py <project-git-root> goal.run
```

새 작업마다 UUID를 하나 생성하고 호출 전에 대화에 남긴다. 표준 입력에는 `{"goal_id":"<UUID>","request":"<사용자의 요청 원문>"}`을 JSON 직렬화하여 UTF-8로 보낸다. 원문을 셸 명령으로 보간하지 않는다. 동일 작업이 중단되거나 응답이 유실되면 같은 프로젝트·ID·원문으로 재개한다. 실행 중인 프로세스가 있으면 그 출력을 계속 관찰한다.

사용자가 워커별 모델이나 effort를 지정하면 담당 작업과 모델의 대응을 요청 원문에 보존한다. 계획에는 각 작업의 선택적 `model`과 `effort`를 기록한다. 요청 최상위의 `model`은 모든 워커에 동일한 모델을 지정할 때 사용한다. 작업별 선택을 생략하면 프로젝트·개인 정책 순서로 적용하며, 정책이 없으면 현재 리드의 에이전트 계열을 사용한다.

로그인된 Codex 또는 Claude Code 세션과 Orca에서 실행할 수 있습니다. 일반 터미널이나 자동화에서는 환경 변수 `JAL_GOAL_HOST`에 `codex`, `claude`, `orca` 중 하나를 지정합니다. 외부 어댑터 `JAL_GOAL_HOST_ARGV`가 있으면 우선 사용합니다. 목표를 재개하면 최초 호스트에서 진행합니다. 대시보드는 대화형 리드에서 열리며 `JAL_GOAL_DASHBOARD_OPEN=1`로 요청하거나 `0`으로 끌 수 있습니다. 대시보드 URL이 출력되면 사용자에게 전달한다. 종료 응답에서 결과표 등 요청한 산출물과 검증 근거를 읽어 보고하고, 보류 상태이면 사유를 전한다. 원격 게시·병합 같은 외부 변경은 별도 승인 범위를 따른다.

호스트가 `runtime_access_denied`를 반환하면 목표 ID와 오류를 보고하고 그 목표를 보류한다. 최초 호스트에 접근 가능한 세션에서 같은 ID와 원문으로 재개할 수 있다. 결과표는 목표가 반환한 검증 결과에서 가져온다.

리드는 URL과 함께 표준 오류에 출력되는 `project_name`을 프로젝트 이름으로 사용자에게 전달하고 이후 보고에서도 같은 이름을 사용한다.

편집 목표에서 `ownership_migration_required`가 발생하면 기준 checkout에서 `project-workflow.py ownership-migrate <base>` 미리보기로 기존 소유권과 전환 범위를 확인한다. 코디네이터가 해당 전환을 승인한 뒤 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`을 붙여 적용하고 같은 목표 ID와 원문으로 재개한다.

편집 결과는 고정된 Git 커밋에서 검증합니다. Codex가 없는 Claude Code 환경에서도 `jal-check-text`는 UTF-8 파일 전체를 비교합니다. CRLF와 LF는 동등하게 처리하며 마지막 줄바꿈을 포함한 다른 차이는 실패합니다. `jal-check-utf8-exact`는 줄바꿈까지 바이트 단위로 비교합니다. 사용자가 지정한 테스트 등 임의 명령을 실행하려면 Claude Code로 작업할 때도 Codex CLI가 설치되어 있고 읽기 전용 샌드박스가 동작해야 합니다. 샌드박스를 사용할 수 없으면 해당 검사는 실패로 보고합니다. 요청된 명령의 검증 결과와 실제 실행 근거를 보고한다.
