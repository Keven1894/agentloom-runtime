# Device default lanes (`dev/<device-id>`)

Without `--lane` (or `AGENTLOOM_SESSION_LANE`), a session normally continues the
shared `default` lane. An operator can opt agents into **device default lanes**,
so that each computer continues its own lane and two machines never overwrite
each other's resume point by accident:

    agentloom-session-service --device-lane-agent my-agent

## Resolution

1. The service authenticates the token first.
2. An explicit lane always wins, including an explicit `--lane default`.
3. If the lane is omitted and the agent is opted in, the service resolves it to
   `dev/<device-id>`. The device ID comes from the token's note, `device:<id>`,
   which the operator writes when issuing the token. The client cannot supply it.
4. A token with no device note gets `device_identity_required`. It never falls
   back to `default`. An explicit lane still works with such a token.
5. Agents that are not opted in keep `default`.

An admin token resolves a device lane only for its own agent.

## Stability

- **Host rename, network change, token rotation:** the lane follows the device
  key in the token note, not the host name or token ID. A rotated token issued
  for the same device continues the same lane.
- **Offline replay:** after a resume, the client remembers which lane the service
  chose. A checkpoint spooled offline is frozen to that lane and session, and a
  replay with another device's token still lands there. If the machine has never
  resumed, the entry keeps the lane omitted, and the replay resolves it with that
  machine's own token.
- **Legacy spool entries** written without a lane field replay into `default`, as
  before.
- **Old clients** always send an explicit `default`, so they keep working
  unchanged. Deploy the service before the clients: an older service does not
  resolve an omitted lane.

## The shared `default` lane after opting in

History in `default` stays where it is. Reach it by name
(`agentloom-session resume --lane default`) to read it or to continue it
deliberately.
