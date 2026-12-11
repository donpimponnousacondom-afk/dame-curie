import traceback

import pytest

from provider_settings import parse_provider_settings

_BASE = {"OPENAI_BASE_URL": "https://primary.example.test/v1", "OPENAI_MODEL": "primary-model"}
_INT_FIELDS = ("OPENAI_MAX_TOKENS", "OPENAI_TOP_K", "OPENAI_RETRY_ATTEMPTS", "OPENAI_EMPTY_RESPONSE_RETRIES")
_FLOAT_FIELDS = ("OPENAI_TEMPERATURE", "OPENAI_TOP_P")


def parse(**overrides):
    return parse_provider_settings({**_BASE, **overrides})


def test_storable_endpoint_and_model_are_required():
    for field in ("OPENAI_BASE_URL", "OPENAI_MODEL"):
        for blank in ("", "   "):
            with pytest.raises(ValueError, match=field):
                parse(**{field: blank})


@pytest.mark.parametrize("field", _INT_FIELDS + _FLOAT_FIELDS)
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_numeric_fields_read_as_unset(field, blank):
    with pytest.raises(ValueError, match=field):
        parse(**{field: blank})


def test_explicitly_blank_role_key_does_not_cascade():
    assert parse(OPENAI_API_KEY="  ", AUX_API_KEY="  ")["AUX_API_KEY"] == "  "
    assert parse(AUX_API_KEY="")["AUX_API_KEY"] == ""
    assert parse(AUX_MODEL="other")["AUX_API_KEY"] is None


def test_garbage_boolean_reads_as_false_like_startup():
    with pytest.raises(ValueError, match="OPENAI_DISABLE_REASONING"):
        parse(OPENAI_DISABLE_REASONING="maybe")


@pytest.mark.parametrize("field,value,expected", [
    ("OPENAI_MAX_TOKENS", "64000", 64000), ("OPENAI_MAX_TOKENS", "999999", 999999),
    ("OPENAI_TOP_K", "-3", -3), ("OPENAI_TOP_P", "5", 5.0),
    ("OPENAI_TEMPERATURE", "-1", -1.0), ("OPENAI_RETRY_ATTEMPTS", "99", 99),
    ("OPENAI_EMPTY_RESPONSE_RETRIES", "9", 9),
])
def test_numeric_ranges_clamp_the_way_startup_clamps_them(field, value, expected):
    assert parse(**{field: value})[field] == expected


def _rendered(error):
    return "".join(traceback.format_exception(error))


@pytest.mark.parametrize("overrides,field,forbidden", [
    ({"OPENAI_EXTRA_HEADERS": '{"synthetic-secret-marker":3}'}, "OPENAI_EXTRA_HEADERS", "synthetic-secret-marker"),
    ({"OPENAI_TEMPERATURE": "nan"}, "OPENAI_TEMPERATURE", None),
    ({"OPENAI_MAX_TOKENS": "0"}, "OPENAI_MAX_TOKENS", None),
    ({"OPENAI_RETRY_ATTEMPTS": "0"}, "OPENAI_RETRY_ATTEMPTS", None),
    ({"OPENAI_EXTRA_BODY": '{"model":"secret-other"}'}, "OPENAI_EXTRA_BODY", "secret-other"),
    ({"OPENAI_EXTRA_BODY": '{"messages":[]}'}, "OPENAI_EXTRA_BODY", None),
    ({"OPENAI_API_KEY": "secret-key", "OPENAI_EXTRA_HEADERS": '{"authorization":"secret-auth"}'}, "OPENAI_API_KEY", "secret-auth"),
    ({"OPENAI_EXTRA_HEADERS": '{"X-Test":"a","x-test":"b"}'}, "OPENAI_EXTRA_HEADERS", None),
    ({"AUX_BASE_URL": "https://secret-role/v1"}, "AUX_BASE_URL", "secret-role"),
    ({"AUX_MODEL": "other", "AUX_API_KEY": "", "OPENAI_API_KEY": "secret-key"}, "AUX_API_KEY", "secret-key"),
])
def test_direct_validation_failures_name_only_the_field(overrides, field, forbidden):
    with pytest.raises(ValueError) as error:
        parse(**overrides)
    assert field in str(error.value)
    assert error.value.__cause__ is None
    if forbidden is not None:
        assert forbidden not in _rendered(error.value)
