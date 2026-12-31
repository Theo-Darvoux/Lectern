#!/bin/sh

set -e

export PYTHONPATH="${PYTHONPATH:-/app}"

# The API container applies the migrations.
echo "Waiting for database and migrations..."
python scripts/wait_for_db.py --migrated

echo "Starting worker..."
exec "$@"
