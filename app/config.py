"""Settings, read from the environment only. Compose and `uv run --env-file` load .env."""

from datetime import time
from typing import Literal

from pydantic import SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.numbers import BadNumber, normal_number

DEMO_SHOPS = "+9120000000"  # and two digits: no real number starts with a 0 after its area code
# no secret: anybody may look at the family of scripts/demo_family.py
DEMO_LOGIN, DEMO_PASSWORD = "demo", "sahai-demo"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_ignore_empty=True, extra="ignore", hide_input_in_errors=True, validate_assignment=True
    )

    database_url: str = "postgresql://assistant:assistant@localhost:5433/assistant"
    redis_url: str = "redis://localhost:6380/0"

    dial_mode: Literal["fake", "test_phones", "open"] = "fake"
    test_phones: str = ""  # comma-separated; kept as +91 numbers
    demo_shop_phone: str = ""  # one of TEST_PHONES: it rings for every made-up shop of scripts/demo_shops.py
    max_spend_rs_per_day: int = 300  # all people together
    call_hours: str = "08:00-21:00"  # in the person's timezone
    clock_offset_hours: float = 0

    sarvam_voice_api_key: SecretStr = SecretStr("")
    sarvam_api_key: SecretStr = SecretStr("")
    sarvam_org_id: str = ""
    sarvam_workspace_id: str = ""
    sarvam_connection_id: str = ""
    sarvam_phone_number: str = ""
    elder_app_id: str = ""
    elder_app_version: str = ""
    connector_app_id: str = ""
    connector_app_version: str = ""
    inbound_webhook_secret: SecretStr = SecretStr("")
    voice_tool_secret: SecretStr = SecretStr("")
    public_url: str = ""
    session_secret: SecretStr = SecretStr("")
    operator_password: SecretStr = SecretStr("")

    @property
    def call_window(self) -> tuple[time, time]:
        start, end = self.call_hours.split("-")
        return time.fromisoformat(start.strip()), time.fromisoformat(end.strip())

    @field_validator("call_hours")
    @classmethod
    def _hours_make_sense(cls, value: str) -> str:
        start, end = value.split("-")
        if time.fromisoformat(start.strip()) >= time.fromisoformat(end.strip()):
            raise ValueError("CALL_HOURS must look like 08:00-21:00 and end after it starts")
        return value

    @field_validator("sarvam_phone_number", "test_phones", "demo_shop_phone")
    @classmethod
    def _phones_are_real(cls, value: str, info: ValidationInfo) -> str:
        try:
            return ",".join(normal_number(phone) for phone in value.split(",") if phone.strip())
        except BadNumber as error:
            raise ValueError(f"{info.field_name.upper()}: {error}") from None

    def rings(self, number: str) -> str:
        """The phone that really rings for a number."""
        demo = self.dial_mode == "test_phones" and self.demo_shop_phone
        return self.demo_shop_phone if demo and number.startswith(DEMO_SHOPS) else number

    @model_validator(mode="after")
    def _real_clock_for_real_calls(self):
        if self.clock_offset_hours and self.dial_mode == "open":
            raise ValueError("CLOCK_OFFSET_HOURS cannot be set with DIAL_MODE=open")
        return self


settings = Settings()
