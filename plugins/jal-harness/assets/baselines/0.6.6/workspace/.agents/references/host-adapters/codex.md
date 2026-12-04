---
type: "Host Adapter"
title: "Codex 어댑터"
description: "codex 호스트 생성·역할 실행·질문·종료와 지원 한계"
applies_when: "Codex에서 작업공간·역할 에이전트 실행을 선택·조정할 때"
read_before: "Codex 작업공간 생성·역할 실행·종료 결정 전"
status: "stable"
---

# Codex 어댑터

Codex 앱의 관리 worktree와 Codex CLI는 구분한다. 이번 작업의 Codex 앱 환경에서는 관리 worktree 생성 후 지시서 작성, 별도 테스터 실행·테스트 커밋·종료 반환, 같은 worktree의 별도 구현자 배정이 관찰되었다. CLI 단독의 동일한 작업공간 가시성·사용자 개입, 실패·재개 전체 수명주기는 미실증이다. 현재 세션에 공개된 도구 스키마와 설치 버전 공식 문서로 기능을 확인한다.

관리 worktree 도구가 있으면 코디네이터가 그것을 사용하며 같은 자원을 다른 관리자로 중복 관리하지 않는다. CLI 단독에 해당 기능이 없으면 코디네이터가 `git worktree add <절대경로> -b <브랜치> <base-ref>`로 준비한다. 명령 전 실제 도움말·기준 저장소·기존 자원을 확인한다. setup·exclude·지시서·공용 안내가 준비된 뒤에만 에이전트를 실행한다.

각 역할의 [공통 위임 절차](../agent-collaboration.md)에서 configure resolve가 성공하면 요청한 모델·effort를 현재 spawn_agent 스키마의 model·reasoning_effort 등 지원 필드에 대응시킨다. 조합 또는 호출 모드가 지정값을 지원하지 않으면 시작 전에 중단한다. 세션 ID와 호스트에서 관측한 설정을 기록한다. 현재 제공된 collaboration spawn_agent는 task_name·message 등을 받아 별도 에이전트를 실행하며 전용 cwd 인자가 없는 환경에서는 메시지에 절대 경로·브랜치·지시서를 명시하고 워커가 첫 편집 전에 실제 위치를 확인한다. 부모와 같은 cwd를 공유할 수 있으므로 명령마다 작업 경로를 지정한다. 지원되지 않는 cwd 플래그나 권한 우회를 만들어 쓰지 않는다. 테스터의 결과와 공식 완료 상태를 확인한 다음 별도 구현자를 생성한다. 이 흐름이 항상 호스트 사이드바의 독립 워크스페이스로 표시된다고 주장하지 않는다.

send_message·결과 반환·상태 조회가 제공되면 자율형 질문·완료 추적에 사용한다. 직접 질문 채널이 없으면 질문·변경·재개 정보를 반환하고 종료한 뒤 코디네이터가 답변을 넣어 재실행한다. 상태가 불명확한 에이전트는 다시 띄우지 않는다. 개입형 직접 대화가 지원되지 않으면 사용자가 작업 폴더에서 `codex` 별도 세션을 열고 지시서를 가리키도록 요청한다. 서브 에이전트 스레드 표시를 사용자 직접 개입과 동일시하지 않는다.

코디네이터는 작업 경로를 지정한 셸로 테스트와 보호 변경을 검사한다. 사용자 설정과 sandbox·approval 정책을 상속·준수하며 권한을 임의 확대하지 않는다. 별도 세션은 공식 완료 정보 또는 사용자 확인·결과 전달을 확보해야 후속 역할을 실행한다. 문서·fixture 검증과 실제 에이전트 준수 실험은 별도 보고한다.

## 0.6.0 정상 진입점 연결

사용자의 명시적 작업 코디네이터 지정 후 호스트가 독립 worktree를 준비하고 공용 task-start preview/apply로 범위와 지침을 고정한다. task-status의 guidance.root를 지시서 본문 경로로 전달한다. 테스터 종료 확인 후 별도 구현자를 배정하며 부모 범위의 하위 worktree는 --parent-task로 배정한다. 워커는 자동 승격하지 않는다.

“아카이빙 해” 요청은 workflow.md의 묶음 승인 범위를 대조하고 archive preview/apply에 실제 검증 JSON argv를 넘긴다. 사용 중인 작업 위치는 호스트에서 먼저 기준 checkout으로 옮기고 해당 세션 종료·사용자 프로세스 부재를 확인한다. 호스트가 자원을 관리하면 해당 관리 API의 정리 receipt를 사용하고 Git CLI와 이중 관리하지 않는다. 이동·종료·정리를 확인할 기능이 없으면 해당 자원을 보존하고 재개 책임을 보고한다. 기본 main/master 통합·재검증·origin push 확인과 지속 정책 범위 후보 PR은 같은 승인 안에서 수행하며 실패는 push_pending/submission_pending으로 구분한다. 실제 호스트 동작 증거는 문서·Git fixture 통과와 구분한다.

중앙 “지식 정리 해”는 승인된 의미 검토·접수·승격·knowledge-check·merge·검증 후 knowledge-cleanup preview/apply로 끝낸다. 열린 PR·새 tip·다른 소유 ref와 작업은 보존한다.

제품 push 후 지식 결정 대기(종료 코드 2)에서는 workflow.md의 질문을 대화에 표시하고 사용자 선택까지 해당 세션·등록·worktree를 보존한다. 같은 작업의 선택별 미리보기·적용 후 기준 checkout의 자료와 호스트 정리 준비 상태를 확인한다. 호스트 관리 자원에서는 archive에 `--retain-resources`를 함께 넘겨 cleanup_pending을 유지한다. 코디네이터가 안전한 이동·종료와 사용자 프로세스 확인 후 호스트 관리 API로 해당 자원을 정리하고 task-release preview/apply로 소유권을 종료한다. CLI 정리와 이중 실행하지 않는다.
