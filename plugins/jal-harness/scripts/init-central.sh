#!/bin/sh

set -eu

inScriptDir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
exec "$inScriptDir/init-project.sh" "$@"
