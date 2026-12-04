---
type: "Guideline"
title: "중앙 지식 체계"
description: "재사용 지식 후보의 근거·민감 정보 검토, 수집과 정식 승격"
applies_when: "지식 후보를 작성·수집·검토하거나 공통·도메인 지식으로 승격할 때"
read_before: "지식 수집·승격 전과 후보 형식·근거 관련 결정 전"
status: "stable"
---

# 중앙 지식 체계

## 수집과 다음 계획

프로젝트 작업과 워커 결과에서 재사용할 사실·가설만 근거와 적용 조건을 붙여 `.ai_planning/knowledge/outbox/`에 기록한다. PRD·Tasklist 생성과 작업 완료는 전제 조건이 아니다. 코디네이터가 후보를 통합해 등록 checkout에 남긴다. 프로젝트 고유 내용은 프로젝트에 보존한다.

중앙 에이전트는 설치된 플러그인 루트의 `scripts/project-workflow.py collect <central>`로 등록 프로젝트 후보를 미리 보고, 승인된 수집 범위에서 `--apply --expect-plan <PLAN_SHA256>`를 사용한다. 원본은 유지하며 inbox 수집은 정식 지침 승격과 구분한다. 자동 push나 자동 승격은 하지 않는다.

## 정식 지식 번들(OKF)

중앙 정식 지식은 `.agents/references/` 하나의 OKF v0.2 번들이다.

- 루트 `index.md`는 번들 색인이며 frontmatter에 `okf_version: "0.2"`만 둔다. 루트 `index.md`와 `host-adapters/index.md`는 `project-workflow.py index <중앙>`이 concept frontmatter로 생성한다. 직접 고치지 않고 미리보기 후 `--apply --expect-plan`으로 갱신한다.
- `log.md`는 승격·이주·폐기 이력이며 concept가 아니다.
- `index.md`·`log.md` 밖의 `.md`는 concept다. 공통 concept는 `domains/` 밖에 두고 도메인 지식은 `domains/<도메인>/` 아래에 둔다. `domains/<도메인>/index.md`가 있는 폴더만 도메인으로 등록된다. 도메인 index.md는 사용자가 관리하고 frontmatter를 두지 않는다. 그 아래 문서·하위 index·원문 파일 구성은 도메인이 정한다.
- concept frontmatter는 `---` 줄 사이에 `키: 값`으로 쓴다. 값이 `"`·`[`·`{`로 시작하면 JSON으로 읽고 `- 항목` 줄은 문자열 목록이다. 들여쓴 중첩 값과 처음 보는 키는 허용한다.
  - 필수: `type`(예: Guideline, Playbook, Host Adapter, Reference). 처음 보는 type도 허용한다.
  - 권장: `title`, `description`, `tags`, `status`. `status`는 draft·stable·deprecated이며 없으면 stable이다. deprecated는 색인 선택에서 빠지고 draft는 상태를 표시한 채 포함한다.
  - 출처: 승격할 때 후보 evidence를 `sources`로 옮기고 생성 주체와 승인자를 `generated`·`verified`(`human:<id>`)로 적는다.
  - 공통 concept 확장: `description`(주제 요약), `applies_when`(적용 조건), `read_before`(읽어야 할 시점). 사용자 요청과 작업 범위로 문서를 선택할 만큼 구체적으로 쓰고 본문 규칙을 복제하지 않는다.
- resolver는 공통 concept 색인과 프로젝트 도메인의 index 경로만 제공한다. 도메인 본문은 그 index에서 필요한 문서를 점진적으로 찾는다. 오프라인 snapshot에는 지침과 색인만 담는다.
- 0.4.0 이하의 `reference-map.json`과 중앙 루트에 따로 둔 OKF 번들은 `update-project.py` 미리보기 후 frontmatter와 `domains/<도메인>/`으로 이주한다. 이동은 `git mv`로 이력을 보존하고 과거 기록(`.ai_planning/archive/`, 번들 `history/`)의 링크는 고치지 않는다. 이동 번들 안 문서의 map 메타데이터는 concept frontmatter에 없는 키로만 더하고, `index.md`·`log.md`의 것은 `log.md` 이주 항목의 표로 남긴다.
- 중앙·프로젝트 루트 `.gitattributes`의 JalHarness 블록은 지침·snapshot 경로의 줄바꿈 변환을 꺼 사용자 `core.autocrlf`와 관계없이 snapshot 해시를 유지한다. 사용자 줄은 보존하며 빠진 규칙 줄은 doctor가 경고하고 `update-project.py`가 보완한다.

## 후보 v2

```json
{
  "schema_version": 2,
  "project_id": "site-a",
  "domain": "common",
  "summary": "실제 데이터 검증에 필요한 관찰",
  "applicability": "이 관찰이 확인된 도구·데이터 조건",
  "sensitivity": "reviewed",
  "claim_state": "verified",
  "evidence": {
    "references": [{"type": "file", "value": "test-results/tool-run.log"}],
    "verification": "검사한 코드/빌드 버전·환경·데이터 조건과 인수 결과를 설명한다."
  }
}
```

- `summary`, `applicability`, `evidence.verification`은 비어 있지 않은 문자열이다. 도메인은 `common` 또는 프로젝트의 등록 도메인이다. 개인정보·비밀을 검토한 후보만 `sensitivity: reviewed`로 공유한다.
- `claim_state`는 검증한 관찰인 `verified` 또는 미검증 해석인 `hypothesis`다. 실제 관찰과 추측을 구분한다. 실패 원인 조사 중에도 후보를 남길 수 있다.
- `evidence.references`는 하나 이상의 `{type, value}` 근거다. `git_commit`은 해당 프로젝트에 존재하는 전체 커밋 해시, `file`은 프로젝트 내부의 실제 파일, `url`은 자격 증명이 없는 HTTP(S) 자료 주소다.
- 파일 근거는 로그·테스트·사용자 결과 요약·문서 등 확인할 수 있는 자료다. `.git` 내부 파일·경로 이탈·심볼릭 링크는 거부한다. v2는 archive PRD와 후보 파일의 커밋을 필수로 요구하지 않는다.
- 후보 내용과 파일 근거 해시는 수집 미리보기에 포함된다. 근거 파일이나 후보가 바뀌면 다시 미리 봐야 한다. 수집기의 형식·파일·커밋 확인은 주장 자체의 사실 검증을 대신하지 않는다.
- URL 내용은 수집기가 자동으로 가져오지 않는다. 중앙 검토자가 자료의 접근 가능성·내용·적용 조건을 확인한다. 외부 자료 변화와 수동 UAT 결과의 타당성을 함께 검토한다.
- 기존 v1의 `evidence.archive`·`evidence.commit`와 커밋된 후보는 기존 검증 방식으로 계속 수집한다.

## 검토와 승격

1. 후보의 근거·재현성·민감 정보·검증 상태를 확인한다. UAT가 필요한 기능은 실제 사용자 결과가 필요한 인수 기준을 충족했는지 확인한다. 로그 무오류만으로 성공을 주장하지 않는다.
2. 기존 공통·도메인 지식과 중복·충돌·대체 관계 및 적용 범위를 비교한다. 가설은 추가 조사 대상으로 유지하며 정식 규칙으로 승격하거나 계획의 확정 근거로 사용하지 않는다.
3. 검토한 정식 반영안을 묶어서 사용자 승인받는다. 공통 사실은 공통 concept, 특정 영역의 지식은 `domains/<도메인>/` concept로 작성·갱신한다. frontmatter의 `description`·`applies_when`·`read_before`와 `sources`·`verified`를 채우고 도메인 문서는 그 도메인 index.md에 링크한다.
4. `log.md`에 날짜별 항목(예: `- **Promotion**: 요약 (근거 경로)`)을 남기고 `project-workflow.py index <중앙>`으로 생성 색인을 다시 만든다. 후보 근거와 승인·검토 판단은 반영 문서의 `sources`나 필요한 짧은 결과 기록에 연결한다. 중앙 PRD를 새로 만들도록 요구하지 않는다. `doctor`로 OKF 적합성을 확인하고 Git 이력으로 보존한다.
5. 다음 작업의 코디네이터 시작 시 resolver의 startup_files와 documents 색인, domain_indexes를 읽고 계획·구현·검증·관련 결정 전에 필요한 최신 정식 지식 본문만 선택해 읽는다. 범위 변경·새 문제 발생 시 색인을 다시 참고하고 동일 버전 본문은 불필요하게 반복해서 읽지 않는다. 위임에는 담당 범위의 지침·근거·버전만 전달한다. 중앙 없이 사용하는 검증 사본은 오래된 상태를 알린다. 미검토 inbox는 확정된 지침으로 취급하지 않는다.

## inbox와 원격 중앙

- `project-workflow.py collect`가 모은 `.ai_planning/knowledge/inbox/<프로젝트>/*.json`이 후보 원본이다. `.ai_planning/knowledge/inbox.md`는 검토 체크리스트이며 후보 내용을 복제하지 않고 검토 결과(승격·보류·기각)와 근거 경로만 짧게 남긴다.
- 중앙이 원격 Git에 있으면 프로젝트 `project.json`의 `central_remote`에 사용자가 지정한 URL을 기록한다. 자격 증명·query·fragment가 든 URL은 거부한다. resolver는 연결 파일·`repos/` 배치가 없을 때 `${JAL_HARNESS_HOME:-~/.jal-harness}/central/...` 캐시를 쓰고 없으면 clone한다. 최신화는 `project-workflow.py sync`의 fast-forward만 사용하며 갈라짐·미커밋 변경은 보고만 한다. 승격 결과의 push는 별도 승인 범위에서 수행한다.

워커에게는 코디네이터가 선별한 본문 절대 경로와 출처를 지시서로 전달한다. 워커는 그 본문을 읽으며 중앙 색인·resolver·해시를 재검증하지 않는다. 작업 간 선행 커밋·계약·검증·주의 사항은 다음 지시서로 전달하고 별도 영구 인계 채널은 만들지 않는다. 코드가 바뀌어도 재사용할 지식만 outbox 후보로 남긴다.
