---
type: "Host Adapter"
title: "VS Code Agent Sessions 어댑터"
description: "vscode 호스트 생성·역할 실행·질문·종료와 지원 한계"
applies_when: "VS Code에서 작업공간·역할 에이전트 실행을 선택·조정할 때"
read_before: "VS Code 작업공간 생성·역할 실행·종료 결정 전"
status: "stable"
---

# VS Code Agent Sessions 어댑터

근거: [세션 관리](https://code.visualstudio.com/docs/agents/run/sessions/manage-sessions), [에이전트 하네스](https://code.visualstudio.com/docs/agents/run/agent-harnesses). 문서 기반이며 이번 작업에서는 직접 실행하지 않았다. 설치 버전과 선택 하네스별 기능·승인 정책을 확인하며 모든 세션을 Bypass Approvals라고 일반화하지 않는다.

수동 세션을 포함해 각 역할 시작 직전에 [공통 위임 절차](../agent-collaboration.md)의 configure resolve를 실행한다. 선택한 하네스의 시작 UI에서 요청 모델·effort를 적용할 수 있는지 확인하고 지정값을 표현할 수 없으면 시작을 보류한다. 시작 후 세션 ID와 실제 표시값을 기록하고 표시되지 않은 값은 미확인으로 남긴다. 코디네이터가 지원되는 Git 기능으로 전용 worktree를 먼저 만들고 환경·지시서·exclude·공용 안내를 준비한 뒤 사용자가 해당 폴더에서 테스터 세션을 연다. New Worktree UI가 생성과 시작을 결합하면 준비 전 작업하지 않는 대기 방식을 실증하기 전에는 사용하지 않는다. 코디네이터의 프로그램적 세션 생성 기능은 미실증이므로 사용자 실행이 필요한 반자동 흐름으로 안내한다.

테스터의 종료·결과를 세션 목록의 공식 상태와 사용자 확인으로 확보하고 같은 폴더의 별도 구현자 세션을 연다. 새 세션이 실제 같은 worktree와 프로젝트 AGENTS.md·CLAUDE.md 시작 분기를 적용하는지는 확인이 필요하다. 세션의 입력 요청은 사용자가 확인하며 직접 코디네이터 채널이 없으면 질문·재개 정보 반환·종료·답변 후 재실행한다. 개입형은 그 세션에서 사용자에게 직접 질문한다.

코디네이터는 작업 절대 경로의 터미널에서 검사한다. 결과는 세션 응답·커밋과 사용자 전달로 확인하고 별도 상태 장부를 만들지 않는다. 세션 선택·대화로 가시성과 개입을 제공할 수 있으나 이번 환경에서는 미실증이다. ignore 파일을 자동 복사한다고 가정하지 않고 필요한 setup 자료만 프로젝트 정책에 맞게 준비한다. 세션·하네스 권한을 사용자 승인 없이 확대하지 않는다.

## 0.6.0 정상 진입점 연결

사용자의 명시적 작업 코디네이터 지정 후 호스트가 독립 worktree를 준비하고 공용 task-start preview/apply로 범위와 지침을 고정한다. task-status의 guidance.root를 지시서 본문 경로로 전달한다. 테스터 종료 확인 후 별도 구현자를 배정하며 부모 범위의 하위 worktree는 --parent-task로 배정한다. 워커는 자동 승격하지 않는다.

신규 작업의 “아카이빙 해”는 workflow.md의 최종 확인을 준비한다. 등록된 대화의 사용자 응답을 호스트에서 확인한 뒤 archive preview/apply에 실제 검증 JSON argv를 넘긴다. 호스트가 사용자 이벤트 출처를 확인할 수 없으면 확인 대기로 남긴다. 사용 중인 작업 위치는 호스트에서 먼저 기준 checkout으로 옮기고 해당 세션 종료·사용자 프로세스 부재를 확인한다. 호스트가 자원을 관리하면 해당 관리 API의 정리 receipt를 사용하고 Git CLI와 이중 관리하지 않는다. 이동·종료·정리를 확인할 기능이 없으면 해당 자원을 보존하고 재개 책임을 보고한다. 승인한 기본 ref 반영·재검증·origin push 확인과 범위 내 후보 PR은 같은 승인으로 재개하며 실패는 push_pending/submission_pending으로 구분한다. 실제 호스트 동작 증거는 문서·Git fixture 통과와 구분한다.

중앙 “지식 정리 해”는 승인된 의미 검토·접수·승격·knowledge-check·merge·검증 후 knowledge-cleanup preview/apply로 끝낸다. 열린 PR·새 tip·다른 소유 ref와 작업은 보존한다.

제품 push 후 지식 결정 대기(종료 코드 2)에서는 workflow.md의 질문을 대화에 표시하고 사용자 선택까지 해당 세션·등록·worktree를 보존한다. 같은 작업의 선택별 미리보기·적용 후 기준 checkout의 자료와 호스트 정리 준비 상태를 확인한다. 호스트 관리 자원에서는 archive에 `--retain-resources`를 함께 넘겨 cleanup_pending을 유지한다. 코디네이터가 안전한 이동·종료와 사용자 프로세스 확인 후 호스트 관리 API로 해당 자원을 정리하고 task-release preview/apply로 소유권을 종료한다. CLI 정리와 이중 실행하지 않는다.
