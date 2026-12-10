---
type: "Host Adapter"
title: "Orca 어댑터"
description: "orca 호스트 생성·역할 실행·질문·종료와 지원 한계"
applies_when: "Orca에서 작업공간·역할 에이전트 실행을 선택·조정할 때"
read_before: "Orca 작업공간 생성·역할 실행·종료 결정 전"
status: "stable"
---

# Orca 어댑터

근거: PRD의 Orca 1.4.235 사용자 관찰과 후보 명령. 이번 Codex 구현에서는 Orca CLI를 사용하지 않았으며 아래 수명주기는 미실증이다. 실제 적용 시 설치 버전의 공식 CLI·orchestration 스킬을 읽어 지원과 권한을 확인한다. 사용자 금지 환경에서는 호출하지 않는다.

각 역할 실행 직전에 [공통 위임 절차](../agent-collaboration.md)를 적용한다. 설치된 Orca가 지원하면 `configure <project> delegate --complexity <tier> --host-argv <JSON 배열> --json`에 현재 대상의 목록 객체를 입력하고 승인된 `orchestration worker-start` 인자 배열을 넘긴다. 엔진이 정책을 resolve하고 모델·effort를 전달한다. 다른 CLI 계약은 먼저 resolve한 뒤 설치 버전이 지원하는 생성 인자로 전달한다. 영수증에서 실행 ID와 관측 설정을 확인한다.

| 단계 | 후보와 검증할 조건 |
|---|---|
| 생성 | `orca worktree create --repo id:<repoId> --name <작업명> --parent-worktree active --setup <run 또는 skip> --json`, agent 옵션 없이 생성; base ref·부모·setup 성공 및 에이전트 미실행 확인 필요 |
| 첫 역할 | 지시서·exclude·ACTIVE_WORK 준비 후 위 절차로 배정 worktree에서 워커 실행; 실제 프롬프트·사이드바 표시 확인 필요 |
| 다음 역할 | 테스터 종료 확인 후 위 절차를 다시 적용해 같은 path에 별도 워커 실행; 독립 세션·같은 공간 확인 필요 |
| 질문·완료 | orchestration 사용 시 ask·check·worker_done 계약 확인; 기존 worktree의 다음 worker 연결 가능 여부 미확인. 미지원이면 질문·재개 정보 반환 후 종료·재실행 |
| 검사 | `orca terminal create --worktree path:<절대경로> --command <검사명령> --json`과 terminal read의 결과·코드 위치 확인 필요 |
| 사용자 개입 | 사용자가 워크스페이스·역할 탭 선택; 브라우저·Design Mode의 작업 환경 연결은 직접 확인 필요 |

worktree ps·terminal read만으로 종료가 확정되는지 공식 상태 계약으로 확인한다. active/current는 호출 위치에 의존하므로 자식은 path 또는 id로 지정한다. repo base-ref 설정이 필요하면 기존 사용자 설정과 다른 작업 영향을 확인해 조율한다. 각 자원은 하나의 관리 주체로만 추적한다. CLI 등록·실험 기능을 임의 활성화하지 않고 사용자 설정의 에이전트 권한을 따른다. 가시성과 개입은 관찰 사례가 있으나 setup 실패·역할 교체·질문·중복 실행 방지 전체의 보장은 아니다.

## 0.6.0 정상 진입점 연결

사용자의 명시적 작업 코디네이터 지정 후 호스트가 독립 worktree를 준비하고 공용 task-start preview/apply로 범위와 지침을 고정한다. task-status의 guidance.root를 지시서 본문 경로로 전달한다. 테스터 종료 확인 후 별도 구현자를 배정하며 부모 범위의 하위 worktree는 --parent-task로 배정한다. 워커는 자동 승격하지 않는다.

신규 작업의 “아카이빙 해”는 workflow.md의 최종 확인을 준비한다. 등록된 대화의 사용자 응답을 호스트에서 확인한 뒤 archive preview/apply에 실제 검증 JSON argv를 넘긴다. 호스트가 사용자 이벤트 출처를 확인할 수 없으면 확인 대기로 남긴다. 사용 중인 작업 위치는 호스트에서 먼저 기준 checkout으로 옮기고 해당 세션 종료·사용자 프로세스 부재를 확인한다. 호스트가 자원을 관리하면 해당 관리 API의 정리 receipt를 사용하고 Git CLI와 이중 관리하지 않는다. 이동·종료·정리를 확인할 기능이 없으면 해당 자원을 보존하고 재개 책임을 보고한다. 승인한 기본 ref 반영·재검증·origin push 확인과 범위 내 후보 PR은 같은 승인으로 재개하며 실패는 push_pending/submission_pending으로 구분한다. 실제 호스트 동작 증거는 문서·Git fixture 통과와 구분한다.

중앙 “지식 정리 해”는 승인된 의미 검토·접수·승격·knowledge-check·merge·검증 후 knowledge-cleanup preview/apply로 끝낸다. 열린 PR·새 tip·다른 소유 ref와 작업은 보존한다.

제품 push 후 지식 결정 대기(종료 코드 2)에서는 workflow.md의 질문을 대화에 표시하고 사용자 선택까지 해당 세션·등록·worktree를 보존한다. 같은 작업의 선택별 미리보기·적용 후 기준 checkout의 자료와 호스트 정리 준비 상태를 확인한다. 호스트 관리 자원에서는 archive에 `--retain-resources`를 함께 넘겨 cleanup_pending을 유지한다. 코디네이터가 안전한 이동·종료와 사용자 프로세스 확인 후 호스트 관리 API로 해당 자원을 정리하고 task-release preview/apply로 소유권을 종료한다. CLI 정리와 이중 실행하지 않는다.

Orca 예시: 공식 설치 버전 스킬 확인 → `orca worktree ps --json`에서 해당 세션 종료 확인 → 기준 위치에서 `orca worktree rm --worktree <exact-selector> --delete-branch --json` → receipt·실제 경로·브랜치·다른 작업 보존 확인 → task-release. worker_done은 종료 보고이며 실제 exited/released 확인은 호스트 계약으로 구분한다.

## 일반 목표 실행

일반 작업 요청은 코디네이터가 원문과 재시작용 goal_id를 UTF-8 JSON 표준 입력으로 전달해 설치된 `python goal-workflow.py <checkout> goal.run`에서 실행한다. 같은 요청의 재개에는 같은 식별자를 사용한다.
