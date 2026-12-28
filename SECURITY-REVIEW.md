# Security and Privacy Review

**Reviewed:** 2026-12-28  
**Scope:** Default branch and relevant public Git history.

## Findings

| Severity | Location | Finding | Confidence |
|---|---|---|---|
| Medium | `backend/app.py:139-153`, `304-374`, `420-432`, `476-478` | Memory-reading and state-changing API routes have no authentication or authorization. The server defaults to `127.0.0.1`, but `MEMLAYERS_HOST` can expose it on other interfaces. If exposed, an unauthenticated client could read or modify memory data. | 8/10 |
| Medium | Public Git commit metadata, including commit `72206859fb29` | A personal QQ email address is present in public author/committer metadata (`3419…@qq.com`). | 10/10 |

**Status**

1. **Fixed** — commit `5f29b33` (unreleased, after v0.1.0). Optional bearer-token auth via `MEMLAYERS_TOKEN` on all API routes (401 when missing/wrong; `/` and `GET /health` exempt), plus a startup gate that refuses non-loopback `MEMLAYERS_HOST` without a token (exit code 2). Verified by `tests/test_auth.py`; see README 「安全说明」 and CHANGELOG 「未发布」. Notes: the startup gate reads the `MEMLAYERS_HOST` environment variable used by `python -m backend.app`; launching via `uvicorn backend.app:app --host ...` bypasses the gate and expects the operator to set `MEMLAYERS_TOKEN`. `/docs` and `/openapi.json` expose only the API schema and are not token-protected.
2. **Fixed** — Git history rewritten: author and committer email `3419…@qq.com` replaced with `muotisi661@users.noreply.github.com` across the 9 affected commits (author names, commit messages, and file contents unchanged; `HEAD` tree SHA unchanged). Tag `v0.1.0` was re-pointed to the rewritten commit and force-pushed, and the `v0.1.0` Release was re-created. Notes: pre-rewrite commit hashes (including `7220685`) no longer exist on the remote; copies already fetched or cached by others are outside our control (see Recommendations).

## Recommendations

- Keep the API bound to loopback unless access controls are in place. Add authentication and authorization before exposing it through a network interface or reverse proxy.
- If the email address should not be public, replace it in future commits and consider rewriting affected Git history. Rewriting history cannot remove copies already fetched or cached by others.

## Review notes

- No API keys, access tokens, passwords, private keys, or `.env` contents were confirmed in the reviewed default branch.
- The sample persona in `sample-vault/kernel/user.md` is identified by the project as fictitious demonstration data.
- The API exposure finding depends on deployment configuration; the default loopback binding is not itself a network exposure.
