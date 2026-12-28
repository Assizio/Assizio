"""Errors that name the form field they belong to (2.27.0; DESIGN.md section 8: errors next to the field as well as
in a summary at the top of the form).

A ``FieldError`` is a ``str``: it compares equal to its sentence, prints as its sentence and goes into a flash
message or JSON as its sentence. So validation services can return them in the same ``list[str]`` they always
returned, and every caller, test and template that treats the list as sentences keeps working unchanged. Templates
that know about fields read ``.field`` (through the ``field_error``, ``invalid`` and ``form_errors`` macros in
``_macros.html``). Messages keep their wording: only the field name is added.
"""
from __future__ import annotations

from collections.abc import Iterable


class FieldError(str):
    """One error sentence plus the name of the form field it is about (None for an error about the whole form)."""

    field: str | None

    def __new__(cls, text: str, field: str | None = None) -> "FieldError":
        obj = super().__new__(cls, text)
        obj.field = field
        return obj

    def __repr__(self) -> str:
        return f"FieldError({str.__repr__(self)}, field={self.field!r})"


def field_of(error: object) -> str | None:
    """The field an error is about, or None for a plain sentence or a form-wide error."""
    return getattr(error, "field", None)


def for_field(errors: Iterable[object], field: str) -> list[str]:
    """The errors about ``field``, in order."""
    return [str(e) for e in errors if field_of(e) == field]


def fields(errors: Iterable[object]) -> set[str]:
    """Every field name that has at least one error."""
    return {f for f in (field_of(e) for e in errors) if f}


def mark(errors: list, start: int, field: str) -> None:
    """Give ``field`` to every plain sentence a helper appended to ``errors`` from index ``start`` on, so shared
    helpers that only know sentences (a person or location lookup, the custom field parser) need no change."""
    for i in range(start, len(errors)):
        if field_of(errors[i]) is None:
            errors[i] = FieldError(str(errors[i]), field)


# The openings of the password rules' messages (security.password_problems, and the "do not match" sentence the
# reset, invitation and account forms add), for keyed() on the forms that set a password (2.30.0).
PASSWORD_OPENINGS: tuple[tuple[str, str], ...] = (
    ("Use at least", "password"),
    ("Use at most", "password"),
    ("That password is too common", "password"),
    ("The two passwords do not match", "confirm_password"),
)


def keyed(text: str, openings: Iterable[tuple[str, str]]) -> str:
    """One message from a service that raises a single sentence, given the field of the first opening it starts
    with; a message that matches none stays a plain sentence (an error about the whole form)."""
    for opening, field in openings:
        if text.startswith(opening):
            return FieldError(text, field)
    return text
