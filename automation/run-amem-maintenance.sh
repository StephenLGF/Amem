#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
export TZ="Asia/Shanghai"
export AMEM_DISTILL_BACKEND=tb
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
export AMEM_DAILY_MAX_PER_RUN="${AMEM_DAILY_MAX_PER_RUN:-10}"
export AMEM_DISTILL_CHUNK_SIZE="${AMEM_DISTILL_CHUNK_SIZE:-12000}"
export AMEM_DISTILL_MAX_CHUNKS="${AMEM_DISTILL_MAX_CHUNKS:-2}"
# TB worker HTTP read timeout is 120s. Leave room to return the model error.
export AMEM_LLM_TIMEOUT="${AMEM_LLM_TIMEOUT:-105}"
export AMEM_MOARK_RETRY_MODEL="${AMEM_MOARK_RETRY_MODEL-DeepSeek-V4.1-Flash-1214}"
cd "$REPO_ROOT"
exec python3 -m amem.maintenance
