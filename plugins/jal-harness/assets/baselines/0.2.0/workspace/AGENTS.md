# JalHarness Central Instructions

## 역할과 경계

- 이 저장소는 소속 프로젝트의 공통 지침과 도메인 지식을 관리하는 중앙 저장소다. 사용자 요청과 더 가까운 프로젝트 `AGENTS.md`가 우선한다.
- 프로젝트의 기준 checkout은 보통 `repos/`에 있지만 다른 위치도 허용한다. 각 프로젝트의 Git 이력, 작업 기록과 개발 worktree는 독립적이다.
- 소속 프로젝트는 `.jal-harness/projects.json`에 등록한다. 프로젝트별 지침 적용 조건과 근거는 `.agents/references/reference-map.json`에서 찾는다.
- 공통 개발 지침은 `.agents/references/project-guidance.md`에 둔다. 프로젝트 에이전트는 중앙에 접근할 수 있으면 작업 시작 시 이 파일과 관련 도메인 자료를 읽고 중앙 커밋을 기록한다.

## 중앙 지식 관리

- 프로젝트의 완료 작업에서 재사용할 수 있는 사실만 근거와 적용 조건을 붙여 중앙 inbox 후보로 가져온다. 개인정보·비밀·프로젝트 내부 정보를 먼저 확인한다.
- 중앙 에이전트가 후보의 중복·충돌·범위를 검토한다. 공통 규칙은 이 파일 또는 공통 레퍼런스에, 도메인 지식은 해당 문서에 반영하고 reference map을 갱신한다.
- 프로젝트에만 유효한 지식은 프로젝트에 남긴다. 오래된 후보를 자동 승격하지 않는다. 중앙 변경은 중앙의 PRD·tasklist와 Git 이력에 기록한다.
- 상세 절차는 `.agents/references/knowledge-system.md`를 읽는다.

## 작업 기록과 개발 위치

- 중앙 지침·등록부·지식 변경은 이 저장소의 `.ai_planning/active/{project}/{task-slug}/`에 PRD와 tasklist를 남긴다. 프로젝트 개발 기록은 해당 프로젝트 저장소에 둔다.
- 작업 시작 전 Git 상태와 기존 active 기록을 확인한다. PRD와 tasklist를 함께 승인받고 승인된 범위에서 진행한다.
- 프로젝트에서 동시 작업하거나 변경을 격리할 때 그 프로젝트 저장소의 작업별 worktree를 사용한다. 중앙의 모든 기록·지식 작업에 worktree를 강제하지 않는다. 병렬 중앙 변경에는 필요에 따라 중앙 worktree를 쓴다.
- 기준 checkout, 다른 작업의 변경, 사용자 프로세스와 파일을 보존한다. 원격 push·게시·배포는 별도 승인 범위에서만 한다.
- 완료 시 검증·커밋·교훈을 PRD에 기록해 archive로 이동한다. 만든 보조 worktree와 브랜치는 청결 및 기준 브랜치 통합을 확인한 후 정리한다.
- 상세 계획·재개·검증 절차는 `.agents/references/workflow.md`를 읽는다.

## 대화와 코드

- 사용자에게 한국어 존댓말로 설명·질문·보고한다.
- 새 주석과 docstring은 한국어로 작성한다. 외부 API와 표준 계약은 기존 형식을 따른다.
- 코드와 문서에서 확인할 수 있는 사실은 먼저 직접 확인한다.
