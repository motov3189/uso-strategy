#!/usr/bin/env bash
set -euo pipefail
PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"
if [[ ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
    printf '请先运行 ./scripts/install.sh\n' >&2
    exit 1
fi
if [[ "${1:-}" == "daemon" ]]; then
    shift
    exec "$PROJECT_DIR/.venv/bin/python" -m uso_strategy.daemon "$@"
fi
exec "$PROJECT_DIR/.venv/bin/python" -m uso_strategy.ui.app "$@"
