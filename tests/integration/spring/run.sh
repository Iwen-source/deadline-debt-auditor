#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAVEN="${MAVEN:-mvn}"
RUNTIME_ROOT="${RUNTIME_ROOT:-$SCRIPT_DIR/.cache}"
MAVEN_REPOSITORY="${MAVEN_REPOSITORY:-$RUNTIME_ROOT/m2}"

mkdir -p "$RUNTIME_ROOT/home" "$RUNTIME_ROOT/tmp"
TEMP="$RUNTIME_ROOT/tmp" \
TMP="$RUNTIME_ROOT/tmp" \
MAVEN_OPTS="${MAVEN_OPTS:-} -Duser.home=$RUNTIME_ROOT/home -Djava.io.tmpdir=$RUNTIME_ROOT/tmp" \
  "$MAVEN" -f "$SCRIPT_DIR/pom.xml" "-Dmaven.repo.local=$MAVEN_REPOSITORY" -B test
