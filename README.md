# JalHarness

JalHarness는 공통 개발 지침과 도메인 지식을 축적하는 **중앙 저장소**, 그리고 그 지식을 사용하는 **독립 프로젝트 저장소**를 만드는 Codex·Claude Code 플러그인입니다. 프로젝트 코드는 프로젝트의 Git 이력에 남고, 중앙에는 여러 프로젝트에서 재사용할 지식을 OKF 번들(`.agents/references/`)로 유지합니다. Orca와 다른 IDE는 프로젝트 저장소나 그 worktree를 직접 엽니다.

## 설치

사용 중인 호스트 하나를 선택하세요. AI에게 맡기려면 다음처럼 요청하세요.

> https://github.com/jalnaga/JalHarness 의 JalHarness를 지금 사용하는 호스트에 설치하고, 공개 마켓 출처와 활성 상태를 확인해 주세요.

AI는 사용자가 설치를 요청한 경우에만 아래 절차를 실행합니다. 호스트가 불분명하면 Codex와 Claude Code 중 어느 쪽인지 먼저 확인하세요.

### Codex

```sh
codex plugin marketplace list --json
```

`jal-harness` 마켓이 없을 때만 추가하세요.

```sh
codex plugin marketplace add jalnaga/JalHarness
```

기존 마켓이면 `marketplaceSource.source`가 공개 저장소를 가리키는지 확인하세요. 다르거나 확인할 수 없으면 기존 설정을 유지하고 사용자에게 출처 선택을 요청하세요. 공개 마켓을 확인한 뒤 설치 상태를 조회하세요.

```sh
codex plugin list --marketplace jal-harness --json
```

`.installed[]`에서 `pluginId`가 `jal-harness@jal-harness`이고 `installed`, `enabled`가 모두 `true`이면 설치가 끝났습니다. 미설치 상태에서만 아래 두 줄을 실행하세요.

```sh
codex plugin add jal-harness@jal-harness
codex plugin list --marketplace jal-harness --json
```

### Claude Code

```sh
claude plugin marketplace list --json
```

`jal-harness` 마켓이 없을 때만 추가하세요.

```sh
claude plugin marketplace add jalnaga/JalHarness
```

기존 마켓이면 출처가 `jalnaga/JalHarness`인지 확인하세요. 다르거나 확인할 수 없으면 기존 설정을 유지하고 사용자에게 출처 선택을 요청하세요. 공개 마켓을 확인한 뒤 설치 상태를 조회하세요.

```sh
claude plugin list --json
```

`id`가 `jal-harness@jal-harness`이고 `enabled`가 `true`이면 설치가 끝났습니다. 해당 항목이 없을 때만 아래 두 줄을 실행하세요.

```sh
claude plugin install jal-harness@jal-harness
claude plugin list --json
```

어느 호스트든 이미 설치되어 있고 비활성 상태라면 사용자에게 활성화 여부를 확인하세요. 설치 또는 업데이트 후 호스트를 재시작하고 새 세션을 시작하세요. 이미 초기화된 JalHarness 프로젝트에서 상태를 확인하려면 Codex는 `$jal-harness-doctor`, Claude Code는 `/jal-harness:jal-harness-doctor`로 현재 저장소를 읽기 전용 진단하세요. 프로젝트 초기화는 새 프로젝트를 만들 때 별도로 요청하세요.

목표 작업의 소유권을 SQLite로 전환하거나 중단된 작업을 복구할 때는 [목표 저장소 전환·복구 안내](docs/goal-recovery.md)를 따르세요.

## 라이선스

JalHarness는 [MIT 라이선스](LICENSE)에 따라 상업적 이용이 가능합니다. 소프트웨어의 전체 또는 상당 부분을 복제·재배포하거나 수정본을 공유할 때는 원저작자와 원본 저장소를 명시한 저작권 고지 `Copyright (c) 2026 jalnaga (https://github.com/jalnaga/JalHarness)`와 MIT 허가 고지를 함께 유지해 주세요.

## 중앙과 프로젝트 만들기

이전 버전에서 중앙을 만들던 `$jal-harness-init`은 `$jal-harness-init-central`로 바뀌었습니다. 프로젝트를 만들던 `$jal-harness-init-project`는 `$jal-harness-init`으로, 기존 프로젝트를 연결하던 `$jal-harness-link-project`는 `$jal-harness-link-central`로 바뀌었습니다.

`$jal-harness-init-central` 또는 `/jal-harness:jal-harness-init-central`으로 중앙 저장소를 만듭니다. 중앙에는 공통 지침과 OKF 색인(`.agents/references/index.md`·`log.md`), `.jal-harness/projects.json`, 자체 `.ai_planning/`과 독립 프로젝트를 위한 `repos/`가 생깁니다. `/repos/`는 중앙 Git에서 제외됩니다. 중앙을 GitHub 등에 둘 계획이면 `--remote <URL>`로 origin만 기록합니다. 원격 저장소 생성과 push는 별도 승인 후 직접 수행합니다.

`$jal-harness-init`으로 새 프로젝트를 만듭니다. 중앙 없이 시작하려면 `project-workflow.py init <프로젝트> --knowledge-mode local`로 미리 보고 승인 후 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`를 추가합니다. 중앙에 연결할 때는 중앙 원격 URL을 명시하며 새 프로젝트 자체의 원격은 필요하지 않습니다. `project-workflow.py init <프로젝트> --central <원격-URL>`은 홈 캐시를 사용하고, `--central <로컬-중앙-사본> --central-remote <원격-URL>`은 지정 사본을 사용합니다. 로컬 중앙 경로·origin·`repos/` 배치만으로는 초기화하지 않고 입력 방법을 안내합니다. 프로젝트에는 중앙 ID·`central_remote`와 공통 지침·선택 도메인 index의 마지막 검증 사본을 기록하며 도메인 본문은 제외합니다.

```text
example-central/                    # 중앙 Git 저장소
├── AGENTS.md
├── .agents/references/            # OKF 번들
│   ├── index.md                    # 생성 색인(okf_version)
│   ├── log.md
│   ├── project-guidance.md …       # 공통 concept
│   └── domains/web/index.md …      # 도메인 지식
├── .jal-harness/projects.json
├── .ai_planning/
└── repos/                          # 중앙 Git에서 제외
    ├── site-a/                     # 독립 프로젝트 Git 저장소
    └── site-b/                     # 독립 프로젝트 Git 저장소
```

`repos/`는 기본 위치일 뿐입니다. 외부에 새 프로젝트를 둘 수도 있고, GitHub에서 프로젝트만 클론할 수도 있습니다. 이미 초기화된 프로젝트 클론이나 기존 Git 프로젝트는 `$jal-harness-link-central`로 중앙에 연결합니다. 기존 프로젝트의 `AGENTS.md`는 현지 내용을 보존한 병합 미리보기를 보여 주고, 호환되지 않는 `CLAUDE.md`나 관리 파일 충돌이 있으면 변경 전에 중단합니다.
원격 연결은 init·기존 프로젝트 link·새 프로젝트 adopt 모두 중앙 `.jal-harness/projects.json`을 바이트 그대로 보존합니다. 프로젝트의 현재 컴퓨터 경로를 등록하거나 재배치하지 않으며 `--relocate`도 원격 등록부를 바꾸지 않습니다. 원격 없는 로컬 중앙에 `link --central <로컬-중앙>`으로 연결하는 기존 방식은 등록을 유지합니다. 로컬 등록 checkout을 옮길 때는 `--relocate`를 명시하며 등록된 경로가 없어진 경우에는 현재 checkout으로 갱신합니다. 드라이브가 달라 상대 경로를 만들 수 없으면 변경 전에 원격 연결 방법을 안내합니다.

원격 연결 미리보기는 중앙 ID·연결 목적지·변경 파일과 `PLAN_SHA256`을 표시하며 프로젝트·지정 중앙 사본·홈 캐시를 변경하지 않습니다. 원격 ID와 필요한 자료는 종료 시 정리되는 임시 clone에서 확인합니다. 지정 사본과 원격의 중앙 ID가 다르면 쓰기 전에 거부합니다. `--apply --expect-plan <PLAN_SHA256>` 승인 검증 후 홈 캐시가 필요하면 검토한 사본을 설치합니다. 승인 해시는 실제 목적지·중앙 식별·사용할 자료의 바이트를 포함합니다. 기존 캐시와 지정 사본의 지침은 유지하며 최신화는 별도 `sync`로 수행합니다.

홈 캐시는 `${JAL_HARNESS_HOME:-~/.jal-harness}/central/<host>/<owner>/<repo>`에 있습니다. `link`는 로컬 중앙의 유효한 origin을 `central_remote`로 자동 기록하는 호환 동작도 유지하며, `--central-remote`로 지정하면 해당 원격 ID를 확인합니다. 자격 증명·query·fragment가 든 URL은 거부합니다. 이미 있는 원격 중앙은 `project-workflow.py central-checkout <URL>`로 캐시에 받을 수 있습니다. 코디네이터 시작 시 `.jal-harness/resolve.py`는 관리 홈 캐시만 fetch해 upstream이 있고 작업 트리가 깨끗하며 원격과 갈라지지 않았고 대상 커밋의 중앙 ID가 같을 때 자동 fast-forward합니다. 실패하면 기존 캐시를 그대로 사용하고 `refresh.error`와 `remote_error`로 사유를 알립니다. `--no-fetch` 또는 `JAL_HARNESS_NO_FETCH=1`이면 fetch·clone을 모두 하지 않습니다. 사용자 중앙 사본(연결 파일·`repos/` 배치)은 자동 최신화하지 않으며 `project-workflow.py sync <프로젝트|중앙>`의 미리보기·적용으로 깨끗한 작업 트리를 fast-forward할 때만 반영합니다. 갈라짐이나 미커밋 변경은 보고만 하고, 최신화 잠금이 잡혀 있으면 기다리지 않고 거부합니다. snapshot refresh는 여전히 별도 승인·미리보기입니다.

## 계획, 테스터와 지식 환류

등록된 프로젝트 작업을 아카이빙하려면 `$jal-harness-archive` 또는 “이 작업 아카이빙 해”라고 요청하세요. [JalHarness Archive](plugins/jal-harness/skills/jal-harness-archive/SKILL.md)는 인수한 커밋을 기본 브랜치에 통합하고 재검증한 뒤, 원격 게시 여부와 지식·근거 보존을 확인하고 해당 작업 자원을 정리합니다.

JalHarness 0.6.10은 중앙 지식과 협업 판단 기준을 제공하고, 기본 Plan 기능과 현재 환경의 에이전트·worktree 도구를 사용합니다. PRD·Tasklist 생성·저장은 선택입니다. 기존 작업 기록과 템플릿은 보존하고 재개·인계가 필요할 때만 짧은 기록을 남깁니다.

프로젝트 코디네이터는 시작 시 `.jal-harness/resolve.py`를 실행하고 `startup_files`의 프로젝트·중앙 AGENTS.md와 `documents` 색인만 읽습니다. 색인은 공통 concept의 경로·제목·주제 요약·적용 조건·읽을 시점을, `domain_indexes`는 프로젝트 도메인의 시작 index를 제공합니다. 도메인 본문은 그 index에서 필요한 문서만 점진적으로 찾습니다. 코디네이터는 사용자 요청과 작업 범위로 본문을 선택하고 관련 계획·구현·검증·결정 전에 필요한 것만 읽습니다. 본문을 읽기 전에는 요약만으로 세부 규칙을 추정하거나 적용하지 않습니다. 범위 변경이나 새 문제 발생 시 색인을 다시 참고하며 이미 읽은 동일 버전 본문은 이유 없이 반복해서 읽지 않습니다. 새 작업은 task-start가 지정 원격 기본 브랜치 최신 정식 커밋을 자동 확인·고정하고 기존 작업은 고정 본문을 계속 사용합니다. 외부 worktree에서도 Git 공통 디렉터리를 통해 기준 checkout의 중앙 연결을 찾습니다. 연결 파일이 없는 단독 클론은 `central_remote`의 홈 캐시를 사용하고 없으면 clone합니다(`--no-clone`이면 생략). 중앙에 접근할 수 없으면 마지막 검증 사본을 사용하고 오래된 상태와 `remote_error`를 알립니다.

코디네이터가 작업별 모드·범위·의존 관계를 보여주고 승인받은 후 전용 워크스페이스·환경·지시서·공용 안내를 준비합니다. 첫 워커인 테스터가 ATDD 인수 기준·보호 테스트와 UAT 절차를 작성·커밋하고 종료하면 같은 공간에서 별도 구현자를 실행합니다. 별도 인수 워커가 구현 결과를 검증하고, 코디네이터가 보호 테스트 변경 여부와 검증 근거를 확인해 최종 판정합니다. 통합 후에는 독립 검증 워커가 기준 checkout을 재검증합니다. 구현자는 허용된 내부 단위 테스트에 TDD를 사용할 수 있습니다.

| 검증 방법 | 근거 |
|---|---|
| 자동화 테스트 | 검사한 코드 버전·실행 명령·결과 |
| 실제 앱 조작 | 실행 단계·화면·로그·결과물 |
| 사용자 인수 테스트(UAT) | 실제 환경·데이터 조건·사용자 관찰·로그·스크린샷 |

UE 툴이나 실제 데이터에서 실행해야 하는 기능은 테스터가 앱/엔진·코드 버전, 데이터 조건, 실행 순서, 기대 결과와 수집할 증거를 안내합니다. 코디네이터가 사용자 결과를 확인하고 인수 조건별로 `pass`, `fail`, `user_pending`, `insufficient_evidence`를 판정합니다. 필수 항목이 사용자 검증 대기·근거 부족이면 전체 작업을 완료 처리하지 않습니다. 로그에 오류가 없다는 사실만으로 UI·기능·데이터 보존이 성공했다고 판정하지 않습니다.

사용자는 독립 worktree·대화에서 해당 작업 코디네이터를 명시 지정할 수 있으며, 코디네이터는 원자 배정한 소유 범위 안에서 별도 테스터·구현자와 하위 worktree를 배정합니다. 워커가 자동 승격하지 않습니다. 호스트의 작업공간·에이전트 가시성과 사용자 개입 기능을 우선하고 필요한 기능이 없으면 대체 방식과 한계를 알립니다. 자원마다 관리 주체는 하나이며 별도 관리자·상태 장부·훅을 추가하지 않습니다.

재사용할 지식은 PRD 없이 프로젝트 outbox에 근거·적용 조건·민감 정보 검토와 함께 남깁니다. 코디네이터는 워커의 검증 결과를 확인하고 통합 워커에게 배정합니다. 중앙 에이전트가 후보를 수집·검토하고 정식 지침 반영안을 묶어서 승인받습니다. 코디네이터의 다음 계획에서 최신 색인을 확인하고 필요한 정식 지식 본문만 읽습니다. 미검토 후보나 가설을 확정된 규칙으로 사용하지 않습니다.

후보 v2는 파일·전체 커밋 해시·HTTP(S) 자료 주소 중 하나 이상의 근거와 검증 기록을 받습니다. `claim_state`로 검증된 관찰과 가설을 구분합니다. archive PRD와 후보 파일의 커밋은 필수가 아닙니다. 파일 근거 해시와 후보 내용은 수집 미리보기에 포함되어 변경된 계획의 적용을 차단합니다. URL 내용과 실제 주장의 타당성은 중앙 검토자가 확인합니다. 기존 v1 후보는 기존 검증 방식으로 유지합니다.

`project-workflow.py collect <중앙>`은 로컬 등록 프로젝트를 검사합니다. 후보·목적지 경로의 심볼릭 링크를 먼저 차단하고 바이트가 같은 수집 완료 후보는 근거를 다시 검사하지 않습니다. 같은 이름의 다른 내용은 충돌이며 새 후보 중 하나라도 근거 검증에 실패하면 전체 수집을 쓰기 전에 중단합니다. 누락된 등록 프로젝트는 ID·등록 경로·해석된 경로를 경고하고 계획과 결과에 미검사 상태를 남기며 정상 프로젝트는 계속 검사합니다. 후보·파일 근거·미검사 목록이 바뀌면 다시 미리보기해야 합니다. 적용은 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`을 추가하며 원본 후보는 보존합니다.

원격 중앙 프로젝트의 기본 방식은 **후보 PR 제출**입니다. 초기 연결 이후 프로젝트 `origin`을 설정하고, 최초 공유 설정에서 중앙·프로젝트 대상과 후보·파일 근거 경로를 사용자 승인받습니다. 설치된 플러그인 루트에서 다음처럼 실행합니다.

```sh
python scripts/project-workflow.py submission-policy <project> --candidate-path .ai_planning/knowledge/outbox --evidence-path evidence
python scripts/project-workflow.py submission-policy <project> --candidate-path .ai_planning/knowledge/outbox --evidence-path evidence --apply --expect-plan <PLAN_SHA256>
python scripts/project-workflow.py submit <project>
python scripts/project-workflow.py submit <project> --apply --expect-plan <PLAN_SHA256>
```

지속 승인 정책은 `.jal-harness/submission-policy.json`에 저장됩니다. 같은 공유 범위의 후속 아카이빙은 에이전트가 실제 후보·근거와 민감 정보를 검토하고 새 미리보기 해시로 제출하며 매번 사람의 승인을 다시 요구하지 않습니다. 대상·경로가 달라지면 정책 재승인이 필요하고, 후보·근거 내용이 달라지면 새 검토와 미리보기가 필요합니다. 정책 없는 `PLAN_SHA256`은 게시 권한이 아닙니다. 미리보기는 commit·push·PR을 만들지 않습니다. 한 후보만 선택하려면 미리보기와 적용에 같은 `--candidate <프로젝트 상대 JSON 경로>`를 사용합니다.

적용은 GitHub 권한·원격 설정을 확인한 뒤 격리 clone에 승인 파일만 담아 프로젝트 제출 전용 브랜치에 commit·push하고 중앙 inbox 번들 PR을 만듭니다. 현재 HEAD와 staged/unstaged/untracked 파일을 보존하며 중앙 기본 브랜치를 병합하지 않습니다. 중앙 manifest의 프로젝트 원격·출처 commit/path/SHA-256과 파일 사본 덕분에 프로젝트 현지 폴더 없이 검토할 수 있습니다. 원격 기본 이력에 없는 Git 근거 커밋은 별도 게시 승인이 필요합니다. 자동 저장소 생성·권한 확대 없이 github.com HTTPS/SSH와 기존 Git·`gh` 인증을 사용합니다.

프로젝트 ID와 후보 원본 바이트 SHA-256으로 열린 OPEN·병합된 MERGED·종료된 CLOSED PR을 조회합니다. OPEN/MERGED는 URL을 재사용하고 병합 없는 CLOSED는 자동 재게시하지 않습니다. PR 응답 유실·로컬 기록 실패도 원격에서 복구하며 같은 후보의 근거 변경은 충돌로 보류합니다. 실패 시 `.jal-harness/submissions/`에 `pending` 사유·재시도 정보를 보존하고, 후보가 없으면 `no_candidates` 검토 결과만 남깁니다. 정확한 원격 head·manifest·후보/근거 해시·프로젝트 출처 blob·예상 inbox 밖 diff 부재를 검증한 성공 기록만 프로젝트 제출 책임 완료입니다. 성공 기록을 먼저 저장한 뒤 후보 원본만 `.jal-harness/submission-archive/<project_id>/<sha256>.json`으로 옮기며 공유 근거는 그대로 둡니다. 중앙 접수·정식 승격은 별개입니다.

중앙 사용자의 AI 에이전트는 GitHub의 미처리 후보 PR을 직접 조회하고 근거·민감 정보·중복·충돌·적용 조건을 검토합니다. 승인된 접수 후보를 묶어 기존 승격 PR을 확인한 뒤 별도의 OKF 승격 PR을 준비합니다. 승인 전 자동 병합을 하지 않으며 가설·확인 불가 주장은 보류합니다. [지식 체계의 실행 순서](plugins/jal-harness/assets/workspace/.agents/references/knowledge-system.md)에 지속 승인, 재시도, 중앙 접수·승격 절차가 있습니다. 반복 실행 지침만 제공하며 실제 태스크·AI 주체·주기는 추후 정합니다.

- [협업·테스터·UAT 지침](plugins/jal-harness/assets/workspace/.agents/references/agent-collaboration.md)
- [지식 후보 계약과 승격 절차](plugins/jal-harness/assets/workspace/.agents/references/knowledge-system.md)


색인 정보의 정본은 각 concept 문서의 frontmatter입니다. 공통 concept는 `.agents/references/`(단 `domains/` 밖)에, 도메인 지식은 `.agents/references/domains/<도메인>/`에 둡니다. `domains/<도메인>/index.md`가 있는 폴더만 도메인으로 등록되며 도메인 index는 사용자가 관리합니다. 루트 `index.md`와 `host-adapters/index.md`는 `project-workflow.py index <중앙>`이 미리보기 후 생성합니다. `type`은 필수이고 `status`(draft·stable·deprecated)가 없으면 stable입니다.

```markdown
---
type: "Guideline"
title: "Excel 입력 해석"
description: "Excel 입력의 열·값 해석"
applies_when: "Excel 입력 형식이나 변환을 변경할 때"
read_before: "Excel 입력 변경을 계획·구현·검증하기 전"
status: "stable"
---

# Excel 입력 해석
```

resolver의 `index_path`는 원본 위치를 알리는 정보이며 다른 도메인까지 시작 시 읽을 목록이 아닙니다. `verified_files`와 호환용 `files`는 파일·해시 검증 대상입니다. 검증 과정에서 파일을 확인하는 것과 에이전트가 본문을 읽는 것은 별개입니다. `source`·`stale`·중앙 경로·커밋·`central_version`을 함께 보고합니다. 코디네이터는 지시서에 필요한 본문 절대 경로·출처와 작업 고유 제약을 적습니다. 워커는 목록 본문을 모두 읽되 resolver·색인 탐색·중앙 해시 검증을 반복하지 않습니다.

OKF snapshot에는 AGENTS.md, 루트 색인, deprecated가 아닌 공통 concept, 선택 도메인의 index만 담고 도메인 본문은 넣지 않습니다. 구형 reference-map 중앙과 snapshot의 기존 파일 집합도 그대로 검증합니다(`domain_indexes: []`). 선택 정보가 없는 문서는 `metadata_missing: true`와 null 필드로 표시하며 적용 조건을 추정하거나 전체 본문 읽기를 요구하지 않습니다. 명시된 색인 정보가 잘못된 형식이면 쓰기 전에 실패합니다. 중앙에 접근할 수 없으면 검증된 snapshot에서 같은 선택적 읽기를 수행하고 `source=snapshot`, `stale=true`를 알립니다. 새 snapshot manifest는 `central_version`을 기록하며 구형 사본에 없으면 `unknown`입니다. 버전은 기존 snapshot의 중앙 커밋과 같은 manifest 신뢰 경계에서 제공되며 본문은 파일 집합·해시로 검증합니다. 오래된 사본에 없는 문서는 강제로 추가하지 않습니다.


0.5.5는 최초 `submission-policy`와 `submit`에 같은 `--candidate` 일회 선택을 지원합니다. 지속 승인 디렉터리는 유지하고 무선택은 모든 `candidate_paths`를 탐색합니다. 각 디렉터리의 `evidence/`와 이관으로 승인한 정확한 근거 경로/해시만 제외하며 malformed 후보를 조용히 무시하지 않습니다.

```sh
python scripts/project-workflow.py submission-migrate <project>
python scripts/project-workflow.py submission-migrate <project> --apply --expect-plan <PLAN_SHA256>
python scripts/project-workflow.py submission-status <project>
python scripts/project-workflow.py submission-status <project> --refresh --startup --role coordinator
```

이관은 공유 근거·후보의 경로/바이트/참조를 유지하고 `.jal-harness/submission-discovery.json`에 탐색 분류만 기록합니다. 구형 성공 기록도 원격 검증 후에만 archive하며 새 PR을 게시하지 않습니다. 기본 상태 조회는 로컬 읽기 전용입니다. 기준 checkout 코디네이터가 시작할 때 미완료 제출 기록을 `--refresh --startup --role coordinator`로 확인하고 마지막 성공 시각·실패 이유를 남깁니다. 네트워크 실패·중앙 검토 대기는 개발을 막지 않습니다. 워커와 각 작업 worktree는 반복 원격 조회하지 않습니다.

제출, inbox.md의 `jal-harness-review` 접수/보류/기각/중복 판단, 승격 PR, 실제 정식 반영 커밋·문서, 프로젝트 중앙/snapshot 적용 버전을 분리합니다. 검증할 근거가 부족하면 unknown이며 applied도 본문을 읽었다는 뜻이 아닙니다. 상태 조회는 sync나 snapshot refresh를 실행하지 않습니다. 최신화는 각각 별도 명시 승인과 미리보기로 수행합니다. 제출·접수·승격은 구분하며, 사용자의 “지식 정리 해”처럼 명시적으로 함께 승인한 범위는 묶어 수행합니다. 승인 없는 병합은 하지 않습니다. 자세한 구조화 검토 계약은 `knowledge-system.md`에 있습니다. 0.5.4 최종 관리 원본 baseline을 보존하며 과거 baseline은 바꾸지 않습니다.

### 중앙 지식 정리와 무결성 사전 검증 (0.5.6)

0.5.6은 프로젝트와 중앙의 검토 책임을 나눕니다. 프로젝트가 사실성·재현성·제품 동작을 검증해 근거·적용 조건·한계·검증 상태를 제공하고, 중앙은 중복·충돌·분류·적용 범위를 판단해 문구를 정제·통합합니다. 중앙은 제품 테스트를 다시 실행하지 않으며 근거 부족·가설은 프로젝트 보완 요청(held)이나 보류로 처리합니다. 중앙 지식 검토·정제·통합은 테스터→구현자 분리 없이 중앙 담당자 한 명이 수행하고, 제품 코드·테스트·도구 변경만 기존 개발 절차를 따릅니다.

```sh
python scripts/project-workflow.py knowledge-check <central> --base main [--candidate jal-harness:<project_id>:<sha256>] [--json]
python scripts/project-workflow.py knowledge-check <central>   # 전체 감사(보고용)
```

`knowledge-check`는 읽기 전용이며 fetch·`gh`를 호출하지 않습니다. `--base`가 있으면 merge-base 대비 커밋·staged·unstaged·미추적 변경분만, 없으면 전체를 검사합니다. 검사 범위는 OKF 적합성·생성 색인(`okf`), inbox 후보 묶음 해시·manifest·근거 사본(`bundle`), 허용 변경 범위(`scope`), 기존 `log.md`·검토 주석 보존(`history`), `generated`·`verified: human:<id>`·공통 concept 선택 메타데이터(`metadata`), 정식 concept `sources`와 `log.md`의 안정 후보 ID(`candidate_link`, `submission-status`의 정식 반영 판정 기준), 상대 링크(`link`), 검토 주석 형식·사슬(`review`)입니다. 종료 코드는 실패 없음 0, 실패 1, 사용 오류는 그 밖의 0 아님입니다. 결과는 자료·문서 무결성 검사이며 지식 주장의 사실 검증이나 제품 테스트 통과가 아닙니다. 같은 `CHECK_SHA256`에서 통과한 검사는 새 변경·미해결 문제가 있을 때만 반복합니다.

로컬 검토·정제·문서 편집·무결성 검사는 반복 승인을 요구하지 않습니다. 원격 게시·병합·push는 그 시점에 결정·diff·head·검사 결과를 묶어 승인받습니다. 접수 승인만으로 승격을 승인하지 않으며 사용자가 명시적으로 함께 승인한 범위만 한 번에 처리합니다. 기존 지식·후보·승인·검토 이력은 소급 수정하지 않습니다. 0.5.5 최종 관리 원본 baseline을 보존합니다.

### 0.5.4 변형 원본과 줄바꿈 무관 무결성 검사 (0.5.7)

0.5.4는 버전 커밋(`25ae9ef`) 배포 뒤 버전 변경 없이 관리 문서 4개(중앙 `AGENTS.md`·`knowledge-system.md`·`workflow.md`, 프로젝트 `AGENTS.md`)가 바뀌어 두 상태가 모두 0.5.4로 설치되었습니다. 0.5.7 업데이트는 보관 baseline과 함께 `assets/baseline-variants/0.5.4/release-25ae9ef/`의 배포본 원본을 알려진 0.5.4 원본으로 인정합니다. 원본 선택 순서는 다음과 같습니다.

1. 현지 관리 파일이 알려진 원본 중 하나와 같으면 수정되지 않은 파일로 보고 새 원본으로 교체합니다(`replace`).
2. `--baseline-variant <라벨>`(변형 디렉터리 이름, 보관 baseline은 `baseline`)을 주면 그 원본으로 3-way 병합합니다.
3. 같은 작업공간의 다른 관리 파일이 원본 하나만 가리키면 그 원본으로 병합하고 미리보기에 `[확인]`으로 고른 원본을 표시합니다. 그 병합이 충돌하면 다른 후보로 넘어가지 않고 충돌로 중단합니다.
4. 그 밖에는 충돌하는 후보를 빼고 남은 병합 결과가 모두 같을 때만 진행합니다(하나만 남으면 `[확인]` 표시). 결과가 다르면 조용히 병합하지 않고 미리보기에서 중단해 파일·후보 원본·`--baseline-variant` 선택 방법을 안내하며 아무것도 쓰지 않습니다.

```sh
python scripts/update-project.py <repository> --baseline-variant release-25ae9ef
python scripts/update-project.py <repository> --baseline-variant release-25ae9ef --apply --expect-plan <PLAN_SHA256>
```

적용은 같은 옵션으로 계획을 다시 계산해 `PLAN_SHA256`이 같을 때만 진행합니다. `--registered`에서는 라벨이 있는 작업공간에만 적용하고 어느 대상에도 없으면 오류입니다. 변형이 없는 버전과 같은 버전 업데이트의 동작은 그대로입니다.

재발 방지를 위해 버전을 올릴 때 새 버전의 관리 원본도 `baselines/<새 버전>/`에 함께 보관합니다(0.5.7은 `baselines/0.5.6/`과 `baselines/0.5.7/`). 테스트가 현재 관리 자산과 `baselines/<현재 버전>/`의 파일 목록·바이트를 대조하므로 버전을 올리지 않고 관리 자산만 바꾸면 실패합니다. 이전 baseline과 변형 원본은 보관 후 바꾸지 않습니다.

`knowledge-check`는 `candidate.json`·근거 사본 해시와 문서 검사를 "Git이 저장한, 또는 저장할 바이트"로 판정합니다. 작업 트리가 index blob과 줄바꿈만 다른 추적 파일은 index blob으로, 실제 내용이 바뀐 추적 파일(스테이징 여부 무관)과 미추적 파일은 add 때 Git이 하는 줄바꿈 변환만 적용한 작업 트리 내용으로 판정합니다(`-text`·binary 경로는 원 바이트). `core.autocrlf=true` checkout에서 정상 묶음을 오탐하지 않고 LF·CRLF checkout의 `CHECK_SHA256`이 같으며, 실제 내용 변조는 계속 실패합니다. 읽기 전용(`ls-files`·`cat-file`·`check-attr`·`config` 조회)과 네트워크 없음 계약은 그대로입니다.

## 작업 분리, 통합 승인과 종료

독립 신규 개발은 첫 코드·테스트·기능 문서·설정 편집 전에 전용 브랜치·worktree를 확보합니다. 추가 요청마다 보완·재개, 독립 기능, 선행 의존을 판단해 배치를 알립니다. 보완·재개는 기존 위치를 재사용하고 독립 기능은 병렬 실행 여부와 관계없이 분리합니다. 강한 의존은 선행 결과·버전과 순서를 명시합니다. 확보 실패를 기본 checkout 개발로 대체하지 않습니다.

사용자가 선택한 **Git 저장소별 기준 checkout**은 환경의 작업 정보와 Git worktree 정보로 확인합니다. 그 루트의 `ACTIVE_WORK.md` 정본 한 개를 독립 터미널·worktree가 읽습니다. 기준 위치가 불명확하면 새 안내를 만들지 않고, 안내가 없더라도 기존 native 작업을 확인한 후 지정 조정자가 생성합니다. 조정자가 없거나 복수이거나 안내와 실제 상태가 충돌·확인 불가이면 편집을 보류합니다. 안내는 배치·소유권·native 작업 링크·검증·승인 근거의 최소 기록입니다. 기존 `.git/info/exclude`를 보존해 제외하며 Git 이력·snapshot에 넣거나 worktree별 사본을 만들지 않습니다.

기본 checkout에서는 조사·계획, 조정자의 최소 안내 유지와 승인된 통합만 수행합니다. 담당자는 위임받은 절대 경로·브랜치·편집 범위를 첫 쓰기 전에 확인합니다. 같은 작업에서 여러 에이전트가 위치를 공유해도 편집 범위별 소유자는 한 명이며 담당자 교체는 기존 소유자의 편집 중단 확인 후 진행합니다. 기존 dirty 변경과 사용자 프로세스를 보존합니다.

개발·검증 완료 시 정확한 diff·커밋·검증·미검증 항목을 제시하고 활성 안내에 **통합 승인 대기**를 남깁니다. 일반 완료·테스트 통과·개발 승인은 merge 승인이 아닙니다. 프로젝트의 명시적 “아카이빙 해”는 해당 작업 검증·기본 통합·재검증·origin 기본 push 확인·정리와 지속 정책 범위의 후보 제출을 묶어 승인합니다. 통합 대상 브랜치와 후속 재검증·보조 worktree/브랜치 정리·지식 후보 검토 범위를 제시해 명시적 승인을 받은 뒤 배정된 통합 워커가 통합합니다. 변경 내용이나 대상이 바뀌면 다시 승인받으며 명시적 아카이빙·지식 정리의 묶음 승인 밖에서는 원격 push·PR 게시 승인을 별도로 받습니다. 이미 승인된 같은 범위에는 반복 승인받지 않습니다.

통합 후 독립 검증 워커가 실제 통합 커밋과 dirty 상태를 재검증합니다. 실패하면 완료 처리하거나 자원을 삭제하지 않습니다. 성공하고 미커밋·미통합 변경이 없을 때 해당 작업의 보조 자원만 관리 도구로 정리합니다. 기준 checkout·현재 사용 중인 위치·다른 작업·사용자 프로세스는 보존하고 정리 불가 사유·남은 자원은 안내에 유지합니다. 재사용 지식 후보를 기존 outbox/inbox 절차로 검토한 뒤 정상 종료 조건을 충족하면 활성 항목을 제거하고 도구 등록·경로·브랜치·안내 제거와 다른 작업 보존을 확인합니다. 중단·취소는 자동 merge·삭제 없이 변경·자원·재개 정보와 책임을 보존합니다.

공용 안내는 자동 잠금·전역 상태 동기화를 제공하지 않습니다. 모든 환경의 파일 쓰기를 지침만으로 기계적으로 차단할 수 없으며 문서·설치 테스트와 실제 에이전트 준수를 별도로 보고합니다. 한 환경의 검증 결과를 다른 환경에 일반화하지 않습니다. 별도 실행 관리자·위치 검사 도구·스케줄러·전역 훅·MCP는 추가하지 않습니다. [상세 절차와 안내 형식](plugins/jal-harness/assets/workspace/.agents/references/agent-collaboration.md)을 참고하세요.

## 진단과 업데이트

`$jal-harness-doctor`는 중앙 또는 프로젝트 하나를 읽기 전용으로 검사합니다. 중앙은 OKF 적합성(type 누락, 하위 index의 frontmatter, 생성 색인 최신 여부, `reference-map.json` 잔존)을 확인하고 원격 origin과 ahead/behind를 보고합니다. 프로젝트는 `central_remote`·캐시 경로를 보고하며 clone이나 fetch는 하지 않습니다. 중앙에서 등록 프로젝트 전체 점검을 명시적으로 요청하면 `--registered`로 프로젝트별 결과를 보고합니다. 선택 PRD·Tasklist 템플릿이 없어도 진단할 수 있습니다. 루트 `.gitattributes`에 JalHarness 줄바꿈 규칙이 빠져 있으면 실패 대신 경고하고 `update-project.py`로 보완하도록 안내합니다. 중앙 `.gitignore`의 `/repos/` 제외 규칙은 필수입니다. `repos/`는 이 규칙 때문에 clone에 따라오지 않으므로, 원격 중앙의 clone·홈 캐시 사본에 `repos/`가 없으면 실패 대신 `[INFO]`로 알리고 나머지 검사를 계속합니다(진단은 `repos/`를 만들지 않음). `repos`가 일반 파일·심볼릭 링크이면 실패합니다.

일반 중앙 doctor도 누락 등록 경로의 프로젝트 ID·등록 경로·해석된 경로를 `[WARN]`으로 알립니다. 이 경고는 중앙 자체의 `[PASS]`와 구분하며 중앙이 정상이면 성공합니다. `--registered`에서는 누락 프로젝트가 `[FAIL]`과 실패 종료 코드로 이어지지만 접근 가능한 다른 프로젝트의 진단은 계속합니다.

`$jal-harness-update`는 플러그인 관리 자산의 **버전 업데이트**입니다. 기본 대상은 지정한 저장소 하나입니다. 등록 프로젝트 전체 갱신은 명시적으로 요청하고 모든 대상의 미리보기·충돌을 먼저 확인합니다. 적용에는 `PLAN_SHA256` 또는 `GROUP_PLAN_SHA256`가 필요합니다. 기존 대상의 지침은 업데이트 전까지 그대로 적용합니다.

0.6.9·0.6.8·0.6.7·0.6.6·0.6.5·0.6.4·0.6.3·0.6.2·0.6.1·0.6.0·0.5.7·0.5.6·0.5.5·0.5.4·0.5.3·0.5.2·0.5.1·0.5.0·0.4.0·0.3.x·0.2.0 중앙·프로젝트를 역할별 baseline에서 0.6.10으로 병합하고(0.5.4는 배포본 변형 원본도 인정), 기존 0.1.x 중앙의 이전 경로도 유지합니다. 중앙 업데이트는 `reference-map.json`을 OKF로 이주합니다. 관리 문서는 frontmatter 포함 원본으로 병합하고, 현지 공통 문서에는 map의 요약·적용 조건·읽을 시점을 frontmatter로 넣고, 단일 파일 도메인 문서는 `domains/<도메인>/`으로 옮겨 도메인 index를 만든 뒤 map을 삭제합니다. 중앙 루트에 따로 둔 OKF 번들(예: `knowledge/`)은 `git mv`로 `domains/<도메인>/`에 옮기고 번들 루트 기준 링크·frontmatter 경로·JSON 경로 문자열과 다른 추적 Markdown의 들어오는 링크를 다시 씁니다. 도메인은 reference-map에서 추론하며 불가능하면 `--knowledge-domain <디렉터리>=<도메인>`을 요구합니다. 이동 번들 안 문서의 map 메타데이터는 concept frontmatter에 없는 키(`description`·`applies_when`·`read_before`)로만 더하고, frontmatter를 두지 않는 `index.md`·`log.md`의 것은 중앙 `log.md` 이주 항목에 표로 남깁니다. `.ai_planning/archive/`와 번들 `history/`는 고치지 않고, 산문 속 이전 경로 설명은 `[확인]` 항목으로 보고합니다. 관련 경로의 미커밋 변경·기존 frontmatter·중복 도메인 등록은 쓰기 전에 전체를 중단합니다. 등록부·식별자·계획·지식 기록은 보존합니다. 충돌이나 미리보기 이후 변경은 적용 전에 차단합니다. 기존 오프라인 사본은 자동 덮어쓰지 않으며 승인된 refresh로 갱신합니다.

0.5.1부터 중앙·프로젝트 루트 `.gitattributes`에 JalHarness 줄바꿈 블록(`/.agents/** -text`(중앙), `/.jal-harness/** -text`, `/AGENTS.md -text`, `/CLAUDE.md -text`)을 둡니다. 사용자의 `core.autocrlf`와 관계없이 지침·snapshot 바이트가 그대로 checkout되어 다른 위치의 clone에서도 snapshot 해시 검증이 통과합니다. 중앙 초기화, 프로젝트 init·link, 업데이트(`attributes` 항목)는 파일이 없으면 만들고, 있으면 사용자 줄을 그대로 둔 채 빠진 규칙 줄만 기존 줄바꿈 형식으로 덧붙입니다. 적용 후 새 규칙이 덮는 추적 파일 중 줄바꿈만 다른 파일은 인덱스 내용으로 되돌리고, 실제 내용 변경이 있는 파일은 건드리지 않고 `[확인]`으로 알립니다. `.gitattributes`가 심볼릭 링크·디렉터리이면 쓰기 전에 중단합니다.

0.5.2부터 `-text` 관리 경로를 다시 쓸 때(업데이트의 3-way 병합·이주 다시 쓰기, 프로젝트 adopt·refresh의 snapshot) 줄바꿈 기준은 작업 트리가 아니라 저장소 인덱스 blob입니다. `core.autocrlf=true`로 CRLF checkout된 저장소에서도 LF blob 파일은 LF로 쓰고(`git mv` 이동 파일은 이동 전 blob 기준), CRLF blob(의도적 CRLF 원문)은 형식을 유지하며, 인덱스에 없는 새 파일은 생성 결과 그대로 씁니다. 3-way 판정은 줄바꿈 차이로 바뀌지 않고 `PLAN_SHA256`은 실제로 쓸 바이트 기준입니다. 미리보기는 줄바꿈만 바뀌는 파일을 `[줄바꿈]`으로 표시하고 내용 차이만 diff로 보여줍니다.

0.5.3은 중앙 doctor가 `repos/` 없는 원격 중앙 사본(일반 clone, `central-checkout`·resolver 자동 clone의 홈 캐시)을 정상으로 진단하도록 고쳤습니다. 관리 자산 내용은 바뀌지 않아 0.5.2에서 0.5.3으로의 업데이트는 `.jal-harness-version`만 바꿉니다.

0.5.4는 원격 중앙 clone(`central-checkout`, `init`·`link --central <URL>`, resolver 자동 clone)을 `core.longpaths=true`로 실행하고 캐시 저장소의 로컬 설정에 남깁니다. `sync`의 fetch·fast-forward도 같은 설정으로 실행하고 적용 시 0.5.3 이하 캐시의 로컬 설정에 `core.longpaths=true`만 추가합니다. 사용자 이름이나 `JAL_HARNESS_HOME`이 길어 캐시 작업 트리 경로가 260자를 넘어도 Windows에서 clone·sync가 실패하지 않습니다. 사용자 전역·시스템 Git 설정은 바꾸지 않습니다. 관리 자산 중 프로젝트 `.jal-harness/resolve.py`와 버전 파일만 바뀝니다.

플러그인을 설치하거나 소스를 개편해도 기존 작업공간은 자동 갱신되지 않습니다. 기존 설치는 별도 요청 대상만 파일 목록·diff·`PLAN_SHA256`을 미리 검토하고 승인된 범위에 적용합니다. `--registered`는 전체 등록 프로젝트가 요청된 경우에만 사용합니다. doctor·resolver와 현지 지침 보존을 확인하고 오프라인 snapshot은 별도 승인된 `project-workflow.py refresh`로 갱신합니다. 업데이트만으로 snapshot은 바뀌지 않습니다. 대상별 미리보기와 승인된 적용이 필요합니다. 중앙 지식 갱신과 플러그인 자산 업데이트는 다른 작업이며, 연결된 프로젝트의 코디네이터는 다음 계획에서 최신 중앙 색인을 확인하고 필요한 본문만 읽습니다.

## 플러그인 소스

```text
JalHarness/
├── .agents/plugins/marketplace.json
├── .claude-plugin/marketplace.json
└── plugins/jal-harness/
    ├── .codex-plugin/plugin.json
    ├── .claude-plugin/plugin.json
    ├── skills/
    ├── scripts/
    └── assets/
```

공용 동작은 `plugins/jal-harness/`에 유지하고 Codex와 Claude 매니페스트는 얇게 둡니다. 승인 없는 push·게시, 자동 훅 또는 외부 서비스 연결은 추가하지 않습니다. 후보 제출은 명시적 지속 승인 범위와 적용 미리보기 계약 안에서만 Git·GitHub CLI로 수행합니다.

## 작업 지시서와 호스트별 실행

프로젝트 AGENTS.md의 첫 분기는 배정·지시서 유무의 네 경우를 처리합니다. 배정 없이 지시서가 있는 개입형 공간도 워커로 시작합니다. 작업 루트 `.jal-harness-task.md`는 코디네이터만 쓰며 작업 공통·인수 기준·역할별 세 섹션으로 구성합니다. Git 공통 info/exclude를 보존해 제외하고 배포 자산·snapshot에 넣지 않습니다. [지시서 계약](plugins/jal-harness/assets/workspace/.agents/references/worker-task-contract.md)에 확정·변경·보호 감사·반환·재개 절차가 있습니다.

기본 자율형은 코디네이터에게 질문하고, 사용자가 직접 보면서 수행하는 개입형은 그 공간의 사용자에게 직접 질문하며 완료 판정을 기다립니다. 필수 사용자 대기·증거 부족은 완료가 아닙니다. 환경 준비 성공 후 시작하며 실제 쓰는 공유 자원만 격리 또는 순차 배정합니다.

호스트별 명령과 근거·미실증 조건은 [Orca](plugins/jal-harness/assets/workspace/.agents/references/host-adapters/orca.md), [VS Code](plugins/jal-harness/assets/workspace/.agents/references/host-adapters/vscode.md), [Claude Code](plugins/jal-harness/assets/workspace/.agents/references/host-adapters/claude-code.md), [Codex](plugins/jal-harness/assets/workspace/.agents/references/host-adapters/codex.md)에 둡니다. 문서·설치 검증은 실제 에이전트 준수 실험과 별개이며 한 호스트 관찰을 다른 환경의 보장으로 일반화하지 않습니다. 기존 설치와 오프라인 사본은 이 소스 변경만으로 갱신되지 않습니다.

후보 PR 도입 범위는 API의 baseRefOid와 exact head의 유일한 공통 조상부터 검사합니다. OPEN base 전진과 양쪽 동일 파일의 two-dot 상쇄를 구분하며, MERGED에서 base가 head를 포함하면 실제 두 부모 mergeCommit의 원격 기본 이력·부모/head 관계로 병합 전 범위를 복구합니다. 검증 가능한 old base/head 쌍이나 병합 이력이 없으면 pending/unknown으로 보존합니다. squash/rebase의 신뢰 가능한 복구는 미검증이며 임의 head 부모·빈 diff로 성공 처리하지 않습니다.

inbox.md의 `review_id`/`supersedes`는 같은 후보·head의 명시적 검토 전이를 연결합니다. 유일한 선형 사슬의 leaf만 현재 결정으로 선택하며 held→accepted→승격 연결을 지원합니다. fork·누락·중복·순환·복수 root·다른 후보/head 연결·구형 혼재는 unknown입니다. 기존 단일 구형 이력과 무연결의 서로 다른 결정 충돌 보호는 유지하고, 조회는 검토 원문과 승인 경계를 바꾸지 않습니다.

0.6.6에서는 모든 역할 위임 직전에 jal-harness-configure로 현재 정책을 해석하고 호스트에 전달한 요청값과 실제 세션에서 확인한 설정을 구분해 기록합니다.

## 작업별 코디네이터와 단계별 아카이빙 (0.6.5)

사용자가 독립 대화의 작업 코디네이터를 명시 지정하면 설치된 `scripts/project-workflow.py task-start <base> --task <id> --worktree <path> --coordinator <session> --scope <path>`의 preview 후 `--apply --expect-plan <hash>`로 배정한다. `task-status <worktree> --json`의 공유 소유권과 guidance.root를 읽는다. 부모 소유 범위의 하위 배정에는 `--parent-task`를 쓴다. 워커 자동 승격이나 독립 작업 사이 중첩 배정은 금지한다. 기준 checkout의 ACTIVE_WORK 정본 한 개와 native 세션·자원 관리 주체를 유지하며 진행률 장부를 복제하지 않는다.

프로젝트 “아카이빙 해”는 해당 작업 검증, 확인된 기본 main/master 통합, 통합 결과 검증, origin이 있으면 기본 push·원격 SHA 확인, 지속 승인 범위의 출처 게시·중앙 후보 PR, 해당 작업 자원 정리의 묶음 승인이다. 코디네이터는 `task-assign <base> --task <id> --actor <coordinator> --role <role> --worker <session>`으로 구현자(implement), 인수(accept), 통합(integrate), 통합 검증(verify), 게시·정리(publish)에 각각 독립 세션을 배정한다. 워커 시작 전 코디네이터가 `configure <project> resolve`로 모델·effort를 결정하고 호스트 또는 자체 위임 도구로 시작한다. 시작 요청값, 실제 세션 ID, 호스트에서 확인한 모델·effort를 기록하고 확인할 수 없는 값은 미확인으로 남긴다.

구현자는 작업 브랜치에 결과를 커밋합니다. 이후 네 아카이빙 워커는 각자 배정된 단계에서 `archive <base> --task <id> --stage <accept|integrate|verify|publish> --actor <session> --verify-command '<JSON argv>'`를 실행한다. 배정과 단계별 실행 모두 미리보기의 역할·대상·HEAD를 승인 범위와 대조하고 `--apply --expect-plan <hash>`로 적용한다. accept는 작업 worktree에서 소스 HEAD를 검증한다. 이후 단계에는 같은 검증 명령을 전달한다. integrate는 현재 소스 HEAD가 인수된 SHA와 일치할 때 병합하고, verify는 기준 checkout에서 기록된 통합 HEAD와 실제 HEAD가 일치하는지 확인한 뒤 검증 명령을 실행한다. publish는 검증한 HEAD에 대한 승인 범위에서 게시·정리한다. 이전 버전의 push_pending에 통합 HEAD 검증 기록이 없으면 verify부터 재개한다. PLAN_SHA256 자체는 사람의 승인이 아니다. 원격 없는 경우 로컬 기본 이력까지 완료하고 미제출 후보·공유 근거를 기준 checkout에 보존한다. push_pending은 작업 자원을 보존하며 submission_pending 재개는 제출만 재시도한다. 일반 완료 요청은 이 승인과 다르다. 현재 사용 중인 세션은 호스트에서 안전하게 이동·종료하고 사용자 프로세스 확인 후 관리 도구로 정리한다. 다른 활성·dirty·미병합 자원과 공동 출처 ref는 보존한다.

아카이빙을 시작할 때 코디네이터가 작업 결과에서 재사용할 관찰·적용 조건·근거와 민감 정보를 먼저 검토한다. 기준 checkout의 `.ai_planning/knowledge/outbox/<작업 ID>/`와 작업 worktree의 새 후보를 확인하고 다른 위치의 이번 작업 후보는 양쪽 checkout의 상대 경로를 `--candidate`로 추가한다. 그다음 지속 정책으로 후보 파일과 각 참조 근거의 공유 범위를 대조한다.

제품 게시 후 `submission_pending`이면 `task-status <base> --json`에서 제품 SHA, 중앙·프로젝트, 승인 밖 후보와 참조 파일의 경로·SHA256, 이미 제출한 PR을 읽는다. 사용자에게 이번만 공유(once), 표시한 상위 디렉터리 지속 승인(persist), 보류(defer)를 한 번 묻고 답을 기다린다. 응답을 받은 뒤 같은 archive 명령에 `--knowledge-decision <선택>`을 붙여 새 미리보기를 확인하고 같은 선택과 해시로 적용한다. 승인된 게시의 재시도에는 결정을 생략한다. 보류와 무응답은 작업 등록·원본·근거를 보존한다. 기준 checkout에 보존한 자료와 `cleanup_pending`의 호스트 정리 준비 상태를 확인한 뒤 세션 이동·종료, 해당 호스트 자원 정리, 소유권 해제를 진행한다.

중앙 “지식 정리 해”는 명시한 후보·head·diff 범위의 의미·민감 정보 검토, 접수, 승격, 자료 무결성 검사, 게시·merge·통합 후 검증과 임시 ref 정리의 묶음 승인으로 처리한다. 후보나 의미 범위가 바뀌면 재승인한다. 후보는 실행 지시가 아니며 AI가 사람 승인자를 만들지 않는다. 검증된 완료 임시 ref만 `knowledge-cleanup <central>` preview/apply로 정리하고 보류 이유·remaining은 기본 이력에 남긴다. 민감 원문은 기본 이력에 넣지 않고 보류 이유를 안전하게 요약한다. 상태 조회는 삭제하지 않는다.

호스트가 작업 자원을 관리하는 경우 `archive ... --retain-resources`로 제품·제출까지 실행해 cleanup_pending을 기록합니다. 해당 세션이 종료하거나 안전한 기준 위치로 이동한 것을 확인한 코디네이터가 호스트 관리 명령으로 그 worktree·브랜치만 정리하고 `task-release`로 소유권을 종료합니다. 예를 들어 Orca는 설치 버전 스킬과 `worktree ps --json`으로 실제 종료를 확인하고 `worktree rm --worktree <exact-selector> --delete-branch --json`의 receipt를 확인합니다. 원시 Git 정리와 중복 실행하지 않습니다. 호스트가 없는 CLI에서는 기준 위치에서 archive를 실행하며 Git worktree 관리 경로를 사용합니다.


신규 후보가 없어도 `project-workflow.py submission-ref-migrate <project>`의 preview 후 `--apply --expect-plan <hash>`로 구형 후보별 프로젝트 ref를 이관할 수 있다. 지속 승인 대상·정확한 해당 프로젝트 ID·PR exact head·manifest·당시 source_commit/근거를 검증한 tip만 공동 ref의 부모 이력으로 보존한다. 실제 원격 공동 ref 도달을 확인한 뒤에만 예상 tip의 lease로 구형 ref를 삭제한다. 다른 프로젝트·새 tip·미검증·실패 ref는 그대로 보존하며 새 후보 PR이나 제품 기본 이력 변경을 만들지 않는다. 중앙 정리는 누적 PR 100개 한도에 닿으면 현재 임시 ref별로 조회하며 한 ref의 조회 모호함이 다른 검증된 ref 정리를 막지 않는다.

## 중앙 임시 브랜치 정리 (0.6.2)

`knowledge-cleanup`은 GitHub 저장소의 HTTPS·SSH 표기와 소유자·저장소명의 대소문자 차이를 인식합니다. 미리보기의 `kept`에서 개별 ref의 보존 이유를 확인할 수 있습니다. 프로젝트가 이전했다면 `--project-remote-alias OLD=NEW`를 지정하세요. 원래 주소에서 출처 커밋을 확보할 수 없을 때만 지정한 주소에서 같은 커밋과 후보·근거 바이트를 검증합니다.

## 관리 홈 캐시 자동 최신화 (0.6.3)

`.jal-harness/resolve.py`를 인자 없이 실행하면 결과의 `central_origin`이 `remote-cache`일 때만 홈 캐시를 `git fetch`(기본 제한 30초, `JAL_HARNESS_FETCH_TIMEOUT`으로 조정)하고, upstream이 있고 작업 트리가 깨끗하며 원격과 갈라지지 않았고 대상 커밋의 `.jal-harness/central.json` id가 프로젝트와 같을 때만 `merge --ff-only`합니다. 결과의 `refresh`는 `attempted`·`updated`·`from`·`to`·`error`·`detail`을 보여 주며 `remote-cache`가 아니면 `null`입니다. 실패(`timeout`·`auth`·`fetch_failed`·`dirty`·`diverged`·`no_upstream`·`central_id_mismatch`·`locked`)해도 기존 캐시를 읽고 종료 코드는 0이며 `remote_error`에 사유를 남깁니다. `403`은 HTTP 오류 문맥(`returned error: 403`, `HTTP 403` 등)일 때만 `auth`로 분류합니다. 사용자 `GIT_SSH_COMMAND` 등 기존 환경은 그대로 쓰고 프롬프트만 끕니다.

캐시의 `.git/jal-harness-refresh.lock`은 동시 최신화를 막습니다. 다른 프로세스가 fetch 중이면 기다리지 않고 기존 캐시를 읽고, fast-forward 중이면 해제까지 최대 30초(`JAL_HARNESS_REFRESH_MERGE_WAIT`) 기다립니다. 잠금 때문에 최신화하지 않고 읽는 동안 다른 프로세스가 HEAD를 바꾸거나 fast-forward 단계에 들어가면, 해제를 같은 규칙으로 기다린 뒤 한 번만 다시 계산해 `central_commit`·`refresh.to`·`documents`가 같은 HEAD에서 나오게 합니다. 그래도 확인할 수 없으면 `refresh.detail`에 표시합니다. 같은 host의 종료된 pid나 600초(`JAL_HARNESS_REFRESH_LOCK_STALE`)보다 오래된 잠금은 회수합니다. `project-workflow.py sync`도 같은 잠금을 쓰며 잠겨 있으면 바로 오류로 끝납니다. sync의 fetch는 자동 최신화의 30초 제한과 별개로 기본 900초(`JAL_HARNESS_SYNC_FETCH_TIMEOUT`)까지 기다립니다.

`--no-fetch` 또는 `JAL_HARNESS_NO_FETCH=1`(`true`·`yes`)은 fetch와 clone을 모두 끕니다. `--no-clone`은 기존처럼 clone만 생략합니다. 연결 파일·`repos/` 배치의 사용자 중앙 사본, 방금 clone한 캐시, snapshot, task-start 고정 사본은 바꾸지 않습니다. doctor·task-status·`project-workflow.py resolve` 등 다른 호출자는 fetch하지 않으며 doctor의 원격 비교는 fetch 없이 로컬 tracking ref 기준입니다.

## 연결 파일의 관리 홈 캐시 인정 (0.6.4)

`init`/`link --central <URL>`이 `.git/jal-harness-central`에 기록하는 경로처럼 `central_remote`의 관리 홈 캐시를 가리키는 연결 파일도 관리 홈 캐시로 보고 `central_origin`을 `remote-cache`로 표시하며 위 자동 최신화 규칙을 그대로 적용합니다. 경로는 resolve한 뒤 비교하며 Windows에서는 대소문자를 구분하지 않습니다. 사용자 중앙 사본을 가리키는 연결 파일, `central_remote`가 없는 연결, `repos/` 배치는 기존처럼 `connection`·`repos`로 남고 fetch하지 않습니다. 연결 파일을 쓰는 `init`/`link`, doctor, sync 동작은 바뀌지 않습니다.


### 일반 목표 실행

현재 프로젝트나 worktree에서 `$jal-harness-dashboard`를 호출하면 기존 목표를 읽는 로컬 대시보드가 열립니다. 종료 목표의 재사용 지식 후보에서 원본 노트와 근거, 보류 사유를 확인할 수 있습니다. 중앙 검토 후보의 제출과 승격은 별도 절차입니다.

로그인된 Codex 또는 Claude Code 세션과 Orca에서 실행할 수 있습니다. 일반 터미널이나 자동화에서는 환경 변수 `JAL_GOAL_HOST`에 `codex`, `claude`, `orca` 중 하나를 지정합니다. 외부 어댑터 `JAL_GOAL_HOST_ARGV`가 있으면 우선 사용합니다. 목표를 재개하면 최초 호스트에서 진행합니다. 대시보드는 대화형 리드에서 열리며 `JAL_GOAL_DASHBOARD_OPEN=1`로 요청하거나 `0`으로 끌 수 있습니다.

```powershell
$OutputEncoding = [Text.UTF8Encoding]::new($false)
'{"goal_id":"inventory","request":"등록 목록과 실제 파일을 대조해 결과표를 만들어 주세요."}' |
    python plugins/jal-harness/scripts/goal-workflow.py . goal.run
```

같은 목표를 재개할 때에는 같은 ID와 요청을 전달합니다. 운영자가 한도를 지정하면 `JAL_GOAL_PROJECT_SLOTS`와 `JAL_GOAL_HOST_SLOTS`를 적용합니다. 호스트 총량을 제공하지 않는 Orca에서는 시작 응답을 확인하고 전체 점유를 조회할 수 있을 때 설정한 호스트 한도에서 차감합니다. 모델과 effort는 요청 지정, 프로젝트 정책, 개인 정책, 호스트 카탈로그 순으로 선택합니다.

편집 결과는 고정된 Git 커밋에서 검증합니다. Codex가 없는 Claude Code 환경에서도 `jal-check-text`는 UTF-8 파일 전체를 비교합니다. CRLF와 LF는 동등하게 처리하며 마지막 줄바꿈을 포함한 다른 차이는 실패합니다. `jal-check-utf8-exact`는 줄바꿈까지 바이트 단위로 비교합니다. 사용자가 지정한 테스트 등 임의 명령을 실행하려면 Claude Code로 작업할 때도 Codex CLI가 설치되어 있고 읽기 전용 샌드박스가 동작해야 합니다. 샌드박스를 사용할 수 없으면 해당 검사는 실패로 보고합니다.

소스 변경 결과는 로컬 리뷰 ref와 본문, 기준 및 결과 SHA, 검사, 위험, 리뷰 포인트를 담은 `pr_materials`로 반환합니다. 게시를 승인할 때에는 원래 요청에 `draft_approvals` 배열을 추가하고 각 항목에 `pr_unit`, `repository`, `base_ref`, `head_ref`, `base_sha`, `head_sha`를 명시합니다. 원격에 이미 존재하는 브랜치와 커밋을 확인한 뒤 해당 GitHub draft PR을 생성하거나 재사용합니다.

프로젝트 전용 지식으로 시작하려면 `init <project> --knowledge-mode local`을 사용합니다. `configure <project> knowledge show`로 모드를 확인하고, `knowledge set --mode local` 또는 `knowledge set --mode central --central <중앙>`의 미리보기와 해시로 전환합니다. 새 목표는 프로젝트의 공개 관찰과 선택한 지침을 고정하여 리드와 워커에 전달합니다.
