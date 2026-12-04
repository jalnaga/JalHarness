---
type: "Host Adapter"
title: "Orca 어댑터"
description: "orca 호스트 생성·역할 실행·질문·종료와 지원 한계"
applies_when: "Orca에서 작업공간·역할 에이전트 실행을 선택·조정할 때"
read_before: "Orca 작업공간 생성·역할 실행·종료 결정 전"
status: "stable"
---

# Orca 어댑터

근거: PRD의 Orca 1.4.235 사용자 관찰과 후보 명령. 이번 Codex 구현에서는 Orca CLI를 사용하지 않았으며 아래 수명주기는 미실증이다. 실제 적용 시 설치 버전의 공식 CLI·orchestration 스킬을 읽어 지원과 권한을 확인한다. 사용자 금지 환경에서는 호출하지 않는다.

| 단계 | 후보와 검증할 조건 |
|---|---|
| 생성 | `orca worktree create --repo id:<repoId> --name <작업명> --parent-worktree active --setup <run 또는 skip> --json`, agent 옵션 없이 생성; base ref·부모·setup 성공 및 에이전트 미실행 확인 필요 |
| 첫 역할 | 지시서·exclude·ACTIVE_WORK 준비 후 `orca agent launch --agent <이름> --worktree path:<절대경로> --prompt <지시서 배정>`; 실제 프롬프트·사이드바 표시 확인 필요 |
| 다음 역할 | 테스터 종료 확인 후 같은 path에 별도 agent launch; 독립 세션·같은 공간 확인 필요 |
| 질문·완료 | orchestration 사용 시 ask·check·worker_done 계약 확인; 기존 worktree의 다음 worker 연결 가능 여부 미확인. 미지원이면 질문·재개 정보 반환 후 종료·재실행 |
| 검사 | `orca terminal create --worktree path:<절대경로> --command <검사명령> --json`과 terminal read의 결과·코드 위치 확인 필요 |
| 사용자 개입 | 사용자가 워크스페이스·역할 탭 선택; 브라우저·Design Mode의 작업 환경 연결은 직접 확인 필요 |

worktree ps·terminal read만으로 종료가 확정되는지 공식 상태 계약으로 확인한다. active/current는 호출 위치에 의존하므로 자식은 path 또는 id로 지정한다. repo base-ref 설정이 필요하면 기존 사용자 설정과 다른 작업 영향을 확인해 조율한다. 각 자원은 하나의 관리 주체로만 추적한다. CLI 등록·실험 기능을 임의 활성화하지 않고 사용자 설정의 에이전트 권한을 따른다. 가시성과 개입은 관찰 사례가 있으나 setup 실패·역할 교체·질문·중복 실행 방지 전체의 보장은 아니다.
