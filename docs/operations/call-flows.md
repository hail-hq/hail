# Call flows in the voicebot

Internal runbook for how the voicebot runs a number's call flow. The public
contract is the call flow route in [openapi/openapi.yaml](../../openapi/openapi.yaml).

## Holding two lines apart

A forward ring dials every target into the caller's LiveKit room. Until a
target presses 1, that target hears only the prompt and the caller hears
only ringback. The voicebot does it with LiveKit track subscriptions:

- When a target leg picks up, `UpdateSubscriptions(subscribe=False)` takes
  the caller's track away from that leg, and that leg's track away from the
  caller.
- The voicebot publishes a ringback track. Only the caller is subscribed to
  it.
- The prompt is said on a track only that leg is subscribed to.
- Two legs that pick up at once never hear each other.
- `sip_dtmf_received` names the leg that pressed a key.
- Joining is the same call with `subscribe=True`, both ways.

Prove it once per carrier Hail dials out with, before relying on it. From
the repo root of a checkout whose `.env` holds the LiveKit project and the
carrier's outbound trunk:

```bash
uv run python scripts/ops/flow_leg_probe.py \
  --carrier twilio \
  --from +<a Hail number on that carrier> \
  --phone +<your first phone> \
  --phone +<your second phone> \
  --i-own-these-phones
```

Answer both phones and follow the prompts. The probe prints one PASS or
FAIL line per check (`destination`, `source_call_id`, `isolation`,
`ringback`, `dtmf`, `join`) and deletes its room. The report holds no phone
numbers or trunk ids, so it can go in a PR body as it is.

If `isolation` or `dtmf` fails on a carrier, the forward ring cannot rely
on one room for that carrier: stop and ask the owner.

### Results

| Carrier | Date | Result |
| ------- | ---- | ------ |
| twilio  |      | not run yet |
| telnyx  |      | not run yet |
| didww   |      | not run yet |
