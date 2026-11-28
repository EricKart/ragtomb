#!/bin/bash
# pg-replica: clone pg-primary on first start, then run as a hot standby.
# REPLICA_APPLY_DELAY (e.g. "3s") adds artificial replay lag via recovery_min_apply_delay.
set -euo pipefail

if [ ! -s "$PGDATA/PG_VERSION" ]; then
  echo "replica: cloning from pg-primary"
  until pg_basebackup \
      -d "host=pg-primary port=5432 user=replicator password=${REPLICATOR_PASSWORD}" \
      -D "$PGDATA" -Fp -Xs -R -w; do
    echo "replica: primary not ready, retrying in 1s"
    rm -rf "${PGDATA:?}"/*
    sleep 1
  done
  chmod 700 "$PGDATA"
fi

exec postgres \
  -c hot_standby=on \
  -c recovery_min_apply_delay="${REPLICA_APPLY_DELAY:-0}"
