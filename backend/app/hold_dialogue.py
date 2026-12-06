"""Bounded, backend-owned context for a caller's hold conversation."""

from dataclasses import dataclass
from time import monotonic

from backend.app.models import PrepareHoldRequest
from backend.app.transcript_eval import evaluate_hold_request, load_clarification_answer, order_clarification_answer


@dataclass
class HoldDialogue:
    order_id: str | None = None
    missing_order_for_load: int | None = None
    needs_load: bool = False
    expires_at: float = 0

    def clear(self) -> None:
        self.order_id = None
        self.missing_order_for_load = None
        self.needs_load = False
        self.expires_at = 0

    def focus_order(self, order_id: str, *, needs_load: bool = False) -> None:
        self.order_id = order_id
        self.missing_order_for_load = None
        self.needs_load = needs_load
        self.expires_at = monotonic() + 60

    def ask_order(self, load_seq: int) -> None:
        self.clear()
        self.missing_order_for_load = load_seq
        self.expires_at = monotonic() + 60

    def _expire(self) -> None:
        if self.expires_at <= monotonic():
            self.clear()

    def followup(self, session_id: str, utterance: str) -> PrepareHoldRequest | None:
        self._expire()
        if self.missing_order_for_load and (order_id := order_clarification_answer(utterance)):
            return PrepareHoldRequest(session_id=session_id, order_id=order_id, load_seq=self.missing_order_for_load)
        if self.order_id and self.needs_load:
            if load_seq := load_clarification_answer(utterance):
                return PrepareHoldRequest(session_id=session_id, order_id=self.order_id, load_seq=load_seq)
            intent = evaluate_hold_request(utterance)
            if intent.status == "HOLD_SPECIFIED":
                return PrepareHoldRequest(session_id=session_id, utterance=utterance,
                                          order_id=intent.order_id_mention or self.order_id)
        return None

    def request(self, session_id: str, utterance: str) -> PrepareHoldRequest:
        if followup := self.followup(session_id, utterance):
            return followup
        intent = evaluate_hold_request(utterance)
        return PrepareHoldRequest(session_id=session_id, utterance=utterance,
                                  order_id=intent.order_id_mention or self.order_id)
