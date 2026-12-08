---
name: jal-harness-archive
description: Archive a registered JalHarness project task when the user explicitly requests archiving, including “아카이빙 해”. Ordinary completion and status requests do not authorize archiving.
---

# JalHarness Archive

설치된 플러그인 루트의 `scripts/project-workflow.py`를 사용한다. 코디네이터는 먼저 `task-status <worktree> --json`의 작업 ID·소유권·기준 checkout을 호스트 등록과 대조한다. 대상이 불명확하면 확인한다. 아카이빙 요청은 해당 작업의 검증·기본 브랜치 통합·게시·승인 범위의 지식 제출·정리를 포함한다.

## 지식과 근거 보존

정리 전에 재사용할 관찰, 적용 조건, 재현 근거와 민감 정보를 검토한다. 목표 작업에서는 기존 `knowledge.observe`로 관찰을 기록하고 `knowledge.search`의 프로젝트 범위로 다시 찾아 확인한다. 일반 작업에서는 기준 checkout의 `.ai_planning/knowledge/outbox/<작업 ID>/`와 작업 worktree의 새 후보를 확인한다. 추가 후보는 checkout 상대 경로로 `--candidate <경로>`를 반복 지정한다. 로컬 지식 모드나 원격 없는 프로젝트에서는 기준 checkout에 후보와 참조 파일을 함께 보존하고 해시를 확인한다. 중앙 연결 시 지속 승인 정책을 후보와 각 근거에 적용한다.

## 배정과 실행

코디네이터는 `configure <project> resolve`로 모델·effort를 결정하고 실제 호스트 세션 ID와 확인된 설정을 기록한다. 등록된 코디네이터와 리드는 고정한다. 기본 judgment_only에서는 독립 인수 판단 후 코디네이터가 기계적인 단계를 실행한다. always 정책에서는 각 단계의 독립 세션을 사용한다. never 정책에서도 기존 작업 소유권을 확인한다.

단일 작업은 `archive <base> --task <id> --stage all --actor <coordinator> --verify-command '<JSON argv>'` 미리보기로 빠른 경로 조건을 확인한다. UAT가 있으면 실제 통과 근거를 확인하고 `--uat passed`, 요구된 UAT가 없으면 `--uat not-required`를 지정한다. 승인된 범위와 해시가 일치하면 같은 옵션으로 적용한다.

관련 작업이 같은 저장소·기본 브랜치를 공유하고 같은 검사 명령을 사용하면 묶는다. 등록된 일반 작업에는 `archive-batch <base> --task <id1> --task <id2> --integration-branch <branch> --actor <session> --verify-command '<JSON argv>' --stage <integrate|verify|publish>`를 사용한다. verify에는 최종 HEAD의 사용자 인수 자료를 `--uat-evidence`로 지정한다.

같은 코디네이터·리드에 등록된 제품 PR은 각 작업의 integrate 미리보기에 나머지 작업 ID를 `--with-task <id>`로 지정한다. 예를 들어 A는 `--with-task B`, B는 `--with-task A`로 각각 승인된 PR을 병합한다. 모두 병합한 뒤 같은 검증 담당자가 한 작업의 verify를 적용하면 묶음의 최종 기본 HEAD에서 공통 명령을 한 번 실행하고 각 작업에 결과를 기록한다. publish와 정리는 작업별 기존 소유자가 진행한다.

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
2. **integrate** — 미리보기가 식별한 기본 main/master와 기준 checkout을 확인하고 인수된 커밋을 통합한다.
3. **verify** — 기준 checkout의 실제 통합 HEAD를 확인하고 명령·결과·SHA를 남긴다. fast-forward로 인수한 트리와 검증 조건이 일치하면 영수증을 재사용한다.
4. **publish** — 검증한 HEAD를 origin이 있으면 기본 브랜치에 push하고 원격 SHA 일치를 확인한다. 승인된 후보는 출처와 중앙 제출 PR을 확인한다. 호스트 관리 자원이 있으면 publish 미리보기와 적용 모두에 `--retain-resources`를 붙인다.

## 리드 제품 PR과 완료 노트

작업 등록에 `product_delivery`가 있으면 `goal-workflow.py <base> delivery.status`에 `{"goal_id":"작업ID"}`를 전달해 DB의 승인 범위, PR, 소스 SHA와 상태를 읽는다. accept 워커는 검증한 SHA의 PR을 ready로 전환한다. integrate 워커는 같은 PR의 병합 결과를 원격 기본 브랜치와 대조한다. verify 워커는 그 병합 SHA에서 독립 검증한다. publish 워커는 검증한 원격 SHA를 확인하고 이 작업의 자원을 정리한다.

리드는 `delivery.complete`에 작업 ID, 배정 리드 actor와 확정한 knowledge 또는 null을 전달한다. 중앙 제출이 보류되거나 실패하면 기준 checkout에서 `delivery.resume`에 같은 작업 ID와 actor를 전달한다. 프로젝트 DB의 노트 버전과 제출 근거는 제품 자원 정리 후에도 유지된다.

## 중단 후 재개와 정리

`task-status <base> --json`에서 상태를 읽는다. **push_pending**이면 자원을 보존하고 verify부터 재개한다. **submission_pending**이면 이미 게시한 제품 SHA·PR과 승인 밖 후보·근거 경로 및 SHA256을 확인하고 미완료 제출만 재시도한다. 승인 밖 공유는 이번만(once), 표시한 상위 디렉터리 지속 승인(persist), 보류(defer) 중 한 번 묻고 기다린다. 응답을 받은 뒤 publish에 `--knowledge-decision <선택>`을 붙여 새 계획을 미리보고 같은 해시로 적용한다. 이미 승인한 제출 재시도에는 결정을 생략한다. 보류·무응답이면 원본·근거·등록을 유지한다.

**cleanup_pending**에서는 기준 checkout의 보존 자료와 호스트 정리 준비 상태(`host_cleanup_ready`)를 확인한다. 준비가 확인된 뒤 사용 중인 세션을 이동·종료하고 사용자 프로세스를 확인한다. 삭제 직전 등록 소유자·정규화된 절대 경로·브랜치 tip을 대조하고 두 checkout이 깨끗하며 소스가 통합 HEAD의 조상인지 확인한다. 불일치·사용 중·미병합이면 자원과 재개 사유를 남긴다. 호스트 관리 worktree, 브랜치, 전용 workspace 폴더는 소유 호스트의 관리 도구로 정확한 해당 자원만 정리한다. 재귀 와일드카드 삭제를 금지하고 기준 checkout, 공유 상위 폴더·ref, 다른 작업을 보존한다. 코디네이터는 등록·경로·브랜치 제거와 다른 작업 보존을 확인한 뒤 `task-release <base> --task <id> --coordinator <session>`을 미리보고 같은 해시로 적용하여 해당 소유권 해제를 확인한다.

## 여러 프로젝트의 상위 기능 아카이빙

사용자가 등록된 **상위 기능**을 아카이빙하라고 요청하면 해당 기능 소유 리드에서 일반 터미널로 한 번 실행한다.

```text
python -B "<plugin-root>/scripts/lead-portfolio.py" <central> merge --request <request.json>
```

요청 JSON에 상위 `feature_id`와 소유 리드 `actor`를 넣는다. 조합 검증과 하위 리드의 제품 PR 승인을 확인하고 등록된 Codex·Claude 세션에서 각 제품의 인수, PR 병합, 실제 병합 SHA 검증, 게시·정리를 의존 순서대로 진행한다. 중단된 프로젝트의 오류와 역할을 확인하고 원인을 해결한 뒤 같은 요청을 재실행한다. 기존 수동 배정은 `resume_request`로 재개할 수 있다. 조합 지식 노트 제출과 패키지 발행은 각각 `submit`과 `publish`에서 다룬다.
