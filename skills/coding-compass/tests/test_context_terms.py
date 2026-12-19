"""Tests that every term in CONTEXT.md has a plain one-sentence explanation."""

from pathlib import Path
import re
import unittest

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
CONTEXT_PATH = COMPASS_DIR / "CONTEXT.md"

TERM_HEADER_RE = re.compile(r"^\s*\*\*(.+?)(?::\*\*|\*\*:)\s*$", re.MULTILINE)
PLAIN_HEADER_RE = re.compile(r"^\s*_(?:Plain(?: language)?|大白话)_:(.*)$")


def count_sentences(text: str) -> int:
    """Count sentences ending with ., !, or ?."""
    cleaned = text.strip()
    if not cleaned:
        return 0
    sentences = [s.strip() for s in re.split(r"[.!?]+(?:\s+|$)", cleaned) if s.strip()]
    return len(sentences)


def extract_terms(content: str) -> list[tuple[str, str]]:
    """Extract list of (term_name, term_body) from markdown content."""
    matches = list(TERM_HEADER_RE.finditer(content))
    terms = []
    for i, m in enumerate(matches):
        term_name = m.group(1).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(content)
        body = content[start:end]
        terms.append((term_name, body))
    return terms


def extract_plain_lines(body: str) -> list[str]:
    """Find _Plain_: line and any continuation lines."""
    lines = body.splitlines()
    plain_lines = []
    in_plain = False
    for line in lines:
        m = PLAIN_HEADER_RE.match(line)
        if m:
            in_plain = True
            content = m.group(1).strip()
            if content:
                plain_lines.append(content)
            continue
        if in_plain:
            stripped = line.strip()
            if not stripped or stripped.startswith("_Avoid_") or stripped.startswith("**"):
                break
            if line.startswith("  ") or line.startswith("\t"):
                plain_lines.append(stripped)
            else:
                break
    return plain_lines


def check_context_terms(content: str) -> list[str]:
    """Check that every term in content has a one-sentence plain explanation.

    Returns a list of error messages (empty if all terms valid).
    """
    terms = extract_terms(content)
    if not terms:
        return ["No terms found in content"]

    errors = []
    for term_name, body in terms:
        if not any(PLAIN_HEADER_RE.match(l) for l in body.splitlines()):
            errors.append(f"Term '{term_name}' lacks a plain explanation (_Plain_: ...)")
            continue
        plain_lines = extract_plain_lines(body)
        if not plain_lines:
            errors.append(f"Term '{term_name}' has an empty plain explanation")
            continue
        if len(plain_lines) > 1:
            errors.append(f"Term '{term_name}' plain explanation spans multiple lines: {plain_lines}")
            continue
        explanation = plain_lines[0].strip()
        num_sentences = count_sentences(explanation)
        if num_sentences > 1:
            errors.append(f"Term '{term_name}' plain explanation has multiple sentences: {explanation}")
    return errors


class TestContextTerms(unittest.TestCase):
    def test_synthetic_term_without_plain_explanation_fails(self):
        """Synthetic markdown with a term lacking plain explanation produces errors."""
        synthetic_content = """# Language
### Category
**Foo term**:
Description of foo without plain explanation.
_Avoid_: bar
"""
        errors = check_context_terms(synthetic_content)
        self.assertTrue(len(errors) > 0)
        self.assertTrue(any("Foo term" in err for err in errors))

    def test_synthetic_term_with_plain_explanation_passes(self):
        """Synthetic markdown with a valid plain explanation passes with no errors."""
        synthetic_content = """# Language
### Category
**Foo term**:
_Plain_: Foo is a sample term used to verify test behavior.
Description of foo.
_Avoid_: bar
"""
        errors = check_context_terms(synthetic_content)
        self.assertEqual(errors, [])

    def test_synthetic_term_with_empty_explanation_fails(self):
        """Synthetic markdown with empty explanation produces an error."""
        synthetic_content = """# Language
### Category
**Foo term**:
_Plain_:
Description of foo.
_Avoid_: bar
"""
        errors = check_context_terms(synthetic_content)
        self.assertTrue(any("empty" in err for err in errors))

    def test_synthetic_term_with_multiline_explanation_fails(self):
        """Synthetic markdown with a multiline plain explanation produces an error."""
        synthetic_content = """# Language
### Category
**Foo term**:
_Plain_: First line of explanation.
  Second line of explanation continuing here.
Description of foo.
_Avoid_: bar
"""
        errors = check_context_terms(synthetic_content)
        self.assertTrue(len(errors) > 0)
        self.assertTrue(any("multiple lines" in err for err in errors))

    def test_synthetic_term_with_multiple_sentences_fails(self):
        """Synthetic markdown with multiple sentences in explanation produces an error."""
        synthetic_content = """# Language
### Category
**Foo term**:
_Plain_: First sentence here. Second sentence starts here.
Description of foo.
_Avoid_: bar
"""
        errors = check_context_terms(synthetic_content)
        self.assertTrue(len(errors) > 0)
        self.assertTrue(any("multiple sentences" in err for err in errors))

    def test_synthetic_term_with_internal_colon_passes(self):
        """Synthetic markdown with colon inside bold (**Foo:**) still parses."""
        synthetic_content = """# Language
### Category
**Foo term:**
_Plain_: Foo is a sample term used to verify test behavior.
Description of foo.
_Avoid_: bar
"""
        errors = check_context_terms(synthetic_content)
        self.assertEqual(errors, [])

    def test_real_context_terms_have_plain_explanations(self):
        """Every term in coding-compass CONTEXT.md must have a plain one-sentence explanation."""
        self.assertTrue(CONTEXT_PATH.is_file(), f"Missing {CONTEXT_PATH}")
        content = CONTEXT_PATH.read_text(encoding="utf-8")
        errors = check_context_terms(content)
        self.assertEqual(
            errors,
            [],
            f"Terms lacking plain explanation in {CONTEXT_PATH.name}:\n" + "\n".join(errors),
        )


if __name__ == "__main__":
    unittest.main()
