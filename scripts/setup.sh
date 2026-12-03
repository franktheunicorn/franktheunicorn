#!/usr/bin/env bash
# Guided setup script for franktheunicorn.
#
# Usage:
#   ./scripts/setup.sh             # Interactive guided setup
#   ./scripts/setup.sh --docker    # Skip to Docker setup
#   ./scripts/setup.sh --local     # Skip to local dev setup
#   ./scripts/setup.sh --mock      # Local setup in mock/demo mode (no API keys)

set -euo pipefail

# --- Helpers ----------------------------------------------------------------

# shellcheck source=scripts/setup_env.sh
source "$(dirname "$0")/setup_env.sh"

portable_sed_i() {
    # macOS BSD sed requires -i '' while GNU sed uses -i alone.
    if sed --version 2>/dev/null | grep -q 'GNU'; then
        sed -i "$@"
    else
        sed -i '' "$@"
    fi
}

set_yaml_value() {
    # Set a top-level key in a YAML file, portable across GNU and BSD sed.
    # Uses a temp-file approach for inserts to avoid BSD sed '1i' incompatibility.
    local key="$1" value="$2" file="$3"
    if grep -q "^${key}:" "$file" 2>/dev/null; then
        portable_sed_i "s/^${key}: .*/${key}: ${value}/" "$file"
    else
        local tmpfile
        tmpfile=$(mktemp "${file}.XXXXXX")
        printf '%s: %s\n' "$key" "$value" > "$tmpfile"
        cat "$file" >> "$tmpfile" 2>/dev/null || true
        mv "$tmpfile" "$file"
    fi
}

# --- Parse flags ------------------------------------------------------------

MODE=""
MOCK_MODE=""

for arg in "$@"; do
    case "$arg" in
        --docker) MODE="docker" ;;
        --local)  MODE="local" ;;
        --mock)   MOCK_MODE="true" ;;
        --help|-h)
            echo "Usage: $0 [--docker|--local] [--mock]"
            echo ""
            echo "  --docker   Set up with Docker Compose (quickest start)"
            echo "  --local    Set up for local Python development"
            echo "  --mock     Use mock/demo mode (no API keys needed)"
            echo ""
            echo "Without flags, the script runs an interactive guided setup."
            exit 0
            ;;
        *)
            err "Unknown flag: $arg"
            exit 1
            ;;
    esac
done

# --- Banner -----------------------------------------------------------------

echo ""
printf "${BOLD}franktheunicorn setup${NC}\n"
echo "Local-first AI code review assistant for open-source maintainers"
echo "================================================================"
echo ""

# --- Pre-flight checks ------------------------------------------------------

info "Checking prerequisites..."

errors=0

# Git
if command -v git &>/dev/null; then
    ok "  git: $(git --version | head -1)"
else
    err "  git: not found (required)"
    errors=$((errors + 1))
fi

# Python (only strictly required for local mode, but check anyway)
PYTHON_CMD=""
for cmd in python3.12 python3.11 python3; do
    if command -v "$cmd" &>/dev/null; then
        py_version=$("$cmd" --version 2>&1 | sed -n 's/.*Python \([0-9]*\.[0-9]*\).*/\1/p')
        py_major=$(echo "$py_version" | cut -d. -f1)
        py_minor=$(echo "$py_version" | cut -d. -f2)
        if [ "$py_major" -ge 3 ] && [ "$py_minor" -ge 11 ]; then
            PYTHON_CMD="$cmd"
            ok "  python: $($cmd --version) ($cmd)"
            break
        fi
    fi
done
if [ -z "$PYTHON_CMD" ]; then
    warn "  python: 3.11+ not found (required for local dev, not needed for Docker)"
fi

# Docker
if command -v docker &>/dev/null; then
    ok "  docker: $(docker --version | head -1)"
    HAS_DOCKER=true
else
    warn "  docker: not found (optional, needed for Docker setup)"
    HAS_DOCKER=false
fi

# Ollama
if command -v ollama &>/dev/null; then
    ok "  ollama: found (optional, for local LLM)"
    HAS_OLLAMA=true
else
    info "  ollama: not found (optional, for local LLM)"
    HAS_OLLAMA=false
fi

# llama.cpp
if command -v llama-server &>/dev/null; then
    ok "  llama.cpp: found (optional, for local LLM)"
else
    info "  llama.cpp: not found (optional, for local LLM)"
fi

# Claude CLI (optional review backend)
if command -v claude &>/dev/null; then
    ok "  claude CLI: found (optional, review backend)"
    HAS_CLAUDE_CLI=true
else
    info "  claude CLI: not found (optional, https://docs.claude.com/en/docs/claude-code)"
    HAS_CLAUDE_CLI=false
fi

# Snowflake code review CLI (optional review backend)
if command -v snowflake-code-review &>/dev/null; then
    ok "  snowflake-code-review: found (optional, review backend)"
    HAS_SNOWFLAKE_REVIEW=true
else
    info "  snowflake-code-review: not found (optional, review backend)"
    HAS_SNOWFLAKE_REVIEW=false
fi

# CodeRabbit CLI (optional review backend)
if command -v coderabbit &>/dev/null; then
    ok "  coderabbit: found (optional, review backend)"
    HAS_CODERABBIT=true
else
    info "  coderabbit: not found (optional, https://docs.coderabbit.ai/cli)"
    HAS_CODERABBIT=false
fi

# ssh client — only meaningful if the operator wants to run review CLIs
# on a remote build box. We don't fail if missing; just surface it.
if command -v ssh &>/dev/null; then
    HAS_SSH=true
else
    info "  ssh: not found (optional, required only for remote CLI execution)"
    HAS_SSH=false
fi

# Export so child Python processes can make informed defaults.
export FRANK_SETUP_HAS_CLAUDE_CLI="$HAS_CLAUDE_CLI"
export FRANK_SETUP_HAS_SNOWFLAKE_REVIEW="$HAS_SNOWFLAKE_REVIEW"
export FRANK_SETUP_HAS_CODERABBIT="$HAS_CODERABBIT"
export FRANK_SETUP_HAS_SSH="$HAS_SSH"

echo ""

if [ "$errors" -gt 0 ]; then
    err "Missing required tools. Please install them and try again."
    exit 1
fi

# --- Choose setup mode ------------------------------------------------------

if [ -z "$MODE" ]; then
    echo "How would you like to set up franktheunicorn?"
    echo ""
    echo "  1. Docker (recommended for trying it out)"
    echo "     Runs in containers. Configure API keys for live PR ingestion."
    echo ""
    echo "  2. Local development"
    echo "     Python virtualenv, editable install, full guided configuration."
    echo ""
    choice=$(ask "Choose [1/2]:" "1")
    case "$choice" in
        1|docker|d) MODE="docker" ;;
        2|local|l)  MODE="local" ;;
        *)          MODE="docker" ;;
    esac
    echo ""
fi

# ============================================================================
# Docker setup
# ============================================================================

if [ "$MODE" = "docker" ]; then
    if [ "$HAS_DOCKER" = false ]; then
        err "Docker is not installed. Install Docker and try again,"
        err "or re-run with: $0 --local"
        exit 1
    fi

    info "Setting up with Docker Compose..."

    setup_env_file

    # Create operator config if missing
    mkdir -p config/active/projects
    if [ ! -f config/active/operator.yaml ]; then
        cp config/examples/operator.yaml config/active/operator.yaml
        ok "Created config/active/operator.yaml from examples"
    else
        ok "config/active/operator.yaml already exists, keeping it"
    fi

    # Ask about mock mode
    if [ -z "$MOCK_MODE" ]; then
        echo ""
        echo "Mock mode uses fixture data so you can explore the dashboard"
        echo "without a GitHub token or API keys."
        echo ""
        use_mock=$(ask "Start in mock mode? (y/N):" "n")
        case "$use_mock" in
            [yY]*) MOCK_MODE="true" ;;
            *)     MOCK_MODE="false" ;;
        esac
    fi

    save_shell_llm_keys
    if [ "$MOCK_MODE" != "true" ]; then
        prompt_github_token
    fi

    # Source .env so docker compose can resolve ${VAR} references and
    # setup_llm can detect API keys.
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a

    # --- LLM backend configuration (via Docker container) ---------------------

    echo ""
    if [ "$MOCK_MODE" = "true" ]; then
        info "You can pre-configure LLM backends now for when you switch to real mode."
    else
        info "Configuring LLM backends..."
    fi
    echo "This wizard sets up which AI models to use for code review."
    echo ""

    info "Building Docker image (this may take a minute on first run)..."
    docker compose build web

    docker compose run --rm -v "$(pwd)/.env:/app/.env" web python manage.py setup_llm --docker
    echo ""

    # Persist the mock_mode choice into operator.yaml (created/updated by setup_llm above).
    if [ "$MOCK_MODE" = "true" ]; then
        set_yaml_value "mock_mode" "true" config/active/operator.yaml
        ok "Set mock_mode: true in config/active/operator.yaml"
    else
        set_yaml_value "mock_mode" "false" config/active/operator.yaml
    fi

    echo ""
    echo "================================================================"
    ok "Setup complete!"
    echo "================================================================"
    echo ""
    echo "Next steps:"
    echo ""
    echo "  ${BOLD}Start the services:${NC}"
    echo "    ./scripts/launch.sh"
    echo "    # Dashboard: http://localhost:7742"
    echo "    # Local inference (Ollama/llama.cpp/vLLM) starts only with:"
    echo "    #   ./scripts/launch.sh --local-inference"
    echo ""
    echo "  ${BOLD}Configuration:${NC}"
    echo "    config/active/operator.yaml  (app config, LLM backends)"
    echo "    .env                         (API keys, secrets)"
    echo ""
    if [ "$MOCK_MODE" = "true" ]; then
        echo "  ${BOLD}Switch to real mode later:${NC}"
        echo "    Edit config/active/operator.yaml: set mock_mode: false"
        echo "    Add API keys to .env"
        echo "    Re-run: ./scripts/setup.sh --docker"
        echo ""
    fi
    exit 0
fi

# ============================================================================
# Local development setup
# ============================================================================

if [ -z "$PYTHON_CMD" ]; then
    err "Python 3.11+ is required for local development."
    err "Install Python 3.11+ and try again, or use: $0 --docker"
    exit 1
fi

info "Setting up local development environment..."
echo ""

# --- Secrets file (before make setup, so it doesn't warn) ------------------

setup_env_file

# --- Virtualenv + dependencies via Make ------------------------------------

do_install=$(ask "Install dependencies now? (Y/n):" "y")
if [[ "$do_install" =~ ^[yY] ]] || [ -z "$do_install" ]; then
    if [ -f Makefile ]; then
        info "Running 'make setup' (creates venv, installs deps, runs migrations)..."
        set -x
        make setup
        set +x
        ok "make setup complete"
        # shellcheck disable=SC1091
        source .venv/bin/activate
    else
        # Fallback if Makefile doesn't exist
        if [ ! -d ".venv" ]; then
            info "Creating virtualenv with $PYTHON_CMD..."
            "$PYTHON_CMD" -m venv .venv
            ok "Created .venv"
        else
            ok "Virtualenv .venv already exists"
        fi

        # shellcheck disable=SC1091
        source .venv/bin/activate
        ok "Activated virtualenv"

        info "Installing dependencies (this may take a minute)..."
        set -x
        pip install -e ".[dev]" --quiet
        set +x
        ok "Dependencies installed"
    fi
else
    warn "Skipping dependency install. Run 'make setup' manually later."
    if [ -d ".venv" ]; then
        # shellcheck disable=SC1091
        source .venv/bin/activate
        ok "Activated existing virtualenv"
    else
        warn "No existing .venv found, so local Python setup steps will be skipped."
        info "Next steps:"
        info "  1. Run 'make setup' to create the virtualenv and install dependencies."
        info "  2. Re-run ./scripts/setup.sh --local (or ./scripts/setup.sh)."
        exit 0
    fi
fi
echo ""

# --- Mock mode vs real mode -------------------------------------------------

if [ -z "$MOCK_MODE" ]; then
    echo ""
    echo "franktheunicorn can run in two modes:"
    echo ""
    echo "  Real mode  — connects to GitHub and an LLM provider."
    echo "               Requires a GitHub token and at least one API key."
    echo ""
    echo "  Mock mode  — uses fixture data, no API keys needed."
    echo "               Great for exploring the dashboard and running tests."
    echo ""
    use_mock=$(ask "Start in mock mode? (y/N):" "n")
    case "$use_mock" in
        [yY]*) MOCK_MODE="true" ;;
        *)     MOCK_MODE="false" ;;
    esac
fi

save_shell_llm_keys
if [ "$MOCK_MODE" = "false" ]; then
    prompt_github_token
fi

echo ""

# --- Data directory + migrations --------------------------------------------

mkdir -p data
if [ ! -f Makefile ]; then
    # Only run migrations if make setup didn't already handle it
    info "Setting up database..."
    python manage.py migrate --verbosity 0
    ok "Database ready"
fi
echo ""

# --- LLM backend configuration (single wizard handles everything) ----------
if [ "$MOCK_MODE" = "true" ]; then
    info "You can pre-configure LLM backends now for when you switch to real mode."
else
    info "Configuring LLM backends..."
fi
echo "This wizard sets up which AI models to use for code review."
echo ""

# Source .env so setup_llm can detect API keys written earlier in this script.
if [ -f .env ]; then
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

python manage.py setup_llm
echo ""

# Persist the mock_mode choice into operator.yaml (created by setup_llm above).
if [ "$MOCK_MODE" = "true" ]; then
    set_yaml_value "mock_mode" "true" config/active/operator.yaml
    ok "Set mock_mode: true in config/active/operator.yaml"
fi

# --- Verification -----------------------------------------------------------

echo ""
info "Verifying setup..."

# Quick import check
if python -c "import franktheunicorn" 2>/dev/null; then
    ok "  Package imports successfully"
else
    warn "  Package import failed — check installation"
fi

# Check migrations
if python manage.py showmigrations --plan 2>/dev/null | grep -q '\[X\]'; then
    ok "  Database migrations applied"
else
    warn "  Some migrations may be pending"
fi

echo ""

# --- Done -------------------------------------------------------------------

echo "================================================================"
ok "Setup complete!"
echo "================================================================"
echo ""
echo "Next steps:"
echo ""
echo "  ${BOLD}Start the dashboard:${NC}"
echo "    make serve                         # or: python manage.py runserver"
echo "    # Open http://localhost:7742"
echo ""
echo "  ${BOLD}Start the worker (separate terminal):${NC}"
echo "    make worker                        # or: python manage.py run_worker"
echo ""
echo "  ${BOLD}Run tests:${NC}"
echo "    make check                         # lint + typecheck + tests"
echo "    make test                          # tests only"
echo ""
if [ "$MOCK_MODE" = "true" ]; then
    echo "  ${BOLD}Switch to real mode later:${NC}"
    echo "    Edit config/active/operator.yaml: set mock_mode: false"
    echo "    Add API keys to .env (referenced via \${VAR} in operator.yaml)"
    echo "    Re-run: ./scripts/setup.sh --local"
    echo ""
fi
echo "  ${BOLD}Configure projects and workspaces:${NC}"
echo "    See docs/install.md for full configuration guide"
echo ""
echo "  ${BOLD}Or use Docker instead:${NC}"
echo "    docker compose up"
echo ""
