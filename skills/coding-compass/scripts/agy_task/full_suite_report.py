"""Read real JUnit case counts from pytest or Node reports."""

from pathlib import Path
import xml.etree.ElementTree as ET

COUNT_KEYS = ("ran", "failures", "errors", "skipped")
CASE_TAGS = {"failures": "failure", "errors": "error", "skipped": "skipped"}


def _case_counts(cases: list[ET.Element]) -> dict[str, int]:
    counts = dict.fromkeys(COUNT_KEYS, 0)
    counts["ran"] = len(cases)
    for key, tag in CASE_TAGS.items():
        counts[key] = sum(case.find(tag) is not None for case in cases)
    return counts


def _declared(element: ET.Element, attr: str) -> int | None:
    raw = element.get(attr)
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"JUnit {attr} count is not an integer: {raw!r}") from exc
    if value < 0:
        raise ValueError(f"JUnit {attr} count is negative: {value}")
    return value


def _test_id(case: ET.Element) -> str:
    classname = case.get("classname") or ""
    name = case.get("name") or ""
    return f"{classname}.{name}" if classname else name


def read_report_counts(report: Path) -> tuple[dict[str, int], list[str]]:
    """Count actual test cases, verify declared counts, and return skipped test ids."""
    try:
        root = ET.parse(report).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"Invalid JUnit XML: {exc}") from exc
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError(f"JUnit report root must be testsuite or testsuites, not {root.tag}")
    cases = list(root.iter("testcase"))
    if not cases:
        raise ValueError("JUnit report contains no test cases")
    counts = _case_counts(cases)
    skipped_tests = [_test_id(case) for case in cases if case.find("skipped") is not None]

    layers = [root, *(element for element in root.iter("testsuite") if element is not root)]
    for layer in layers:
        actual = _case_counts(list(layer.iter("testcase")))
        for key, attr in (("ran", "tests"), ("failures", "failures"), ("errors", "errors"), ("skipped", "skipped")):
            declared = _declared(layer, attr)
            if declared is not None and declared != actual[key]:
                raise ValueError(f"JUnit {attr} count disagrees with test cases")
    return counts, skipped_tests
