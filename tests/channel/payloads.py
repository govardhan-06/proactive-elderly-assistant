"""The payloads in Sarvam's docs (campaign and inbound webhooks, lists), with made-up numbers.
What a single outbound call posts back is not documented; it is assumed to have the campaign shape."""

US = "+918040000000"
ELDER = "elder-app"
CONNECTOR = "connector-app"


def outbound(ref: str, number: str, app_id: str = ELDER, **changes) -> dict:
    return {
        "app_id": app_id,
        "app_version": 1,
        "experiment": None,
        "attempt_id": f"attempt-{ref}",
        "campaign_id": "c",
        "cohort_id": "k",
        "completion_status": "completed",
        "connectivity_status": "connected",
        "next_action_status": None,
        "failure_reason": None,
        "user_identifier": "user-1001",
        "user_phone_number": number,
        "agent_phone_number": US,
        "duration": 42.5,
        "interaction_id": f"20260329/{ref}",
        "retry_attempt": 0,
        "executed_at": "2026-03-29T10:30:45+05:30",
        "start_datetime": "2026-03-29T05:00:32Z",
        "end_datetime": "2026-03-29T05:01:15Z",
        "initial_agent_variables": {"ref": ref},
        "final_agent_variables": {"ref": ref, "heard": "yes"},
        "output_agent_variables": {"heard": "yes"},
        "interaction_transcript": [
            {"role": "agent", "en_text": "Hello, I am an AI assistant."},
            {"role": "user", "en_text": "Yes, tell me."},
        ],
        "metadata": {"ref": ref},
    } | changes


def not_connected(ref: str, number: str, status: str = "no_answer", **changes) -> dict:
    nothing = dict.fromkeys(
        (
            "duration",
            "interaction_id",
            "start_datetime",
            "end_datetime",
            "final_agent_variables",
            "output_agent_variables",
            "interaction_transcript",
        )
    )
    return outbound(ref, number, completion_status="failed", connectivity_status=status, **nothing | changes)


def inbound(number: str, interaction_id: str = "20260828/8448d531-12:47:17-0f1a2cb7", **changes) -> dict:
    return {
        "app_id": ELDER,
        "app_version": 3,
        "deployment_id": "d-1",
        "interaction_id": interaction_id,
        "user_phone_number": number,
        "agent_phone_number": US,
        "duration": 61,
        "final_agent_variables": {"caller_status": "known", "identity_confirmed": "yes"},
        "output_agent_variables": {"identity_confirmed": "yes"},
        "start_datetime": "2026-08-28T07:16:25Z",
        "end_datetime": "2026-08-28T07:17:26Z",
        "interaction_transcript": [
            {"role": "agent", "en_text": "Who is speaking?", "indic_text": "ആരാണ് സംസാരിക്കുന്നത്?"},
            {"role": "user", "en_text": "Cancel my order.", "indic_text": "എന്റെ ഓർഡർ വേണ്ട."},
        ],
        "metadata": None,
    } | changes


def attempt(ref: str, number: str, **changes) -> dict:
    """An item of List attempts."""
    return {
        "attempt_id": f"attempt-{ref}",
        "interaction_id": f"20260329/{ref}",
        "user_contact": number,
        "connectivity_status": "connected",
        "failure_reason": "NO_FAILURE_REASON",
        "next_action_status": "UNKNOWN",
        "duration_in_seconds": 42.5,
        "start_datetime": "2026-03-29T05:00:32",
        "end_datetime": "2026-03-29T05:01:15",
        "attempted_at": "2026-03-29T05:00:20",
        "channel_direction": "outbound",
        "is_debug_call": 0,
        "agent_variables": {"ref": ref, "brief": "b", "heard": "yes"},
    } | changes


def interaction(ref: str, number: str, **changes) -> dict:
    """An item of List interactions with include_transcript=true."""
    return (
        attempt(ref, number)
        | {
            "job_id": f"attempt-{ref}",
            "original_transcript": [{"role": "agent", "text": "നമസ്കാരം"}, {"role": "user", "text": "പറയൂ"}],
            "translate_transcript": [{"role": "agent", "text": "Hello"}, {"role": "user", "text": "Tell me"}],
        }
        | changes
    )
