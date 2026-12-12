---
name: jal-harness-run
description: Run, resume, or inspect work in an installed JalHarness project when the user asks for a verified deliverable, changes across related repositories, or progress on an existing goal. Apply when the user does not name JalHarness. Skip dispatched workers, general questions, and requests limited to advice or planning.
---

# JalHarness 프로젝트 작업 실행

현재 Git 루트의 `.jal-harness/project.json`과 저장소의 역할별 시작 절차를 먼저 확인한다. Orca 배정 메시지, 작업 지시서 또는 기존 목표의 시도 ID를 받은 워커는 자기 배정을 수행한다. 리드로 등록된 세션은 같은 배정을 사용한다. 코디네이터 소유권이 불명확하면 기준 checkout의 ACTIVE_WORK, `task-status --json` 및 호스트의 세션을 먼저 대조한다. 조회 요청에는 `goal.snapshot`·`goal.resume`을 사용한다. 재개 요청에는 기존 ID·배정·원문을 사용한다. 초기화·진단·설정·게시 등 별도 절차가 있는 요청에는 해당 절차를 따른다.

설치된 이 스킬의 실제 파일 경로(링크는 해석)의 상위 `skills/jal-harness-run`을 제외한 디렉터리가 플러그인 루트다. 다른 저장소의 소비자·공급자·참조 프로젝트가 관련되면 세션 프로젝트에서 아래 중앙 관계 계획을 먼저 작성한다. 한 저장소의 파일 편집은 단일 저장소 실행으로 진행한다. 자료 대조와 읽기 전용 산출물은 기존 `goal.run` 요청 형식을 사용한다.

“이어서 해”를 받으면 먼저 `goal-dashboard.py --project "current=CHECKOUT" --status`로 기존 작업과 담당자를 찾는다. 기존 goal은 `goal.snapshot`과 `goal.resume`에서 원래 시도와 실행 키를 읽는다. 시작 응답이 유실됐거나 세션 상태를 확인해야 하면 배정된 리드가 같은 시도에 `worker.reconcile`을 실행하고 기존 세션을 조회한다. 호스트가 이 시도의 결과를 확인할 수 없으면 소유권과 시도를 유지하고 확인할 세션을 보고한다. 확인된 goal은 같은 ID와 요청으로 진행한다.

기존 lead 배정은 `project-workflow.py join --task 기존ID --json`의 현재 세션과 재개 명령을 확인한다. archive 기록은 원래 배정된 담당자와 검증 명령으로 기록된 단계부터 재개한다. 포트폴리오에서는 확인된 제품 반영을 다시 지시하지 않고 조회에 표시된 다음 프로젝트와 담당자를 사용한다. 단순 진행 질문에는 jal-harness-dashboard의 상태 조회를 사용한다.

```text
python -B <plugin-root>/scripts/goal-workflow.py <project-git-root> goal.run
```

별도 리드 배정이 없는 새 작업마다 작업 ID를 하나 정하고 호출 전에 대화에 남긴다. 표준 입력은 UTF-8 JSON으로 직렬화한다. 읽기 전용 산출물에는 `goal_id`와 사용자의 원문 `request`를 보낸다. 파일을 변경하는 요청에는 아래 단일 저장소 필드를 모두 포함하여 등록된 리드 `actor`와 `delivery`를 함께 보낸다. 원문을 셸 명령으로 보간하지 않는다. 동일 작업이 중단되거나 응답이 유실되면 같은 프로젝트·ID·원문과 배정으로 재개한다.

`goal-workflow.py --help`에서 연산을 찾고 `<checkout> <operation> --help`에서 필수 필드, 타입과 예시를 확인한다. 공백·한글·역슬래시가 있는 경로를 전달할 때는 체크아웃 인자를 인용하고 UTF-8로 저장한 요청 파일을 쓸 수 있다.

```powershell
python -B "<plugin-root>/scripts/goal-workflow.py" "C:\작업 폴더\프로젝트" review.preview --request-file "검토 요청.json"
```

사용자가 워커별 모델이나 effort를 지정하면 담당 작업과 모델의 대응을 요청 원문에 보존한다. 계획에서 각 작업의 `model`과 `effort`는 선택 사항이다. `effort`를 지정하려면 같은 작업에 `model`을 반드시 명시한다. 요청 최상위의 `model`은 모든 워커에 동일한 모델을 지정할 때 사용한다. 작업별 선택을 생략하면 프로젝트·개인 정책 순서로 적용하며, 정책이 없으면 현재 리드의 에이전트 계열을 사용한다.

로그인된 Codex 또는 Claude Code 세션과 Orca에서 실행할 수 있습니다. 일반 터미널이나 자동화에서는 환경 변수 `JAL_GOAL_HOST`에 `codex`, `claude`, `orca` 중 하나를 지정합니다. 외부 어댑터 `JAL_GOAL_HOST_ARGV`가 있으면 우선 사용합니다. 목표를 재개하면 최초 호스트에서 진행합니다. 대시보드는 대화형 리드에서 열리며 `JAL_GOAL_DASHBOARD_OPEN=1`로 요청하거나 `0`으로 끌 수 있습니다. 대시보드 URL이 출력되면 사용자에게 전달한다. 종료 응답에서 결과표 등 요청한 산출물과 검증 근거를 읽어 보고하고, 보류 상태이면 사유를 전한다. 원격 게시·병합 같은 외부 변경은 별도 승인 범위를 따른다.

호스트가 `runtime_access_denied`를 반환하면 목표 ID와 오류를 보고하고 그 목표를 보류한다. 최초 호스트에 접근 가능한 세션에서 같은 ID와 원문으로 재개할 수 있다. 결과표는 목표가 반환한 검증 결과에서 가져온다.

리드는 URL과 함께 표준 오류에 출력되는 `project_name`을 프로젝트 이름으로 사용자에게 전달하고 이후 보고에서도 같은 이름을 사용한다.

편집 목표에서 `ownership_migration_required`가 발생하면 기준 checkout에서 `project-workflow.py ownership-migrate <base>` 미리보기로 기존 소유권과 전환 범위를 확인한다. 코디네이터가 해당 전환을 승인한 뒤 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`을 붙여 적용하고 같은 목표 ID와 원문으로 재개한다.

## 단일 저장소 실행

1. 기준 checkout, 등록된 통합 리드 세션, 편집 범위, 의존성과 프로젝트의 검사 절차를 확인한다. 다른 작업의 소유권과 범위를 대조한다. 신규 작업은 Git ref로 유효한 slug를 정하고 `feature/<slug>`로 계획한다. 충돌하면 전체 작업에 사용할 새 공통 브랜치를 사용자와 결정한다. 등록된 브랜치는 저장한 이름으로 재개한다. 로컬 작업이 기본이며 원격 초안 PR 게시를 사용자가 선택한 경우 대상 저장소·remote·브랜치를 함께 확인한다.
2. 사용자에게 범위와 계획을 확인받고 리드가 내부 호출을 구성한다. 사용자는 작업 ID나 JSON을 작성할 필요가 없다. `goal.run`에 `goal_id`, `actor`, `request`, `delivery`를 보낸다. `actor`는 확인한 통합 리드 ID다. `delivery`는 `repository`(origin이 없으면 프로젝트 ID), `scope`, `publish_product`와 `workflow: "single-repo"`를 포함한다. 브랜치 이름을 따로 승인받았으면 `branch`를 전달한다. `plan_only: true`로 등록된 작업에서 계획만 확인하고, 편집 배정을 시작할 때 같은 요청에서 이 필드를 뺀다. 기존 `delivery.status`에서 등록된 입력을 복구할 수 있다.

   기본 모드는 `autonomous`다. 사용자가 개입형을 요청하면 `delivery.mode: "interactive"`와 `delivery.checkpoints`에 합의한 수동 검사 ID를 전달한다. 등록 뒤에는 저장된 모드와 확인 지점으로 재개한다. `waiting_user`에서 검사 실행 ID와 소스 SHA를 표시하고, 실제 사용자 판정이 관측되면 `check.report`로 등록한다. 이후 같은 목표에서 실행을 이어간다.

   ```json
   {"goal_id":"<task-id>","actor":"<등록된 리드 ID>","request":"<사용자 요청 원문>","delivery":{"repository":"<저장소 ID>","scope":["src"],"publish_product":false,"workflow":"single-repo"},"plan_only":true}
   ```

3. `goal.resume`과 `goal.snapshot`으로 작업과 실제 워커 상태를 확인한다. 겹치지 않는 직접 배정은 병행할 수 있다. 분리 편집은 계획에 `workspace: "separate"`를 지정한다. 워커는 지정 범위와 필요한 검사를 보고하고 공유 인덱스의 커밋은 리드가 관리한다. 추가 리드는 배정 시작 전에 `review.lead.assign`으로 `lead_id`, `scope`를 등록하고 배정된 하위 worktree에서 자기 범위를 작업한다. 추가 리드는 자기 `actor`, `lead_id`, `head_sha`로 `review.request`를 호출한다. 로컬 검토 대상은 공통 작업 브랜치다.
4. 로컬 검토에는 `goal_id`, `actor`, `lead_generation`, 재시도용 `operation_id` 및 `review_id`, `head_sha`를 전달한다. `goal.snapshot`의 `review_units`에서 실제 diff, 기준 SHA, 작업 SHA와 결합 검사 SHA를 확인한다. `review.decide`는 `outcome`에 `changes_requested`, `held`, `approved`를 받고 `reason`을 기록한다. 헤드나 대상이 바뀌면 워커 결과는 `review.refresh`, 추가 리드 결과는 `review.request`로 갱신하고 새 diff와 근거를 검토한다. 승인한 결과는 `review.apply`로 공통 브랜치에 반영한다. 분리 브랜치의 로컬 검토 상태와 원격 초안 PR 상태를 각각 확인한다.

   `goal.run`의 로컬 검토 대기는 종료 코드 0과 `status: "waiting_review"`로 반환한다. 이전 `local_review_required:<리뷰 ID>`를 처리하던 호출자는 `code: "local_review_required"`, `reviews`, `next_action`, `resume`을 읽는다. 검토와 반영을 마친 뒤 같은 `goal.run` 요청을 다시 보낸다. 실제 요청·저장소 오류는 기존 `error`와 실패 종료 코드로 구분한다.
5. 프로젝트의 준비·검사 명령을 기준별 `project_checks`에 계획한다. 승인된 준비 절차는 한 검사 진입점에 포함할 수 있다. 리드는 같은 SHA의 깨끗한 checkout을 확인하거나 `review.checkout`으로 분리한다. `review.preview`에 추가로 `criterion_id`, 검사 `checkout`, 필요한 경로·네트워크 등 `access`를 보내 정확한 argv·저장소·checkout·SHA를 사용자에게 보여 준다. 호스트의 승인 경로에서 해당 검사와 자식 프로세스의 실행 권한을 확인한다. 허용된 범위에서 `review.execute`에 같은 값과 `expect_plan`을 전달한다. 명령 접근 거부·환경 준비 실패·실행기 부재에서는 보류하고 기록한 편집 SHA를 보존한다. 출처가 불분명한 코드나 의존성·실행 훅은 해당 출처를 승인한 격리 실행기에서만 실행한다.
6. 계획에서 신뢰하는 GitHub 검사 이름과 앱 ID를 `project_checks[].github`의 `name`, `app_id`로 지정할 수 있다. 접근 권한이 있는 리드는 `review.ci`에 기준 ID와 `job_id`를 보내 저장소·SHA·검사·앱·완료 상태를 직접 대조한다. CI가 게시를 요구하면 승인받은 작업 브랜치의 초안만 `delivery.commit`으로 게시한다. 게시 승인이 없는 작업은 로컬 결과와 CI 대기를 기록한다.
7. 관측한 실행 상태·로그와 실제 충족한 기준을 대조한다. `review.verdict`에 `criterion_id`, `outcome`(`passed`, `failed`, `held`), `evidence_ref`(실행 로그 또는 CI 관측 참조), `reason`을 남긴다. 워커의 성공 문장이나 최종 JSON은 검사 근거로 사용하지 않는다. 수집 성공은 수집 기준에 귀속한다. 통합 결과의 검토를 요청받으면 같은 방식으로 검증하고 기존 작업을 재개한다. Claude의 워커 도구는 Read·Glob·Grep이며 검사 실행은 승인받은 리드 호스트가 담당한다.
8. 리드는 `notice.publish`에 `recipients`(대상 작업 ID), `body`, `evidence_ref`, `required`를 전달한다. 필수 공지는 적용이나 근거 있는 유지 판정이 필요하다. 현재 리드가 결과를 직접 확인했다면 `review.notice`에 로컬 검토 공통 필드, `note_id`, `task_id`, `attempt_id`, `disposition`(`applied` 또는 `retained`), 검사 영수증의 `evidence_ref`와 `reason`을 보낸다. 판정은 현재 리드 세대와 해당 시도 및 검토 SHA에 귀속된다. SHA 또는 검사 영수증이 달라지면 새 근거로 확인한다. 일반 노트와 발견은 참고용이며 미응답은 후속 작업과 목표 완료에 영향을 주지 않는다. 수신 시도가 끝나면 미처리 정보 노트는 종결되고 전달과 실제 회신 이력은 `goal.snapshot`에서 조회할 수 있다.

반영된 네이티브 분리 워커의 작업공간은 `review.retire`로 정리할 수 있다. 호스트 종료 여부나 깨끗한 작업공간을 확인할 수 없으면 상태를 보고하고 경로를 보존한다.

프로젝트 검사 CLI의 미리보기 해시는 표시 범위를 고정한다. 호스트의 실제 실행 권한은 그 호스트에서 확인한다. 편집 검토 반영 대상은 공통 작업 브랜치다. 기본 브랜치 반영과 원격 게시는 각각 승인한 범위에서 수행한다.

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

## 중앙 관계를 사용하는 여러 프로젝트 작업

코디네이터는 요청을 받은 프로젝트의 checkout에서 설치된 `lead-portfolio.py CENTRAL plan --request PLAN.json`을 실행한다. 공통 `feature_id`와 코디네이터 `actor`를 넣는다. `change`는 최초 변경할 프로젝트 ID 배열이며 생략하면 현재 프로젝트를 사용한다. `research`에는 조사 ID를, `required_relationships`에는 반드시 확인할 [선행, 후행] 쌍을 넣는다.

중앙 기본 이력의 `.jal-harness/project-relations.json`은 `[{"producer":"library","consumer":"plugin","kind":"dependency"},{"producer":"library","consumer":"specs","kind":"research"}]` 형식이다. `projects --json`에서 중앙 SHA와 캐시 상태를 확인한다. 레지스트리의 도메인과 기존 checkout의 패키지 의존 선언에서 찾은 후보는 근거 위치와 불확실성을 함께 보여 준다. 리드가 찾은 프로젝트 문서의 근거는 `project_evidence`에 `producer`, `consumer`, `path`, 판정에 사용한 문자열 `match`를 넣어 추적 커밋의 행과 대조한다. 사용자가 이번 작업에 포함한 후보만 `include_candidates`에 넣는다. 캐시에서 확인한 필수 관계는 추가 확인을 기다리고 독립 저장소는 진행할 수 있다. 영구 관계 제안에는 `relation-candidate`의 프로젝트·커밋·문서 근거를 포함해 기존 중앙 지식 승인과 PR 절차를 따른다.

각 변경 프로젝트의 `assignments`에 `lead`, `host`, `scope`, `criteria`를 넣고, 사용자에게 변경·조사 범위와 작업 순서 및 근거를 보여 준다. 확인 후 같은 요청에 `expect_plan`으로 출력의 `plan_sha256`을 넣어 `approve`한다. `handoff` 요청에는 `project_id`와 원문을 보존할 `request_file`을 추가한다. 받은 입력과 발견을 리드에게 인계하고 반환된 argv로 기존 `lead` 미리보기와 적용 절차를 진행한다. 각 프로젝트가 같은 작업 ID로 자기 기준 SHA에서 `feature/<feature_id>`를 사용한다. 승인된 게시 범위는 기존 `lead` 미리보기에서도 확인한다.

조사에 필요한 추적 파일은 `inspect`에 `project_id`와 `files` 배열을 전달해 읽는다. 기존 checkout 또는 관리 사본의 커밋을 우선 읽는다. 사본이 없으면 코드 checkout 없이 임시 bare clone에서 읽고 경로·소스 SHA·삭제 결과를 기록한다. `finding`에 발신 프로젝트, `recipient`, `body`, `evidence_ref`를 넣는다. 코디네이터는 `handoff`의 발견 ID와 근거를 지정 리드에 전달하고, 수신 리드는 `acknowledge`에서 자기 `project_id`와 `finding_id`로 확인한다. 각 리드의 `ready`는 실제 `source_sha`, 완료한 발행 준비 기록과 수신한 발견의 확인 여부를 대조한다. 후행 `handoff`는 선행 프로젝트가 준비될 때 열리고 필요한 버전의 근거를 전달한다. `coordination-status`로 처음 승인한 계획과 근거를 다시 읽는다.

제품 조합을 `register`할 때 소유 프로젝트와 별개로 구성원 목표, 변경 대상 ref·SHA, [선행, 후행] 쌍을 기록한다. `dependency_inputs`에는 각 실제 입력의 `producer`, `consumer`, `source_sha` 및 절대 `load_path`를 넣는다. 패키지 또는 빌드 산출물은 `artifact_id`와 `artifact_sha256`으로도 고정할 수 있다. 프로젝트 절차에 따라 해당 버전을 연결한 후 `verify_command`를 실행한다. 검사기는 실제 경로·출처 SHA·산출물 해시를 읽고 JSON 표준 출력의 `dependency_observations` 배열에 기록한다. 종료 코드가 0이어도 관측이 예상과 다르면 후속 반영이 보류된다.

병합 후 기존 검사를 재사용하려면 입력의 `reuse`에 실제 병합 방법(`merge` 또는 `fast-forward`), `sha_independent: true`, 환경 식별자 `environment`, 확인 가능한 외부 입력 해시 맵 `external_inputs`, `probe_argv`를 계약으로 적는다. 실제 사용 산출물의 SHA256도 필요하다. 원래 검사는 환경과 외부 입력을 보고하고, 병합 후 프로브는 실제 사용 입력·환경·외부 입력과 `verify_command`를 보고한다. 병합의 부모·소스 트리·실제 산출물·argv·환경·외부 입력이 기록과 일치해야 기존 검사를 재사용한다. SHA 의존 검사와 필수 SHA CI는 실제 병합본에서 검사한다. 보류 시 프로젝트 절차대로 실제 병합본의 입력을 연결한 뒤 기존 조합 검사를 `verify`의 `post_merge: true`, `project_id`로 재실행하고 `merge`를 재개한다. 승인한 대상·소스 ref·범위가 바뀌면 영향받는 변경을 다시 확인한다.

동일 호스트의 슬롯 상한은 `JAL_GOAL_HOST_SLOTS`, 프로젝트별 제한은 `JAL_GOAL_PROJECT_SLOTS`로 지정할 수 있다. Orca의 명시 상한은 호스트 전체 활성 워커를 조회하고 호스트의 시작 승인도 따른다. 외부 어댑터는 호스트 전체의 `total_slots` 또는 `available_slots`를 보고해 공유 예약에 참여한다. 같은 JalHarness 홈을 쓰는 리드의 시작 예약은 해당 호스트 별로 직렬화하고, 응답 불확실 시 동일 실행 키를 재조회한다.

일반 기능은 구현과 기능 검증을 한 워커에 배정한다. 등록된 코디네이터와 목표의 리드는 재개 전후 같은 역할을 유지한다. 독립 인수 판단이나 보호 테스트가 필요할 때 해당 워커를 추가한다.

검증한 등록 작업을 기본 브랜치에 반영해 달라는 요청은 `jal-harness-archive` 절차로 넘긴다. 신규 등록의 첫 아카이빙 요청은 인수 완료 여부를 확인하고 최종 확인을 연다. 실제 호스트 사용자 응답을 확보한 뒤 그 범위의 통합 담당 리드와 후속 단계로 진행한다.

보류된 목표의 리드는 `goal-workflow.py <project> goal.decide`에 `goal_id`, `actor`, `lead_generation`, `operation_id`, `decision_id`, `body`, `evidence_ref`를 담은 JSON을 표준 입력으로 보낸다. 결정 후 원래 요청과 같은 목표 ID로 goal.run을 재개한다.
