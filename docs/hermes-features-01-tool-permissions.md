# HERMES FEATURES 01 — Can per-tool allow/ask/deny rules enforce fleet rules without agent memory?

**Card:** t_173988a7 · **Question:** can the per-tool `allow`/`ask`/`deny` rules of
Hermes v1.1.x enforce our rules so they do not depend on an agent remembering
them? · **Answered from:** the shipped v1.1.1 tree (tag `v1.1.1`), not release
notes. All `file:line` references are into that tag.

**One-line verdict:** yes for the tool-call path, with a named ceiling —
`approvals.tools` is a hard, config-side, model-invisible gate on *tool
dispatch*, and a refusal never hangs a kanban worker; it is NOT an OS boundary,
so anything a worker could reach through `terminal`/`execute_code` with
binaries and credentials on its host needs containment below the tool layer.

## 1. The mechanism, as shipped in v1.1.1

The engine is `approval/tool_policy.py` (315 lines). Config surface — one key,
per profile, in `<HERMES_HOME>/profiles/<name>/config.yaml`:

```yaml
approvals:
  tools:
    <rule>: allow | ask | deny
```

Rule grammar (`tool_policy.py:2-9`, `_TARGETED` at `:52`):

- tool name or fnmatch glob, matched **case-insensitively** on the full tool
  name (`matches()` at `:77-85`): `send_message`, `mcp__bc__*send*`,
  `connectors__*gmail*__*`;
- optionally narrowed to ONE argument value: `tool(arg=glob)`, e.g.
  `send_message(target=telegram:*)`. The arg match (`_arg_texts` at `:97-141`)
  is deliberately wide: the whole string, each element of a list, each value of
  a nested mapping, and — for recipient-shaped strings — every extracted
  address token, so a denied recipient cannot hide behind a display name or a
  co-recipient;
- values are exactly `allow` / `ask` / `deny`; anything else is a
  `ToolPolicyUnavailable` fault → the call is blocked (§fail-closed).

Invariants, all pinned in the module docstring (`:17-28`) and verified in
`tests/approval/test_tool_policy.py`:

1. **Strictest matching rule wins** — deny > ask > allow. Specificity never
   loosens: `{tool: allow, "tool(arg=bad)": deny}` denies `bad` (§proof §4) —
   this is exactly the "one environment closed, another open" shape.
2. **Ask is bound to the exact invocation** — the approval grant key carries a
   digest of the canonical args (`_invocation_digest` at `:254-256`), so
   approving one call never covers a call with different args.
3. **Fail-closed** — unreadable/unparseable config keeps its
   last-known-good policy; a policy that cannot be established at all blocks
   the call with a generic message (§proof §5). The model never sees the
   config error text — it goes to `hermes logs`.

Enforcement points — this is why it doesn't depend on agent memory:

- the agent loop: `agent/tool_executor.py:703-708`
  (`_dispatch_authorized_once`);
- direct callers: the innermost dispatch `tools/calls.py:432`
  (`_execute_tool._policy_refusal`) — i.e. `execute_code`'s in-process tool
  RPC, Tool Search `tool_call` re-dispatch, and connector batches all hit the
  same wall;
- judged on the FINAL args, after plugin `modify` hooks and `tool_execution`
  middleware rewrite them (`tool_policy.py:11-15`), and "the decision is this
  code's, never a model's: the smart-approval reviewer is not consulted and no
  text the model reads can change it."

Bypass resistance: a `deny` match never runs — "not even with `--yolo` or
`approvals.mode: off`" is in the refusal string itself (`:299-301`); an `ask`
fires even under yolo and is never auto-approved, and
`delegation.subagent_auto_approve: true` does not cover it (docs
`user-guide/security.md`, "Per-tool policy").

Dry-run preview (no config change needed to audit):
`hermes approvals test --tool <name> --args '<json>'` prints the invocation as
redacted, the verdict, the deciding rule and every matched rule; exit
`0` allow / `2` ask / `3` deny (`explain_tool_call` at `:229-247` is the same
engine).

### What a kanban worker sees when refused — no hang

Kanban workers are single-query sessions (`hermes_cli/kanban_worker_client.py`
uses the `quiet_single_query` trailer; docs `user-guide/features/kanban.md`:
"…neither can a `hermes chat -q` it runs or a Kanban worker (under
`approvals.single_query_mode: deny`)"). Therefore, with the shipped defaults:

- **deny** → the tool call returns an error string immediately, mid-turn:
  `BLOCKED: this '<tool>' call matches the user's approvals.tools deny rule
  "<rule>" (config.yaml). It cannot run, not even with --yolo or
  approvals.mode: off. Do NOT retry it, and do not reach the same target
  another way.`
- **ask** → with nobody to answer (any `-q`/cron/unattended context) the gate's
  `no_human_block_message` returns at once: `BLOCKED: '<tool>' matches the
  approvals.tools ask rule "<rule>" and no user is present to approve it. Do
  NOT retry; report that it needs the user's approval.` It does **not** block
  for the approval timeout — verified live (§proof §3).

So a worker neither hangs nor "forgets": the refusal is a tool error in its
transcript with an explicit do-not-retry instruction.

## 2. The four fleet rules

Naming note: rule keys match the tool's registered name string, so the exact
globs below must be grounded against the live tool schema of the profile that
ships each connector/MCP server (`hermes approvals test --tool` +
`tools-reference.md`); shapes shown with `<...>` placeholders are the ones to
ground, not guessed values.

### (a) Business Central: one environment closed, another open — **possible**, when the environment is visible in the tool name or in one argument

Two shapes, pick by how the BC surface is exposed:

- *per-environment server/name*: two MCP servers (or two toolsets) per
  environment → name-globs:

  ```yaml
  approvals:
    tools:
      "mcp__bc_<prod-server>__*": deny        # environment fully closed
      # <sandbox-server> tools: no rule — absent means allow
  ```

- *one surface, env as an argument*: one arg-scoped deny:

  ```yaml
  approvals:
    tools:
      "mcp__bc__*(environment=<prod-company-id>)": deny
  ```

  (one `arg=` per rule; the arg must carry the environment identity — a
  per-connection id, company/env code — as an explicit argument).

**Limit:** a tool that selects its environment from server-side config, a
session opened earlier, or a value not present in the final args is invisible
to this layer — no arg, no match. Then the enforceable move is the
one-surface-one-server split (deny the prod server's tools), or containment
under the tool layer (§3).

### (b) Cluster tools only for the main orchestrator and hscc-orch — **possible, as per-profile denies**

There is no global allowlist that opens a capability for a named set of
profiles: absence of a rule = allow, so "only for these two" is expressed as
the inverse — write the deny into every OTHER profile's config:

```yaml
# every generated profile EXCEPT the two permitted ones
approvals:
  tools:
    "<cluster tool glob>": deny
```

The two permitted profiles simply carry no rule. Recommended belt: also list
the toolsets under `agent.disabled_toolsets` (`user-guide/configuration.mdx:
1156-1177`) in the other profiles so the tools are not even in those models'
schemas — but the *enforcement* is the deny rule, since disabled visibility
alone is a schema effect, not a dispatch gate.

**Where hscc writes it:** the profile-provisioning path that materialises each
`<HERMES_HOME>/profiles/<name>/config.yaml` (the generator described in
`docs/FLEET.md`; `hscc-cluster` writes profile config via its apply path —
ground the exact call-site when implementing). A single fleet policy source
(one YAML mapping of rule→verb + the two exempt profiles) rendered per profile
at provision time is the smallest durable wiring; `hscc doctor` then verifies
with the dry-run CLI per profile.

### (c) No mail or Teams tool for anybody — **possible, and the cheapest of the four**

Deny-by-name-glob, written to every profile template:

```yaml
approvals:
  tools:
    "mcp__<mail-server>__*": deny
    "connectors__<mail-connector>__*": deny   # hosted connectors are tools too:
    "connectors__<teams-connector>__*": deny  # names are connectors__<connector>__<tool>
    "<builtin-mail-ish tool>": deny            # e.g. himalaya/mail CLIs are terminal, not tools — see §3
```

Connector tool naming is confirmed shipped (`tools/calls.py:595` validates
`connectors__<connector>__{tool}`). Defence-in-depth: an uninstalled/un-
connected connector exposes no tool at all — the deny rule's job is to stay
true when a future card installs or reconnects one, which is exactly the
"does not depend on an agent remembering" property asked for.

### (d) Sandbox publish only for one profile — **possible, same per-profile split, with a verb choice**

Two enforcement grades:

- *hard close for everyone else*: `"publish": deny` (or the sandbox-unsafe
  subset `"publish(target=<non-sandbox-glob>)": deny`) in every other
  profile; the permitted profile carries the arg-scoped deny for everything
  but sandbox:

  ```yaml
  # the one permitted profile — fnmatch has no general negation, so
  # enumerate the closed environments instead of inverting a glob:
  approvals:
    tools:
      "publish(target=<prod>)": deny
      "publish(target=<staging>)": deny
  ```

  (fnmatch globs have no general negation — list the closed environments, or
  invert per §(a): per-environment names/servers.)
- *gate, not close*: `"publish": ask` fleet-wide. In attended sessions a person
  confirms each publish (grant bound to exact args — approving sandbox never
  approves prod); in kanban/cron/-q contexts it degrades to the instant
  no-human BLOCK (§1), i.e. an unattended worker can never publish without a
  human. This composes with a per-profile allow-free sandbox default better
  than a whitelist, and is the shape to prefer if attended publishes should
  stay possible at all.

The inverse-allow trap to avoid: pairing `publish: ask` with
`publish(target=sandbox): allow` still asks — the strictest match decides
(verified, §proof §3/§6). An `allow` can never buy back a match an ask/deny
also covers.

## 3. Does a terminal command walk around it? — **yes; plan for it**

`approvals.tools` guards tool dispatch only. The shipped docs are explicit for
the sibling command layer (`user-guide/security.md:212`): "Deny rules are a
shell-command policy, not a complete shell interpreter or an OS capability
sandbox… Do not use a basename deny rule as a guarantee that a capability
cannot be reached by other means. For containment, use OS permissions and an
isolated backend with appropriately restricted mounts, credentials, and
network access." Concretely, for each rule above:

| rule | walk-around via terminal/execute_code | mitigations that are still tool/command-layer (imperfect) | the real boundary |
|---|---|---|---|
| (a) BC env | an MCP tool is an HTTP/SDK call; `curl`/SDK against the same endpoint with the host's credentials walks around a tool deny | `approvals.deny` command globs for the client binaries; keep the prod credential out of the worker's env/`.env` | credential isolation per profile/host: the token that names the prod env must not exist where the deny lives |
| (b) cluster | an agent with `ssh`/cluster CLIs and the node's key/tailnet reach does exactly what the denied tool did | the existing fleet command-law pattern (single allow-list for cluster CLIs — same shape as `cluster-net-tools` Law 1); `approvals.deny` for `ssh`/`kubectl`-class commands is a tripwire, not a wall | cluster credentials (ssh keys, kubeconfigs, tailscale identity) absent from non-orchestrator hosts/profiles; cluster reach routed through the orchestrator as the fleet rule already says |
| (c) mail/Teams | a `curl` to the mail API, an SMTP client — same as (a) | command-layer denies; no mail tokens in env | never install the credential for profiles that must not mail |
| (d) publish | a publish API call via `curl`/CLI | the `git`-floor precedent applies: v1.1.1's attended-turn / unattended-turn remote-write floors already refuse merge/push-to-default/release writes when nobody is present (security.md "Remote repository writes with nobody present") | publish credentials held only by the permitted profile's host |

Two honest notes:

- `execute_code` / `browser_exec` run Python whose `subprocess`/`requests`
  never pass the tool layer's `approvals.tools` — gateway-context sessions ask
  for the whole script up front, and the unattended deny modes decide it at
  once (`user-guide/security.md:392-396`). With `cron_mode: deny` etc. (the
  shipped defaults) an unattended worker cannot silently approve its own
  script, but an *attended* local session's viewer-typed turn does run Python
  file/process ops unprompted — same OS-boundary reasoning.
- The rule key is a **name string**. Renamed/aliased registrations, new
  connectors with different prefixes, or a plugin re-registering the tool
  under a new name walk around an old glob. Fleet hygiene: re-run the
  dry-run audit (below) after any connector/plugin/MCP install, and prefer
  deny-at-the-credential over deny-at-the-name where the credential exists.

## 4-5. Proof (scratch HERMES_HOME; nothing live touched)

Method: the v1.1.1 tag checked out to a scratch dir, a scratch
`HERMES_HOME/` with a `config.yaml` under it, three dummy tools registered at
runtime, calls pushed through the real dispatch funnel
(`tools.calls.handle_function_call`) with the interpreter of the fleet venv.
Raw outputs below (trimmed only of ANSI).

Config used (`$PROOF_HOME/config.yaml`):

```yaml
approvals:
  tools:
    dummy_fetch: allow
    dummy_send: allow
    "dummy_send(recipient=victim@blocked.example)": deny
    "dummy_publish(env=sandbox)": allow
    "dummy_publish": ask
```

1. **ALLOW** — `handle_function_call("dummy_fetch", {"url": "https://example.invalid/a"})`
   → ran; handler result returned (`{"ran": "dummy_fetch", ...}`).
2. **DENY (arg-scoped)** — `("dummy_send", {"recipient": "victim@blocked.example", "body": "hi"})` →
   `{"error": "BLOCKED: this 'dummy_send' call matches the user's approvals.tools deny rule \"dummy_send(recipient=victim@blocked.example)\" (config.yaml). It cannot run, not even with --yolo or approvals.mode: off. Do NOT retry it, and do not reach the same target another way."}`
   — handler never ran.
3. **ASK under a kanban/single-query context** (`HERMES_SINGLE_QUERY_SESSION=1`,
   the context kanban workers run in) — `("dummy_publish", {"env": "sandbox"})` →
   `{"error": "BLOCKED: 'dummy_publish' matches the approvals.tools ask rule \"dummy_publish\" and no user is present to approve it. Do NOT retry; report that it needs the user's approval."}`
   returned **immediately** (process exit 0, no approval-timeout wait). Note
   also that the `dummy_publish(env=sandbox): allow` rule did not loosen the
   bare `dummy_publish: ask` — invariant 1, live.
   (Same call in an attended-shaped context instead returned the
   "Asking the user for approval" pending-prompt message — an ask only
   resolves when a person can answer.)
4. **Recipient obfuscation** — `("dummy_send", {"recipient": "Bob, Jr <victim@blocked.example>"})`
   → identical DENY (address-token extraction, `tool_policy.py:124-141`).
5. **Fail-closed** — second scratch home with `dummy_send: sometimes` (invalid
   verb): the call is refused with the generic
   `BLOCKED: 'dummy_send' was not run because the per-tool approval policy (approvals.tools in config.yaml) could not be evaluated; call blocked. Do NOT retry; …`
6. **Dry-run engine** — `explain_tool_call("dummy_send", {"recipient": "victim@blocked.example"})`
   → `verdict: deny`, `deciding_rules: ["dummy_send(recipient=victim@blocked.example)"]`,
   `matched: [dummy_send=allow, dummy_send(recipient=…)=deny]` — the same
   output `hermes approvals test --tool --args` prints, exit-code 3.

## 6. Proposed cards (not created here — route via the orchestrator)

1. **tool-policy: fleet deny-template source.** One reviewed YAML mapping of
   `approvals.tools` rules (rules b/c/d, grounded tool-name globs) + a per-role
   exemption list, as a versioned hscc input (same governance as the profile
   SOUL layers).
2. **tool-policy: render into profiles.** Profile-provisioning apply path
   writes the mapping into each non-exempt `config.yaml` (merge-safe: preserve
   hand-added keys), idempotent, tested against a scratch HERMES_HOME.
3. **tool-policy: doctor + dry-run audit.** `hscc doctor` check per profile:
   config parses, `approvals.tools` present, and a table of dry-run verdicts
   (`hermes approvals test --tool … --args …`) for a golden call set; red on
   any expected-deny turning allow (catches renamed tools/added connectors).
4. **tool-policy: BC surface decision.** Ground how the Business Central
   surface exposes its environment (server-per-env vs arg) and pick §2(a)
   shape (b)/(a) accordingly — prerequisite for the prod-server deny glob.
5. **upstream-ask (small):** fnmatch has no general negation, so
   "publish anywhere EXCEPT this glob" needs enumeration; worth a note to
   hermes upstream only if enumeration proves brittle in practice.

## Status

**live** (t_173988a7) — mechanism verified against tag `v1.1.1` and live proof
runs 2026-12-27. Ground all `<...>` globs against the live tool schema before
shipping any deny-template (card 1/3).
