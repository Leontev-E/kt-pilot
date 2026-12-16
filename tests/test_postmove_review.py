"""Sensitive headers in external FBTool diagnostics must not reach public launch jobs."""
import pytest

from app import launches


@pytest.mark.parametrize(
    ("diagnostic", "secret_values"),
    [
        (
            "Cookie: c_user=123; xs=COOKIE_SECRET; fr=FR_SECRET\r\nMeta: Session expired",
            ("123", "COOKIE_SECRET", "FR_SECRET"),
        ),
        (
            "Authorization: Basic AUTH_SECRET\r\nMeta: Session expired",
            ("AUTH_SECRET",),
        ),
        (
            '{"Cookie":"c_user=123; xs=COOKIE_SECRET", "error":"Session expired"}',
            ("123", "COOKIE_SECRET"),
        ),
        (
            '{"Authorization":"Basic AUTH_SECRET", "error":"Session expired"}',
            ("AUTH_SECRET",),
        ),
    ],
)
def test_external_diagnostics_redact_complete_header_values(diagnostic, secret_values):
    result = launches._upload_text(diagnostic)
    assert "Session expired" in result
    for value in secret_values:
        assert value not in result


def test_header_redaction_happens_before_line_boundaries_are_collapsed():
    result = launches._upload_text(
        "Cookie: c_user=123; xs=COOKIE_SECRET\n"
        "Authorization: Basic AUTH_SECRET\n"
        "Meta: Session expired"
    )
    assert "Session expired" in result
    assert "COOKIE_SECRET" not in result
    assert "AUTH_SECRET" not in result
    assert "123" not in result
