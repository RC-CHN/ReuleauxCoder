from reuleauxcoder.app.commands.view_models import (
    SessionSummaryViewModel,
    SessionsViewModel,
)


def test_sessions_payload_round_trip_uses_typed_model() -> None:
    payload = {
        "fingerprint": "local",
        "show_all": False,
        "sessions": [
            {
                "id": "s1",
                "position": None,
                "model": "gpt",
                "saved_at": "today",
                "preview": "hello",
                "fingerprint": "local",
                "active": False,
            }
        ],
    }

    model = SessionsViewModel(
        fingerprint="local",
        show_all=False,
        sessions=(
            SessionSummaryViewModel(
                session_id="s1",
                model="gpt",
                saved_at="today",
                preview="hello",
                fingerprint="local",
            ),
        ),
    )

    assert isinstance(model, SessionsViewModel)
    assert model.sessions[0].session_id == "s1"
    assert model.to_payload() == payload
