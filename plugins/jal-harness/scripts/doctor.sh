#!/bin/sh

set -eu

inScriptDir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)

if [ "$#" -eq 0 ]; then
  set -- .
fi

exec python3 "$inScriptDir/project-workflow.py" doctor "$@"
