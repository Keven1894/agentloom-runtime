# Effect Gating

**Module:** `agentloom_runtime.execution` · **Since:** v0.2.0
**Specification:** [AgentLoom — Effect Gating](https://github.com/Keven1894/AgentLoom/blob/main/docs/builder/execution/effect-gating.md)

Run an agent on as many machines as you like; only the **master of record** produces outbound
effects (email, messages, dispatch to other agents, auto-replies, scheduled jobs that act). Every
other copy is a **follower**: it serves reads, dashboards and search, and refuses effects before any
handler runs.

## Adopting it

Your deployment supplies three things: how to read its registry, which tools have effects, and the
port this process serves on.

```python
from agentloom_runtime.execution import EffectGate, RoleResolver

def registry(agent_name):                      # your registry; may raise if unreachable
    row = db.execute("SELECT host, port FROM agents WHERE name = ?", (agent_name,)).fetchone()
    return (row[0], row[1]) if row else (None, None)

resolver = RoleResolver("my-agent", registry, bind_port=8765,
                        force_env="MY_AGENT_RUNTIME_ROLE", host_env="MY_AGENT_HOST_IP")
gate = EffectGate(resolver, denied_tools={"messages/send", "dispatch/call_tool"})

# Policy layer: at the tool-dispatch boundary
if (refusal := gate.check_tool(tool_name)):
    return error_result(refusal)               # clear, names the master, do not retry

# Transport layer: on the code that actually sends
@gate.gated("Sending the weekly digest")
def send_digest(): ...
```

## Rules the module enforces

| Situation | Role |
|---|---|
| Registry names this host (and port, if set) | master |
| Registry names another host, or the port differs | follower |
| Registry unreachable, or nothing claimed | follower (fail closed) |
| `force_env=follower` | follower |
| `force_env=master` | ignored with a warning: master is claimed in the registry, never by configuration |

The role is resolved **once** per process and cached, so a network partition cannot flip a running
process into master. Moving the master is a human handover: update the registry, confirm the old
host has stopped, re-point consumers.

## What it does not do

- It is **not failover**: the registry claim has no lease.
- It does **not deduplicate** a message the master sends twice when a model retries; that is
  intent-scoped idempotency, a separate mechanism.
