"""The SIP participants of one call, kept as carrier legs.

Each SIP participant in the room is one phone line the carrier bills: the
caller (or the person Hail dialed), each handover dial, and each call flow
forward ring dial.
The tracker notes the ids that find the leg in the carrier's records and
when it joined, was answered and left. The call's shutdown hands the legs
to ``hailhq.core.call_legs.record_call_legs``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from uuid import UUID

from hailhq.core.call_legs import LegRecord
from livekit import rtc

SIP_CALL_STATUS_ACTIVE = "active"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class LegTracker:
    """``live_legs`` maps a forward leg's identity to the leg row the ring
    wrote at dial time (``hailhq.core.call_legs.open_live_leg``): that row
    is updated at call end, not inserted again. ``browser_person`` is the
    identity of the person on a call from the browser: on the line like a
    phone leg (``any_up``), but no carrier leg (``records``)."""

    def __init__(
        self,
        inbound: bool,
        is_handover: Callable[[str], bool],
        is_forward: Callable[[str], bool] = lambda _identity: False,
        live_legs: dict[str, UUID | None] | None = None,
        *,
        browser_person: str | None = None,
    ) -> None:
        self._browser_person = browser_person
        self._browser_up = False
        self._inbound = inbound
        self._is_handover = is_handover
        self._is_forward = is_forward
        self._live_legs = live_legs if live_legs is not None else {}
        self._legs: dict[str, dict] = {}

    def seen(self, participant: rtc.Participant) -> None:
        """A SIP participant joined or its attributes changed."""
        if self._in_browser(participant):
            self._browser_up = True
            return
        if participant.kind != rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
            return
        attrs = participant.attributes or {}
        leg = self._legs.get(participant.identity)
        if leg is not None and leg["left_at"] is not None:
            # The same identity joined again: a forward ring redials a target
            # the carrier refused under that identity. The refused leg was
            # never answered; the new one is the leg that rings now.
            leg = None
        if leg is None:
            identity = participant.identity
            forward = self._is_forward(identity)
            dialed = forward or self._is_handover(identity)
            leg = self._legs[identity] = {
                "role": "forward" if forward else "handover" if dialed else "call",
                "direction": (
                    "inbound" if self._inbound and not dialed else "outbound"
                ),
                "joined_at": _now(),
                "answered_at": None,
                "left_at": None,
            }
        # Attributes can arrive after the join; keep the latest non-empty.
        for key, attr in (
            ("sip_call_id", "sip.callIDFull"),
            ("carrier_call_id", "sip.twilio.callSid"),
        ):
            if attrs.get(attr):
                leg[key] = attrs[attr]
        # Inbound: the number the caller dialed. Outbound: the number dialed.
        number = attrs.get(
            "sip.trunkPhoneNumber"
            if leg["direction"] == "inbound"
            else "sip.phoneNumber"
        )
        if number:
            leg["to_e164"] = number
        if (
            leg["answered_at"] is None
            and attrs.get("sip.callStatus") == SIP_CALL_STATUS_ACTIVE
        ):
            leg["answered_at"] = _now()

    def backdate(self, identity: str, seconds: float) -> None:
        """The leg was up, and answered, ``seconds`` before this process first
        saw it. One that left meanwhile may no longer say it was answered."""
        leg = self._legs.get(identity)
        if leg is not None:
            leg["joined_at"] = leg["answered_at"] = _now() - timedelta(seconds=seconds)

    def left(self, participant: rtc.Participant, at: datetime | None = None) -> None:
        """A SIP participant left, now or at ``at`` (a leave noted earlier)."""
        if self._in_browser(participant):
            self._browser_up = False
            return
        leg = self._legs.get(participant.identity)
        if leg is not None and leg["left_at"] is None:
            self.seen(participant)
            leg["left_at"] = at or _now()

    def _in_browser(self, participant: rtc.Participant) -> bool:
        return (
            self._browser_person is not None
            and participant.identity == self._browser_person
        )

    def any_up(self) -> bool:
        """A phone leg, or the person in the browser, joined and has not left
        (as far as room events said)."""
        return self._browser_up or any(
            leg["left_at"] is None for leg in self._legs.values()
        )

    def records(self) -> list[LegRecord]:
        """Every leg seen so far. A leg still in the room ends now."""
        now = _now()
        return [
            LegRecord(
                role=leg["role"],
                direction=leg["direction"],
                sip_call_id=leg.get("sip_call_id"),
                carrier_call_id=leg.get("carrier_call_id"),
                to_e164=leg.get("to_e164"),
                joined_at=leg["joined_at"],
                answered_at=leg["answered_at"],
                left_at=leg["left_at"] or now,
                row_id=self._live_legs.get(identity),
            )
            for identity, leg in self._legs.items()
        ]
