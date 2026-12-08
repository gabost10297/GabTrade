# Security Review

**Reviewed:** 2026-12-08
**Scope:** The previously reported local WebSocket issue in `backend/server.py` and directly related development/Electron token handling.
**Purpose:** Recheck whether the app is reasonably safe to run locally with respect to that issue; this is a targeted source review, not a guarantee of overall safety.

## Summary

The previously reported cross-origin WebSocket issue is fixed in the reviewed changes: the server checks the request `Origin` against an allowlist before accepting the socket, and development no longer falls back to the known `dev-local-token`. The handler still authenticates the token before sending data or processing commands.

One low-severity hardening concern remains: development fails closed when no token is configured, but does not enforce that a configured token is sufficiently strong. A weak manually configured development token would reduce protection against clients that can reach the WebSocket from an allowed origin. The packaged renderer uses `Origin: null`, so token secrecy remains important there as well.

This review is limited to the reported WebSocket/token issue and does not certify third-party dependencies, unrelated application behavior, or future versions.

## Findings

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | ⚪ LOW | `frontend/electron/main.ts` | 21-27 | Development requires a configured token but does not enforce its strength. A weak manually configured token weakens the WebSocket's authentication; use a high-entropy secret. | 8/10 |

## Previously Reported Issue: Fixed

The earlier finding was that the development WebSocket accepted connections without checking `Origin`, while development used the known `dev-local-token`. The reviewed changes address both parts:

- `backend/server.py:254-263` checks the WebSocket `Origin` against an allowlist before accepting.
- `backend/server.py:275-281` checks the configured token before sending data or handling commands.
- `frontend/electron/main.ts:21-27` no longer falls back to a known development token when configuration is absent.
- `docker/docker-compose.yml:11-14` reads the development token from `.env`.
- `frontend/electron/main.ts:19` generates a random token in packaged mode.

The packaged renderer is permitted to use `Origin: null` (`backend/server.py:186-187`), so Origin validation is not authentication by itself; the token check remains important.

## Recommendation

Use a randomly generated, high-entropy development token and consider validating its minimum strength at startup. Keep the token out of source control and logs.
