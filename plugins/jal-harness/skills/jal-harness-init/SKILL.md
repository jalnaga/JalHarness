---
name: jal-harness-init
description: Create a new independent JalHarness project repository with local knowledge or a remote central connection. Use only when the user asks to initialize a new project, not to attach an existing clone.
---

# JalHarness Init

프로젝트 전용(local)과 중앙 연결(central) 중 사용할 모드를 확인한다. local은 `python3 <plugin-root>/scripts/project-workflow.py init <project-path> --knowledge-mode local`을 미리 보고 같은 인자와 승인된 해시로 적용한다. 중앙 연결은 다음 절차를 따른다.

1. 이 파일의 두 단계 상위에서 플러그인 루트를 찾고 새 프로젝트 경로와 중앙 원격 URL을 확인한다. 새 프로젝트 자체의 원격은 필요하지 않다. 로컬 중앙 경로·origin·`repos/` 배치만 주어졌다면 중앙 원격 URL 입력 방법을 안내한다.
2. `python3 <plugin-root>/scripts/project-workflow.py init <project-path> --central <remote-url> [--id <project-id>] [--domain <domain>]`으로 미리 본다. 지정한 중앙 사본을 사용하려면 `--central <central-path> --central-remote <remote-url>`을 쓴다. 기존 프로젝트 디렉터리는 덮어쓰지 않는다.
3. 중앙 ID, 목적지, 변경 파일·바이트 해시, 선택 지침 snapshot과 `PLAN_SHA256`을 검토한다. snapshot에는 공통 지침과 선택 도메인 index를 담고 도메인 본문은 제외한다. 원격 조회는 종료 시 정리되는 임시 clone을 사용하며 승인 전 프로젝트·중앙 사본·홈 캐시를 바꾸지 않는다. 지정 사본과 원격 중앙 ID가 다르면 중단한다.
4. 승인된 범위에서 같은 명령에 `--apply --expect-plan <PLAN_SHA256>`을 추가한다. URL 연결은 승인 후 필요한 홈 캐시를 설치하고, 지정 사본 연결은 홈 캐시를 만들지 않는다. 프로젝트에는 중앙 ID·`central_remote`와 실제 중앙 연결을 기록한다. 중앙 등록부는 바이트 그대로 유지하며 프로젝트의 로컬 위치를 등록하지 않는다.
5. `<plugin-root>/scripts/doctor.sh <project-path>`를 실행하고 프로젝트·중앙 경로, 선택 도메인, snapshot 버전과 남은 커밋 작업을 보고한다.

이 스킬은 요청된 로컬 프로젝트와 중앙 연결을 만든다. 원격 저장소 생성·push·게시·다른 프로젝트 갱신은 별도 승인 범위다.

중앙 연결 시 작업 노트 공유를 사용자가 해당 프로젝트·중앙에 승인했다면 미리보기와 적용에 `--note-policy approved`를 지정한다. 보류는 `--note-policy defer`이며 최초 연결의 기본값이다. 공유 선택은 해당 checkout의 Git 공통 디렉터리에 보존한다. 여러 중앙을 연결했을 때 기본 조회에는 처음 연결한 중앙을 사용하며 다른 중앙은 `--central ID`로 지정한다. 연결 후 `project-workflow.py projects --json`에서 경로와 팀 등록 여부를 확인한다. 팀 등록이 필요하면 `project-register --project <id>` 미리보기와 승인 해시로 중앙 등록부 변경을 준비한다. 게시에는 별도 승인이 필요하다.
