from __future__ import annotations

import dataclasses
import re
import types
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from functools import cache
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints, is_typeddict

FieldParser = Callable[[object], Any]


class InvalidRequestError(ValueError):
    """A request that does not match the request type of its action."""


@dataclass(frozen=True)
class Range:
    """The inclusive bounds of a number in a request."""

    minimum: float
    maximum: float


@dataclass(frozen=True)
class Pattern:
    """The expression a text in a request must match in full, and its longest length."""

    expression: str
    max_length: int


def encode(value: object) -> Any:
    """The JSON form of a request or a response; raise for a value that has none."""
    if value is None or type(value) in (bool, int, float, str):
        return value
    if isinstance(value, Enum):
        return value.value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: encode(getattr(value, field.name)) for field in dataclasses.fields(value)}
    if isinstance(value, list | tuple):
        return [encode(item) for item in value]
    if isinstance(value, dict) and all(type(key) is str for key in value):
        return {key: encode(item) for key, item in value.items()}
    raise TypeError(f"A {type(value).__name__} cannot cross a peer boundary.")


def parse_request(request_type: type, payload: object) -> Any:
    """Build the request from its JSON form; raise InvalidRequestError for any other shape or value."""
    parsers = get_request_parsers(request_type)
    if not isinstance(payload, dict) or set(payload) != set(parsers):
        raise InvalidRequestError(
            f"The request must have exactly these fields: {', '.join(parsers) or 'none'}."
        )
    values = {}
    for name, parser in parsers.items():
        try:
            values[name] = parser(payload[name])
        except InvalidRequestError as error:
            raise InvalidRequestError(f"{name} {error}") from None
    return request_type(**values)


@cache
def get_request_parsers(request_type: type) -> dict[str, FieldParser]:
    """One parser per field of a request type; raise TypeError for a field type a request may not have."""
    if not dataclasses.is_dataclass(request_type):
        raise TypeError(f"{request_type.__name__} is not a dataclass, so it cannot be a request type.")
    hints = get_type_hints(request_type, include_extras=True)
    return {field.name: _field_parser(hints[field.name]) for field in dataclasses.fields(request_type)}


def _field_parser(annotation: Any) -> FieldParser:
    """The parser of one request field type. The set is closed: a flag, a bounded number, a
    matched text, a choice, and unions of those. A bare text, a path or a collection has no parser."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        return _union_parser([_member_parser(member) for member in get_args(annotation)])
    if origin is Annotated:
        base, *constraints = get_args(annotation)
        return _constrained_parser(base, constraints)
    if annotation is bool:
        return _parse_flag
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return _choice_parser(annotation)
    raise TypeError(f"{annotation!r} is not a request field type.")


def _member_parser(annotation: Any) -> FieldParser:
    """The parser of one member of a union."""
    return _parse_nothing if annotation is type(None) else _field_parser(annotation)


def _union_parser(parsers: list[FieldParser]) -> FieldParser:
    def parse(value: object) -> Any:
        for parser in parsers:
            try:
                return parser(value)
            except InvalidRequestError:
                continue
        raise InvalidRequestError("has a value that is not allowed.")

    return parse


def _constrained_parser(base: Any, constraints: list[Any]) -> FieldParser:
    """The parser of a number with a Range or a text with a Pattern."""
    if base in (int, float) and len(constraints) == 1 and isinstance(constraints[0], Range):
        return _number_parser(base, constraints[0])
    if base is str and len(constraints) == 1 and isinstance(constraints[0], Pattern):
        return _text_parser(constraints[0])
    raise TypeError(f"{base!r} with {constraints!r} is not a request field type.")


def _number_parser(base: type, bounds: Range) -> FieldParser:
    allowed = (int,) if base is int else (int, float)

    def parse(value: object) -> Any:
        if type(value) not in allowed or not bounds.minimum <= value <= bounds.maximum:  # type: ignore[operator]
            raise InvalidRequestError(f"must be a number from {bounds.minimum} to {bounds.maximum}.")
        return base(value)

    return parse


def _text_parser(pattern: Pattern) -> FieldParser:
    expression = re.compile(pattern.expression)

    def parse(value: object) -> str:
        if type(value) is not str or len(value) > pattern.max_length or not expression.fullmatch(value):
            raise InvalidRequestError("has a value that is not allowed.")
        return value

    return parse


def _choice_parser(choices: type[Enum]) -> FieldParser:
    values = {choice.value: choice for choice in choices}

    def parse(value: object) -> Enum:
        if type(value) not in (str, int) or value not in values:
            raise InvalidRequestError(f"must be one of: {', '.join(str(choice) for choice in values)}.")
        return values[value]

    return parse


def _parse_flag(value: object) -> bool:
    if type(value) is not bool:
        raise InvalidRequestError("must be true or false.")
    return value


def _parse_nothing(value: object) -> None:
    if value is not None:
        raise InvalidRequestError("must be empty.")


def decode(annotation: Any, payload: Any) -> Any:
    """Build a response of the annotated type from its JSON form; raise TypeError when they differ."""
    origin = get_origin(annotation)
    if annotation is None or annotation is type(None):
        return _decode_nothing(payload)
    if annotation is Any or annotation is dict or is_typeddict(annotation):
        return payload
    if origin is Annotated:
        return decode(get_args(annotation)[0], payload)
    if origin in (Union, types.UnionType):
        return _decode_union(get_args(annotation), payload)
    if origin is list:
        return [decode(get_args(annotation)[0], item) for item in _require(payload, list)]
    if origin is dict:
        value_type = get_args(annotation)[1]
        return {key: decode(value_type, item) for key, item in _require(payload, dict).items()}
    if dataclasses.is_dataclass(annotation):
        return _decode_dataclass(annotation, _require(payload, dict))
    return _decode_scalar(annotation, payload)


def _decode_nothing(payload: Any) -> None:
    if payload is not None:
        raise TypeError("The response must be empty.")


def _decode_union(members: tuple[Any, ...], payload: Any) -> Any:
    """The payload as the first member it fits. A dataclass member fits only a payload with exactly its fields."""
    if payload is None and type(None) in members:
        return None
    for member in members:
        if member is type(None) or (dataclasses.is_dataclass(member) and not _has_fields_of(member, payload)):
            continue
        try:
            return decode(member, payload)
        except TypeError:
            continue
    raise TypeError(f"{payload!r} fits none of {members!r}.")


def _has_fields_of(dataclass_type: Any, payload: Any) -> bool:
    return isinstance(payload, dict) and set(payload) == {
        field.name for field in dataclasses.fields(dataclass_type)
    }


def _decode_dataclass(dataclass_type: Any, payload: dict) -> Any:
    """Fields the type does not know are dropped, so an older reader accepts a newer response."""
    hints = get_response_hints(dataclass_type)
    return dataclass_type(**{name: decode(hints[name], payload[name]) for name in hints if name in payload})


@cache
def get_response_hints(dataclass_type: Any) -> dict[str, Any]:
    """The type of each field of a response dataclass."""
    hints = get_type_hints(dataclass_type)
    return {field.name: hints[field.name] for field in dataclasses.fields(dataclass_type)}


def _decode_scalar(annotation: Any, payload: Any) -> Any:
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return annotation(payload)
    if annotation is float and type(payload) is int:
        return float(payload)
    if annotation in (bool, int, float, str) and type(payload) is annotation:
        return payload
    raise TypeError(f"{payload!r} is not a {getattr(annotation, '__name__', annotation)}.")


def _require(payload: Any, expected: type) -> Any:
    if not isinstance(payload, expected):
        raise TypeError(f"{payload!r} is not a {expected.__name__}.")
    return payload
