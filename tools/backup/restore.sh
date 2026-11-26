#!/bin/sh
# OPS-02: restoring the database from an encrypted copy.
#
#   restore.sh <copy> [database]
#     <copy>     - a file in /backups (name or path), the word latest (the freshest in /backups)
#                  or remote:<name> / remote:latest (download from the BACKUP_RCLONE_REMOTE cloud)
#     [database] - where to restore (default ambershell_restore_<time>).
#
# The age private key is the file /key/backup.key (mount the key folder only for the duration of the restore,
# `-v <key folder>:/key:ro`); the key is never kept on the server.
#
# Protection: restoring is allowed only into a NEW or EMPTY database (no tables). The script never writes over a live
# database - so a test restore can never damage working data. A real disaster on a clean machine: the ambershell
# database there is empty - restore straight into it.
set -eu

KEY="${BACKUP_AGE_KEY_FILE:-/key/backup.key}"
REMOTE="${BACKUP_RCLONE_REMOTE:-}"
NAME="${BACKUP_NAME:-ambershell-${ENV:-dev}}"
SRC="${1:-}"
TARGET="${2:-ambershell_restore_$(date -u +%Y%m%d_%H%M%S)}"

die() { echo "[RESTORE] ERROR: $*" >&2; exit 1; }
log() { echo "[RESTORE] $*"; }

[ -n "$SRC" ] || die "specify a copy: restore.sh latest | <file> | remote:latest | remote:<name> [database]"
[ -r "$KEY" ] || die "no private key $KEY - mount the key folder: -v <folder>:/key:ro"
case "$TARGET" in *[!a-zA-Z0-9_]*) die "database name - Latin letters, digits and _ only";; esac

# 1. Where the copy is
case "$SRC" in
    remote:*)
        [ -n "$REMOTE" ] || die "BACKUP_RCLONE_REMOTE is not set"
        want="${SRC#remote:}"
        if [ "$want" = "latest" ]; then
            want=$(rclone lsf "$REMOTE" --include "${NAME}-*.dump.age" | sort | tail -n 1)
            [ -n "$want" ] || die "no ${NAME}-*.dump.age copies in the cloud"
        fi
        FILE="/tmp/$want"
        log "downloading ${REMOTE}/${want}"
        rclone copyto "${REMOTE}/${want}" "$FILE"
        ;;
    latest)
        FILE=$(ls -1t /backups/"${NAME}"-*.dump.age 2>/dev/null | head -n 1) || true
        [ -n "$FILE" ] || die "no ${NAME}-*.dump.age copies in /backups"
        ;;
    /*) FILE="$SRC" ;;
    *) FILE="/backups/$SRC" ;;
esac
[ -r "$FILE" ] || die "no file $FILE"
log "copy: $(basename "$FILE"), sha256 $(sha256sum "$FILE" | cut -d' ' -f1)"

# 2. Decrypt (to a temporary file in the container) - before touching any database: wrong key -> nothing is created
PLAIN="/tmp/restore-$$.dump"
trap 'rm -f "$PLAIN"' EXIT
age -d -i "$KEY" -o "$PLAIN" "$FILE" || die "cannot decrypt: wrong key or corrupted file"
pg_restore --list "$PLAIN" >/dev/null || die "decrypted, but the snapshot is unreadable"

# 3. Where to: only a new or empty database
until pg_isready -q; do sleep 2; done
exists=$(psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$TARGET'")
if [ "$exists" = "1" ]; then
    tables=$(psql -d "$TARGET" -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'")
    [ "$tables" = "0" ] || die "database $TARGET is not empty ($tables tables) - not restoring over existing data"
else
    createdb "$TARGET"
fi

# 4. Restore
pg_restore --no-owner --exit-on-error -d "$TARGET" "$PLAIN"
log "restored into database $TARGET"

# 5. What is inside - compare with expectations by eye
psql -d "$TARGET" -c "SELECT version_num AS schema_version FROM alembic_version;"
psql -d "$TARGET" -c "SELECT
  (SELECT count(*) FROM users) AS users,
  (SELECT count(*) FROM deals) AS deals,
  (SELECT count(*) FROM deal_events) AS events,
  (SELECT count(*) FROM chain_operations) AS operations,
  (SELECT count(*) FROM incidents) AS incidents,
  (SELECT max(created_at) FROM deal_events) AS last_event_utc;"
