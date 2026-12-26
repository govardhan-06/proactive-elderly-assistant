"""The payloads in Sarvam's docs, with made-up numbers: instant outbound and inbound webhooks, and lists."""

US = "+918040000000"
ELDER = "elder-app"
CONNECTOR = "connector-app"


def outbound(ref: str, app_id: str = ELDER, **changes) -> dict:
    """api-reference/instant-outbound/webhook-payload, "Connected call". It never holds the number we rang."""
    return {
        "attempt_id": f"attempt-{ref}",
        "status": "connected",
        "channel_info": {"channel_type": "v2v", "channel_provider": "exotel", "agent_phone_number": US},
        "app_id": app_id,
        "app_version": 2,
        "duration": 42.5,
        "interaction_id": f"20250920/{ref}",
        "failure_reason": None,
        "final_agent_variables": {"ref": ref, "brief": "b", "heard": "yes"},
        "webhook_config": {"url": "https://assistant.test/x", "metadata": {"ref": ref}},
        "interaction_transcript": [
            {"role": "agent", "en_text": "Hello, I am an AI assistant."},
            {"role": "user", "en_text": "Yes, tell me."},
        ],
    } | changes


def not_connected(ref: str, status: str = "no_answer", **changes) -> dict:
    """The same page, "No answer" and "Provider failure"."""
    nothing = dict.fromkeys(("duration", "interaction_id", "final_agent_variables", "interaction_transcript"))
    reason = "exotel: Phone number is registered under TRAI NDNC" if status == "failed" else None
    return outbound(ref, **nothing | {"status": status, "failure_reason": reason} | changes)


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
