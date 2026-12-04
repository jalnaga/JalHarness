# 목표 저장소 전환과 복구

## 전환 전

리드, 호환 CLI, 워커와 외부 실행기의 쓰기를 멈추고 진행 중인 호스트 요청의 키와 영수증을 보관합니다. 기준 checkout에서 `git rev-parse --path-format=absolute --git-common-dir`로 공통 디렉터리를 찾습니다. 모든 worktree의 위치·변경 파일, Git ref·커밋, 후보·근거 파일과 해시를 보관하고 `project-workflow.py task-status <base> --json`으로 소유자와 archive 단계를 기록합니다.

`python project-workflow.py ownership-migrate <base>`의 BACKUP_PATH와 PLAN_SHA256를 확인한 후 같은 명령에 `--apply --expect-plan <hash>`를 붙입니다. 구 소유권 JSON 백업의 해시와 전환 표식을 보존합니다. 다시 task-status를 실행하여 같은 작업·소유자·단계를 확인합니다. 전환 직후 SQL 쓰기가 없을 때만 `ownership-migrate <base> --rollback`을 미리 보고 해당 계획 해시로 적용할 수 있습니다.

## 정상 SQL에서 재개

새 프로세스에서 task-status와 `python goal-workflow.py <base> goal.resume`을 실행합니다. 목표 CLI에는 `{"goal_id":"목표 ID","after":마지막커서}`를 JSON 표준입력으로 전달합니다. 같은 프로젝트·리드 세대·시도와 현재 대기를 대조한 뒤 기존 요청 키로 미확정 호스트 실행·병합을 조회합니다. 현재 소유자와 권한을 확인한 다음 유효한 다음 작업을 수행합니다. 새 SQL 쓰기가 생긴 후에는 이 SQL이 정본입니다.

## SQL 백업 시점으로 복구

1. 모든 작성자를 정지하고 커서·작업·소유자·archive 단계와 Git ref를 기록합니다. 전환 표식, worktree와 공통 Git 저장소, 미추적 후보·근거, 외부 영수증을 같은 시점에 보존합니다. 아래 명령은 공통 디렉터리의 DB와 **새 백업 파일**의 절대 경로를 인자로 받습니다.

   아래 코드를 `backup_goal.py`로 저장하고 `python backup_goal.py "<DB 절대 경로>" "<새 백업 절대 경로>"`로 실행합니다. DB 파일명은 `jal-harness-goals.sqlite3`입니다.

   ```python
   import sqlite3
   import sys
   from contextlib import closing
   from pathlib import Path

   source, backup = map(Path, sys.argv[1:])
   with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
       backup.touch(exist_ok=False)
       with closing(sqlite3.connect(backup)) as copy:
           db.backup(copy)
           print(copy.execute("PRAGMA integrity_check").fetchall())
   ```

   결과가 `[('ok',)]`인지 확인하고 백업 경로·해시·시각·마지막 커서·프로젝트 ID와 스키마 판본을 기록합니다. 이후 변경은 요청 JSON, operation_id, 예상 판본, 적용 순서, 대상 ref·영수증을 DB 외부에 보관합니다.
2. 복구 시 작성자를 다시 멈추고 현재 SQL과 Git·근거를 별도로 보존합니다. 먼저 폐기 가능한 복구 사본을 준비합니다. Git 공통 디렉터리와 연결된 worktree·소유권의 절대 경로가 그 사본을 가리켜야 합니다. 필요하면 원래 경로 구성을 격리 환경에서 재현합니다.
3. 복구 사본의 모든 DB 연결을 닫고 빈 복구 위치에 검증한 SQL 백업을 원래 파일명으로 배치합니다. 다른 시점의 SQLite WAL·SHM을 가져오지 않습니다. 백업 시점의 프로젝트 ID·스키마·커서, 작업, 소유자, archive 단계와 자료 해시를 확인합니다.
4. DB 밖에 보존한 요청을 원래 순서·키·예상 판본으로 새 CLI에서 재적용합니다. 외부 세션·PR이 있으면 실제 호스트 영수증과 ref를 먼저 대조합니다. 확인할 수 없는 외부 실행은 보류합니다. 같은 키로 재조회하여 중복 시도·병합이 없는지 확인합니다.
5. 정상 원본과 목표·계획, 커서, 시도 수, 소유자·세대, ref와 근거 해시를 대조합니다. 무결성 검사, 구 CLI의 쓰기 차단, 새 CLI의 다음 유효한 작업을 확인한 뒤 작성자를 재개합니다. 백업 이후 요청이나 근거가 유실된 구간은 마지막으로 확인한 시점까지만 복구할 수 있습니다. 구 JSON 백업을 덮어쓰면 SQL에서 진행된 작업은 보존되지 않습니다.
