"""factory doctor --model: rate-limit headers → limits (zero tokens)."""
from factory.probe import _limits_from_headers


def test_openai_style_headers_are_per_minute():
    h = {"x-ratelimit-limit-requests": "60", "x-ratelimit-limit-tokens": "200000", "x-ratelimit-remaining-tokens": "199000"}
    assert _limits_from_headers(h) == {"rpm": 60, "tpm": 200000, "remaining_tpm": 199000}


def test_groq_requests_header_is_per_day_when_configured():
    h = {"x-ratelimit-limit-requests": "1000", "x-ratelimit-limit-tokens": "8000"}
    assert _limits_from_headers(h, {"requests": "rpd"}) == {"rpd": 1000, "tpm": 8000}


def test_explicit_windows_and_unrelated_headers():
    h = {"x-ratelimit-limit-tokens-minute": "500000", "x-ratelimit-limit-tokens-month": "1000000000",
         "x-ratelimit-limit-req-second": "1", "content-type": "application/json", "x-ratelimit-reset": "soon"}
    assert _limits_from_headers(h) == {"tpm": 500000, "tpmonth": 1000000000, "rps": 1}
