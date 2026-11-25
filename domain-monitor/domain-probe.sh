#!/usr/bin/env bash

# InfraGuard
# Domain probe: run the requested domain checks once and print one
# observation document on standard output.
#
# Contract:  docs/architecture/domain-observation-contract.md
# Reference: domain-monitor/watch.py (behaviour this script matches)
#
# Exit status: 0 document written, 2 usage error, 3 missing tool,
# 1 internal error (no document written).

set -uo pipefail
export LC_ALL=C

readonly PROBE_VERSION="0.2.0"
readonly SCHEMA="infraguard.domain-observations"
readonly SCHEMA_VERSION=1
readonly CANONICAL_CHECKS=(dns https tls http mail_dns registration)
readonly RDAP_BASE="https://rdap.verisign.com/com/v1/domain"

readonly COMMAND_TIMEOUT=12     # hard stop for any one external command
readonly TLS_TIMEOUT=10         # openssl s_client has no connect timeout
readonly MAX_BODY_BYTES=1048576 # HTTP body and RDAP response limit
readonly WARNING_DAYS=30        # certificate and registration expiry
readonly MAX_ADDRESSES=8        # per hostname; keeps rows <= 64
readonly MAX_ANSWERS=64         # per DNS query
readonly MAX_ERROR_CHARS=512
readonly MAX_SELECTORS=16
readonly REDIRECT_CODES=" 301 302 303 307 308 "
# curl exit codes that mean the TLS layer failed (handshake, certificate,
# hostname, pinning). Anything else is a connect or HTTP problem.
readonly CURL_TLS_CODES=" 35 51 53 54 58 59 60 64 66 77 80 82 83 90 91 "

usage() {
    cat <<'EOF'
Usage: domain-probe.sh [options]

Run domain checks once and print one JSON observation document.

  --domain NAME            Registered .com domain (default vivekshyamm.com)
  --checks LIST            Comma list of dns,https,tls,http,mail_dns,
                           registration, or "all" (default all)
  --slot TIME              Scheduled minute, YYYY-MM-DDTHH:MM:00Z
                           (default: the current UTC minute)
  --marker TEXT            Text the primary HTTPS page must contain
  --no-www                 Do not check www.<domain>
  --dkim-selector NAME     Also read NAME._domainkey TXT (repeatable)
  --require-http-redirect  Plain HTTP must redirect to https://<domain>/
  --require-www-redirect   www HTTPS must redirect to https://<domain>/
  --probe-label LABEL      Display label for this probe (default local)
  --config-revision N      Revision of the configuration this run used
  --next-slots CHECK=T[,T[,T]]
                           Next scheduled slots of CHECK after --slot,
                           for the Master's staleness rule (repeatable)
  -h, --help               Show this help
EOF
}

die_usage() {
    printf 'domain-probe: %s\n' "$1" >&2
    printf 'Try domain-probe.sh --help\n' >&2
    exit 2
}

# ---------------------------------------------------------------- arguments

DOMAIN="vivekshyamm.com"
CHECKS_ARG="all"
SLOT=""
MARKER=""
MARKER_SET=0
INCLUDE_WWW=1
REQUIRE_HTTP_REDIRECT=0
REQUIRE_WWW_REDIRECT=0
PROBE_LABEL="local"
CONFIG_REVISION=""
NEXT_SLOTS=()
DKIM_SELECTORS=()

need_value() {
    [[ $# -ge 2 ]] || die_usage "$1 needs a value"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --domain) need_value "$@"; DOMAIN="$2"; shift 2 ;;
        --checks) need_value "$@"; CHECKS_ARG="$2"; shift 2 ;;
        --slot) need_value "$@"; SLOT="$2"; shift 2 ;;
        --marker) need_value "$@"; MARKER="$2"; MARKER_SET=1; shift 2 ;;
        --no-www) INCLUDE_WWW=0; shift ;;
        --dkim-selector) need_value "$@"; DKIM_SELECTORS+=("$2"); shift 2 ;;
        --require-http-redirect) REQUIRE_HTTP_REDIRECT=1; shift ;;
        --require-www-redirect) REQUIRE_WWW_REDIRECT=1; shift ;;
        --probe-label) need_value "$@"; PROBE_LABEL="$2"; shift 2 ;;
        --config-revision) need_value "$@"; CONFIG_REVISION="$2"; shift 2 ;;
        --next-slots) need_value "$@"; NEXT_SLOTS+=("$2"); shift 2 ;;
        -h | --help) usage; exit 0 ;;
        *) die_usage "unknown option: $1" ;;
    esac
done

DOMAIN="${DOMAIN,,}"
DOMAIN="${DOMAIN%.}"
[[ "$DOMAIN" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.com$ ]] ||
    die_usage "--domain must be a registered .com name"

if [[ $MARKER_SET -eq 1 ]]; then
    [[ -n "$MARKER" ]] || die_usage "--marker must not be empty"
    [[ ${#MARKER} -le 1024 ]] || die_usage "--marker is longer than 1024 characters"
    # grep -F treats each line as its own pattern, so a newline would
    # turn one marker into several.
    [[ "$MARKER" != *$'\n'* ]] || die_usage "--marker must be one line"
fi

[[ ${#DKIM_SELECTORS[@]} -le $MAX_SELECTORS ]] ||
    die_usage "at most $MAX_SELECTORS --dkim-selector values"
for selector in "${DKIM_SELECTORS[@]}"; do
    [[ "$selector" =~ ^[A-Za-z0-9_.-]{1,63}$ ]] ||
        die_usage "--dkim-selector must be a DNS label or dotted selector"
done

[[ "$PROBE_LABEL" =~ ^[A-Za-z0-9._-]{1,64}$ ]] ||
    die_usage "--probe-label must be 1-64 letters, digits, dot, dash or underscore"

[[ -z "$CONFIG_REVISION" || "$CONFIG_REVISION" =~ ^[1-9][0-9]{0,8}$ ]] ||
    die_usage "--config-revision must be a whole number from 1 to 999999999"

if [[ -z "$SLOT" ]]; then
    SLOT="$(date -u '+%Y-%m-%dT%H:%M:00Z')"
else
    [[ "$SLOT" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z$ ]] ||
        die_usage "--slot must look like 2026-11-25T10:00:00Z"
    # Reject dates that match the pattern but do not exist (2026-02-30).
    [[ "$(date -u -d "$SLOT" '+%Y-%m-%dT%H:%M:00Z' 2>/dev/null)" == "$SLOT" ]] ||
        die_usage "--slot is not a valid UTC time"
fi

declare -A WANTED=()
if [[ "$CHECKS_ARG" == "all" ]]; then
    for check in "${CANONICAL_CHECKS[@]}"; do WANTED[$check]=1; done
else
    IFS=',' read -r -a requested <<<"$CHECKS_ARG"
    [[ ${#requested[@]} -gt 0 ]] || die_usage "--checks is empty"
    for check in "${requested[@]}"; do
        [[ " ${CANONICAL_CHECKS[*]} " == *" $check "* ]] ||
            die_usage "unknown check: ${check:-<empty>}"
        WANTED[$check]=1
    done
fi
CHECKS=()
for check in "${CANONICAL_CHECKS[@]}"; do
    [[ -n "${WANTED[$check]:-}" ]] && CHECKS+=("$check")
done

# --next-slots: CHECK=T1[,T2[,T3]], each a whole minute after --slot,
# oldest first, for a check this run performs.
SLOT_EPOCH="$(date -u -d "$SLOT" '+%s')"
declare -A NEXT_SEEN=()
NEXT_LINES=""
for entry in "${NEXT_SLOTS[@]}"; do
    check="${entry%%=*}"
    times="${entry#*=}"
    [[ "$entry" == *=* && -n "${WANTED[$check]:-}" && -z "${NEXT_SEEN[$check]:-}" ]] ||
        die_usage "--next-slots needs CHECK=TIME for a requested check, once per check"
    NEXT_SEEN[$check]=1
    IFS=',' read -r -a list <<<"$times"
    [[ ${#list[@]} -ge 1 && ${#list[@]} -le 3 ]] || die_usage "--next-slots takes 1 to 3 times"
    previous="$SLOT_EPOCH"
    for t in "${list[@]}"; do
        [[ "$t" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z$ ]] &&
            epoch="$(date -u -d "$t" '+%s' 2>/dev/null)" && ((epoch > previous)) ||
            die_usage "--next-slots times must be whole UTC minutes after --slot, oldest first"
        previous="$epoch"
        NEXT_LINES+="$check"$'\t'"$t"$'\n'
    done
done

ENDPOINTS=("$DOMAIN")
[[ $INCLUDE_WWW -eq 1 ]] && ENDPOINTS+=("www.$DOMAIN")
readonly CANONICAL_REDIRECT="https://$DOMAIN/"

# -------------------------------------------------------------------- tools

required=(jq dig curl timeout date grep)
[[ -n "${WANTED[tls]:-}" ]] && required+=(openssl)
for tool in "${required[@]}"; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        printf 'domain-probe: required tool not found: %s\n' "$tool" >&2
        exit 3
    fi
done

WORK="$(mktemp -d "${TMPDIR:-/tmp}/infraguard-domain-probe.XXXXXX")" || exit 1
trap 'rm -rf -- "$WORK"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
OBSERVATIONS="$WORK/observations.jsonl"
: >"$OBSERVATIONS"

# ------------------------------------------------------------------ helpers

utc_now() {
    date -u '+%Y-%m-%dT%H:%M:%SZ'
}

# Microseconds since the epoch, from bash's own clock (no fork).
now_us() {
    local t="$EPOCHREALTIME"
    printf '%s' "${t//[!0-9]/}"
}

# Microseconds -> milliseconds with one decimal.
format_ms() {
    printf '%d.%d' $(($1 / 1000)) $((($1 % 1000) / 100))
}

# Whole days from now until an epoch second, rounded down (negative when
# already past), as Python's timedelta.days does. Microseconds, not whole
# seconds: exactly N days away minus a fraction of a second is N-1 days.
days_until() {
    local -r day_us=86400000000
    local diff=$(($1 * 1000000 - $(now_us)))
    if ((diff >= 0)); then
        printf '%d' $((diff / day_us))
    else
        printf '%d' $((-((-diff + day_us - 1) / day_us)))
    fi
}

# First line of a file matching a pattern, else its last non-empty line,
# trimmed and length-limited. Used for human-readable error evidence.
error_text() {
    local file="$1" pattern="$2" fallback="$3" text=""
    if [[ -n "$pattern" ]]; then
        text="$(grep -m1 -E -- "$pattern" "$file" 2>/dev/null)"
    fi
    [[ -n "$text" ]] || text="$(grep -v '^[[:space:]]*$' "$file" 2>/dev/null | tail -n 1)"
    [[ -n "$text" ]] || text="$fallback"
    text="${text#"${text%%[![:space:]]*}"}"
    text="${text%"${text##*[![:space:]]}"}"
    printf '%s' "${text:0:$MAX_ERROR_CHARS}"
}

# emit check endpoint target outcome reason evidence-json
emit() {
    jq -cn \
        --arg check "$1" --arg endpoint "$2" --arg target "$3" \
        --arg outcome "$4" --arg reason "$5" --argjson evidence "$6" \
        --arg observed_at "$(utc_now)" \
        '{check: $check, endpoint: $endpoint,
          target: (if $target == "" then null else $target end),
          outcome: $outcome, reason: $reason, observed_at: $observed_at,
          evidence: $evidence}' >>"$OBSERVATIONS"
}

# ---------------------------------------------------------------------- DNS

declare -A DNS_CACHE=()
DNS_JSON=""

# dns_query NAME TYPE: sets DNS_JSON to {status, answers, elapsed_ms[,
# error][, truncated]}. Each name and type is asked once per run.
dns_query() {
    local name="$1" record="$2" key="$1|$2"
    if [[ -n "${DNS_CACHE[$key]+set}" ]]; then
        DNS_JSON="${DNS_CACHE[$key]}"
        return
    fi
    local started out err rc
    started="$(now_us)"
    # -r: ignore ~/.digrc so results do not depend on the user running it.
    out="$(timeout "$COMMAND_TIMEOUT" dig -r +time=3 +tries=1 +noall +comments +answer \
        -q "$name" -t "$record" 2>"$WORK/dig.err")"
    rc=$?
    err="$(<"$WORK/dig.err")"
    [[ $rc -eq 124 ]] && err="dig timed out"
    DNS_JSON="$(jq -cn --arg out "$out" --arg err "$err" --arg record "$record" \
        --argjson elapsed "$(format_ms $(($(now_us) - started)))" \
        --argjson max "$MAX_ANSWERS" '
        def strip: sub("^\\s+"; "") | sub("\\s+$"; "");
        ([$out | match("status: ([A-Z]+)")] | first | .captures[0].string) as $status
        | [$out | split("\n")[]
           | select(startswith(";") | not)
           | capture("^\\s*\\S+\\s+\\S+\\s+\\S+\\s+(?<type>\\S+)\\s+(?<value>\\S.*)$")
           | select(.type == $record) | .value] as $answers
        | {status: ($status // "ERROR"), answers: $answers[:$max], elapsed_ms: $elapsed}
          + (if ($answers | length) > $max then {truncated: true} else {} end)
          + (if $status == null
             then {error: (if ($err | strip) != "" then $err else $out end | strip)}
             else {} end)')"
    DNS_CACHE[$key]="$DNS_JSON"
}

declare -A HOST_ADDRESSES=()

# resolve_host HOST: fills HOST_ADDRESSES[HOST] with up to MAX_ADDRESSES
# distinct IPv4 then IPv6 addresses, one per line.
resolve_host() {
    local host="$1" a aaaa
    [[ -n "${HOST_ADDRESSES[$host]+set}" ]] && return
    dns_query "$host" A
    a="$DNS_JSON"
    dns_query "$host" AAAA
    aaaa="$DNS_JSON"
    HOST_ADDRESSES[$host]="$(jq -rn --argjson a "$a" --argjson b "$aaaa" \
        --argjson max "$MAX_ADDRESSES" '
        [($a.answers[] | select(test("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$"))),
         ($b.answers[] | select(test("^[0-9A-Fa-f:.]+$") and contains(":")))]
        | reduce .[] as $ip ([]; if any(.[]; . == $ip) then . else . + [$ip] end)
        | .[:$max][]')"
}

check_dns() {
    local host a aaaa cname addresses
    for host in "${ENDPOINTS[@]}"; do
        resolve_host "$host"
        dns_query "$host" A; a="$DNS_JSON"
        dns_query "$host" AAAA; aaaa="$DNS_JSON"
        dns_query "$host" CNAME; cname="$DNS_JSON"
        addresses="$(jq -cn --arg list "${HOST_ADDRESSES[$host]}" \
            '$list | split("\n") | map(select(. != ""))')"
        jq -cn --argjson a "$a" --argjson aaaa "$aaaa" --argjson cname "$cname" \
            --argjson addresses "$addresses" '
            {records: {A: $a, AAAA: $aaaa, CNAME: $cname}, addresses: $addresses}' \
            >"$WORK/evidence.json"
        local v4 v6 failed outcome reason
        v4="$(jq -r '[.addresses[] | select(contains(":") | not)] | length' "$WORK/evidence.json")"
        v6="$(jq -r '[.addresses[] | select(contains(":"))] | length' "$WORK/evidence.json")"
        failed="$(jq -r '[.records | to_entries[] | select(.value.status != "NOERROR")
                          | "\(.key) \(.value.status)"] | join(", ")' "$WORK/evidence.json")"
        if ((v4 + v6 == 0)); then
            outcome="FAIL"
            reason="No IPv4 or IPv6 address returned by DNS"
            [[ -n "$failed" ]] && reason+=" ($failed)"
        elif [[ -n "$failed" ]]; then
            outcome="WARNING"
            reason="$v4 IPv4 and $v6 IPv6 addresses; some queries failed: $failed"
        else
            outcome="PASS"
            reason="$v4 IPv4 and $v6 IPv6 addresses"
        fi
        emit dns "$host" "" "$outcome" "$reason" "$(<"$WORK/evidence.json")"
    done
}

check_mail_dns() {
    local queries=() name record query records="{}" missing=0
    for record in NS MX TXT CAA DS; do queries+=("$DOMAIN $record"); done
    queries+=("_dmarc.$DOMAIN TXT")
    for name in "${DKIM_SELECTORS[@]}"; do queries+=("$name._domainkey.$DOMAIN TXT"); done
    for query in "${queries[@]}"; do
        read -r name record <<<"$query"
        dns_query "$name" "$record"
        [[ "$(jq -r '.status' <<<"$DNS_JSON")" == "ERROR" ]] && missing=$((missing + 1))
        records="$(jq -cn --argjson r "$records" --arg n "$name" --arg t "$record" \
            --argjson v "$DNS_JSON" '$r | .[$n][$t] = $v')"
    done
    if ((missing > 0)); then
        emit mail_dns "$DOMAIN" "" UNKNOWN "$missing DNS queries got no reply" \
            "$(jq -cn --argjson r "$records" '{records: $r}')"
    else
        emit mail_dns "$DOMAIN" "" OBSERVED "${#queries[@]} mail and delegation records read" \
            "$(jq -cn --argjson r "$records" '{records: $r}')"
    fi
}

# ---------------------------------------------------------------------- TLS

tls_probe() {
    local host="$1" ip="$2" address="$2" rc
    [[ "$ip" == *:* ]] && address="[$ip]"
    timeout "$TLS_TIMEOUT" openssl s_client -connect "$address:443" \
        -servername "$host" -verify_hostname "$host" -verify_return_error \
        </dev/null >"$WORK/tls.out" 2>"$WORK/tls.err"
    rc=$?

    local protocol not_after expiry_epoch expires_at days outcome reason error
    if [[ $rc -eq 0 ]]; then
        protocol="$(sed -n 's/^New, \([^,]*\), Cipher is .*/\1/p' "$WORK/tls.out" | head -n 1)"
        not_after="$(openssl x509 -noout -enddate <"$WORK/tls.out" 2>/dev/null)"
        not_after="${not_after#notAfter=}"
        if [[ -n "$protocol" && "$protocol" != "(NONE)" && -n "$not_after" ]] &&
            expiry_epoch="$(date -u -d "$not_after" '+%s' 2>/dev/null)"; then
            expires_at="$(date -u -d "@$expiry_epoch" '+%Y-%m-%dT%H:%M:%SZ')"
            days="$(days_until "$expiry_epoch")"
            if ((days < WARNING_DAYS)); then
                outcome="WARNING"
                reason="Certificate expires in $days days"
            else
                outcome="PASS"
                reason="Certificate valid for $days days"
            fi
            emit tls "$host" "$ip" "$outcome" "$reason" "$(jq -cn \
                --arg p "$protocol" --arg e "$expires_at" --argjson d "$days" \
                '{protocol: $p, expires_at: $e, days_remaining: $d}')"
            return
        fi
        error="TLS handshake completed but the certificate could not be read"
    elif [[ $rc -eq 124 ]]; then
        error="TLS connection timed out after ${TLS_TIMEOUT}s"
    else
        cat "$WORK/tls.err" "$WORK/tls.out" >"$WORK/tls.all"
        error="$(error_text "$WORK/tls.all" 'verify error:|errno=|[Ee]rror' "openssl s_client exited $rc")"
    fi
    emit tls "$host" "$ip" FAIL "TLS handshake or certificate validation failed" \
        "$(jq -cn --arg e "$error" '{protocol: null, expires_at: null, days_remaining: null, error: $e}')"
}

# --------------------------------------------------------------------- HTTP

# web_probe CHECK HOST IP SCHEME EXPECTED_CODE EXPECTED_REDIRECT MARKER
# EXPECTED_CODE and EXPECTED_REDIRECT are empty when not asserted. MARKER is
# empty when not asserted.
web_probe() {
    local check="$1" host="$2" ip="$3" scheme="$4"
    local expected_code="$5" expected_redirect="$6" marker="$7"
    local port=80 address="$ip" url rc
    [[ "$scheme" == "https" ]] && port=443
    [[ "$ip" == *:* ]] && address="[$ip]"
    url="$scheme://$host/"

    : >"$WORK/body"
    # -q first: ignore ~/.curlrc. --resolve pins the connection to the
    # address under test while keeping the real hostname for SNI and Host.
    timeout "$COMMAND_TIMEOUT" curl -q --silent --show-error --noproxy '*' \
        --connect-timeout 5 --max-time 10 --max-filesize "$MAX_BODY_BYTES" \
        --resolve "$host:$port:$address" --output "$WORK/body" \
        --write-out '%{http_code}\n%{redirect_url}\n%{time_connect}\n%{time_appconnect}\n%{time_starttransfer}\n%{time_total}\n' \
        "$url" >"$WORK/curl.out" 2>"$WORK/curl.err"
    rc=$?

    local lines=() code redirect
    mapfile -t lines <"$WORK/curl.out"
    code="${lines[0]:-000}"
    [[ "$code" =~ ^[0-9]{3}$ ]] || code="000"
    code=$((10#$code))
    redirect="${lines[1]:-}"

    local marker_found="null"
    if [[ -n "$marker" && $rc -eq 0 ]]; then
        if grep -qF -- "$marker" "$WORK/body"; then marker_found=true; else marker_found=false; fi
    fi

    local stage="http" error="" outcome reason
    if [[ $rc -ne 0 ]]; then
        if [[ $rc -eq 124 ]]; then
            error="curl timed out after ${COMMAND_TIMEOUT}s"
        else
            error="$(error_text "$WORK/curl.err" '' "curl exited $rc")"
        fi
        if [[ "$scheme" == "https" && "$CURL_TLS_CODES" == *" $rc "* ]]; then
            stage="tls"
        elif [[ "${lines[2]:-0}" =~ ^0*(\.0*)?$ ]]; then
            stage="connect"   # no TCP connection was made
        fi
    fi

    local shown="HTTP $code"
    [[ $code -eq 0 ]] && shown="no response"
    [[ -n "$redirect" ]] && shown+=" to $redirect"

    if [[ $rc -ne 0 ]]; then
        if [[ "$stage" == "tls" ]]; then
            outcome="BLOCKED"; reason="TLS validation failed"
        elif [[ "$stage" == "connect" ]]; then
            outcome="FAIL"; reason="Connection failed"
        else
            outcome="FAIL"; reason="Request failed"
        fi
    elif [[ -n "$expected_redirect" ]]; then
        if [[ "$REDIRECT_CODES" == *" $code "* && "$redirect" == "$expected_redirect" ]]; then
            outcome="PASS"; reason="Redirects to $expected_redirect"
        else
            outcome="FAIL"; reason="Expected a redirect to $expected_redirect, got $shown"
        fi
    elif [[ -z "$expected_code" ]]; then
        outcome="OBSERVED"
        reason="$shown"
        [[ -z "$redirect" ]] && reason+=", no redirect"
    elif [[ $code -ne $expected_code ]]; then
        outcome="FAIL"; reason="Expected HTTP $expected_code, got $shown"
    elif [[ "$marker_found" == false ]]; then
        outcome="FAIL"; reason="HTTP $code but the expected marker is missing"
    else
        outcome="PASS"; reason="HTTP $code"
        [[ "$marker_found" == true ]] && reason+=" with the expected marker"
    fi

    emit "$check" "$host" "$ip" "$outcome" "$reason" "$(jq -cn \
        --arg url "$url" --arg stage "$stage" --argjson code "$code" \
        --arg redirect "$redirect" --arg expected_code "$expected_code" \
        --arg expected_redirect "$expected_redirect" --argjson marker_found "$marker_found" \
        --arg connect "${lines[2]:-}" --arg appconnect "${lines[3]:-}" \
        --arg starttransfer "${lines[4]:-}" --arg total "${lines[5]:-}" \
        --arg error "$error" '
        def ms: if test("^[0-9]+(\\.[0-9]+)?$") then (tonumber * 10000 | round) / 10 else null end;
        def nullable: if . == "" then null else . end;
        {url: $url, stage: $stage,
         code: (if $code == 0 then null else $code end),
         redirect: ($redirect | nullable),
         expected_code: ($expected_code | nullable | if . == null then null else tonumber end),
         expected_redirect: ($expected_redirect | nullable),
         marker_found: $marker_found,
         timing_ms: ({connect: ($connect | ms), appconnect: ($appconnect | ms),
                      starttransfer: ($starttransfer | ms), total: ($total | ms)}
                     | with_entries(select(.value != null)))}
        + (if $error == "" then {} else {error: $error} end)')"
}

# web_check CHECK: run tls/https/http for every endpoint and address.
web_check() {
    local check="$1" host ip addresses primary
    for host in "${ENDPOINTS[@]}"; do
        # Not $(...): a subshell would drop the per-run DNS cache.
        resolve_host "$host"
        addresses="${HOST_ADDRESSES[$host]}"
        if [[ -z "$addresses" ]]; then
            emit "$check" "$host" "" BLOCKED "No IPv4 or IPv6 address returned by DNS" \
                '{"addresses": []}'
            continue
        fi
        primary=0
        [[ "$host" == "$DOMAIN" ]] && primary=1
        while IFS= read -r ip; do
            case "$check" in
                tls) tls_probe "$host" "$ip" ;;
                https)
                    if [[ $primary -eq 1 ]]; then
                        web_probe https "$host" "$ip" https 200 "" "$MARKER"
                    elif [[ $REQUIRE_WWW_REDIRECT -eq 1 ]]; then
                        web_probe https "$host" "$ip" https "" "$CANONICAL_REDIRECT" ""
                    else
                        web_probe https "$host" "$ip" https "" "" ""
                    fi
                    ;;
                http)
                    if [[ $REQUIRE_HTTP_REDIRECT -eq 1 ]]; then
                        web_probe http "$host" "$ip" http "" "$CANONICAL_REDIRECT" ""
                    else
                        web_probe http "$host" "$ip" http "" "" ""
                    fi
                    ;;
            esac
        done <<<"$addresses"
    done
}

# ------------------------------------------------------------- registration

check_registration() {
    local url="$RDAP_BASE/$DOMAIN" rc error="" parsed expires_raw
    timeout "$COMMAND_TIMEOUT" curl -q -fsS --proto '=https' --max-time 10 \
        --max-filesize "$MAX_BODY_BYTES" --output "$WORK/rdap.json" "$url" \
        2>"$WORK/rdap.err"
    rc=$?
    if [[ $rc -ne 0 ]]; then
        if [[ $rc -eq 124 ]]; then
            error="curl timed out after ${COMMAND_TIMEOUT}s"
        else
            error="$(error_text "$WORK/rdap.err" '' "curl exited $rc")"
        fi
    elif ! parsed="$(jq -c '
            if type != "object" then error("RDAP response is not a JSON object") else . end
            | {registry_status: ((.status // []) | if type == "array"
                                 then map(select(type == "string"))[:32] else [] end),
               expires_at: ([(.events // []) | if type == "array" then .[] else empty end
                             | select(type == "object" and .eventAction == "expiration")
                             | .eventDate] | first
                            | if type == "string" then . else null end)}' \
            "$WORK/rdap.json" 2>"$WORK/rdap.err")"; then
        error="$(error_text "$WORK/rdap.err" '' "RDAP response is not valid JSON")"
    fi

    if [[ -n "$error" ]]; then
        emit registration "$DOMAIN" "" UNKNOWN "Registration lookup failed" "$(jq -cn \
            --arg s "$url" --arg e "$error" \
            '{source: $s, registry_status: [], expires_at: null, days_remaining: null, error: $e}')"
        return
    fi

    local expiry_epoch="" expires_at="" days="" outcome reason
    expires_raw="$(jq -r '.expires_at // ""' <<<"$parsed")"
    if [[ "$expires_raw" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$ ]] &&
        expiry_epoch="$(date -u -d "$expires_raw" '+%s' 2>/dev/null)"; then
        expires_at="$(date -u -d "@$expiry_epoch" '+%Y-%m-%dT%H:%M:%SZ')"
        days="$(days_until "$expiry_epoch")"
        if ((days < WARNING_DAYS)); then
            outcome="WARNING"; reason="Registration expires in $days days"
        else
            outcome="PASS"; reason="Registration valid for $days days"
        fi
    else
        outcome="UNKNOWN"
        reason="Registry response has no usable expiry date"
    fi
    emit registration "$DOMAIN" "" "$outcome" "$reason" "$(jq -cn \
        --argjson p "$parsed" --arg s "$url" --arg e "$expires_at" --arg d "$days" '
        {source: $s, registry_status: $p.registry_status,
         expires_at: (if $e == "" then null else $e end),
         days_remaining: (if $d == "" then null else ($d | tonumber) end)}')"
}

# --------------------------------------------------------------------- main

STARTED_AT="$(utc_now)"
for check in "${CHECKS[@]}"; do
    case "$check" in
        dns) check_dns ;;
        https | tls | http) web_check "$check" ;;
        mail_dns) check_mail_dns ;;
        registration) check_registration ;;
    esac
done
FINISHED_AT="$(utc_now)"

checks_json="$(printf '%s\n' "${CHECKS[@]}" | jq -R . | jq -cs .)"
next_json="$(printf '%s' "$NEXT_LINES" | jq -Rn '
    [inputs | select(. != "") | split("\t")]
    | if length == 0 then null
      else reduce .[] as [$c, $t] ({}; .[$c] += [$t]) end')"
endpoints_json="$(printf '%s\n' "${ENDPOINTS[@]}" | jq -R . | jq -cs .)"
jq -cs \
    --arg schema "$SCHEMA" --argjson version "$SCHEMA_VERSION" \
    --arg producer_version "$PROBE_VERSION" --arg label "$PROBE_LABEL" \
    --arg domain "$DOMAIN" --argjson endpoints "$endpoints_json" \
    --arg slot "$SLOT" --arg started "$STARTED_AT" --arg finished "$FINISHED_AT" \
    --arg revision "$CONFIG_REVISION" --argjson next_slots "$next_json" \
    --argjson checks "$checks_json" '
    {schema: $schema, schema_version: $version,
     producer: {name: "infraguard-domain-probe", version: $producer_version},
     probe_label: $label,
     config_revision: (if $revision == "" then null else ($revision | tonumber) end),
     domain: $domain, primary_endpoint: $domain,
     endpoints: $endpoints, slot: $slot,
     started_at: $started, finished_at: $finished,
     checks: $checks, next_slots: $next_slots, observations: .}' "$OBSERVATIONS" || exit 1
