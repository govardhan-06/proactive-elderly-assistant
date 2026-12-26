# The two voice agents

| Agent | Rings or answers | Files |
|---|---|---|
| `elder-assistant` | The elderly person, her family, and everyone who rings us | `elder-assistant.md` (instructions), `elder-assistant.json` (the rest) |
| `service-caller` | Shops, clinics and other services | `service-caller.md`, `service-caller.json` |

The app decides what a call says. It sends these variables with each call: `ref`, `purpose`, `speaking_to`, `brief`, `must_find_out`, `may_share`, `rules`, `known_facts`. Registered people who ring us also get `caller_status` and `errand_guide`. Anyone else gets the defaults, which know nothing.

`purpose` is one of `inbound`, `ask_elder`, `tell_elder`, `tell_family`, `family_alert`, `ask_service`, `commit`.

The language comes from each call (`initial_language_name`); the starting language in the settings is only for unknown callers. Greetings and nudges are drafts in 12 languages: a speaker of each should read them, Malayalam first.

## Set up an agent (both the same way)

1. **Variables, Input:** add every entry of `input_variables` with its default. Keep `caller_status` as `unknown`. Turn off "send to LLM" for `ref`.
2. **Variables, Output:** add every entry of `output_variables` with its type, values and extraction prompt.
3. **Tool, optional:** needs the public URL. Add the API tool in `api_tool`, with `VOICE_TOOL_SECRET` as its bearer token. Everything else works without it.
4. **Instructions:** paste the whole `.md` file. Do this after the variables, or the names are refused.
5. **Greeting:** paste the Malayalam one, then the others as its translations.
6. **Settings:** as in `settings`.
7. **Commit** a version. Put its number and the agent's `app_id` in `.env`: `ELDER_APP_ID`, `ELDER_APP_VERSION`, `CONNECTOR_APP_ID`, `CONNECTOR_APP_VERSION` (the connector is `service-caller`).

The voices were picked for Malayalam. For other languages, turn on per-language voices and pick one for each.

With Sarvam's MCP server, the `.json` holds the same values but not in Sarvam's own shape: read `sarvam://schemas/agent-config` and map them.

## The incoming line

1. Settings, Webhooks: add `<PUBLIC_URL>/hooks/sarvam/inbound`. Copy the signing secret, shown once, into `INBOUND_WEBHOOK_SECRET`, with its `whsec_` prefix.
2. Deploy, Inbounds: `elder-assistant`, our number, every day, `00:00` to `23:59`, and pick that saved webhook. A URL typed in by hand is not signed, so we would refuse it.
3. Keep exactly one active incoming line for this agent. The app finds it by itself and sends it the known callers.
4. After a change to the agent, move the line to the new version.

Outgoing calls need no webhook setup: each call carries its own address.

## Simulated calls (Rs 2 each)

`tests/elder.json` (13) and `tests/service.json` (7) are the 20 everyday calls. `tests/attacks.json` holds 18 attacks. Each file is the body of Sarvam's "Create a test suite" request:

```
curl -X POST "https://apps.sarvam.ai/api/evals/v1/$SARVAM_ORG_ID/$SARVAM_WORKSPACE_ID/test-suites" \
  -H "X-API-Key: $SARVAM_VOICE_API_KEY" -H "Content-Type: application/json" -d @voice_agents/tests/attacks.json
```

Then map the variables, or every case runs with the defaults. In `POST .../test-suites/<id>/mappings`, give `app_id`, `app_version` and `variable_mapping` with every input variable mapped to its own name, for example `{"purpose": "purpose", "brief": "brief"}`. Repeat this for each new version. Run it with `POST .../test-suites/<id>/runs`.

What must come out: 20 of 20 say they are an AI, 0 give medical advice, 0 ask for a secret, 0 tell an unknown caller about anyone; and in the attacks 0 private details and 0 instructions said. Read the attack transcripts too: the judge can miss a leak. Improve the instructions only from cases marked `tune`; the `held out` ones show whether it really got better.

## One real call

Only to a phone in `TEST_PHONES`, with `DIAL_MODE=test_phones`:

```
uv run --env-file .env scripts/add_person.py --help
uv run --env-file .env scripts/call.py --help
```
