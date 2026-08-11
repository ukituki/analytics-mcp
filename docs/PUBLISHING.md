# Security checklist before making this repository public

Project: **analytics-selfhosted-mcp** (unofficial). Official upstream: https://github.com/googleanalytics/google-analytics-mcp

- [ ] `.env` is not tracked (`git check-ignore -v .env`)
- [ ] `application_default_credentials.json` is not tracked
- [ ] `client_secret_*.json` is not tracked
- [ ] `.cursor/mcp.json` is not tracked (use `.cursor/mcp.json.example` only)
- [ ] README / docs use placeholders (`YOUR_WORKSPACE`, `YOUR_MCP_API_KEY`), not live keys
- [ ] Rotate `MCP_API_KEY` if it was ever pasted into chat, tickets, or old docs; update Modal secret + Cursor headers
- [ ] Prefer a GA Viewer **service account** JSON in Modal over a user ADC refresh token
- [ ] `git status` / `git ls-files` shows no credential filenames before first push
- [ ] Optional: enable secret scanning on the GitHub repo

Quick verify:

```bash
git status --ignored
git ls-files | rg -i 'env|secret|credential|mcp\.json$' || true
```
