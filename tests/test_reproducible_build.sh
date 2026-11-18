#!/usr/bin/env bash

# InfraGuard — the same sources always build the same package bytes
# (finding 15), and a published version cannot be overwritten with
# different contents. Builds run in throw-away copies of the sources,
# so nothing under packaging/ in the working tree is touched.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

passed=0
failed=0

pass() {
    echo "PASS: $1"
    passed=$((passed + 1))
}

fail() {
    echo "FAIL: $1"
    failed=$((failed + 1))
}

# Copy the build scripts and every file a manifest names into $1.
make_tree() {
    local tree="$1"
    local manifest
    local line
    local source

    mkdir -p "$tree/packaging"
    cp "$ROOT"/packaging/build-agent.sh "$ROOT"/packaging/build-master.sh \
       "$ROOT"/packaging/install-agent.sh "$ROOT"/packaging/install-master.sh \
       "$tree/packaging/"
    cp -R "$ROOT/packaging/manifests" "$tree/packaging/"

    for manifest in "$ROOT"/packaging/manifests/*.files; do
        while IFS= read -r line; do
            [[ -z "$line" || "$line" == \#* ]] && continue
            source="${line%% -> *}"
            mkdir -p "$tree/$(dirname "$source")"
            cp "$ROOT/$source" "$tree/$source"
        done < "$manifest"
    done
}

# Build one kind (agent|master) in a tree; print the published package.
build() {
    local tree="$1"
    local kind="$2"

    bash "$tree/packaging/build-$kind.sh" > "$WORK/build.out" 2>&1 || return 1

    if [[ "$kind" == "agent" ]]; then
        ls "$tree"/packaging/dist/infraguard-agent-*.tar.gz
    else
        ls "$tree"/packaging/dist-master/infraguard-master-*.tar.gz
    fi
}

echo "=== REPRODUCIBLE BUILD ==="

make_tree "$WORK/a"
make_tree "$WORK/b"

# Tree b differs in everything a plain tar would record: file times,
# permissions and the umask of the build.
find "$WORK/b" -exec touch -d '2020-05-05 05:05:05' {} +
find "$WORK/b" -type f -exec chmod 600 {} +

for kind in agent master; do
    package_a="$(umask 022; build "$WORK/a" "$kind")" || { fail "$kind build (tree a)"; cat "$WORK/build.out"; continue; }
    sleep 1
    package_b="$(umask 077; build "$WORK/b" "$kind")" || { fail "$kind build (tree b)"; cat "$WORK/build.out"; continue; }

    sum_a="$(sha256sum < "$package_a")"
    sum_b="$(sha256sum < "$package_b")"

    if [[ "$sum_a" == "$sum_b" ]]; then
        pass "$kind: two builds with different times, modes and umask are identical"
    else
        fail "$kind: two builds with different times, modes and umask are identical"
    fi

    # The printed checksum is the published file's.
    if grep -qx "${sum_a%% *}" "$WORK/build.out"; then
        pass "$kind: build prints the published package's SHA-256"
    else
        fail "$kind: build prints the published package's SHA-256"
    fi

    # Every entry: root owner, the fixed time, names in sorted order.
    listing="$(TZ=UTC tar --list --verbose --numeric-owner --full-time -zf "$package_a")"
    names="$(tar -tzf "$package_a")"

    if ! grep -qv ' 0/0 ' <<< "$listing" &&
       [[ "$(awk '{print $4, $5}' <<< "$listing" | sort -u)" == "2026-01-01 00:00:00" ]] &&
       [[ "$names" == "$(LC_ALL=C sort <<< "$names")" ]]; then
        pass "$kind: entries are root-owned, dated 2026-01-01 and sorted"
    else
        fail "$kind: entries are root-owned, dated 2026-01-01 and sorted"
        head -5 <<< "$listing"
    fi

    # Modes still come from the build, not from the source files.
    if grep -q '^-rwxr-xr-x .*/installer/install.sh$' <<< "$listing" &&
       grep -q '^-rw-r--r-- .*/VERSION$' <<< "$listing" &&
       grep -q '^drwxr-xr-x ' <<< "$listing"; then
        pass "$kind: file modes are set by the build"
    else
        fail "$kind: file modes are set by the build"
    fi

    # The gzip header carries no time stamp (bytes 5-8 are zero).
    if [[ "$(od -An -tx1 -j4 -N4 "$package_a" | tr -d ' \n')" == "00000000" ]]; then
        pass "$kind: gzip header has no time stamp"
    else
        fail "$kind: gzip header has no time stamp"
    fi
done

# The Agent installer's own package check accepts the new archive.
eval "$(sed -n '/^validate_package() {/,/^}/p' "$ROOT/installer/install.sh")"
log_error() { echo "$1" >&2; }
log_info() { :; }
agent_package="$(ls "$WORK"/a/packaging/dist/infraguard-agent-*.tar.gz)"
AGENT_VERSION="$(basename "$agent_package" .tar.gz)"
AGENT_VERSION="${AGENT_VERSION#infraguard-agent-}"
TEMP_DIR="$(dirname "$agent_package")"
PACKAGE_NAME="$(basename "$agent_package")"

if validate_package > "$WORK/validate.out" 2>&1; then
    pass "Agent installer accepts the reproducible package"
else
    fail "Agent installer accepts the reproducible package"
    cat "$WORK/validate.out"
fi

# A published version cannot be replaced by different bytes.
published="$(ls "$WORK"/a/packaging/dist/infraguard-agent-*.tar.gz)"
before="$(sha256sum < "$published")"
printf '# changed\n' >> "$WORK/a/agent/runtime.sh"

if ! bash "$WORK/a/packaging/build-agent.sh" > "$WORK/guard.out" 2>&1 &&
   grep -q 'already published with different contents' "$WORK/guard.out" &&
   [[ "$(sha256sum < "$published")" == "$before" ]]; then
    pass "Changed sources cannot overwrite a published version"
else
    fail "Changed sources cannot overwrite a published version"
    cat "$WORK/guard.out"
fi

if ALLOW_REPUBLISH=1 bash "$WORK/a/packaging/build-agent.sh" > /dev/null 2>&1 &&
   [[ "$(sha256sum < "$published")" != "$before" ]]; then
    pass "ALLOW_REPUBLISH=1 replaces an unreleased version"
else
    fail "ALLOW_REPUBLISH=1 replaces an unreleased version"
fi

if ! SOURCE_DATE_EPOCH="yesterday" bash "$WORK/a/packaging/build-agent.sh" > /dev/null 2>&1; then
    pass "Invalid SOURCE_DATE_EPOCH is refused"
else
    fail "Invalid SOURCE_DATE_EPOCH is refused"
fi

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "REPRODUCIBLE BUILD: PASS"
