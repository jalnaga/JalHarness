# JalHarness 변경 이력

## v0.7.2

- Run에서 기존 이력을 대조하고 Archive에서 JalKnowledge 0.3.0으로 중복 사본을 연결합니다. 공유와 편집이 허용된 중앙 검토 목록에 신규·갱신 후보를 전달합니다.

## v0.7.1

- Setup과 Doctor에서 JalKnowledge 경로와 검색 가능 여부를 확인합니다.
- Run이 작업 전에 JalSearch로 관련 지식을 찾고 완료 시 검증한 사례를 기록합니다. Archive는 같은 관찰을 중복 집계하지 않고 중앙 원칙의 적용 범위와 예외를 검토합니다.

## v0.7.0

- Codex와 Claude Code에서 Setup, Doctor, Run, Archive를 플러그인으로 설치하거나 필요한 스킬 하나만 프로젝트에 배치할 수 있습니다. [설치와 시작](README.md)
- 준비와 진단은 프로젝트 진입점을 따릅니다. Run과 Archive는 호스트·Git을 사용해 범위, 인수 후보, 근거 보존과 승인된 반영을 관리합니다.
- 0.6.14의 관리 CLI, 설치 자산과 관리 자산 업데이트를 퇴역했습니다. 플러그인 전환은 기존 프로젝트의 설정·자산·기록을 자동으로 변경하지 않습니다.
- 독립 검증에 [합성 입력과 인수 절차](docs/acceptance/README.md)를 사용합니다. [공개 0.6.14 이력](https://github.com/jalnaga/JalHarness/blob/31889fcc8e634771ff7472ea9115355d478e9d19/CHANGELOG.md)
