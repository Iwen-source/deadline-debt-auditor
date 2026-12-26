#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAVEN="${MAVEN:-mvn}"
CACHE_ROOT="${CACHE_ROOT:-$SCRIPT_DIR/.cache}"
MAVEN_REPOSITORY="${MAVEN_REPOSITORY:-$CACHE_ROOT/m2}"

mkdir -p "$CACHE_ROOT/home" "$CACHE_ROOT/tmp" "$SCRIPT_DIR/consumer/.cache/tmp" "$SCRIPT_DIR/consumer/.cache/home"
TEMP="$CACHE_ROOT/tmp" \
TMP="$CACHE_ROOT/tmp" \
MAVEN_OPTS="${MAVEN_OPTS:-} -Duser.home=$CACHE_ROOT/home -Djava.io.tmpdir=$CACHE_ROOT/tmp" \
  "$MAVEN" -f "$SCRIPT_DIR/pom.xml" "-Dmaven.repo.local=$MAVEN_REPOSITORY" -B test
