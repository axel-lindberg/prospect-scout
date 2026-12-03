from prospect_scout.config import Settings, load_icp


def test_settings_load_without_env_or_keys(monkeypatch):
    for key in ("OPENAI_API_KEY", "HUBSPOT_TOKEN", "SLACK_WEBHOOK_URL", "WEBHOOK_SECRET"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None)
    assert s.openai_api_key is None
    assert s.hubspot_token is None
    assert s.max_pages == 4 and s.cache_ttl_days == 7


def test_settings_read_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("EXTRACT_MODEL", "some-model")
    s = Settings(_env_file=None)
    assert s.openai_api_key == "sk-test"
    assert s.extract_model == "some-model"


def test_load_icp():
    icp = load_icp()
    assert icp["base"] == 30
    assert icp["rules"]["customer_type"]["b2b"] == 25
    assert set(icp["tiers"]) == {"A", "B"}


def test_extract_temperature_none_from_env(monkeypatch):
    from prospect_scout.config import Settings

    monkeypatch.setenv("EXTRACT_TEMPERATURE", "none")
    assert Settings(_env_file=None).extract_temperature is None
    monkeypatch.setenv("EXTRACT_TEMPERATURE", "0")
    assert Settings(_env_file=None).extract_temperature == 0.0
