# Call duration limits

Set `max_duration_seconds` on the agent or workspace. A call runs through
three steps:

1. **Soft end.** Shortly before the limit, the agent gets a private note
   (never spoken): finish the task, confirm the outcome details it still
   needs (a reference or case number, amounts, dates), or add time with
   `extend_call`. The note waits for both sides to be quiet for one second,
   so it never talks over the other person, and is skipped in the last 10
   seconds. It comes 2 minutes before the limit, or a quarter of the limit
   for calls shorter than 8 minutes. After an extension it comes again
   before the new end, at most half of the time then left.
2. **Extension.** `extend_call` adds 1 to 10 minutes per use, and at most
   10 minutes per call in total. The API adds only what the workspace's
   plan minutes and balance pay for. It prices the whole call with the new
   limit, the way a call start does (per-call fee from the plan first),
   against what no other call holds, and replaces the call's balance hold
   with that (cents and plan minutes as one pair) before the voicebot moves
   its deadline. It refuses when the price is unknown, once a handover dial
   was approved (that hold also pays for the contact's line), and on
   browser calls. `calls.max_duration_seconds` grows with it, so the sweepers do
   not close a call that still runs. The added minutes are billed like the
   rest of the call. A call whose `tools` list leaves out `extend_call`
   cannot be extended.
3. **Hard end.** At the limit (extended or not) the worker says a short
   goodbye, allows up to 10 seconds for it, then deletes the room. Room
   deletion is retried and falls back to removing the room's phone legs,
   so the phone call really ends. A successful handover starts the
   separate handover limit, which cannot be extended.

Outbound SIP legs also receive LiveKit's native `max_call_duration` at
creation. This timer includes ringing and cannot be changed after the
dial, by a handover or by `extend_call`. The worker still enforces the
limits; the native timer is a larger backstop that does not depend on the
worker or later room API requests.

| Leg / configuration | Native budget |
| --- | --- |
| Caller without an eligible transfer or `extend_call` | Agent limit + 80s ringing + 30s hangup grace |
| Caller with `extend_call` | Above + 600s (the most a call can be extended) |
| Caller with an eligible transfer | Above + handover limit + 25s pickup checks |
| New handover contact | Handover limit + 30s ringing + 25s pickup checks + 30s grace |
| Agent limit disabled (`0`) | Omit the caller limit; a later handover leg still receives its own positive limit |
| Inbound caller | Existing trunk policy; this change does not alter shared inbound trunks |

For a 300-second agent limit, an ordinary outbound call without
`extend_call` receives a 410-second native backstop, and 1010 seconds with
it. With an eligible 1800-second handover and `extend_call`, its caller
leg receives 2835 seconds and the new contact leg receives 1885 seconds.
No extra handover time is reserved when `transfer_call` is excluded,
targets are absent, or all targets are already on the call. Omitting the
native field retains LiveKit's existing defaults; it does not request an
unlimited SIP call.

The 25-second pickup budget covers a 15-second silence check and a
10-second settle check. The hangup grace covers goodbye playback and
bounded room teardown. Native expiry can appear as a normal hangup;
LiveKit's disconnect reason does not identify it as Hail's limit.

Implementation: [shared budgets and constants](../../core/hailhq/core/call_limits.py),
[the extend_call tool](../../core/hailhq/core/agent_tools/extend_call.py),
[the extension route](../../api/hailhq/api/routes/internal/call_time.py),
[the deadline and soft end](../../voicebot/hailhq/voicebot/call_time.py),
[outbound setup](../../api/hailhq/api/routes/calls.py), and
[handover dialing and the goodbye](../../voicebot/hailhq/voicebot/agent.py).
References: [LiveKit SIP API](https://docs.livekit.io/reference/telephony/sip-api/),
[native timer lifecycle](https://github.com/livekit/sip/blob/main/pkg/sip/outbound.go),
and [documented hangup behavior](https://docs.livekit.io/telephony/making-calls/outbound-calls/#hang-up).
