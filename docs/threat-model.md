---
reviewed: 2026-12-15
---
# Threat model

The broker is a Go HTTP proxy in front of Ollama or an OpenAI-compatible server. It runs as the `ollama-broker` systemd unit
(`deploy/broker.service`) on the GPU machine and serves a trusted home LAN. The repo is public.

## Assets
- The GPU and the models loaded in it. A caller that controls the broker decides who gets the GPU.
- Prompts and completions that pass through the proxy.
- The Plex token (`PLEX_TOKEN`), the upstream API keys (`UPSTREAM_API_KEY`, `BROKER_ROUTE_<N>_API_KEY`) and the control token (`BROKER_CONTROL_TOKEN`). They come from the environment only.
- The durable job store (SQLite, `internal/job/sqlite.go`) with queued job payloads and results.

## Entry points / trust boundaries
- E1 The interactive and batch listeners (`BROKER_INTERACTIVE_ADDR`, `BROKER_BATCH_ADDR`). LAN clients send Ollama or OpenAI requests. No credentials are required.
- E2 The control listener (`BROKER_CONTROL_ADDR`): `POST /control` changes the yield mode; `GET /metrics`, `/healthz` and `/status` are read-only.
- E3 The jobs API (`internal/job/api.go`): LAN clients submit and read long jobs.
- E4 The upstream model server and the Plex API. Their responses are untrusted input.
- E5 `/proc` on the host, read to detect games and transcodes.

## Threats
- T1 (E2, spoofing) A LAN device sets the mode to `serve` or `yield` and either stutters games or denies inference.
- T2 (E1, denial of service) A client floods the proxy or holds the GPU slot until other callers time out.
- T3 (E1, denial of service) One request body is huge and the proxy buffers all of it.
- T4 (E1, information disclosure) Prompts or tokens reach logs or metrics.
- T5 (E4, tampering) A model name or upstream response steers a request to an unintended backend.
- T6 (E3, tampering) A caller reads or cancels another caller's job.
- T7 (E5, spoofing) A process name that looks like a game or a Plex maintenance task forces a yield.
- T8 (E1, information disclosure) Traffic is read on the LAN, because the transport is plain HTTP.

## Mitigations
- T1 mitigated: `internal/admin/admin.go` requires a bearer token for `POST /control` when `BROKER_CONTROL_TOKEN` is set and accepts loopback callers only when it is not (ADR-0005). Tested in `internal/admin/admin_test.go`.
- T2 mitigated: the queue gate in `internal/queue` bounds in-flight work with `BROKER_MAX_INFLIGHT` and bounded waits per lane, and rejects instead of queueing without limit. Tested in the `internal/queue` tests. A LAN client can still use its share of the slots, which is accepted.
- T3 mitigated: `internal/httpx/peek.go` reads at most 64 KiB of a body to find the model, and a property test checks the bound in `internal/httpx/peek_property_test.go`.
- T4 mitigated: the upstream and route API keys are never logged (README configuration table), `internal/config/config.go` reads the keys from the environment and nothing else, and `.golangci.yml` keeps gosec on.
- T5 mitigated: `internal/backend/router.go` routes only to backends named in config, and `internal/backend/backend_test.go` covers the factory.
- T6 accepted risk: the jobs API has no per-caller identity. Every LAN client is trusted, as in ADR-0005. Anyone who can reach the batch port can see every job.
- T7 mitigated: Plex corroboration through the Plex session list, and a debounce on consecutive detections (ADR-0012). Tested in `internal/detect` and `internal/yield`.
- T8 accepted risk: transport is plain HTTP on the trusted LAN (ADR-0005). The token is a capability check, not confidentiality.

## LLM / agent threats
The broker fronts LLM servers for other services. It runs no agent and does not act on model output.
Source: OWASP Top 10 for LLM Applications 2026.
- Prompt injection: the broker never reads prompt text for decisions beyond the `model` field, so injected text cannot change broker behavior. Defense belongs to the calling service.
- Sensitive information disclosure: bodies pass through to the model server and are not logged. See T4 and T8.
- Excessive agency: none here. The broker has no tools and executes nothing from model output.
- Lethal trifecta: the broker holds private data (prompts) and external communication (calls to the model server and Plex), but it reads no untrusted content as instructions. That leg is cut because it executes nothing from model output.
