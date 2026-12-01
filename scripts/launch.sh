#!/usr/bin/env bash
# Launch franktheunicorn with docker compose.
#
# Local inference services (Ollama, llama.cpp, vLLM) are NOT started unless
# asked for. setup_llm can generate compose overrides for them
# (compose.ollama.yaml, compose.llama-cpp.yaml, compose.vllm.yaml); each one
# starts its server unconditionally and pulls a model, so picking them up just
# because the file exists meant every launch started Ollama and loaded a model
# onto the GPU, whether or not any configured backend used it.
#
# Usage:
#   ./scripts/launch.sh                      # foreground, no local inference
#   ./scripts/launch.sh -d                   # detached
#   ./scripts/launch.sh --build              # rebuild images first
#   ./scripts/launch.sh logs -f              # tail logs (any compose subcommand)
#   ./scripts/launch.sh --local-inference    # also start the generated
#                                            # Ollama / llama.cpp / vLLM overrides
#   FRANK_LOCAL_INFERENCE=1 ./scripts/launch.sh   # same, from the environment

set -euo pipefail

cd "$(dirname "$0")/.."

LOCAL_INFERENCE="${FRANK_LOCAL_INFERENCE:-0}"
ARGS=()
for arg in "$@"; do
    if [ "$arg" = "--local-inference" ]; then
        LOCAL_INFERENCE=1
    else
        ARGS+=("$arg")
    fi
done

COMPOSE_FILES=("-f" "compose.yaml")

skipped=()
for override in compose.ollama.yaml compose.llama-cpp.yaml compose.vllm.yaml; do
    if [ -f "$override" ]; then
        if [ "$LOCAL_INFERENCE" = "1" ]; then
            COMPOSE_FILES+=("-f" "$override")
        else
            skipped+=("$override")
        fi
    fi
done

echo "Compose files: ${COMPOSE_FILES[*]}"
if [ ${#skipped[@]} -gt 0 ]; then
    echo "Not starting local inference (${skipped[*]}); pass --local-inference to include it."
fi

# Default to "up" if no subcommand given; a leading flag (-d, --build) is
# an option to "up", not a subcommand.
if [ ${#ARGS[@]} -eq 0 ]; then
    exec docker compose "${COMPOSE_FILES[@]}" up
elif [[ "${ARGS[0]}" == -* ]]; then
    exec docker compose "${COMPOSE_FILES[@]}" up "${ARGS[@]}"
else
    exec docker compose "${COMPOSE_FILES[@]}" "${ARGS[@]}"
fi
