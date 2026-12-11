---
type: "Host Adapter"
title: "Claude Code 단독 어댑터"
description: "claude-code 호스트 생성·역할 실행·질문·종료와 지원 한계"
applies_when: "Claude Code에서 작업공간·역할 에이전트 실행을 선택·조정할 때"
read_before: "Claude Code 작업공간 생성·역할 실행·종료 결정 전"
status: "stable"
---

# Claude Code 단독 어댑터

근거: [Agent teams 공식 문서](https://code.claude.com/docs/en/agent-teams). Agent teams는 실험 기능이며 기본 활성화를 가정하지 않는다. 팀원은 별도 전체 세션이고 메시지·공유 작업 목록과 직접 대화를 제공한다. 이번 작업에서는 Claude 실행을 실증하지 않았다.

코디네이터가 Git으로 worktree를 만들고 setup·지시서·exclude·공용 안내를 준비한다. 작업공간 생성과 agent 시작이 결합된 isolation 방식은 지시서 준비 전 작업하지 않는 대기를 실증하기 전에는 사용하지 않는다. 팀원을 특정 worktree에서 시작하는 방법과 실제 cwd·프로젝트 지침 적용은 설치 버전 문서와 임시 환경에서 확인해야 한다.

각 팀원·Agent·수동 세션 시작 직전에 [공통 위임 절차](../agent-collaboration.md)의 configure resolve를 실행한다. 요청값을 현재 팀·Agent 인자 또는 실제 CLI 옵션에 대응시키고 지정값을 지원하지 않으면 중단한다. 실행한 세션 ID와 호스트에서 관측한 설정을 기록한다. 팀 기능이 지원되면 코디네이터가 테스터 팀원을 실행하고 메시지와 공식 종료 확인 후 같은 위치에 별도 구현자를 시작한다. 팀원이 중간 코디네이터나 추가 팀원을 생성하지 않도록 배정한다. 팀이 없고 필요한 별도 세션 생성 도구도 없으면 사용자가 작업 폴더에서 `claude`를 실행하고 지시서를 첫 메시지로 전달하는 반자동 흐름을 사용한다.

팀 질문은 리드에게 전달하고 개입형은 사용자와 직접 대화한다. named subagent 메시지 등 지원은 버전별로 달라질 수 있으므로 서브 에이전트가 항상 질문할 수 없다고 단정하지 않는다. 직접 채널이 없는 방식은 질문·현재 변경·재개 정보 반환 후 종료하고 답변을 포함해 재실행한다. 개입형은 사용자 직접 대화를 지원하는 팀원 또는 별도 세션을 사용한다.

코디네이터가 작업 경로의 셸에서 테스트를 실행한다. 팀의 작업 표시만으로 프로세스 종료를 추정하지 않고 세션 식별자·완료 계약을 확인한다. 팀 재개·종료 제한과 권한은 설치 버전 정책을 따른다. 서브 에이전트만 가능한 경우 작업공간 가시성·개입의 한계를 명시하고 전체 팀 수명주기를 실증했다고 주장하지 않는다.

## 0.6.0 정상 진입점 연결

사용자의 명시적 작업 코디네이터 지정 후 호스트가 독립 worktree를 준비하고 공용 task-start preview/apply로 범위와 지침을 고정한다. task-status의 guidance.root를 지시서 본문 경로로 전달한다. 테스터 종료 확인 후 별도 구현자를 배정하며 부모 범위의 하위 worktree는 --parent-task로 배정한다. 워커는 자동 승격하지 않는다.

신규 작업의 “아카이빙 해”는 workflow.md의 최종 확인을 준비한다. 등록된 대화의 사용자 응답을 호스트에서 확인한 뒤 archive preview/apply에 실제 검증 JSON argv를 넘긴다. 호스트가 사용자 이벤트 출처를 확인할 수 없으면 확인 대기로 남긴다. 사용 중인 작업 위치는 호스트에서 먼저 기준 checkout으로 옮기고 해당 세션 종료·사용자 프로세스 부재를 확인한다. 호스트가 자원을 관리하면 해당 관리 API의 정리 receipt를 사용하고 Git CLI와 이중 관리하지 않는다. 이동·종료·정리를 확인할 기능이 없으면 해당 자원을 보존하고 재개 책임을 보고한다. 승인한 기본 ref 반영·재검증·origin push 확인과 범위 내 후보 PR은 같은 승인으로 재개하며 실패는 push_pending/submission_pending으로 구분한다. 실제 호스트 동작 증거는 문서·Git fixture 통과와 구분한다.

중앙 “지식 정리 해”는 승인된 의미 검토·접수·승격·knowledge-check·merge·검증 후 knowledge-cleanup preview/apply로 끝낸다. 열린 PR·새 tip·다른 소유 ref와 작업은 보존한다.

제품 push 후 지식 결정 대기(종료 코드 2)에서는 workflow.md의 질문을 대화에 표시하고 사용자 선택까지 해당 세션·등록·worktree를 보존한다. 같은 작업의 선택별 미리보기·적용 후 기준 checkout의 자료와 호스트 정리 준비 상태를 확인한다. 호스트 관리 자원에서는 archive에 `--retain-resources`를 함께 넘겨 cleanup_pending을 유지한다. 코디네이터가 안전한 이동·종료와 사용자 프로세스 확인 후 호스트 관리 API로 해당 자원을 정리하고 task-release preview/apply로 소유권을 종료한다. CLI 정리와 이중 실행하지 않는다.
