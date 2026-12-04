#!/bin/sh

set -eu

usage() {
  printf '%s\n' '사용법: init-project.sh [중앙-저장소] [--remote <원격-URL>]'
  printf '%s\n' '대상 생략 시 현재 디렉터리에 JalHarness 중앙 저장소를 초기화합니다.'
  printf '%s\n' '--remote는 origin이 없을 때만 설정하며 원격 저장소 생성이나 push는 하지 않습니다.'
}

fail() {
  printf '[ERROR] %s\n' "$1" >&2
  exit 1
}

inTarget=''
inTargetGiven=0
inRemote=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --remote)
      [ "$#" -ge 2 ] || { usage >&2; exit 2; }
      inRemote=$2
      shift 2
      ;;
    --remote=*)
      inRemote=${1#--remote=}
      shift
      ;;
    -*)
      usage >&2
      exit 2
      ;;
    *)
      [ "$inTargetGiven" -eq 0 ] || { usage >&2; exit 2; }
      inTarget=$1
      inTargetGiven=1
      shift
      ;;
  esac
done

command -v git >/dev/null 2>&1 || fail 'Git을 찾을 수 없습니다.'
command -v python3 >/dev/null 2>&1 || fail 'Python 3을 찾을 수 없습니다.'

inScriptDir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
inPluginRoot=$(CDPATH= cd -- "$inScriptDir/.." && pwd -P)
inAssetRoot="$inPluginRoot/assets/workspace"
inResolver="$inPluginRoot/assets/project/.jal-harness/resolve.py"
inTarget=${inTarget:-.}

for inRequiredAsset in \
  AGENTS.md \
  CLAUDE.md \
  .jal-harness-version \
  .agents/references/index.md \
  .agents/references/log.md \
  .agents/references/workflow.md \
  .agents/references/design-principles.md \
  .agents/references/knowledge-system.md \
  .agents/references/project-guidance.md \
  .agents/references/agent-collaboration.md \
  .ai_planning/knowledge/inbox.md \
  .jal-harness/projects.json
do
  [ -f "$inAssetRoot/$inRequiredAsset" ] || fail "플러그인 자산이 없습니다: $inRequiredAsset"
done

inRemoteUrl=''
if [ -n "$inRemote" ]; then
  # 쓰기 전에 원격 URL을 검증한다. 자격 증명·query·fragment·허용하지 않는 스킴은 거부한다.
  inRemoteUrl=$(python3 -c 'import importlib.util, sys
spec = importlib.util.spec_from_file_location("jal_harness_resolver", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    print(module.checked_remote(sys.argv[2]))
except module.ResolveError as error:
    print("[ERROR] " + str(error), file=sys.stderr)
    raise SystemExit(1)' "$inResolver" "$inRemote") || fail '원격 중앙 URL이 올바르지 않아 아무 것도 만들지 않았습니다.'
fi

[ ! -L "$inTarget" ] || fail '대상 경로가 심볼릭 링크입니다.'
inTargetRoot=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().resolve())' "$inTarget")
[ ! -e "$inTargetRoot" ] || [ -d "$inTargetRoot" ] || fail '대상 경로가 디렉터리가 아닙니다.'

case "$inTargetRoot/" in
  "$inPluginRoot/"*) fail '플러그인 소스 내부에는 작업공간을 만들 수 없습니다.' ;;
esac

inConflicts=''
for inPath in AGENTS.md CLAUDE.md .agents .ai_planning .jal-harness .jal-harness-version
do
  if [ -e "$inTargetRoot/$inPath" ] || [ -L "$inTargetRoot/$inPath" ]; then
    inConflicts="$inConflicts $inPath"
  fi
done

if [ -L "$inTargetRoot/.gitignore" ]; then
  inConflicts="$inConflicts .gitignore"
elif [ -e "$inTargetRoot/.gitignore" ] && [ ! -f "$inTargetRoot/.gitignore" ]; then
  inConflicts="$inConflicts .gitignore"
fi
if [ -L "$inTargetRoot/repos" ] || { [ -e "$inTargetRoot/repos" ] && [ ! -d "$inTargetRoot/repos" ]; }; then
  inConflicts="$inConflicts repos"
fi
# .gitattributes는 충돌이 아니라 관리 줄바꿈 규칙 블록 보장 대상이다. 일반 파일이 아니면 충돌로 멈춘다.
if [ -L "$inTargetRoot/.gitattributes" ] || { [ -e "$inTargetRoot/.gitattributes" ] && [ ! -f "$inTargetRoot/.gitattributes" ]; }; then
  inConflicts="$inConflicts .gitattributes"
fi

if [ -n "$inConflicts" ]; then
  fail "기존 파일과 충돌합니다. 아무 것도 덮어쓰지 않았습니다:$inConflicts"
fi
if [ -f "$inTargetRoot/.gitattributes" ]; then
  python3 "$inScriptDir/attributes_block.py" check "$inTargetRoot" "$inAssetRoot/.gitattributes" \
    || fail '기존 .gitattributes에 줄바꿈 규칙을 덧붙일 수 없어 아무 것도 만들지 않았습니다.'
fi

mkdir -p "$inTargetRoot"
cp "$inAssetRoot/AGENTS.md" "$inTargetRoot/AGENTS.md"
cp "$inAssetRoot/CLAUDE.md" "$inTargetRoot/CLAUDE.md"
cp "$inAssetRoot/.jal-harness-version" "$inTargetRoot/.jal-harness-version"
cp -R "$inAssetRoot/.agents" "$inTargetRoot/.agents"
cp -R "$inAssetRoot/.ai_planning" "$inTargetRoot/.ai_planning"
cp -R "$inAssetRoot/.jal-harness" "$inTargetRoot/.jal-harness"
inCentralId=$(python3 -c 'import uuid; print(uuid.uuid4())')
printf '{\n  "schema_version": 1,\n  "id": "%s"\n}\n' "$inCentralId" > "$inTargetRoot/.jal-harness/central.json"
mkdir -p \
  "$inTargetRoot/.ai_planning/active" \
  "$inTargetRoot/.ai_planning/archive" \
  "$inTargetRoot/repos"
: > "$inTargetRoot/.ai_planning/active/.gitkeep"
: > "$inTargetRoot/.ai_planning/archive/.gitkeep"

python3 "$inScriptDir/attributes_block.py" ensure "$inTargetRoot" "$inAssetRoot/.gitattributes" \
  || fail '.gitattributes 줄바꿈 규칙을 보장하지 못했습니다.'

if [ ! -e "$inTargetRoot/.gitignore" ]; then
  printf '.DS_Store\n/repos/\n' > "$inTargetRoot/.gitignore"
elif ! grep -qx '/repos/' "$inTargetRoot/.gitignore"; then
  printf '\n# JalHarness 하위 저장소는 각자의 Git 이력으로 관리합니다.\n/repos/\n' >> "$inTargetRoot/.gitignore"
fi

if [ ! -e "$inTargetRoot/.git" ]; then
  if ! git -C "$inTargetRoot" init -q -b main 2>/dev/null; then
    git -C "$inTargetRoot" init -q
    git -C "$inTargetRoot" symbolic-ref HEAD refs/heads/main
  fi
fi

if [ -n "$inRemoteUrl" ]; then
  if git -C "$inTargetRoot" remote get-url origin >/dev/null 2>&1; then
    printf '[안내] 기존 origin을 유지했습니다: %s\n' "$(git -C "$inTargetRoot" remote get-url origin)"
  else
    git -C "$inTargetRoot" remote add origin -- "$inRemoteUrl"
    printf '원격 origin: %s (원격 저장소 생성과 push는 별도 승인 후 직접 수행합니다)\n' "$inRemoteUrl"
  fi
fi

inVersion=$(sed -n '1p' "$inTargetRoot/.jal-harness-version")
printf '[OK] JalHarness %s 중앙 저장소를 만들었습니다.\n' "$inVersion"
printf '경로: %s\n' "$inTargetRoot"
printf '하위 저장소 위치: %s/repos\n' "$inTargetRoot"
