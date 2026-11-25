#!/bin/bash

# InfraGuard
# Domain monitoring: five-field cron schedules
#
# Sourced by domain-dispatch.sh. The dispatcher (which slots are due) and
# the preview (next runs shown before saving) both use these functions,
# so they follow exactly the same rules:
#
# - Fields: minute hour day-of-month month day-of-week. Numbers only.
#   Each field is a comma list of *, N or N-M, each with an optional
#   /STEP. N/STEP means N to the field's maximum in steps.
# - Day of week 0 and 7 are both Sunday.
# - When both day fields are restricted (neither starts with *), a day
#   matches if either matches, as in Vixie cron.
# - Times are wall-clock times in the configured timezone. A local time
#   that a daylight-saving change skips never runs. A local time that
#   happens twice runs twice, since each is a different UTC minute.
#
# A compiled schedule is kept in globals: CRON_MIN (60 characters of 0/1),
# CRON_HOUR (24), CRON_DOM (32, index 0 unused), CRON_MON (13, index 0
# unused), CRON_DOW (7), and CRON_DAY_AND (1 when either day field
# starts with *).

CRON_ERROR=""
CRON_BITS=""
CRON_MATCHES=()

# _cron_field SPEC LOW HIGH: CRON_BITS gets HIGH+1 characters of 0/1.
# Returns 1 when SPEC is not valid for the range.
_cron_field() {
    local spec="$1" low="$2" high="$3"
    local item range step a b v
    local -a items=() bits=()

    for ((v = 0; v <= high; v++)); do bits[v]=0; done
    [[ "$spec" =~ ^[0-9*/,-]+$ ]] || return 1
    [[ "$spec" != ,* && "$spec" != *, && "$spec" != *,,* ]] || return 1
    IFS=',' read -r -a items <<<"$spec"

    for item in "${items[@]}"; do
        step=1
        range="$item"
        if [[ "$item" == */* ]]; then
            range="${item%/*}"
            step="${item##*/}"
            [[ "$step" =~ ^[0-9]{1,2}$ ]] || return 1
            step=$((10#$step))
            ((step >= 1)) || return 1
        fi
        if [[ "$range" == "*" ]]; then
            a=$low
            b=$high
        elif [[ "$range" =~ ^([0-9]{1,2})-([0-9]{1,2})$ ]]; then
            a=$((10#${BASH_REMATCH[1]}))
            b=$((10#${BASH_REMATCH[2]}))
        elif [[ "$range" =~ ^[0-9]{1,2}$ ]]; then
            a=$((10#$range))
            b=$a
            [[ "$item" == */* ]] && b=$high
        else
            return 1
        fi
        ((a >= low && b <= high && a <= b)) || return 1
        for ((v = a; v <= b; v += step)); do bits[v]=1; done
    done

    CRON_BITS="$(IFS=; printf '%s' "${bits[*]}")"
}

# cron_compile EXPRESSION: set the CRON_* globals, or return 1 with
# CRON_ERROR explaining which field is wrong.
cron_compile() {
    local expression="$1"
    local -a fields=()
    local -a names=(minute hour day-of-month month day-of-week)
    local -a lows=(0 0 1 1 0)
    local -a highs=(59 23 31 12 7)
    local -a compiled=()
    local i

    CRON_ERROR=""
    if [[ ${#expression} -gt 64 || "$expression" == *$'\n'* ]]; then
        CRON_ERROR="schedule is longer than 64 characters or has several lines"
        return 1
    fi
    read -r -a fields <<<"$expression"
    if [[ ${#fields[@]} -ne 5 ]]; then
        CRON_ERROR="schedule needs 5 fields (minute hour day-of-month month day-of-week), got ${#fields[@]}"
        return 1
    fi
    for i in 0 1 2 3 4; do
        if ! _cron_field "${fields[i]}" "${lows[i]}" "${highs[i]}"; then
            CRON_ERROR="${names[i]} field '${fields[i]}' is not valid (allowed ${lows[i]}-${highs[i]}: *, N, N-M, /STEP, commas)"
            return 1
        fi
        compiled[i]="$CRON_BITS"
    done

    CRON_MIN="${compiled[0]}"
    CRON_HOUR="${compiled[1]}"
    CRON_DOM="${compiled[2]}"
    CRON_MON="${compiled[3]}"
    # Fold 7 (Sunday) into 0 and keep 0-6.
    CRON_DOW="${compiled[4]:0:7}"
    [[ "${compiled[4]:7:1}" == 1 ]] && CRON_DOW="1${CRON_DOW:1}"
    CRON_DAY_AND=0
    [[ "${fields[2]}" == \** || "${fields[4]}" == \** ]] && CRON_DAY_AND=1
    return 0
}

# valid_timezone NAME: a zone name with a zoneinfo file, no path tricks.
valid_timezone() {
    local zone="$1"
    [[ "$zone" =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ && ${#zone} -le 64 ]] || return 1
    [[ -f "/usr/share/zoneinfo/$zone" ]]
}

# _cron_day_hour_match H D MO W: the compiled hour, month and day fields
# accept this local hour.
_cron_day_hour_match() {
    local h="$1" d="$2" mo="$3" w="$4" dd ww
    [[ "${CRON_HOUR:h:1}" == 1 && "${CRON_MON:mo:1}" == 1 ]] || return 1
    dd="${CRON_DOM:d:1}"
    ww="${CRON_DOW:w:1}"
    if ((CRON_DAY_AND)); then
        [[ "$dd" == 1 && "$ww" == 1 ]]
    else
        [[ "$dd" == 1 || "$ww" == 1 ]]
    fi
}

# _cron_add EPOCH FIRST LAST LIMIT: keep EPOCH if inside the range.
# Returns 1 once LIMIT matches are held.
_cron_add() {
    (($1 >= $2 && $1 <= $3)) && CRON_MATCHES+=("$1")
    ((${#CRON_MATCHES[@]} < $4))
}

# cron_scan TIMEZONE FIRST LAST LIMIT: CRON_MATCHES gets the epoch
# seconds of the minutes from FIRST to LAST (epoch seconds, inclusive)
# that match the compiled schedule, oldest first, at most LIMIT.
#
# Local time is read once per UTC quarter hour, one `date` process per
# day scanned. Every current UTC offset and daylight-saving change is a
# multiple of 15 minutes, so the 15 minutes after a quarter-hour start
# share its offset and its local hour. A block that does not start on a
# local quarter hour (historical offsets) is read minute by minute.
cron_scan() {
    local zone="$1" first="$2" last="$3" limit="$4"
    local block chunk_end t list e m h d mo w s k done=0

    CRON_MATCHES=()
    first=$(((first + 59) / 60 * 60))
    block=$((first - first % 900))
    while ((block <= last && !done)); do
        chunk_end=$((block + 95 * 900))
        ((chunk_end > last)) && chunk_end=$last
        list=""
        for ((t = block; t <= chunk_end; t += 900)); do list+="@$t"$'\n'; done

        while read -r e m h d mo w s; do
            m=$((10#$m)); h=$((10#$h)); d=$((10#$d)); mo=$((10#$mo)); s=$((10#$s))
            if ((m % 15 == 0 && s == 0)); then
                _cron_day_hour_match "$h" "$d" "$mo" "$w" || continue
                for ((k = 0; k < 15; k++)); do
                    [[ "${CRON_MIN:m+k:1}" == 1 ]] || continue
                    _cron_add $((e + k * 60)) "$first" "$last" "$limit" || { done=1; break 2; }
                done
            else
                while read -r t m h d mo w; do
                    m=$((10#$m)); h=$((10#$h)); d=$((10#$d)); mo=$((10#$mo))
                    [[ "${CRON_MIN:m:1}" == 1 ]] || continue
                    _cron_day_hour_match "$h" "$d" "$mo" "$w" || continue
                    _cron_add "$t" "$first" "$last" "$limit" || { done=1; break 3; }
                done < <(for ((k = 0; k < 15; k++)); do printf '@%d\n' $((e + k * 60)); done |
                    TZ="$zone" date -f - '+%s %M %H %d %m %w')
            fi
        done < <(printf '%s' "$list" | TZ="$zone" date -f - '+%s %M %H %d %m %w %S')

        block=$((chunk_end + 900))
    done
}
