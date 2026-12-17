# Third-party gateway source notice

`gateway/muse-gateway/` vendors the Python source of
[Echiiiro453/muse-gateway](https://github.com/Echiiiro453/muse-gateway)
at commit `eccd53daca26afc2328accdcec853565d5405385` (2026-12-16),
used under the MIT License. The full license text and copyright notice
are in `gateway/muse-gateway/LICENSE` and must ship with any distribution.

Only runtime files were vendored (`server.py`, `muse/*.py`,
`requirements.txt`, `LICENSE`); tests, docs, Docker files and scripts
were not copied.

## Audit summary (2026-12-17, before vendoring)

- Network destinations in the vendored code: `https://muse.ai`
  (session/token endpoints) and `wss://hatch.metaaivm.com/v1/noise`
  (Noise XX + protobuf channel). No telemetry/analytics endpoints found.
- The optional media proxy can fetch generated-media URLs; the workbench
  starts the sidecar with `MUSE_MEDIA_PROXY=0` to disable it.
- The optional "presence" feature (read-only local file commands reachable
  from account conversations) is off by default upstream; the workbench
  also forces `MUSE_PRESENCE=0`.
- No subprocess/eval/exec usage in the vendored code; the gateway itself
  does not execute local tools, it only translates `client.invoke` events
  into OpenAI `tool_calls` for the calling client.
- File writes are confined to its state directory (sessions, node ids,
  response store, media cache) and the cookie file it is pointed at
  (session-cookie rotation). The workbench points all of these into a
  per-account directory under the app userData folder.
- The HTTP API binds loopback by default, requires a Bearer/x-api-key,
  enforces a Host allowlist and sends no CORS headers.

This is an unofficial, experimental protocol implementation. It is not
affiliated with or endorsed by Meta, may stop working when the upstream
protocol changes, and using it may conflict with the service terms.
Only use it with your own accounts, at your own risk.
