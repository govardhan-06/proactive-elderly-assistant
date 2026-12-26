from functools import cache

from app.config import settings
from app.contracts import Models, ModelUnavailable


def get_models() -> Models:
    """Call as `models.get_models()`, so tests can replace it."""
    if not settings.sarvam_api_key.get_secret_value():
        raise ModelUnavailable("SARVAM_API_KEY is not set")
    return _sarvam()


@cache
def _sarvam() -> Models:
    from app.models.client import Sarvam
    from app.models.sarvam import SarvamModels

    return SarvamModels(Sarvam(settings.sarvam_api_key))
