---
name: jal-harness-archive
description: Archive a registered JalHarness project task when the user explicitly requests archiving, including “아카이빙 해”. Ordinary completion and status requests do not authorize archiving.
---

# JalHarness Archive

설치된 플러그인 루트의 `scripts/project-workflow.py`를 사용한다. 코디네이터는 먼저 `task-status <worktree> --json`의 작업 ID·소유권·기준 checkout을 호스트 등록과 대조한다. 대상이 불명확하면 확인한다. `final_approval_status`가 있는 작업에서 “아카이빙 해”를 받으면 인수 상태를 확인하고 최종 확인을 준비한다. 이전 버전이 이미 기록한 통합·묶음 실행은 기존 범위와 기록으로 해당 단계부터 재개한다.

## 신규 작업의 최종 확인

1. `final-approval`로 기존 인수의 재사용 가능 여부를 조회한다. `assignment_pending`이면 `next_action`의 checkout·코디네이터·배정 명령을 확인한다. 작업 worktree에서 독립 호스트 세션을 시작하거나 이미 준비된 세션을 찾고, 실제 세션 ID를 사용해 배정 미리보기와 적용을 진행한다. `acceptance_pending`이면 이미 배정한 세션에서 인수하며 같은 역할을 다시 시작하지 않는다. `acceptance_evidence_required`이면 현재 소스・검증 명령과 표시된 부족한 근거를 대조한다. 필수 수동 검사의 통과 실행은 `--uat-run <run_id>`로 지정한다. 필수 UAT가 없으면 `--uat not-required`를 사용한다. 게시할 산출물은 `--artifact <상대 경로>`로 해시를 인수 범위에 고정한다.
2. 코디네이터가 `final-approval <base> --task <id> --actor <session>`을 실행한다. 수동 outbox 후보나 호스트 정리 옵션이 있으면 `--candidate`와 `--retain-resources`를 사용한다. 승인 밖 자료는 화면에 표시한 `--knowledge-decision once|persist|defer` 중 사용자가 정한 선택으로 확인을 준비한다. 지속 공유에 포함할 확정 노트 종류는 `--persist-note-candidates`, 수동 후보와 근거 디렉터리는 `--persist-candidate-path` 및 `--persist-evidence-path`로 지정한다.
3. 확인 ID, 저장소, 실제 변경 범위, 대상 ref·SHA, 병합 방법·순서, push, 후보·참조 해시와 정리 자원을 같은 사용자 대화에 보여 준다. 실제 사용자의 명확한 진행 지시는 당시 표시를 호스트가 대조할 때 재사용한다. 모호한 지시는 `next_action.confirmation`으로 한 번 확인한다. `approval_host_unconfigured`와 `approval_host_failed`는 같은 요청을 보존한다. 연결을 복구하면 같은 명령으로 `awaiting_user`와 사용자 응답을 조회한다. 보류 또는 거절한 동일 범위는 사용자가 다시 확인을 요청한 경우 `--reopen`으로 연다. `managed_update_approval_required`이면 표시된 관리 커밋을 제품 소스에서 분리하거나 별도 승인에 따라 관리 업데이트를 먼저 게시한다.
4. 등록된 통합 담당 리드가 확인된 범위의 integrate를 실행한다. 호스트에 같은 리드 세션을 먼저 조회한다. 종료·편집 중단과 재개 불가가 확인되면 코디네이터가 `task-lead-transfer <base> --task <id> --actor <session> --expected-generation <n> --successor <session>`으로 통합 역할을 넘긴다. 성공한 accept의 검증 조건과 승인 범위가 그대로면 인수·확인을 반복하지 않는다.
5. 실제 통합 SHA 검증 뒤 publish를 실행한다. 단계별 미리보기와 적용에 기존 범위의 `--candidate`와 `--retain-resources`를 일치시킨다. `submission_pending`에서 자료 범위가 달라졌으면 제품 SHA를 유지하고 `final-approval`로 미완료 범위만 확인한다. 원격 작업 브랜치는 보존한다.

사용자 이벤트를 증명하는 호스트가 있어야 확인할 수 있다. 호스트 연결과 지원하는 관측 계약은 [최종 승인 호스트 연결](references/final-approval-host.md)을 따른다. 이벤트 출처를 확인할 수 없는 호스트에서는 결과와 대기 상태를 보존한다.

## 지식과 근거 보존

신규 goal 전달의 지식 후보는 리드가 `delivery.complete`로 확정한 노트 ID·버전과 명시한 근거다. 여러 후보는 같은 목표에서 서로 다른 `candidate_key`로 확정한다. 같은 키는 그 후보의 후속 판본을 가리킨다. 키 생략 시 기본 후보를 사용한다. 제품 게시·통합 검증을 확인한 후 `publish`가 보존 자료와 공유 결정을 기록한다. 다른 묶음 코디네이터가 인수할 경우 `final-approval --bundle-coordinator <session>`에 지정한다.

묶음 코디네이터는 `submission-bundle <central> <draft|receive|finalize|submit|status> --request <UTF-8 JSON 파일> --json`을 사용한다. `draft`에는 `actor`, `receive`에는 `actor`, `bundle_id`, 프로젝트 기준 `project`, `task_id`, `note_id`, `version`을 전달한다. 프로젝트의 보존과 인수를 확인하면 해당 작업은 제출 대기로 남고 편집 범위를 해제한다.

`finalize`의 `members`에 공유할 프로젝트·작업·노트·버전만 넣고 반환한 manifest와 예상 변경 경로를 검토한다. 중앙 브랜치 게시 전에는 동일한 ID로 후보를 추가 인수하거나 제출 목록을 줄여 새 계획을 확정할 수 있다. 목록이나 중앙 기본 SHA가 바뀌면 새 변경 범위를 확인한다. `submit`에는 `actor`, `bundle_id`, 승인한 최신 `expect_plan`을 전달한다. 오류가 나면 같은 계획으로 재시도한다. 완료한 후보의 영수증은 `task-status`의 `archive.handoff.candidates`에 남는다. 한 작업의 모든 후보를 제출하고 나면 publish 담당자가 기존 아카이빙 명령으로 정리를 마친다. 일부 후보를 여러 묶음으로 제출할 수 있으며 보류한 노트와 근거는 보존한다.

정리 전에 재사용할 관찰, 적용 조건, 재현 근거와 민감 정보를 검토한다. 목표 작업에서는 기존 `knowledge.observe`로 관찰을 기록하고 `knowledge.search`의 프로젝트 범위로 다시 찾아 확인한다. 일반 작업에서는 기준 checkout의 `.ai_planning/knowledge/outbox/<작업 ID>/`와 작업 worktree의 새 후보를 확인한다. 추가 후보는 checkout 상대 경로로 `--candidate <경로>`를 반복 지정한다. 로컬 지식 모드나 원격 없는 프로젝트에서는 기준 checkout에 후보와 참조 파일을 함께 보존하고 해시를 확인한다. 중앙 연결 시 지속 승인 정책을 후보와 각 근거에 적용한다.

`submission-policy --note-candidates`는 리드 확정 노트의 종류를 지속 공유 범위에 추가한다. `--candidate-path`는 수동 후보 폴더의 범위를 지정한다. 근거 공유는 지정한 `--evidence-path`와 프로젝트·중앙 목적지에 귀속한다. 파일 없는 커밋 근거는 근거 디렉터리를 생략할 수 있다.

## 배정과 실행

코디네이터는 `configure <project> resolve`로 모델·effort를 결정하고 실제 호스트 세션 ID와 확인된 설정을 기록한다. 등록된 코디네이터와 리드는 고정한다. 기본 judgment_only에서는 인수와 신규 승인 작업의 통합 후 검증에 독립 세션을 배정한다. always 정책에서는 각 단계의 독립 세션을 사용한다. never 정책에서도 기존 작업 소유권을 확인한다. 수동 병합 결과를 승계한 경우에는 별도 검증 세션이 필요하다.

이전 묶음 승인 단일 작업은 `archive <base> --task <id> --stage all --actor <coordinator> --verify-command '<JSON argv>'` 미리보기로 빠른 경로 조건을 확인한다. UAT가 있으면 실제 통과 근거를 확인하고 `--uat passed`, 요구된 UAT가 없으면 `--uat not-required`를 지정한다. 승인된 범위와 해시가 일치하면 같은 옵션으로 적용한다.

이전 묶음 승인 작업이 같은 저장소·기본 브랜치를 공유하고 같은 검사 명령을 사용하면 `archive-batch <base> --task <id1> --task <id2> --integration-branch <branch> --actor <session> --verify-command '<JSON argv>' --stage <integrate|verify|publish>`를 사용한다. verify에는 최종 HEAD의 사용자 인수 자료를 `--uat-evidence`로 지정한다.

이전 승인에서 같은 코디네이터·리드에 등록된 제품 PR은 각 작업의 integrate 미리보기에 나머지 작업 ID를 `--with-task <id>`로 지정한다. 예를 들어 A는 `--with-task B`, B는 `--with-task A`로 각각 승인된 PR을 병합한다. 모두 병합한 뒤 같은 검증 담당자가 한 작업의 verify를 적용하면 묶음의 최종 기본 HEAD에서 공통 명령을 한 번 실행하고 각 작업에 결과를 기록한다. publish와 정리는 작업별 기존 소유자가 진행한다.

GitHub에서 관련 PR을 기존 승인 절차로 병합한 경우에는 마지막 병합 후 다음 명령을 한 번 실행한다. 실행기는 각 PR의 실제 대상·병합 상태·병합 SHA의 도달 여부를 확인하고 같은 검증 명령을 한 번만 실행한다. 기본 브랜치가 검사 도중 이동하면 최신 HEAD로 다시 실행한다.

```text
python scripts/verify-pr-batch.py <checkout> --target main --pr 12 --pr 15 --verify-command '["python","-m","pytest"]'
```

개별 단계가 필요한 작업에서는 다음 명령을 사용한다. 아래 명령의 자리표시자를 실제 값으로 바꾼다.

```text
python scripts/project-workflow.py task-assign <base> --task <id> --actor <coordinator> --role <role> --worker <session>
python scripts/project-workflow.py archive <base> --task <id> --stage <stage> --actor <session> --verify-command '<JSON argv>'
```

배정은 코디네이터가, archive는 해당 단계 워커가 자기 세션에서 실행한다. 각 명령은 먼저 미리보기로 실행하고 역할·대상·HEAD·옵션을 대조한 뒤 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`를 추가한다. 해시가 바뀌면 새 계획을 검토한다. 구현 완료 후 archive 단계는 아래 순서로 진행한다.

1. **accept** — 실제 인수 명령을 JSON 인자 배열로 전달하여 소스 HEAD를 검증한다. 필수 UAT 결과와 dirty 상태를 확인한다.
2. **integrate** — 미리보기가 식별한 프로젝트 기본 ref와 기준 checkout을 확인하고 인수된 커밋을 통합한다.
3. **verify** — 기준 checkout의 실제 통합 HEAD를 확인하고 명령·결과·SHA를 남긴다. fast-forward로 인수한 트리와 검증 조건이 일치하면 영수증을 재사용한다.
4. **publish** — 검증한 HEAD를 origin이 있으면 기본 브랜치에 push하고 원격 SHA 일치를 확인한다. 승인된 후보는 출처와 중앙 제출 PR을 확인한다. 호스트 관리 자원이 있으면 publish 미리보기와 적용 모두에 `--retain-resources`를 붙인다.

## 리드 제품 PR과 완료 노트

작업 등록에 `product_delivery`가 있으면 `goal-workflow.py <base> delivery.status`에 `{"goal_id":"작업ID"}`를 전달해 DB의 승인 범위, PR, 소스 SHA와 상태를 읽는다. accept 워커는 검증한 SHA의 PR을 ready로 전환한다. integrate 워커는 같은 PR의 병합 결과를 원격 기본 브랜치와 대조한다. verify 워커는 그 병합 SHA에서 독립 검증한다. publish 워커는 검증한 원격 SHA를 확인하고 이 작업의 자원을 정리한다.

리드는 `delivery.complete`에 작업 ID, 배정 리드 actor와 확정한 knowledge 또는 null을 전달한다. 중앙 제출이 보류되거나 실패하면 기준 checkout에서 `delivery.resume`에 같은 작업 ID와 actor를 전달한다. 프로젝트 DB의 노트 버전과 제출 근거는 제품 자원 정리 후에도 유지된다.

신규 승인 작업에서 제품 노트를 공유하려면 확정한 내용을 검토한 후보 파일과 참조 근거로 준비해 최종 확인에 올린다. `delivery.complete`의 DB 노트는 보존하며 기존 제출 PR의 검토 상태는 계속 조회할 수 있다.

## 중단 후 재개와 정리

`task-status <base> --json`에서 상태를 읽는다. **push_pending**이면 기록한 통합 SHA에 대한 검증의 유무를 확인하여 verify 또는 publish부터 재개한다. **submission_pending**이면 이미 게시한 제품 SHA·PR과 미완료 자료의 경로·SHA256을 확인한다. 신규 작업은 같은 영수증으로 재시도하고 바뀐 범위는 최종 확인에 올린다. 이전 묶음 승인에서 공유 선택이 남아 있다면 사용자 응답으로 publish에 `--knowledge-decision <선택>`을 붙여 미리보고 적용한다. 보류 또는 무응답 시 원본과 근거를 보존한다.

이미 수동으로 로컬 병합했다면 `task-status`의 `manual_integration_recovery_ready`와 실제 기본 HEAD를 대조한다. 등록된 통합 담당자가 `archive --stage integrate`에서 기존 승인·인수와 실제 기본 ref를 확인한다. 승인한 fast-forward SHA이거나 승인된 기본과 소스의 두 부모 및 병합 트리가 일치하면 통합 SHA를 기록한다. 그 SHA는 독립 `verify`가 확인한 뒤 게시한다. 계보나 근거가 다르면 `manual_integration_evidence_required` 또는 범위 변경 진단을 확인하고 기존 기록과 자원을 보존한다.

**cleanup_pending**에서는 기준 checkout의 보존 자료와 호스트 정리 준비 상태(`host_cleanup_ready`)를 확인한다. 준비가 확인된 뒤 사용 중인 세션을 이동·종료하고 사용자 프로세스를 확인한다. 삭제 직전 등록 소유자·정규화된 절대 경로·브랜치 tip을 대조하고 두 checkout이 깨끗하며 소스가 통합 HEAD의 조상인지 확인한다. 불일치·사용 중·미병합이면 자원과 재개 사유를 남긴다. 호스트 관리 worktree, 브랜치, 전용 workspace 폴더는 소유 호스트의 관리 도구로 정확한 해당 자원만 정리한다. 재귀 와일드카드 삭제를 금지하고 기준 checkout, 공유 상위 폴더·ref, 다른 작업을 보존한다. 코디네이터는 등록·경로·브랜치 제거와 다른 작업 보존을 확인한 뒤 `task-release <base> --task <id> --coordinator <session>`을 미리보고 같은 해시로 적용하여 해당 소유권 해제를 확인한다.

## 여러 프로젝트의 상위 기능 아카이빙

승인된 여러 저장소 계획에서 만든 조합은 각 프로젝트의 인수와 조합 검증을 마친 뒤 `lead-portfolio.py CENTRAL final-approval --request REQUEST.json`을 실행한다. 요청의 `feature_id`, `actor`는 승인한 조합의 ID와 코디네이터다. `project_options`는 프로젝트 ID별 후보 경로(`candidate`), 정리 보존(`retain_resources`), 지식 선택(`knowledge_decision`, `persist_candidate_path`, `persist_evidence_path`)을 고정한다. 시작 프로젝트의 신뢰 호스트가 표시한 전체 범위에서 사용자 응답을 확인할 때까지 대기한다.

확인 후 `merge`의 `next_action`에 표시된 프로젝트 리드 또는 독립 검증 담당에게 기존 `archive` 단계와 정확한 옵션을 전달한다. 그 담당자가 자기 세션에서 적용하고 코디네이터가 `merge`를 다시 조회한다. 시작 프로젝트의 호스트는 사용자 확인을 관측하고, 각 반영 프로젝트의 호스트는 해당 리드 실행과 정리 가능 여부를 확인한다. 의존 입력이 바뀌었다면 승인된 실제 제품 SHA에서 `verify`의 `post_merge` 검증을 수행한다. 이미 반영된 프로젝트는 실제 결과와 검증 기록으로 확인한다. `submission_pending` 자료 범위가 바뀌면 그 프로젝트의 `project_options`를 지정하여 남은 게시 범위를 다시 확인한다.

사용자가 등록된 **상위 기능**을 아카이빙하라고 요청하면 해당 기능 소유 리드에서 일반 터미널로 한 번 실행한다.

```text
python -B "<plugin-root>/scripts/lead-portfolio.py" <central> merge --request <request.json>
```

요청 JSON에 상위 `feature_id`와 소유 리드 `actor`를 넣는다. 조합 검증과 하위 리드의 제품 PR 승인을 확인하고 등록된 Codex·Claude 세션에서 각 제품의 인수, PR 병합, 실제 병합 SHA 검증, 게시·정리를 의존 순서대로 진행한다. 중단된 프로젝트의 오류와 역할을 확인하고 원인을 해결한 뒤 같은 요청을 재실행한다. 기존 수동 배정은 `resume_request`로 재개할 수 있다. 조합 지식 노트 제출과 패키지 발행은 각각 `submit`과 `publish`에서 다룬다.
