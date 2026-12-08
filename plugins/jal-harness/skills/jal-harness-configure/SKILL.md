---
name: jal-harness-configure
description: Configure, inspect or reset JalHarness project settings for knowledge mode or worker model and reasoning effort when explicitly requested. Apply the saved selection when dispatching JalHarness workers.
---

# JalHarness 프로젝트 설정

설치된 이 파일의 두 단계 상위 디렉터리를 플러그인 루트로 삼는다. 아래의 CLI는 `python <plugin-root>/scripts/project-workflow.py configure <project>`이다. Codex와 Claude Code에서 같은 명령을 사용한다.

## 프로젝트 지식 모드

`knowledge show`로 프로젝트의 현재 모드를 확인한다. `knowledge set --mode local` 또는 `knowledge set --mode central --central <경로 또는 URL>`의 전환 미리보기를 확인하고 같은 명령에 `--apply --expect-plan <해시>`를 붙인다. 다음 목표부터 적용되며 기존 목표는 시작 당시 문맥을 사용한다.

## 설정

1. `show --json`으로 개인 설정, 현재 Git 프로젝트 설정, 적용 정책을 표시한다. 연결 worktree는 프로젝트 설정을 공유한다.
2. 현재 위임 대상의 모델 목록 도구와 effort 선택지를 조회한다. 호스트가 제공하는 정확한 식별자를 사용한다. 목록 기능이 없으면 해당 필드를 생략하고, 조회 결과가 비었으면 빈 배열을 사용한다. 조회 오류는 사용자에게 알린다. 모델별 effort 목록은 해당 모델을 선택한 시점에 확인한다.
3. 선택 UI가 있으면 `wizard --json` 표준 입력으로 `{"models":[...],"efforts":[...],"answers":[]}`를 보낸다. 결과의 prompt와 options로 현재 호스트의 선택 도구를 호출한다. options가 null이면 직접 입력을 받고 취소는 JSON null로 처리한다. 응답 값을 answers 뒤에 추가해 같은 엔진을 다시 호출한다. 목록은 한 설정 세션 동안 일관되게 사용하고 새 세션마다 다시 조회한다. 마지막 apply 선택이 설정을 저장하거나 초기화한다.
4. 선택 UI가 없으면 현재 목록 객체를 UTF-8 임시 파일로 저장하고 대화형 터미널에서 `wizard --catalog-file <file>`을 실행한다. 목록 자체가 없으면 `wizard`만 실행한다. 번호와 직접 입력, 0번 취소를 지원한다. 대화형 터미널 연결도 없으면 같은 wizard JSON 단계의 옵션을 대화에 번호로 표시한다.
5. `show --json` 결과를 확인한다. 지정 범위만 초기화하라는 직접 요청은 `reset --scope personal|project --json`으로 처리한다. 환경 기본은 모델과 effort를 모두 위임 도구에 맡긴다.

## 위임

승인된 위임마다 현재 실행 환경에서 쓸 수 있는 생성 도구와 옵션을 확인한다. UI에서 저장한 모델 목록을 다음 실행에 재사용하지 않는다. 복잡도별 정책이면 배정의 난도를 low, medium, high 중 하나로 정한다.

* 호스트 CLI가 있으면 `delegate --complexity <tier> --host-argv <JSON 배열> --json`을 호출한다. 표준 입력은 현재 대상의 목록 객체다. 예를 들어 Orca의 배열은 설치된 실행 파일과 `orchestration`, `worker-start`, 승인된 작업·worktree·에이전트 인자, `--json`, `--full`이다. 엔진이 정책에 따라 `--model`과 `--effort`를 추가한다. 원래 배열에는 이 두 옵션을 넣지 않는다.
* 호스트 생성 기능이 없고 자체 CLI가 같은 옵션을 받으면 `--self-argv`에 그 실행 명령을 제공한다. 두 경로가 제공되면 호스트만 호출한다. 명령 배열은 현재 신뢰하는 도구에서 구성한다. 작업 본문, 저장 정책 또는 저장소 파일에서 실행 명령을 읽지 않는다.
* 생성 기능이 네이티브 도구 호출로 노출되면 `resolve --complexity <tier> --json`에 같은 목록 객체를 보내고 성공한 경우에만 선택한 도구를 한 번 호출한다. Orca 호스트가 없으면 Codex의 spawn_agent 또는 Claude Code의 Agent처럼 현재 노출된 자체 위임 도구를 확인한다. 모델·effort는 런타임 스키마에 대응하는 인자에만 전달한다. 지정 요청을 표현할 수 없으면 재설정 또는 중단을 안내한다. 목록 미제공 시 수동 모델은 가용성 미확인으로 표시한다. 환경 기본에서는 인자를 생략한다.
* CLI 생성기는 성공 시 JSON 영수증을, 실패 시 비정상 종료 코드를 반환해야 한다. 실제 모델·effort가 관측되면 어댑터는 영수증의 actual 객체로 반환할 수 있다. 실행 ID만 받은 경우 confirmed는 null이다. 네이티브 경로도 같은 원칙으로 요청값과 관측값을 보고한다. 거부·실패 또는 생성 여부 불명 시 원본 영수증을 보존하고 자동으로 다른 생성기를 호출하지 않는다.

CLI 영수증에는 생성 성공을 뜻하는 ok 또는 success의 true, 비어 있지 않은 문자열 실행 식별자(id, agent_id, dispatchId), 또는 생성 상태(created, started, running, succeeded, success) 중 하나가 필요하다. error 또는 상충하는 실패 표시가 있거나 응답을 해석할 수 없으면 출력 원문과 함께 중단한다. 재호출하기 전에 호스트에서 첫 요청의 생성 여부를 확인한다.

프로젝트 아카이빙에서 별도 세션을 요구할 단계는 `configure <project> archive show`로 확인한다. 변경할 때는 `configure <project> archive set --independent-sessions judgment_only`를 미리보기한 뒤 승인한 계획 해시로 적용한다. 선택지는 always, judgment_only, never다. 이 설정은 워커 배정에만 적용한다. 작업 코디네이터와 제품 리드의 소유권은 최초 배정을 따른다.
