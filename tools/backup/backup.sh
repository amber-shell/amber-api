#!/bin/sh
# OPS-02: scheduled database backup - snapshot, check, encryption, off-server copy, report to the database.
#
# age encryption with a public key: there is NO private key on the server, so copies stolen from the server or the cloud
# cannot be read without the owner's key. Off-server copy - rclone to cloud storage.
#
# Variables (docker-compose.yml -> backup service):
#   BACKUP_AGE_RECIPIENT   age public key (age1...). Without it no backup is made (there are no unencrypted copies)
#   BACKUP_EVERY_HOURS     how often (default 6)
#   BACKUP_KEEP_LOCAL      how many recent copies to keep in /backups (default 28 = a week at 6 h)
#   BACKUP_RCLONE_REMOTE   where to upload, e.g. "offsite:ambershell-backups" (empty - local only);
#                          storage settings - RCLONE_CONFIG_OFFSITE_* variables (see .env.example)
#   BACKUP_KEEP_REMOTE_DAYS  how many days to keep copies in the cloud (default 30)
#   BACKUP_NAME            file name prefix (default ambershell-<ENV>)
#   PGHOST/PGUSER/PGPASSWORD/PGDATABASE - database access
set -u

EVERY_HOURS="${BACKUP_EVERY_HOURS:-6}"
KEEP_LOCAL="${BACKUP_KEEP_LOCAL:-28}"
KEEP_REMOTE_DAYS="${BACKUP_KEEP_REMOTE_DAYS:-30}"
REMOTE="${BACKUP_RCLONE_REMOTE:-}"
NAME="${BACKUP_NAME:-ambershell-${ENV:-dev}}"
DIR=/backups

log() { echo "[BACKUP] $(date -u '+%Y-%m-%d %H:%M:%S') $*"; }

# Short safe error text for JSON (no quotes, backslashes or newlines)
clean() { printf '%s' "$1" | tr -d '"\\' | tr '\n\r\t' '   ' | cut -c1-300; }

# Write a mark to system_state (key, JSON). A database error - log only: the backup matters more than the report.
put_state() {
    printf "INSERT INTO system_state (key, value, updated_at) VALUES (:'k', :'v'::json, now() AT TIME ZONE 'utc') \
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at;\n" \
        | psql -q -v ON_ERROR_STOP=1 -v k="$1" -v v="$2" >/dev/null 2>&1 \
        || log "could not write mark $1 to the database (database unavailable or has no tables yet)"
}

fail() {
    msg=$(clean "$1")
    log "ERROR: $msg"
    put_state backup_last_try "{\"at\": \"$(date -u +%Y-%m-%dT%H:%M:%S)\", \"ok\": false, \"error\": \"$msg\", \"every_hours\": $EVERY_HOURS}"
    rm -f "${TMP:-/nonexistent}" "${OUT:-/nonexistent}.part"
    return 1
}

run_once() {
    if [ -z "${BACKUP_AGE_RECIPIENT:-}" ]; then
        fail "BACKUP_AGE_RECIPIENT is not set - no backup without a public key"; return 1
    fi
    ts=$(date -u +%Y%m%d-%H%M%S)
    TMP="/tmp/${NAME}-${ts}.dump"
    OUT="${DIR}/${NAME}-${ts}.dump.age"

    # 1. Snapshot. -Fc - pg_restore compressed format (can be restored fully or selectively)
    err=$(pg_dump -Fc -Z 6 -f "$TMP" 2>&1) || { fail "pg_dump: $err"; return 1; }
    # 2. The copy is readable: pg_restore sees the table of contents and table data
    tables=$(pg_restore --list "$TMP" 2>/dev/null | grep -c "TABLE DATA") || true
    if [ "${tables:-0}" -lt 1 ]; then fail "the snapshot is unreadable (pg_restore --list: 0 tables)"; return 1; fi
    # 3. Public key encryption; the unencrypted snapshot is deleted immediately
    err=$(age -r "$BACKUP_AGE_RECIPIENT" -o "${OUT}.part" "$TMP" 2>&1) || { fail "age: $err"; return 1; }
    rm -f "$TMP"
    mv "${OUT}.part" "$OUT"
    size=$(wc -c < "$OUT" | tr -d ' ')
    sha=$(sha256sum "$OUT" | cut -d' ' -f1)
    log "done: $(basename "$OUT"), ${size} bytes, tables with data: ${tables}"

    # 4. Off-server copy
    offsite="off"; offsite_err=""
    if [ -n "$REMOTE" ]; then
        if err=$(rclone copyto "$OUT" "${REMOTE}/$(basename "$OUT")" 2>&1); then
            offsite="ok"
            log "uploaded: ${REMOTE}/$(basename "$OUT")"
            rclone delete "$REMOTE" --min-age "${KEEP_REMOTE_DAYS}d" --include "${NAME}-*.dump.age" >/dev/null 2>&1 \
                || log "could not delete old copies in the cloud (harmless, will retry next time)"
        else
            offsite="failed"; offsite_err=$(clean "$err")
            log "ERROR uploading to the cloud: $offsite_err"
        fi
    fi

    # 5. Locally - only the last KEEP_LOCAL copies
    ls -1t "${DIR}/${NAME}"-*.dump.age 2>/dev/null | tail -n +"$((KEEP_LOCAL + 1))" | while read -r old; do
        rm -f "$old"
    done

    now=$(date -u +%Y-%m-%dT%H:%M:%S)
    put_state backup_last_ok "{\"at\": \"$now\", \"file\": \"$(basename "$OUT")\", \"size\": $size, \"sha256\": \"$sha\", \"tables\": $tables, \"offsite\": \"$offsite\", \"every_hours\": $EVERY_HOURS}"
    put_state backup_last_try "{\"at\": \"$now\", \"ok\": true, \"offsite\": \"$offsite\", \"offsite_error\": \"$offsite_err\", \"every_hours\": $EVERY_HOURS}"
}

mkdir -p "$DIR"
log "started: every ${EVERY_HOURS} h, keeping ${KEEP_LOCAL} locally, cloud: ${REMOTE:-none}"
# Wait for the database (after all services restart)
until pg_isready -q; do sleep 2; done

if [ "${1:-}" = "--once" ]; then
    run_once; exit $?
fi

while true; do
    # Do not take an extra snapshot after every restart: if a fresh copy exists - wait until it is due
    newest=$(ls -1t "${DIR}/${NAME}"-*.dump.age 2>/dev/null | head -n 1)
    wait_s=0
    if [ -n "$newest" ]; then
        age_s=$(( $(date +%s) - $(stat -c %Y "$newest") ))
        wait_s=$(( EVERY_HOURS * 3600 - age_s ))
    fi
    if [ "$wait_s" -gt 0 ]; then
        log "a fresh copy exists ($(basename "$newest")), next in $((wait_s / 60)) min"
        sleep "$wait_s"
    fi
    # Success - the next round waits until due by itself (by the fresh file's time); error - retry in 15 min.
    if ! run_once; then
        log "retry in 15 min"
        sleep 900
    fi
done
