import base64
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from backend.cursor import MAX_CURSOR_LENGTH, decode_cursor, encode_cursor
from backend.errors import ApiError

UTC = timezone.utc
URL_SAFE = re.compile(r"[A-Za-z0-9_-]+")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _json_token(payload) -> str:
    return _b64(json.dumps(payload).encode("utf-8"))


VALID_ST = "2024-05-01T12:00:00.000000+00:00"


@pytest.mark.parametrize(
    ("start_time", "trace_id"),
    [
        (datetime(2024, 5, 1, 12, 0, 0, tzinfo=UTC), "trace-1"),
        (datetime(2024, 5, 1, 12, 0, 0, 123456, tzinfo=UTC), "4bf92f3577b34da6a3ce929d0e0e4736"),
        (datetime(2024, 5, 1, 0, 0, 0, 1, tzinfo=UTC), "a"),
        (
            datetime(2023, 12, 31, 23, 59, 59, 999999, tzinfo=timezone(timedelta(hours=5, minutes=30))),
            "trace/with?url&chars=",
        ),
        (datetime(2024, 1, 1, 8, 0, 0, 500, tzinfo=timezone(timedelta(hours=-8))), "trâce-ü-日本-🙂"),
    ],
)
def test_round_trip(start_time, trace_id):
    token = encode_cursor(start_time, trace_id)

    decoded_start, decoded_id = decode_cursor(token)

    assert decoded_start == start_time
    assert decoded_start.utcoffset() == start_time.utcoffset()
    assert decoded_start.tzinfo is not None
    assert decoded_id == trace_id


def test_non_utc_offset_equals_same_instant_in_utc():
    local = datetime(2024, 5, 1, 17, 30, 0, 250, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    decoded_start, _ = decode_cursor(encode_cursor(local, "t"))

    assert decoded_start == datetime(2024, 5, 1, 12, 0, 0, 250, tzinfo=UTC)


@pytest.mark.parametrize("trace_id", ["plain-trace-id", "trâce-ü-日本", "a+b/c=d"])
def test_token_is_url_safe_unpadded_and_opaque(trace_id):
    token = encode_cursor(datetime(2024, 5, 1, 12, 0, 0, 123456, tzinfo=UTC), trace_id)

    assert URL_SAFE.fullmatch(token)
    assert "=" not in token
    assert trace_id not in token


def test_token_payload_is_compact_json():
    token = encode_cursor(datetime(2024, 5, 1, 12, 0, 0, 123456, tzinfo=UTC), "t1")
    raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))

    assert raw == b'{"st":"2024-05-01T12:00:00.123456+00:00","id":"t1"}'


@pytest.mark.parametrize("trace_id", ["a", "ab", "abc", "abcd"])
def test_repadded_token_still_decodes(trace_id):
    start_time = datetime(2024, 5, 1, 12, 0, 0, tzinfo=UTC)
    token = encode_cursor(start_time, trace_id)
    repadded = token + "=" * (-len(token) % 4)

    assert decode_cursor(repadded) == (start_time, trace_id)


def test_encode_rejects_naive_datetime():
    with pytest.raises(ValueError):
        encode_cursor(datetime(2024, 5, 1, 12, 0, 0), "trace-1")


def test_encode_rejects_empty_trace_id():
    with pytest.raises(ValueError):
        encode_cursor(datetime(2024, 5, 1, tzinfo=UTC), "")


def test_encode_rejects_trace_id_too_long_to_decode():
    with pytest.raises(ValueError):
        encode_cursor(datetime(2024, 5, 1, tzinfo=UTC), "x" * MAX_CURSOR_LENGTH)


MALFORMED_TOKENS = {
    "empty": "",
    "not_base64url_chars": "eyJzdCI6!!!",
    "standard_base64_chars": "ab+/",
    "bad_length": "abcde",
    "too_much_padding": "abc===",
    "padding_in_middle": "ab=cd",
    "not_utf8": _b64(b"\xff\xfe\xfd"),
    "not_json": _b64(b"not json"),
    "json_array": _json_token([VALID_ST, "t1"]),
    "json_string": _json_token("t1"),
    "json_null": _json_token(None),
    "missing_id": _json_token({"st": VALID_ST}),
    "missing_st": _json_token({"id": "t1"}),
    "extra_key": _json_token({"st": VALID_ST, "id": "t1", "x": 1}),
    "duplicate_key": _b64(('{"st":"%s","id":"t1","id":"t2"}' % VALID_ST).encode("utf-8")),
    "id_not_string": _json_token({"st": VALID_ST, "id": 123}),
    "id_null": _json_token({"st": VALID_ST, "id": None}),
    "st_not_string": _json_token({"st": 1714564800, "id": "t1"}),
    "st_bool": _json_token({"st": True, "id": "t1"}),
    "empty_id": _json_token({"st": VALID_ST, "id": ""}),
    "unparseable_st": _json_token({"st": "yesterday", "id": "t1"}),
    "naive_st": _json_token({"st": "2024-05-01T12:00:00.000000", "id": "t1"}),
    "date_only_st": _json_token({"st": "2024-05-01", "id": "t1"}),
    "too_long": "A" * (MAX_CURSOR_LENGTH + 1),
    "too_long_but_otherwise_valid": _json_token({"st": VALID_ST, "id": "x" * MAX_CURSOR_LENGTH}),
}


@pytest.mark.parametrize("token", MALFORMED_TOKENS.values(), ids=MALFORMED_TOKENS.keys())
def test_malformed_cursor_is_rejected(token):
    with pytest.raises(ApiError) as excinfo:
        decode_cursor(token)

    error = excinfo.value
    assert error.status_code == 400
    assert error.code == "invalid_cursor"
    if token:
        assert token not in error.message
