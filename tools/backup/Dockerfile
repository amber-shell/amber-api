# OPS-02: database backups. The same Postgres as the db service (pg_dump must not be older than the database server),
# plus age (public key encryption) and rclone (upload to cloud storage outside the server).
# Versions are pinned exactly (image postgres:15.19-alpine3.24, Alpine 3.24 packages).
FROM postgres:15.19-alpine3.24

RUN apk add --no-cache age=1.3.2-r1 rclone=1.75.2-r0

COPY backup.sh restore.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/backup.sh /usr/local/bin/restore.sh

# Not a database server: the postgres image entrypoint is replaced with our backup loop
ENTRYPOINT []
CMD ["backup.sh"]
