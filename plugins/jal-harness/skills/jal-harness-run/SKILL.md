---
name: jal-harness-run
description: Complete an ordinary project task through goal.run when a lead in a JalHarness project is asked to produce a verified deliverable, including reconciling records with files, completing a result table, or implementing and checking a change. Apply even when the user does not name JalHarness. Skip dispatched workers, general questions, and requests limited to advice or planning.
---

# JalHarness 프로젝트 작업 실행

프로젝트 선택이나 기존 작업 합류를 요청받으면 아래 프로젝트 선택 절차를 따른다. 현재 Git 루트에 `.jal-harness/project.json`이 있고 사용자가 리드에게 프로젝트 산출물을 맡긴 경우 사용한다. Orca 배정 메시지, 작업 지시서 또는 기존 목표의 시도 ID를 받은 워커는 자신의 배정을 수행한다. 초기화·진단·설정·게시 등 별도 절차가 있는 요청에는 해당 절차를 따른다.

자료 대조나 구현에 착수하기 전에 설치된 이 스킬로 목표 실행기를 호출한다. 이 SKILL.md의 실제 파일 경로(링크는 해석)의 상위 `skills/jal-harness-run`을 제외한 디렉터리가 플러그인 루트다.

```text
python -B <plugin-root>/scripts/goal-workflow.py <project-git-root> goal.run
```

별도 리드 배정이 없는 새 작업마다 UUID를 하나 생성하고 호출 전에 대화에 남긴다. 표준 입력에는 `{"goal_id":"<UUID>","request":"<사용자의 요청 원문>"}`을 JSON 직렬화하여 UTF-8로 보낸다. 원문을 셸 명령으로 보간하지 않는다. 동일 작업이 중단되거나 응답이 유실되면 같은 프로젝트·ID·원문으로 재개한다. 실행 중인 프로세스가 있으면 그 출력을 계속 관찰한다.

사용자가 워커별 모델이나 effort를 지정하면 담당 작업과 모델의 대응을 요청 원문에 보존한다. 계획에는 각 작업의 선택적 `model`과 `effort`를 기록한다. 요청 최상위의 `model`은 모든 워커에 동일한 모델을 지정할 때 사용한다. 작업별 선택을 생략하면 프로젝트·개인 정책 순서로 적용하며, 정책이 없으면 현재 리드의 에이전트 계열을 사용한다.

로그인된 Codex 또는 Claude Code 세션과 Orca에서 실행할 수 있습니다. 일반 터미널이나 자동화에서는 환경 변수 `JAL_GOAL_HOST`에 `codex`, `claude`, `orca` 중 하나를 지정합니다. 외부 어댑터 `JAL_GOAL_HOST_ARGV`가 있으면 우선 사용합니다. 목표를 재개하면 최초 호스트에서 진행합니다. 대시보드는 대화형 리드에서 열리며 `JAL_GOAL_DASHBOARD_OPEN=1`로 요청하거나 `0`으로 끌 수 있습니다. 대시보드 URL이 출력되면 사용자에게 전달한다. 종료 응답에서 결과표 등 요청한 산출물과 검증 근거를 읽어 보고하고, 보류 상태이면 사유를 전한다. 원격 게시·병합 같은 외부 변경은 별도 승인 범위를 따른다.

호스트가 `runtime_access_denied`를 반환하면 목표 ID와 오류를 보고하고 그 목표를 보류한다. 최초 호스트에 접근 가능한 세션에서 같은 ID와 원문으로 재개할 수 있다. 결과표는 목표가 반환한 검증 결과에서 가져온다.

리드는 URL과 함께 표준 오류에 출력되는 `project_name`을 프로젝트 이름으로 사용자에게 전달하고 이후 보고에서도 같은 이름을 사용한다.

편집 목표에서 `ownership_migration_required`가 발생하면 기준 checkout에서 `project-workflow.py ownership-migrate <base>` 미리보기로 기존 소유권과 전환 범위를 확인한다. 코디네이터가 해당 전환을 승인한 뒤 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`을 붙여 적용하고 같은 목표 ID와 원문으로 재개한다.

편집 결과는 고정된 Git 커밋에서 검증합니다. Codex가 없는 Claude Code 환경에서도 `jal-check-text`는 UTF-8 파일 전체를 비교합니다. CRLF와 LF는 동등하게 처리하며 마지막 줄바꿈을 포함한 다른 차이는 실패합니다. `jal-check-utf8-exact`는 줄바꿈까지 바이트 단위로 비교합니다. 사용자가 지정한 테스트 등 임의 명령을 실행하려면 Claude Code로 작업할 때도 Codex CLI가 설치되어 있고 읽기 전용 샌드박스가 동작해야 합니다. 샌드박스를 사용할 수 없으면 해당 검사는 실패로 보고합니다. 요청된 명령의 검증 결과와 실제 실행 근거를 보고한다.

## 프로젝트 선택과 터미널 합류

작업 위치가 정해지지 않았으면 설치된 `project-workflow.py projects [--central ID] --json`으로 기본 중앙 또는 선택한 중앙의 프로젝트를 조회한다. 프로젝트 ID·별칭과 현재 checkout을 대조하고 복제되지 않은 프로젝트는 개발 요청의 lead 미리보기에서 준비할 경로를 확인한다. 오프라인 목록의 `last_checked_at`은 마지막 확인 시각이다.

개발 요청은 원문을 UTF-8 파일에 보존하고 다음 명령으로 미리 본다.

```text
project-workflow.py lead --project ID --task TASK --host codex --request-file REQUEST.txt --scope docs --scope src
```

호스트는 codex 또는 claude를 선택한다. 기존 checkout을 채택하거나 복제 목적지를 지정하려면 `--checkout PATH`를 추가한다. 기본 설정 `publish_product=false`는 결과를 로컬 feature에 보존한다. 제품 초안 PR 게시를 명시적으로 승인받을 때는 미리보기부터 `--publish-product`를 추가한다. 중앙·프로젝트·원격 저장소·대상 브랜치·분기 기준 SHA·checkout 경로·원문·편집 범위·게시 여부를 확인한 뒤 같은 명령에 `--apply --expect-plan HASH`를 붙인다. 승인된 배정의 feature에서 리드가 원문과 범위를 인수하고 진행 여부를 판단한다. 진행이 가능하면 터미널의 JalHarness CLI가 같은 배정으로 `goal.run`을 실행한다. 초안 PR을 병합하거나 지식 노트를 제출하는 작업은 각각 별도의 승인 범위를 따른다.

적용 결과의 `session_id`는 리드 대화를 가리킨다. `execution.state`가 `completed`이면 `goal_receipt`에서 계획과 독립 워커 세션을, `result_head`에서 검증한 feature HEAD를 확인한다. 중단되면 종료 코드는 0이 아니며 `last_error`와 `resume_argv`를 확인한다. `join --task TASK --json`은 실행 상태를 조회하고 `join --task TASK`는 실행 영수증과 함께 기존 리드 대화를 연다. `join --task TASK --start`는 기록된 원문·범위·게시 권한·분기 기준으로 재개한다. feature 준비 단계에서 실패했다면 같은 ID·호스트·경로·범위·원문·게시 옵션으로 미리보기와 적용을 다시 한다. 배정이 기록된 뒤 게시 범위나 분기 기준을 바꾸려면 새 작업 ID의 계획을 승인받는다. 같은 중앙에 작업 ID가 겹치면 `--project ID`를 지정한다.

원문 없이 기존 방식으로 리드만 배정할 때는 `lead --project ID --task TASK --host codex|claude` 미리보기를 적용한다. 합류 정보의 `start_argv`로 준비 대화를 열 수 있다.

리드 준비와 원문 인수의 첫 요청은 도구 호출 없이 응답한다. 영속 세션은 호스트의 기존 권한 정책을 사용한다. 사용자가 별도의 합성 검증 세션을 승인했다면, 사전 배정한 feature worktree가 있는 프로젝트에서 `lead` 미리보기부터 `--permission-profile PATH`를 추가할 수 있다. 선언에는 `name`, `host`, `task`, `checkout`, `worktree`, `local_remote`, `state_root`, `network`의 JSON 필드를 사용한다. `network`에는 `false`를 지정한다. 경로는 서로 겹치지 않는 합성 fixture의 실제 절대 경로로 지정한다. `local_remote`는 프로젝트의 fetch·push 대상인 로컬 bare 저장소이며, `state_root`는 시험용 `JAL_HARNESS_HOME`과 일치해야 한다. `GIT_ALLOW_PROTOCOL=file`로 실행한다. 선언 파일은 쓰기 범위 밖에 둔다.

미리보기의 이름·경로·파일 SHA256·checkout과 `.git`·worktree·로컬 bare·시험 상태의 쓰기 경로를 확인하고 승인한다. 이미 배정된 세션의 프로필을 바꾸려면 새 작업을 승인받는다. 합류와 새 아카이빙 역할은 저장된 선언과 현재 경로를 다시 대조한다. Codex는 해당 실행에만 범위와 네트워크 제한을 전달한다. Claude는 기존 작업공간 신뢰를 확인하고 리드 인수에서는 도구를 끄며, 아카이빙에서는 역할별 승인된 명령을 사용한다. 실제 제품 PR 게시에는 이 프로필을 적용하지 않는다.

원문 없이 배정한 기존 리드에서 제품 전달을 시작할 때는 `goal-workflow.py CHECKOUT goal.run`의 표준 입력에 다음 형식을 사용한다. `goal_id`에는 join의 task_id, `actor`에는 lead_id, `request`에는 사용자 원문, `repository`와 `scope`에는 확인한 저장소와 배정 범위를 넣는다. `publish_product`는 제품 PR 게시를 명시적으로 승인한 경우에만 true로 설정한다.

```json
{"goal_id":"write-docs","request":"설치 절차를 갱신해 주세요","actor":"<lead_id>","delivery":{"repository":"org/product","scope":["docs"],"publish_product":false}}
```

이후 같은 CLI에서 `delivery.status`에 `{"goal_id":"write-docs"}`를 전달해 제품 작업 상태를 조회한다. `join --json`을 다시 호출하면 배정 후의 feature worktree를 확인할 수 있다. 완료 시 리드가 `delivery.complete`에 goal_id, actor, 확정한 knowledge 객체를 보내고 지식이 없으면 knowledge에 null을 보낸다. 브랜치 정리 후 제출 재시도는 기준 checkout에서 `delivery.resume`에 같은 goal_id와 actor를 전달한다.

독립 프로젝트 PR들을 묶은 기존 상위 기능을 아카이빙하려면 `feature_id`와 상위 기능 리드의 `actor`를 UTF-8 JSON 파일에 기록하고 `lead-portfolio.py <central> merge --request <JSON 파일>`을 실행한다. 실패 지점부터 재개할 때는 같은 요청 파일과 명령을 사용한다. 조합 노트 제출과 패키지 발행은 각각 별도 절차로 진행한다.

일반 기능은 구현과 기능 검증을 한 워커에 배정한다. 등록된 코디네이터와 목표의 리드는 재개 전후 같은 역할을 유지한다. 독립 인수 판단이나 보호 테스트가 필요할 때 해당 워커를 추가한다.

보류된 목표의 리드는 `goal-workflow.py <project> goal.decide`에 `goal_id`, `actor`, `lead_generation`, `operation_id`, `decision_id`, `body`, `evidence_ref`를 담은 JSON을 표준 입력으로 보낸다. 결정 후 원래 요청과 같은 목표 ID로 goal.run을 재개한다.
