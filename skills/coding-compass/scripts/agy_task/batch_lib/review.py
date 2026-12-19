"""Review verdict parsing."""

from ..ship_review_checks import extract_last_verdict


def review_verdict(response: str) -> str:
    """Require an explicit final VERDICT line via ship's parser; anything else is BLOCK."""
    return "PASS" if extract_last_verdict(response) == "PASS" else "BLOCK"
