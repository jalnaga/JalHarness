---
name: jal-harness-archive
description: Archive a registered JalHarness project task when the user explicitly requests archiving, including “아카이빙 해”. Ordinary completion and status requests do not authorize archiving.
---

# JalHarness Archive

설치된 플러그인 루트의 `scripts/project-workflow.py`를 사용한다. 코디네이터는 먼저 `task-status <worktree> --json`의 작업 ID·소유권·기준 checkout을 호스트 등록과 대조한다. 대상이 불명확하면 확인한다. 아카이빙 요청은 해당 작업의 검증·기본 브랜치 통합·게시·승인 범위의 지식 제출·정리를 포함한다.

## 지식과 근거 보존

정리 전에 재사용할 관찰, 적용 조건, 재현 근거와 민감 정보를 검토한다. 목표 작업에서는 기존 `knowledge.observe`로 관찰을 기록하고 `knowledge.search`의 프로젝트 범위로 다시 찾아 확인한다. 일반 작업에서는 기준 checkout의 `.ai_planning/knowledge/outbox/<작업 ID>/`와 작업 worktree의 새 후보를 확인한다. 추가 후보는 checkout 상대 경로로 `--candidate <경로>`를 반복 지정한다. 로컬 지식 모드나 원격 없는 프로젝트에서는 기준 checkout에 후보와 참조 파일을 함께 보존하고 해시를 확인한다. 중앙 연결 시 지속 승인 정책을 후보와 각 근거에 적용한다.

## 배정과 실행

코디네이터는 `configure <project> resolve`로 모델·effort를 결정하고 실제 호스트 세션 ID와 확인된 설정을 기록한다. implement, accept, integrate, verify, publish에 각각 독립 세션을 배정한다. 아래 명령의 자리표시자를 실제 값으로 바꾼다.

```text
python scripts/project-workflow.py task-assign <base> --task <id> --actor <coordinator> --role <role> --worker <session>
python scripts/project-workflow.py archive <base> --task <id> --stage <stage> --actor <session> --verify-command '<JSON argv>'
```

배정은 코디네이터가, archive는 해당 단계 워커가 자기 세션에서 실행한다. 각 명령은 먼저 미리보기로 실행하고 역할·대상·HEAD·옵션을 대조한 뒤 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`를 추가한다. 해시가 바뀌면 새 계획을 검토한다. 구현 완료 후 archive 단계는 아래 순서로 진행한다.

1. **accept** — 실제 인수 명령을 JSON 인자 배열로 전달하여 소스 HEAD를 검증한다. 필수 UAT 결과와 dirty 상태를 확인한다.
2. **integrate** — 미리보기가 식별한 기본 main/master와 기준 checkout을 확인하고 인수된 커밋을 통합한다.
3. **verify** — 독립 세션에서 기준 checkout의 실제 통합 HEAD를 재검증하고 명령·결과·SHA를 남긴다.
4. **publish** — 검증한 HEAD를 origin이 있으면 기본 브랜치에 push하고 원격 SHA 일치를 확인한다. 승인된 후보는 출처와 중앙 제출 PR을 확인한다. 호스트 관리 자원이 있으면 publish 미리보기와 적용 모두에 `--retain-resources`를 붙인다.

## 중단 후 재개와 정리

`task-status <base> --json`에서 상태를 읽는다. **push_pending**이면 자원을 보존하고 verify부터 재개한다. **submission_pending**이면 이미 게시한 제품 SHA·PR과 승인 밖 후보·근거 경로 및 SHA256을 확인하고 미완료 제출만 재시도한다. 승인 밖 공유는 이번만(once), 표시한 상위 디렉터리 지속 승인(persist), 보류(defer) 중 한 번 묻고 기다린다. 응답을 받은 뒤 publish에 `--knowledge-decision <선택>`을 붙여 새 계획을 미리보고 같은 해시로 적용한다. 이미 승인한 제출 재시도에는 결정을 생략한다. 보류·무응답이면 원본·근거·등록을 유지한다.

**cleanup_pending**에서는 기준 checkout의 보존 자료와 호스트 정리 준비 상태(`host_cleanup_ready`)를 확인한다. 준비가 확인된 뒤 사용 중인 세션을 이동·종료하고 사용자 프로세스를 확인한다. 삭제 직전 등록 소유자·정규화된 절대 경로·브랜치 tip을 대조하고 두 checkout이 깨끗하며 소스가 통합 HEAD의 조상인지 확인한다. 불일치·사용 중·미병합이면 자원과 재개 사유를 남긴다. 호스트 관리 worktree, 브랜치, 전용 workspace 폴더는 소유 호스트의 관리 도구로 정확한 해당 자원만 정리한다. 재귀 와일드카드 삭제를 금지하고 기준 checkout, 공유 상위 폴더·ref, 다른 작업을 보존한다. 코디네이터는 등록·경로·브랜치 제거와 다른 작업 보존을 확인한 뒤 `task-release <base> --task <id> --coordinator <session>`을 미리보고 같은 해시로 적용하여 해당 소유권 해제를 확인한다.
