"""Loads errand_types/*.toml. A new kind of errand is a new file; a bad file stops startup."""

import tomllib
from pathlib import Path

from app.contracts import ErrandType

FOLDER = Path(__file__).parent.parent / "errand_types"


class BadErrandType(Exception):
    """The message names the file."""


def load() -> dict[str, ErrandType]:
    """Every errand type by kind. Call as `errand_types.load()`; tests may point FOLDER elsewhere."""
    types = {path.stem: _read(path) for path in sorted(FOLDER.glob("*.toml"))}
    if not types:
        raise BadErrandType(f"no errand types in {FOLDER}")
    return types


def _read(path: Path) -> ErrandType:
    try:
        errand_type = ErrandType.model_validate({**tomllib.loads(path.read_text()), "kind": path.stem})
    except ValueError as error:  # bad TOML, unknown or missing keys
        raise BadErrandType(f"{path}: {error}") from error
    fields = {field.name for field in errand_type.fields}
    unknown = (set(errand_type.share_before_yes) - fields) | (
        set(errand_type.share_after_yes) - fields - {"person_name", "address"}
    )
    if unknown:
        raise BadErrandType(f"{path}: shares fields that do not exist: {', '.join(sorted(unknown))}")
    return errand_type
