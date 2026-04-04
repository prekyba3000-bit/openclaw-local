# Proxy follow-up fixtures

Capture a **real** rewritten follow-up (better than hand-written JSON):

1. Run the proxy with `PROXY_DUMP_FOLLOWUP=1` and complete one tool → non-empty summary turn.
2. **Copy immediately** — `/tmp` is cleared on reboot:

   ```bash
   cp /tmp/followup_<ts>.json tests/fixtures/golden_followup.json
   ```

3. Commit. The dump includes `tools_stripped: true` so you know this payload is already sanitized; replay it **against the upstream API** or tests, not through the proxy again (avoid double-strip).

Tune thresholds and re-capture when the model or router changes.
