"""Settings refuse the dummy secrets that .env.example ships with."""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

EXAMPLE = Path(__file__).resolve().parent.parent / ".env.example"


def example_placeholders() -> dict[str, str]:
    """Every secret-looking value in .env.example, commented out or not."""
    found = {}
    for line in EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^#?\s*([A-Z_]+)=(replace-with-\S+)$", line)
        if match:
            found[match.group(1)] = match.group(2)
    return found


def test_the_example_file_still_has_its_placeholders():
    assert set(example_placeholders()) == {
        "QG_ADMIN_TOKEN",
        "QG_SERVICE_TOKEN",
        "QG_WEBHOOK_SECRET",
    }


@pytest.mark.parametrize("name", sorted(example_placeholders()))
def test_a_secret_left_at_its_example_value_is_refused(name):
    # `cp .env.example .env` without editing it used to start a server whose admin API
    # answered to a token published in the repository.
    values = {"redis_url": "redis://localhost:6379/0", "qg_admin_token": "a-real-admin-token"}
    values[name.lower()] = example_placeholders()[name]
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **values)
    assert name.lower() in str(caught.value)


def test_real_values_and_unset_optional_secrets_are_accepted():
    settings = Settings(
        _env_file=None,
        redis_url="redis://localhost:6379/0",
        qg_admin_token="a-real-admin-token",
        qg_service_token=None,
        qg_webhook_secret=None,
    )
    assert settings.qg_admin_token == "a-real-admin-token"
