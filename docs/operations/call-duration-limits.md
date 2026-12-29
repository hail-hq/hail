# Call duration limits

Set `max_duration_seconds` on the agent or workspace. Every call has a
limit: with none set, `HAIL_VOICE_MAX_DURATION_SECONDS` applies, and when
that is 0 or less, 300 seconds. A call runs through three steps:

1. **Soft end.** Shortly before the limit, the agent gets a private note
   (never spoken): finish the task, confirm the outcome details it still
   needs (a reference or case number, amounts, dates), or add time with
   `extend_call` (offered only while time can still be added). The note
   waits for both sides to be quiet for one second,
   so it never talks over the other person, and is skipped in the last 10
   seconds. It comes 2 minutes before the limit, or a quarter of the limit
   for calls shorter than 8 minutes. After an extension it comes again
   before the new end, at most half of the time then left. The limit's
   clock starts where the goodbye timer is armed (before machine detection
   and the greeting), not when the tools are built.
2. **Extension.** `extend_call` is on every call, whatever its `tools`
   list says (it is hidden only when the voicebot has no API client). It adds 1 to 10 minutes per
   use, and at most 10 minutes per call in total. The API adds only what the workspace's
   plan minutes and balance pay for. It prices the whole call with the new
   limit, the way a call start does (per-call fee from the plan first),
   against what no other call holds, and replaces the call's balance hold
   with that (cents and plan minutes as one pair) before the voicebot moves
   its deadline. It refuses when the price is unknown, once a handover dial
   was approved (that hold also pays for the contact's line), and on
   free calls (a trial call, a free conversation from the browser). `calls.max_duration_seconds` grows with it, so the sweepers do
   not close a call that still runs. The added minutes are billed like the
   rest of the call. Once a handover dial started, the voicebot stops
   offering it and the tool says no time can be added.
3. **Hard end.** At the limit (extended or not) the worker says a short
   goodbye, then deletes the room. The goodbye and the hang-up together
   fit in the 10 seconds the limit keeps spare (`SAFETY_SECONDS`): the
   goodbye gets up to 7 seconds, the room teardown the rest. Room deletion
   is retried and falls back to removing the room's phone legs, so the
   phone call really ends. Any other end of the job (worker shutdown, a
   failing per-call LLM, a shutdown during the goodbye) also deletes the
   room while a phone leg is still in it. A successful handover starts the
   separate handover limit, which cannot be extended.

Outbound SIP legs also receive LiveKit's native `max_call_duration` at
creation. This timer includes ringing and cannot be changed after the
dial, by a handover or by `extend_call`. The worker still enforces the
limits; the native timer is a larger backstop that does not depend on the
worker or later room API requests.

| Leg / configuration              | Native budget                                                                                                                        |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Caller                           | Agent limit + 80s ringing + 30s hangup grace + 600s (the most `extend_call` can add)                                                 |
| Caller with an eligible transfer | Above + handover limit + 35s pickup checks                                                                                           |
| New handover contact             | Handover limit + 30s ringing + 25s pickup checks + 30s grace                                                                         |
| Agent limit not set, or `0`      | The workspace limit, else `HAIL_VOICE_MAX_DURATION_SECONDS`, else 300s (0 or less is never "no limit"), with the caller budget above |
| Inbound caller                   | Existing trunk policy; this change does not alter shared inbound trunks                                                              |

For a 300-second agent limit, an ordinary outbound call receives a
1010-second native backstop. With an eligible 1800-second handover, its
caller leg receives 2845 seconds and the new contact leg receives 1885
seconds.
No extra handover time is reserved when `transfer_call` is excluded,
targets are absent, or all targets are already on the call. Omitting the
native field retains LiveKit's existing defaults; it does not request an
unlimited SIP call.

On the caller leg, the 35-second pickup budget covers the longer pickup
check (a 15-second silence check, or a call flow's press 1 prompt and key
time of up to 25 seconds) and a 10-second settle check. The new contact
leg keeps 25 seconds for the silence and settle checks; a call flow ring
adds its press 1 time to that leg's ring time. The hangup grace covers goodbye playback and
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
