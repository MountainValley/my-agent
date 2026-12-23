import pytest
from pydantic import ValidationError

from my_agent.config import Settings


def test_openai_api_key_has_no_hardcoded_default():
    assert Settings.model_fields["openai_api_key"].is_required()


def test_openai_api_key_must_be_configured(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
