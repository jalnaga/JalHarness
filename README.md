# JalHarness

JalHarness 0.7.2은 Codex와 Claude Code에서 프로젝트 준비, 읽기 전용 진단, 목표 실행, 아카이빙을 돕는 네 개의 독립 스킬을 제공합니다. 스킬은 호스트의 작업 공간·세션 기능, Git과 프로젝트의 기존 실행 방법을 사용합니다.

[릴리스](https://github.com/jalnaga/JalHarness/releases) · [변경 이력](CHANGELOG.md)

## 설치

사용 중인 호스트 하나를 선택하세요. AI에게 맡기려면 이렇게 요청할 수 있습니다.

> https://github.com/jalnaga/JalHarness 의 JalHarness를 지금 사용하는 호스트에 설치하고, 공개 마켓 출처와 활성 상태를 확인해 주세요.

AI는 사용자가 설치를 요청했을 때 아래 절차를 실행합니다. 호스트가 불분명하면 Codex와 Claude Code 중 어느 쪽인지 확인합니다.

### Codex

```sh
codex plugin marketplace list --json
```

`jal-harness` 마켓이 없을 때 추가하세요.

```sh
codex plugin marketplace add jalnaga/JalHarness
```

마켓 목록에서 `jal-harness` 항목의 `root`를 확인하세요. 해당 경로가 Git checkout이면 `git -C "<root>" remote get-url origin`으로 공개 저장소 `jalnaga/JalHarness`에서 왔는지 확인하세요. 아래 플러그인 목록에 `marketplaceSource.source`가 있으면 출처를 함께 대조할 수 있습니다. 출처가 다르거나 확인할 수 없으면 기존 설정을 보존하고 사용자에게 사용할 출처를 확인하세요. 공개 마켓을 확인한 뒤 설치 상태를 조회하세요.

```sh
codex plugin list --marketplace jal-harness --json
```

`.installed[]`에 `pluginId`가 `jal-harness@jal-harness`이며 `installed`와 `enabled`가 모두 `true`인 항목이 있으면 설치를 반복할 필요가 없습니다. 미설치일 때 다음 명령을 실행하세요.

```sh
codex plugin add jal-harness@jal-harness
codex plugin list --marketplace jal-harness --json
```

### Claude Code

```sh
claude plugin marketplace list --json
```

`jal-harness` 마켓이 없을 때 추가하세요.

```sh
claude plugin marketplace add jalnaga/JalHarness
```

기존 마켓의 출처가 `jalnaga/JalHarness`인지 확인하세요. 출처가 다르거나 확인할 수 없으면 기존 설정을 보존하고 사용자에게 사용할 출처를 확인하세요. 공개 마켓을 확인한 뒤 설치 상태를 조회하세요.

```sh
claude plugin list --json
```

`id`가 `jal-harness@jal-harness`이며 `enabled`가 `true`인 항목이 있으면 설치를 반복할 필요가 없습니다. 설치 항목이 없을 때 다음 명령을 실행하세요.

```sh
claude plugin install jal-harness@jal-harness
claude plugin list --json
```

어느 호스트든 설치된 플러그인이 비활성 상태라면 사용자에게 활성화 여부를 확인하세요. 이전 버전에서 전환하려면 대상 플러그인과 버전을 확인하고 사용자가 선택한 호스트의 플러그인 업데이트 절차를 따르세요. 설치나 업데이트 후에는 호스트를 다시 시작하고 새 세션에서 스킬 목록을 확인하세요.

플러그인 설치와 업데이트는 기존 저장소의 설정·자산·작업 기록을 자동으로 변경하지 않습니다. 별도의 프로젝트 준비가 필요하면 대상 경로와 범위를 지정하고 Setup을 요청하세요. 현재 설치와 프로젝트 상태는 Doctor로 읽기 전용 확인할 수 있습니다.

## 시작하기

| 요청 | 스킬 |
| --- | --- |
| “이 프로젝트에서 작업할 수 있도록 준비하고 기존 설정을 유지해 주세요.” | [jal-harness-setup](plugins/jal-harness/skills/jal-harness-setup/SKILL.md) |
| “설정이나 작업 파일을 바꾸지 말고 준비 상태와 막힌 조건을 확인해 주세요.” | [jal-harness-doctor](plugins/jal-harness/skills/jal-harness-doctor/SKILL.md) |
| “두 결과를 각각 준비하고 함께 검증해 주세요.” | [jal-harness-run](plugins/jal-harness/skills/jal-harness-run/SKILL.md) |
| “검증한 후보와 근거를 아카이빙하고 기본 브랜치 반영은 보류해 주세요.” | [jal-harness-archive](plugins/jal-harness/skills/jal-harness-archive/SKILL.md) |

Codex에서는 입력창에 `$`를 입력해 스킬 목록에서 `jal-harness:jal-harness-<role>`을 찾으세요. Claude Code에서는 `/jal-harness:jal-harness-<role>`로 호출하세요. `<role>`은 표의 `setup`, `doctor`, `run`, `archive` 중 하나입니다.

Run은 사용자가 확인한 작업 범위 안에서 후보와 검증 근거를 준비합니다. Archive는 기존 공유 정책에 맞게 근거를 보존하며 기본 브랜치 병합과 원격 푸시는 후보와 실제 대상을 각각 확인한 뒤 진행합니다. 배정·권한·승인·정리는 호스트가 제공하는 실제 기능으로 확인합니다.

## 프로젝트와 중앙 지식 활용

[JalKnowledge 0.2.0](https://github.com/jalnaga/JalKnowledge/releases/tag/v0.2.0)과 [JalSearch 0.2.0](https://github.com/jalnaga/JalSearch/releases/tag/v0.2.0)을 설치하면 네 스킬에서 프로젝트와 중앙 지식을 함께 사용할 수 있습니다. 새 프로젝트에서 다음과 같이 시작합니다.

```sh
jalknowledge init
jalknowledge doctor
jalsearch search "선택 복원"
```

이미 지식 문서가 있다면 초기화할 때 `--knowledge docs/knowledge`처럼 실제 폴더를 지정합니다. 초기화된 중앙 저장소를 연결하려면 `jalknowledge link ../Wiki`를 실행합니다. 사용자별 중앙 경로 등록은 같은 중앙을 사용하는 모든 프로젝트에 적용됩니다.

Run을 실행하면 에이전트가 작업 범위 안에서 먼저 검색하고 관련 사례를 검증에 반영합니다. 완료 시 재사용할 경험을 프로젝트에 기록하고 Archive에서 중복과 반례를 검토합니다. 중앙 편집 권한이 있는 경우에만 공통 원칙을 갱신합니다. 검색 도구가 없으면 허용된 Markdown과 Git 이력을 직접 확인합니다.

### 정류와 중앙 검토

JalKnowledge와 JalSearch 0.3.0 이상에서는 Run이 기존 기록을 다시 확인하고 Archive가 중복 후보와 원본을 대조합니다. 대표 문서는 기본 검색에서, 사본과 퇴역 기록은 `jalsearch --include-history search "선택 복원"`에서 확인합니다. 중앙 전달 권한이 있으면 Archive가 프로젝트 식별자·경로·해시를 연결된 중앙의 로컬 검토 목록에 기록합니다. 중앙 루트에서 `jalknowledge review`로 검토 대상을 확인하세요.

## 스킬 하나만 사용하기

[플러그인의 스킬 디렉터리](plugins/jal-harness/skills)에서 원하는 스킬 폴더 하나를 통째로 복사하세요. 대상에 같은 이름의 폴더가 있으면 먼저 내용을 확인하고 기존 설치를 보존하세요.

| 호스트 | 프로젝트 안의 배치 경로 | 새 세션에서 호출 |
| --- | --- | --- |
| Codex | `.agents/skills/jal-harness-<role>/SKILL.md` | `$jal-harness-<role>` |
| Claude Code | `.claude/skills/jal-harness-<role>/SKILL.md` | `/jal-harness-<role>` |

[합성 입력과 독립 인수 절차](docs/acceptance/README.md)로 각 스킬을 별도 임시 프로젝트에서 시험할 수 있습니다.

## 라이선스

JalHarness는 [MIT 라이선스](LICENSE)에 따라 상업적으로 이용할 수 있습니다. 소프트웨어의 전체 또는 상당 부분을 복제·재배포하거나 수정본을 공유할 때 저작권 고지 `Copyright (c) 2026 jalnaga (https://github.com/jalnaga/JalHarness)`와 MIT 허가 고지를 함께 유지해 주세요.
