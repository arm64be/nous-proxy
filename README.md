# nous-proxy

Nous Portal OAuth → OpenAI-compatible API proxy.

Handles the full Nous Portal device-code OAuth lifecycle (token refresh, agent key minting) and re-exposes a stable OpenAI-compatible endpoint. Any OpenAI-compatible client can connect to it.

## Quick Start

```bash
# Install
pip install -e .

# Import existing Hermes auth (if you already have Nous tokens)
nous-proxy --import-auth ~/.hermes/auth.json

# OR run device code login
nous-proxy --login

# Start the proxy
nous-proxy --port 8000
```

## Usage with OpenAI clients

```bash
export OPENAI_BASE_URL=http://localhost:8000/v1
export OPENAI_API_KEY=nous-proxy  # any non-empty value works

# Now use any OpenAI-compatible tool as usual
curl http://localhost:8000/v1/models
```

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/v1/chat/completions` | Chat completions (streaming + non-streaming) |
| POST | `/v1/completions` | Legacy completions |
| GET | `/v1/models` | List available models |
| GET | `/v1/auth/status` | Auth diagnostics |
| GET | `/health` | Health check |

## Auth Flow

1. `nous-proxy --login` — runs device code flow (opens browser)
2. Tokens saved to `~/.nous-proxy/state.json`
3. On each request, proxy checks if tokens need refreshing
4. Access token refreshes automatically from refresh token
5. Agent key mints automatically when expiring

## Optional: Require API key on proxy

```bash
nous-proxy --api-key my-secret-key
# Then clients must send: Authorization: Bearer my-secret-key
```

## Configuration

All options available via CLI flags or environment variables:

| Env var | Default | Description |
|---------|---------|-------------|
| `NOUS_PORTAL_URL` | `https://portal.nousresearch.com` | Portal base URL |
| `NOUS_INFERENCE_URL` | `https://inference-api.nousresearch.com/v1` | Inference API URL |
| `NOUS_CLIENT_ID` | `hermes-cli` | OAuth client ID |
| `NOUS_SCOPE` | `inference:mint_agent_key` | OAuth scope |
| `NOUS_PROXY_HOST` | `127.0.0.1` | Bind host |
| `NOUS_PROXY_PORT` | `8000` | Bind port |
| `NOUS_PROXY_STATE` | `~/.nous-proxy/state.json` | State file path |
| `NOUS_PROXY_API_KEY` | (none) | Require API key for proxy requests |
