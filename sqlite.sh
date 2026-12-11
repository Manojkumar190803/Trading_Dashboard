#!/usr/bin/env bash

set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
database_path="${SQLITE_DB_PATH:-${project_dir}/data/trading.db}"
action="${1:---help}"

usage() {
    printf '%s\n' \
        'Usage: ./sqlite.sh [--start|--status|--tables|--open|--help]' \
        '  --start, --status  Check that the existing SQLite database is readable' \
        '  --tables           List application database tables' \
        '  --open             Open the database in read-only interactive mode' \
        'SQLite is file-based and does not require a separate server.'
}

case "$action" in
    --help|-h)
        usage
        exit 0
        ;;
    --start|--status|--tables|--open)
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac

if [[ $# -gt 1 ]]; then
    usage >&2
    exit 2
fi

if ! command -v sqlite3 >/dev/null 2>&1; then
    printf '%s\n' 'Error: sqlite3 is not installed or is not in PATH.' >&2
    exit 1
fi

if [[ ! -f "$database_path" ]]; then
    printf 'Error: SQLite database not found: %s\n' "$database_path" >&2
    printf '%s\n' 'No database was created. Complete the data migration before continuing.' >&2
    exit 1
fi

case "$action" in
    --start|--status)
        result="$(sqlite3 -readonly "$database_path" 'PRAGMA quick_check;')"
        if [[ "$result" != 'ok' ]]; then
            printf 'SQLite integrity check failed: %s\n' "$result" >&2
            exit 1
        fi
        printf 'SQLite database is available: %s\n' "$database_path"
        printf '%s\n' 'Integrity check: ok' 'No database server needs to be started.'
        ;;
    --tables)
        exec sqlite3 -readonly "$database_path" \
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
        ;;
    --open)
        exec sqlite3 -readonly "$database_path"
        ;;
esac