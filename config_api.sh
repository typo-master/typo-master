#!/bin/bash
# Configure an OpenAI-compatible API endpoint for local CLI runs.
#
# The key is NOT stored here. Export it in your own shell (or a gitignored
# file) and source this script for the endpoint/model only:
#
#   export OPENAI_API_KEY="<your key>"
#   source config_api.sh
#
# A previously committed key was removed from this file on 2027-01-01; it
# had been sitting in plaintext in a public repository, so treat it as
# compromised and revoke it at the provider.

: "${OPENAI_API_KEY:?OPENAI_API_KEY must be exported before sourcing config_api.sh}"

export OPENAI_BASE_URL="${OPENAI_BASE_URL:-https://coding.dashscope.aliyuncs.com/apps/anthropic}"
export OPENAI_MODEL="${OPENAI_MODEL:-kimi-k2.5}"
export LLM_ENABLED="true"

echo "API configured:"
echo "  Base URL: $OPENAI_BASE_URL"
echo "  Model: $OPENAI_MODEL"
if [ -n "$OPENAI_API_KEY" ]; then
    echo "  API Key: set (${#OPENAI_API_KEY} chars)"
else
    echo "  API Key: not set"
fi
