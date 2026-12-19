#!/bin/sh
# The hook fails closed before Python runs, then delegates to execution/gate.py.
# instruction_tests/test_gate.py covers the gate steps themselves.
set -eu

repo_root=$(git rev-parse --show-toplevel)
hook="$repo_root/.githooks/pre-push"
tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/earnings-pre-push.XXXXXX")
trap 'rm -rf "$tmp_dir"' EXIT HUP INT TERM
bin_dir="$tmp_dir/bin"
mkdir -p "$bin_dir"
log="$tmp_dir/python.log"

cat >"$bin_dir/git" <<'EOF'
#!/bin/sh
case "$*" in
  "rev-parse --show-toplevel") printf '%s\n' "$TEST_REPO_ROOT" ;;
  "rev-parse HEAD") printf '%s\n' checked-head ;;
  *) printf 'unexpected fake git call: %s\n' "$*" >&2; exit 2 ;;
esac
EOF
chmod +x "$bin_dir/git"

cat >"$bin_dir/fake-python" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >>"$TEST_PYTHON_LOG"
if [ "${FAKE_GATE_EXIT:-0}" != "0" ]; then exit "$FAKE_GATE_EXIT"; fi
exit 0
EOF
chmod +x "$bin_dir/fake-python"

run_hook() {
  TEST_REPO_ROOT="$repo_root" TEST_PYTHON_LOG="$log" \
    PATH="$bin_dir:/usr/bin:/bin" PYTHON_BIN="$bin_dir/fake-python" \
    "$hook" >/dev/null 2>"$tmp_dir/stderr"
}

# An outgoing ref that is not the checked-out commit fails before any Python runs.
: >"$log"
if printf '%s\n' 'refs/heads/other unchecked-head refs/heads/other old-head' | run_hook; then
  printf 'expected unchecked outgoing ref to fail\n' >&2
  exit 1
fi
grep -q 'checkout the commit being pushed' "$tmp_dir/stderr"
[ ! -s "$log" ] || { printf 'gate ran for an unchecked ref\n' >&2; exit 1; }

# A missing explicit interpreter fails closed.
if TEST_REPO_ROOT="$repo_root" TEST_PYTHON_LOG="$log" \
  PATH="$bin_dir:/usr/bin:/bin" PYTHON_BIN="$tmp_dir/missing-python" \
  "$hook" </dev/null >/dev/null 2>"$tmp_dir/stderr"; then
  printf 'expected missing explicit interpreter to fail\n' >&2
  exit 1
fi
grep -q 'PYTHON_BIN is not executable' "$tmp_dir/stderr"

# A bare PYTHON_BIN that is not on PATH fails closed.
if TEST_REPO_ROOT="$repo_root" TEST_PYTHON_LOG="$log" \
  PATH="$bin_dir:/usr/bin:/bin" PYTHON_BIN="no-such-python-here" \
  "$hook" </dev/null >/dev/null 2>"$tmp_dir/stderr"; then
  printf 'expected an unknown PYTHON_BIN name to fail\n' >&2
  exit 1
fi
grep -q 'PYTHON_BIN is not on PATH' "$tmp_dir/stderr"

# A failing gate blocks the push.
if printf '%s\n' 'refs/heads/main checked-head refs/heads/main old-head' \
  | FAKE_GATE_EXIT=3 run_hook; then
  printf 'expected a failed gate to block the push\n' >&2
  exit 1
fi
grep -q 'PRE-PUSH FAILED at: execution/gate.py pre-push (exit 3)' "$tmp_dir/stderr"

# The checked-out commit and a deleted ref delegate once to the gate.
: >"$log"
printf '%s\n' \
  'refs/heads/main checked-head refs/heads/main old-head' \
  '(delete) 0000000000000000000000000000000000000000 refs/heads/gone old-head' | run_hook
[ "$(cat "$log")" = 'execution/gate.py pre-push' ] || {
  printf 'unexpected delegation: %s\n' "$(cat "$log")" >&2
  exit 1
}

# LEAK_SCAN=1 adds the leak scan.
: >"$log"
LEAK_SCAN=1 run_hook </dev/null
grep -qx -- 'execution/gate.py pre-push --leak-scan' "$log"

printf 'pre-push-tests: ok\n'
