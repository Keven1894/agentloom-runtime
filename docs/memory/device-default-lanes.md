# Optional device default lanes (`dev/<device-id>`)

By default, omitting `--lane` (and `AGENTLOOM_SESSION_LANE`) resolves to the
shared `"default"` lane so existing instances keep their historical continuity.

An operator can opt specific agents into **device default lanes** on
`SessionService` (`device_lane_agents={"my-agent"}`), or on the command line with
`agentloom-session-service --device-lane-agent my-agent` (repeatable; `'*'` opts in every agent):

## Resolution order

1. **Authenticate and authorize first**: the service verifies the caller's token
   before resolving any lane.
2. **Explicit lane always wins**: passing `--lane <name>` or setting
   `AGENTLOOM_SESSION_LANE`—including explicit `--lane default`—always targets
   that exact lane. Clients talking to a remote service keep an omitted lane
   distinct from an explicit `"default"`.
3. **Per-agent default lane policy** (when lane is omitted):
   - **Shared (default)**: resolves to `"default"`.
   - **Device (`device_lane_agents`)**: resolves to `dev/<stable-device-id>`
     using a server-side device mapping (`device_resolver(principal)` or a
     `device:<id>` prefix on the token's `note`).
   - **Fail closed on unknown device**: if an opted-in agent omits `lane` while
     using a token with no verified device mapping, the service returns
     `device_identity_required` instead of silently falling back to `"default"`.

## Stability and offline replay

- **Host renames and credential rotations do not split lanes**: because the
  lane derives from the server-side stable `device_id` rather than `host_hint`
  or `token_id`, renaming a machine or rotating its token continues on the same
  `dev/<stable-device-id>` lane.
- **Offline spool replay never switches lanes**: when a client resumes on a
  device default lane and later checkpoints offline, the spool pins the concrete
  resolved lane (`dev/<stable-device-id>`) in `target.lane` and `identity.lane`.
  Flushing later—even after token rotation—delivers only to that original lane
  and session.
- **Privacy**: `checkpoint_capabilities` reports a caller's own `default_lane`
  only and never exposes another agent's device list or mappings.
