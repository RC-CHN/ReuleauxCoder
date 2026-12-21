"""Fail closed on every request for human input."""

from reuleauxcoder.app.interaction_contracts import cancelled_response
from reuleauxcoder.app.rpc.codec import encode
from reuleauxcoder.infrastructure.persistence.run_paths import ExecJournal


class ExecInteractor:
    waiting = False

    def __init__(self, journal: ExecJournal):
        self.journal = journal

    def notify(self, event):
        self.journal.event("ui", encode(event))

    def cancel(self, request_id):
        pass  # Requests never remain pending.

    def _deny(self, request):
        self.journal.event(
            "interaction_denied",
            {"kind": type(request).__name__, "request_id": request.request_id},
        )
        return cancelled_response(
            request, "Interactive prompts are disabled in rcoder exec"
        )

    confirm = choose_one = input_text = review = _deny
