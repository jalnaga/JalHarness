# 최종 승인 호스트 연결

호스트 운영자가 저장소 로컬 Git 설정 `jalharness.approvalHost`에 신뢰하는 호스트 실행기의 JSON argv를 등록한다. 실행 파일에는 절대 경로를 사용하고 Windows에서는 `.exe`를 지정한다. 실행기는 등록된 사용자 대화와 실제 호스트 이벤트를 직접 조회할 권한이 있어야 한다. 실행기는 요청을 UTF-8 JSON 표준 입력으로 읽고 관측을 UTF-8 JSON 표준 출력으로 반환한다. 사용자 이벤트 확인 기능이 없는 호스트는 빈 객체를 반환한다.

- `final_approval` 요청의 `request_id`를 멱등 키로 사용한다. `session`의 사용자에게 `scope`, `selection`과 확인 ID를 표시한다. 해당 사용자의 실제 응답이 확인되면 `source: "human"`, `session`, `request_id`, `scope_sha256`, `selection`, `decision` (`approve`, `defer`, `reject`), `event_id`와 응답 원문 `text`를 반환한다. 메시지의 사용자 표시만 제공하는 대화 내역, 전달된 요약, 입력 파일이나 명령행의 텍스트로 이벤트를 만들지 않는다.
- `lead_execution`에서는 `execution_session`과 등록된 `lead`, `generation`, `request_id`를 호스트 실행 기록에서 대조한다. 확인되면 `status: "confirmed"`와 실제 `session`, `generation`, `request_id`를 반환한다.
- `lead_transfer`에서는 등록된 `lead`의 기존 세션부터 재개 가능 여부를 확인한다. 종료·편집 중단·재개 불가와 `successor`의 실제 인계가 확인되면 `status: "confirmed"`, `lead`, `generation`, `prior_session: "exited"`, `resumable: false`, `editing_stopped: true`, `successor`, `worktree`, `event_id`를 반환한다.
- `cleanup_observe`에서는 표시된 `cleanup` 자원의 활성 세션과 프로세스 점유를 확인한다. CLI가 이전 정리 시도에서 작업 경로를 이동했다면 현재 Git 기록을 `current_worktree`로 전달한다. 모든 자원이 비어 있으면 `status: "confirmed"`, `request_id`, 원래 `cleanup`, `idle: true`를 반환한다. 확인이 없거나 호스트 도구에 정리를 맡긴 경우 CLI가 자료 보존을 마치고 `cleanup_pending`을 남긴다.
- `uat_observe`는 `session`, `goal_id`, `criterion_id`, `run_id`, `source_sha`, `outcome`, 선택적 `event_id`를 받는다. 확인한 `source: "human"`, `session`, `goal_id`, `criterion_id`, `source_sha`, `outcome`, `event_id`를 반환한다.

Windows Orca의 Codex 대화에는 `scripts/orca-codex-approval.py`를 사용할 수 있다. 프로젝트 로컬 Git 값에 절대 Python 실행 파일, 이 스크립트의 절대 경로, 절대 Orca 실행 파일 순서로 배열을 등록한다. 호스트는 디스크의 Orca 데스크톱 영수증과 Codex 원본 메시지의 세션·턴·본문을 대조한다. 호스트 스키마가 달라지면 승인 기록 없이 진단을 반환한다.

코디네이터는 검토 화면과 함께 Orca 대화에 실제 사용자 응답 문구 `JalHarness final <request_id> <scope_sha256> approve`를 제시한다. 보류 또는 거절은 끝 단어를 `defer` 또는 `reject`로 바꾼다. 수동 검사에는 해당 검사 요청 대화에서 `JalHarness uat <run_id> <source_sha> passed` 또는 `failed`를 사용한다. `check.report`에 실행 ID, 판정, 근거 경로를 보내면 호스트의 이벤트 ID와 함께 보존한다.

Windows Orca 호스트는 승인된 단일 로컬 worktree의 Git 경로·브랜치·HEAD와 Orca 작업공간을 대조한다. 같은 Orca 런타임에서 해당 작업공간에 에이전트와 터미널이 없고 Windows 파일·디렉터리의 점유가 확인되지 않을 때 정리를 진행한다. 위치나 점유를 확인할 수 없거나 보조 자원이 포함된 범위는 `cleanup_pending`에서 기존 호스트 절차를 사용한다. [Windows 파일 공유 규칙](https://learn.microsoft.com/en-us/windows/win32/fileio/creating-and-opening-files)

보호 브랜치에는 기존 제품 PR을 사용한다. 제품 PR 호스트는 기존 PR의 `final_observe`와 `final_merge`를 지원할 수 있다. 관측은 정확한 저장소·번호·base/head SHA의 리뷰·필수 CI·병합 가능 여부를 `required_reviews_satisfied`, `required_checks_satisfied`, `mergeable`로 반환한다. `atomic_pair: true`는 호스트가 쓰기 시점에도 동일한 base/head SHA 및 필수 리뷰와 검사를 보장하는 경우에만 반환한다. `final_merge`는 해당 조건을 적용한 실제 병합 결과를 반환한다. 호스트가 이 조건을 증명할 수 없으면 작업과 PR을 대기 상태로 보존한다.
