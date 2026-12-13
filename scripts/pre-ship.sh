#!/usr/bin/env bash
# scripts/pre-ship.sh — co-status's ship gate: the vendored one, given
# TEST_DATABASE_URL from .env and nothing else (#187).
#
# shipping-work's push.sh and its Step 1 run a repo's scripts/pre-ship.sh
# ahead of the vendored gate (gregoryfoster/skills#301). The gate's pytest
# needs TEST_DATABASE_URL (tests/conftest.py, which pins DATABASE_URL from
# it); nothing else in either env file is the gate's business. Before #187
# the push recipe sourced load_env.sh for it, which put every
# GH_TOKEN_<REPO>, ANTHROPIC_API_KEY and production's DATABASE_URL into the
# shell that ships.
#
# - The value is read as data by using-github-cli's env-value.sh, never
#   sourced. A linked worktree has no .env, so it is the primary checkout's.
# - Every other name either env file defines is removed from the gate's
#   environment (env -u at the exec, never this shell's own variables), so a
#   shell that sourced load_env.sh, or the session's GH_TOKEN line, passes
#   none of them on. Only names are read for that, never values.
# - PRE_SHIP_ENV_NAMES carries the name into the gate's stamp key; empty,
#   it tells the gate to record no pass. GATE_STAMP_INPUTS, unless already
#   chosen, names the .env read, so editing it invalidates a recorded pass
#   from a worktree too.
#
# PRE_SHIP_ETC_ENV moves /etc/status/.env, for the tests only.
#
# Exit codes: the vendored gate's own, or 2 when it or the reader is missing.
set -euo pipefail

DELEGATE=skills/shipping-work/scripts/pre-ship.sh # the symlink, never skills-vendor/
READER=skills/using-github-cli/scripts/env-value.sh
WANT=TEST_DATABASE_URL

PROJECT_ROOT=$(git rev-parse --show-toplevel)
cd "$PROJECT_ROOT"

for f in "$DELEGATE" "$READER"; do
  if [[ ! -f $f ]]; then
    echo "ERROR: $f is missing; fix: git submodule update --init --recursive" >&2
    exit 2
  fi
done

ENV_FILE=$PROJECT_ROOT/.env
if [[ ! -r $ENV_FILE ]]; then
  common=$(git rev-parse --path-format=absolute --git-common-dir)
  # Only a <primary>/.git names a checkout; a submodule's common dir does not.
  case $common in */.git) ENV_FILE=${common%/.git}/.env ;; esac
fi
ETC_ENV=${PRE_SHIP_ETC_ENV:-/etc/status/.env}

# The names a .env file assigns, by env-value.sh's grammar (but any blanks
# after `export`, as bash sourcing it would read them); never a value.
env_names() {
  local line key
  [[ -r $1 ]] || return 0
  while IFS= read -r line || [[ -n $line ]]; do
    line=${line%$'\r'}
    line=${line#"${line%%[![:space:]]*}"}
    case $line in '' | \#*) continue ;; esac
    # `export` and any blanks after it: bash sets the name either way.
    if [[ $line =~ ^export[[:blank:]]+(.*)$ ]]; then line=${BASH_REMATCH[1]}; fi
    case $line in *=*) ;; *) continue ;; esac
    key=${line%%=*}
    key=${key%"${key##*[![:space:]]}"}
    if [[ $key =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      printf '%s\n' "$key"
    fi
  done <"$1"
}

# The names this script hands the gate itself are kept.
DROP=()
while IFS= read -r name; do
  case $name in "$WANT" | PRE_SHIP_ENV_NAMES | GATE_STAMP_INPUTS) continue ;; esac
  DROP+=(-u "$name")
done < <(env_names "$ETC_ENV"; env_names "$ENV_FILE")

rc=0
value=$(bash "$READER" "$WANT" "$ENV_FILE") || rc=$?
if [[ $rc -eq 0 ]]; then
  export "$WANT=$value"
  export PRE_SHIP_ENV_NAMES=$WANT
else
  if [[ -n ${!WANT:-} ]]; then
    echo "WARN: no $WANT in $ENV_FILE; the caller's is used, and no pass is recorded" >&2
  else
    echo "WARN: no $WANT in $ENV_FILE, nor from the caller; the tests that need it fail, and no pass is recorded" >&2
  fi
  export PRE_SHIP_ENV_NAMES=""
fi
unset value

# gate-stamp splits the list on `:` and globs each piece unquoted, so a path
# with a blank, `:` or a glob character would hash as absent; its default
# stands for one of those.
if [[ -z ${GATE_STAMP_INPUTS:-} && ! -f .skills/gate-stamp-inputs ]]; then
  if [[ $ENV_FILE == *[[:space:]:*?[]* ]]; then
    echo "NOTE: $ENV_FILE can't be a gate-stamp input as spelled; gate-stamp's default is used" >&2
  else
    export GATE_STAMP_INPUTS=$ENV_FILE
  fi
fi

exec env ${DROP[@]+"${DROP[@]}"} bash "$DELEGATE" "$@"
