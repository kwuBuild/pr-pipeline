#!/bin/sh
#
# Engine double for second-account.sh, installed first on PATH as `claude` and
# `codex` with @CALLS@ and @VERSION@ rewritten. It answers the version check
# that a tick makes at startup. Any other call is an engine that the check must
# not start: it is recorded and refused, so it can neither cost money nor act on
# the issue's text. The reviewer's scrubbed environment carries no ladder
# variables, so nothing is read from the environment.

if [ "$1" = --version ]; then
  echo "@VERSION@"
  exit 0
fi
printf '%s in %s\n' "$(basename "$0")" "$PWD" >>"@CALLS@"
echo "ladder: this check starts no engine" >&2
exit 1
