# Model providers for coding-agent sessions

A coding-agent session in AISLE runs a pinned front end (Codex CLI 0.153.4)
whose model requests go through a controller-owned relay to one upstream: the
provider. The relay speaks the OpenAI Responses API only, counts and retains
every request, and is described in
[provider call admission](monolithic/provider-admission.md). This page lists
the upstreams that binding can name and what each is good for. It adds no
requirement and admits nothing by itself.

| Provider | `base_url` | Credential | Cost | Used for |
| --- | --- | --- | --- | --- |
| Hosted | `https://api.openai.com/v1`, or the ChatGPT-login upstream the pilot registrations name | API key or seeded login | metered, or bounded by the account | the confirmatory matched study and its pilots |
| Scripted fixture | loopback HTTP | none | none | acceptance tests; no model inference |
| Local model | loopback HTTP | none | none | exploratory work, so far the Agentic WAM P3 rehearsals |

A loopback provider sets `"requires_openai_auth": false`. The P3 launch tool
accepts a local provider only in the exact form `http://127.0.0.1:<port>/v1`
(not `localhost`, not a trailing slash).

## Local model

A local provider is an open-weight model served on this machine by a server
that implements `/v1/responses` with streaming and function calls. The one
tried so far is llama.cpp 1.1.0 serving Inkling 2 Mini (Apache 2.0, 17.6 GB,
32 GB of memory or more). Setup, the exact command and the rehearsal results
are in the [P3 participant launch note](agentic-wam-p3-participant-launch.md).

Why use it:

- **No API cost and no account limit**, so exploration is not rationed.
- **No credential in the session**: nothing is seeded into the front end's
  home and nothing has to be scrubbed afterwards.
- **No outside network**: the front end reaches only the relay, and the relay
  reaches only loopback.

What to know before relying on it:

- **It is a weaker participant than a hosted frontier model.** A failed
  session may say more about the model than about the treatment. Register
  local-model work as exploratory.
- **The server must cap reasoning and response length.** One protocol message
  from the front end is limited to 64 KiB, and an uncapped model exceeded it
  with a single reasoning passage. The tested limits are
  `--reasoning-budget 4096 -n 8192`.
- **The server needs a large context.** A long session filled 65,536 tokens
  and the cut-off response ended the session. The setting in use is
  `-c 262144`, about 25 GB of memory.
- **The relay does not attest the upstream.** The model file hash, the server
  build and its flags are part of the treatment, and a registration has to
  bind them. Generation is not seeded.
- **It is qualified only as far as it was run:** four unmeasured participant
  rehearsals through the relay with the pinned front end. No conformance
  profile, complete-coverage claim or measured session rests on it.
- **Speed:** about 35 tokens per second on an M3 Max, about 24 with a long
  context. Wall time, not tokens, is the binding budget.

## Choosing

Use a hosted provider when the result must stand as evidence about the
treatment and the registration names it. Use a local model to shake down a
pipeline, rehearse a protocol, or run an exploratory pilot whose report says
which model it used. Do not mix providers inside one comparison: both arms of
a matched pair get the same provider, model and settings.
