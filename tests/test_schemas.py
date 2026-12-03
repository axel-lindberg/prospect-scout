"""Every model must work with OpenAI strict structured outputs:
all properties required, no defaults, enums as plain string enums."""

import pytest
from pydantic import BaseModel

from prospect_scout.schemas import (
    CompanyProfile, CustomerType, DraftResponse, EmailDraft, Evidence, ExtractedProfile, ExtractedSignal, FieldFix, RepairResponse, FitResult, PricingModel, RunResult, Signal,
)

MODELS = [Evidence, ExtractedSignal, Signal, ExtractedProfile, FieldFix, RepairResponse, CompanyProfile, FitResult, DraftResponse, EmailDraft, RunResult]


def _objects(schema: dict):
    """Yield every object schema, including those under $defs."""
    yield schema
    for sub in schema.get("$defs", {}).values():
        yield sub


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_strict_compatible(model: type[BaseModel]):
    for obj in _objects(model.model_json_schema()):
        if obj.get("type") != "object":
            continue
        props = obj.get("properties", {})
        assert set(obj.get("required", [])) == set(props), f"{obj.get('title')}: not all fields required"
        for name, prop in props.items():
            assert "default" not in prop, f"{obj.get('title')}.{name} has a default"


def test_enums_are_strings():
    assert PricingModel("usage_based") == "usage_based"
    assert CustomerType.b2b == "b2b"


def test_unknown_evidence_roundtrip():
    e = Evidence(value=None, source_url=None, quote=None)
    assert Evidence.model_validate_json(e.model_dump_json()) == e


def test_extracted_profile_is_company_profile_minus_code_fields():
    assert set(ExtractedProfile.model_fields) == set(CompanyProfile.model_fields) - {"domain", "pages_used"}
