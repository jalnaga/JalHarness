# JalHarness

JalHarness는 Codex와 Claude Code에서 독립 Git 프로젝트를 만들고 작업을 실행·검증하는 플러그인입니다. 프로젝트 안에서 지식을 관리하거나, 여러 프로젝트에서 쓸 지침을 중앙 저장소에 모을 수 있습니다.

[Releases](https://github.com/jalnaga/JalHarness/releases) · [변경 이력](CHANGELOG.md)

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

## 시작하기

- 새 프로젝트를 만들려면 Codex에서 `$jal-harness-init`, Claude Code에서 `/jal-harness:jal-harness-init`을 호출하고 프로젝트 경로와 지식을 관리할 위치를 알려 주세요.
- 프로젝트에서 작업을 맡기려면 `$jal-harness-run` 또는 `/jal-harness:jal-harness-run`과 함께 결과물을 설명하세요. 예를 들어 “등록 목록과 실제 파일을 대조해 차이를 표로 정리해 주세요”라고 요청할 수 있습니다.

## 라이선스

JalHarness는 [MIT 라이선스](LICENSE)에 따라 상업적 이용이 가능합니다. 소프트웨어의 전체 또는 상당 부분을 복제·재배포하거나 수정본을 공유할 때는 원저작자와 원본 저장소를 명시한 저작권 고지 `Copyright (c) 2026 jalnaga (https://github.com/jalnaga/JalHarness)`와 MIT 허가 고지를 함께 유지해 주세요.
