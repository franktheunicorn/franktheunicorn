#!/usr/bin/env bash
# Create .env and walk through the secrets it needs.
#
# Usage:
#   ./scripts/setup_env.sh     # what `make setup` runs when .env is missing
#
# scripts/setup.sh sources this for the helpers and setup_env_file /
# prompt_env_secrets. Every prompt is skippable; nothing is required to
# get the dashboard up in mock mode.

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m' # No Color

info()  { printf "${CYAN}%s${NC}\n" "$*"; }
ok()    { printf "${GREEN}%s${NC}\n" "$*"; }
warn()  { printf "${YELLOW}%s${NC}\n" "$*"; }
err()   { printf "${RED}%s${NC}\n" "$*" >&2; }

ask() {
    local prompt="$1" default="${2:-}"
    if [ -n "$default" ]; then
        printf "${BOLD}%s${NC} [%s] " "$prompt" "$default" > /dev/tty
    else
        printf "${BOLD}%s${NC} " "$prompt" > /dev/tty
    fi
    read -r answer < /dev/tty || answer=""
    echo "${answer:-$default}"
}

ask_secret() {
    # Like ask, but doesn't echo the key onto the screen (or into a scrollback).
    printf "${BOLD}%s${NC} " "$1" > /dev/tty
    read -rs answer < /dev/tty || answer=""
    printf '\n' > /dev/tty
    echo "$answer"
}

has_tty() { { : < /dev/tty; } 2>/dev/null; }

set_env() {
    # Safely set a key=value in .env without sed pattern injection.
    local key="$1" value="$2" file="${3:-.env}"
    local tmpfile
    tmpfile=$(mktemp "${file}.XXXXXX")
    grep -v "^${key}=" "$file" > "$tmpfile" 2>/dev/null || true
    printf '%s=%s\n' "$key" "$value" >> "$tmpfile"
    mv "$tmpfile" "$file"
}

env_value() { grep "^$1=" .env 2>/dev/null | cut -d= -f2- || true; }

validate_github_token() {
    # Validate a GitHub token by hitting GET /user and checking PR-listing scopes.
    local token="$1"
    if ! command -v curl &>/dev/null; then
        warn "curl not found — skipping GitHub token validation"
        return 0
    fi

    local response_headers
    response_headers=$(curl -sI \
        -H "Authorization: token ${token}" \
        -H "Accept: application/vnd.github+json" \
        https://api.github.com/user 2>/dev/null) || {
        warn "Could not reach api.github.com — skipping token validation"
        return 0
    }

    local http_code
    http_code=$(echo "$response_headers" | grep -i "^HTTP/" | tail -1 | awk '{print $2}')

    if [ "$http_code" != "200" ]; then
        err "GitHub token validation failed (HTTP $http_code)"
        err "Check that the token is correct and not expired."
        err "Create a new token at: https://github.com/settings/tokens/new"
        err "Required scopes: public_repo (public repos) or repo (private repos), read:org"
        return 1
    fi

    # Check granted scopes from X-OAuth-Scopes header (classic PATs only;
    # fine-grained PATs omit this header — skip scope check if absent).
    local granted_scopes
    granted_scopes=$(echo "$response_headers" | grep -i "^X-OAuth-Scopes:" | sed 's/^[^:]*: *//' | tr -d '\r')

    if [ -n "$granted_scopes" ]; then
        # Verify at least one of: repo, public_repo
        if ! echo "$granted_scopes" | grep -qE '(^|, )(repo|public_repo)(,|$)'; then
            err "Token is valid but lacks the scope needed to list pull requests."
            err "Granted scopes: ${granted_scopes:-'(none)'}"
            err "Add 'public_repo' (public repos) or 'repo' (private repos) at:"
            err "  https://github.com/settings/tokens"
            return 1
        fi
        ok "GitHub token is valid (scopes: ${granted_scopes})"
    else
        # Fine-grained PAT — no X-OAuth-Scopes header; can't verify scopes here.
        ok "GitHub token is valid (fine-grained PAT — ensure 'Pull requests: Read' permission is set)"
    fi
    return 0
}

infer_github_username() {
    # Extract the login from GET /user. Prints the username on stdout.
    local token="$1"
    if ! command -v curl &>/dev/null; then
        return 1
    fi
    local response
    response=$(curl -s \
        -H "Authorization: token ${token}" \
        -H "Accept: application/vnd.github+json" \
        https://api.github.com/user 2>/dev/null) || return 1
    # Extract login using grep+sed (avoids jq dependency)
    echo "$response" | grep -o '"login":"[^"]*"' | head -1 | sed 's/"login":"//;s/"//'
}

setup_env_file() {
    if [ ! -f .env ]; then
        cp .env.example .env
        ok "Created .env from .env.example (secrets only — it's gitignored)"
    else
        ok ".env already exists, keeping it"
    fi
}

prompt_github_token() {
    local token var val
    token=$(env_value FRANK_GITHUB_TOKEN)
    if [ -n "$token" ]; then
        ok "GitHub token already set in .env"
    elif has_tty; then
        # Never without a terminal: in CI $GITHUB_TOKEN is the job's, not yours.
        for var in GITHUB_TOKEN GH_TOKEN; do
            val="${!var:-}"
            if [ -n "$val" ]; then
                set_env FRANK_GITHUB_TOKEN "$val"
                ok "Borrowed \$$var (${val:0:4}****) as FRANK_GITHUB_TOKEN"
                token="$val"
                break
            fi
        done
    fi

    if [ -z "$token" ] && has_tty && command -v gh &>/dev/null \
        && val=$(gh auth token 2>/dev/null) && [ -n "$val" ]; then
        case "$(ask "You're logged in to the gh CLI — use its token? (Y/n):" "y")" in
            [nN]*) ;;
            *) set_env FRANK_GITHUB_TOKEN "$val"; ok "Saved your gh token to .env"; token="$val" ;;
        esac
    fi

    if [ -z "$token" ]; then
        echo ""
        info "GitHub token — lets frank read PRs (and, only when you click post, comment)."
        info "  1. Open https://github.com/settings/tokens/new?scopes=repo,read:org&description=franktheunicorn"
        info "  2. Pick an expiry, hit 'Generate token', copy the ghp_... value"
        info "  (public repos only? public_repo instead of repo is plenty)"
        if has_tty; then
            token=$(ask_secret "Paste it here (input hidden, Enter to skip):")
        fi
        if [ -n "$token" ]; then
            set_env FRANK_GITHUB_TOKEN "$token"
            ok "Saved FRANK_GITHUB_TOKEN to .env"
        else
            warn "No worries — set FRANK_GITHUB_TOKEN in .env whenever you're ready."
            return 0
        fi
    fi

    validate_github_token "$token" || warn "Saved anyway — fix FRANK_GITHUB_TOKEN in .env before running the worker."
    local login
    login=$(infer_github_username "$token" || true)
    if [ -n "$login" ]; then
        ok "Hi, $login 👋"
    fi
}

# (env var, provider, where to get one): the cloud providers setup_llm offers.
LLM_PROVIDERS=(
    "ANTHROPIC_API_KEY|Anthropic (Claude)|https://console.anthropic.com/settings/keys"
    "OPENAI_API_KEY|OpenAI|https://platform.openai.com/api-keys"
    "GOOGLE_API_KEY|Google Gemini|https://aistudio.google.com/app/apikey"
)

save_shell_llm_keys() {
    # Copy a key from your shell into .env so the worker sees it too; .env keeps its own value.
    local entry var label url val
    for entry in "${LLM_PROVIDERS[@]}"; do
        IFS='|' read -r var label url <<< "$entry"
        val="${!var:-}"
        if [ -n "$val" ] && [ -z "$(env_value "$var")" ]; then
            set_env "$var" "$val"
            ok "Saved \$$var from your shell to .env"
        fi
    done
}

prompt_llm_keys() {
    local entry var label url val
    save_shell_llm_keys
    # FRANK_LLM_API_KEY is what setup_llm saves for a custom endpoint (llm.apache.org etc).
    for var in FRANK_LLM_API_KEY ANTHROPIC_API_KEY OPENAI_API_KEY GOOGLE_API_KEY; do
        if [ -n "$(env_value "$var")" ]; then
            ok "LLM key $var is set — you're good"
            return 0
        fi
    done

    echo ""
    info "LLM API key — you only need one, and local models (Ollama, llama.cpp) need none."
    for entry in "${LLM_PROVIDERS[@]}"; do
        IFS='|' read -r var label url <<< "$entry"
        if ! has_tty; then
            info "  $var  ($label): $url"
            continue
        fi
        info "  $label — grab a key at $url"
        val=$(ask_secret "  $var (input hidden, Enter to skip):")
        if [ -n "$val" ]; then
            set_env "$var" "$val"
            ok "Saved $var to .env"
            return 0
        fi
    done
    if has_tty; then
        warn "Skipped all three — totally fine for mock mode or a local model."
        warn "Add a key to .env later, or re-run ./scripts/setup_env.sh"
    fi
}

prompt_env_secrets() {
    prompt_github_token
    prompt_llm_keys
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    set -euo pipefail
    cd "$(dirname "$0")/.."
    setup_env_file
    prompt_env_secrets
    echo ""
    ok "✨ .env is ready. Edit it any time — it's just KEY=value lines."
fi
