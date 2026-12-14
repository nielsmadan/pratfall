import pytest

from pratfall.adapters.accounting import cost, model, model_map, split_error, valid_model
from pratfall.models import ResultError

MALFORMED = ResultError("protocol_error", "Agent field is malformed")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, (None, None)),
        ({}, (None, None)),
        ({"fable-5": {}, "haiku": {}}, (("fable-5", "haiku"), None)),
        ({"": {}}, (None, MALFORMED)),
        ({"fable-5": {}, "\ud800": {}}, (None, MALFORMED)),
        (["fable-5"], (None, MALFORMED)),
    ],
)
def test_model_map_reports_the_model_names_or_a_malformed_field(
    value: object, expected: tuple[tuple[str, ...] | None, ResultError | None]
) -> None:
    assert model_map(value, "Agent field") == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, (None, None)),
        ("fable-5", ("fable-5", None)),
        ("", (None, MALFORMED)),
        ("\ud800", (None, MALFORMED)),
        (5, (None, MALFORMED)),
    ],
)
def test_model_reports_the_name_or_a_malformed_field(
    value: object, expected: tuple[str | None, ResultError | None]
) -> None:
    assert model(value, "Agent field") == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, (None, None)),
        (0, (0, None)),
        (1.25, (1.25, None)),
        (True, (None, MALFORMED)),
        (-0.1, (None, MALFORMED)),
        (float("inf"), (None, MALFORMED)),
        (float("nan"), (None, MALFORMED)),
        (10**400, (None, MALFORMED)),
        ("1.25", (None, MALFORMED)),
    ],
)
def test_cost_reports_a_finite_non_negative_number_or_a_malformed_field(
    value: object, expected: tuple[int | float | None, ResultError | None]
) -> None:
    assert cost(value, "Agent field") == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, (None, None)),
        (3, (3, None)),
        (MALFORMED, (None, MALFORMED)),
    ],
)
def test_split_error_separates_a_value_from_an_error(
    value: int | ResultError | None, expected: tuple[int | None, ResultError | None]
) -> None:
    assert split_error(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("fable-5", True), ("", False), ("\ud800", False), (None, False), (5, False)],
)
def test_valid_model_accepts_only_a_non_empty_utf8_string(value: object, expected: bool) -> None:
    assert valid_model(value) is expected
