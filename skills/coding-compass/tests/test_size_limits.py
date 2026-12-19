"""Byte-budget checks for the fixed eight-file hot-layer reread set (card 05).

Budget unit is raw UTF-8 bytes including frontmatter, whitespace, links, newlines
and code blocks. The eight hot-layer files are fixed; the on-demand manual layer
and the cold history layer are deliberately NOT counted here.
"""

from pathlib import Path
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent

SKILL_FILE = "SKILL.md"
HOT_LAYER_FILES = (
    SKILL_FILE,
    "references/backends.md",
    "references/verification.md",
    "references/gates.md",
    "references/worker-sessions.md",
    "references/plan-format.md",
    "references/supervisor-style.md",
    "references/review-verdict.md",
)
# User 2026-12-06: 文档可以多写字，让无背景的 AI/人读懂并正确执行。
# Supervisor #410: 130,000 B total; SKILL's 12,619 B rewrite + about 10% headroom.
MAX_SKILL_BYTES = 13_800
MAX_TOTAL_BYTES = 130_000
MAX_FILE_LINES = 350


def measure_bytes(path: Path) -> tuple[int | None, str | None]:
    """Return (byte_count, error). Missing or invalid UTF-8 is an error, not zero."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, f"missing hot-layer file: {path}"
    except OSError as exc:
        return None, f"unreadable hot-layer file: {path}: {exc}"
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        return None, f"invalid UTF-8 in hot-layer file: {path}: {exc}"
    return len(raw), None


def check_hot_layer_budget(skill_dir: Path) -> tuple[list[str], dict[str, int], int]:
    """Check the fixed eight-file byte budget.

    Returns (errors, per-file sizes, required-file total). Only the fixed eight
    files are measured; growing references/manual or references/history must not
    change the budget.
    """
    errors: list[str] = []
    sizes: dict[str, int] = {}
    for rel in HOT_LAYER_FILES:
        count, error = measure_bytes(skill_dir / rel)
        if error is not None:
            errors.append(error)
            continue
        sizes[rel] = count
        lines = len((skill_dir / rel).read_text(encoding="utf-8").splitlines())
        if lines > MAX_FILE_LINES:
            errors.append(f"{rel} exceeds {MAX_FILE_LINES} lines: {lines} lines")

    skill = sizes.get(SKILL_FILE)
    if skill is not None and skill > MAX_SKILL_BYTES:
        errors.append(f"SKILL.md exceeds {MAX_SKILL_BYTES} B: {skill} B")

    total = sum(sizes.values())
    if len(sizes) == len(HOT_LAYER_FILES) and total > MAX_TOTAL_BYTES:
        errors.append(f"8 hot-layer files exceed {MAX_TOTAL_BYTES} B: {total} B")
    return errors, sizes, total


def format_budget_gap(skill_dir: Path, errors: list[str], sizes: dict[str, int], total: int) -> str:
    rows = [f"{rel}: {sizes.get(rel, 'MISSING')} B" for rel in HOT_LAYER_FILES]
    rows.append(f"total: {total} B (cap {MAX_TOTAL_BYTES} B)")
    return "hot-layer budget gap in {}:\n{}".format(
        skill_dir, "\n".join(rows + ["-" * 40] + errors))


class TestSizeLimits(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="test_size_limits_"))

    def tearDown(self):
        import shutil

        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def write_hot_layer(self, skill_bytes: bytes, refs: dict[str, bytes] | None = None) -> Path:
        skill_dir = self.temp_dir / "fake-skill"
        (skill_dir / "references").mkdir(parents=True, exist_ok=True)
        (skill_dir / SKILL_FILE).write_bytes(skill_bytes)
        for rel, content in (refs or {}).items():
            path = skill_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return skill_dir

    def test_real_tree_size_limits(self):
        """The real eight-file hot layer must be inside the hard caps."""
        errors, sizes, total = check_hot_layer_budget(COMPASS_DIR)
        self.assertEqual(errors, [], format_budget_gap(COMPASS_DIR, errors, sizes, total))

    def test_skill_at_exact_byte_cap_passes_and_one_over_fails(self):
        for extra, should_pass in ((0, True), (1, False)):
            with self.subTest(byte_over=extra):
                refs = {rel: b"x" for rel in HOT_LAYER_FILES[1:]}
                skill_dir = self.write_hot_layer(b"a" * (MAX_SKILL_BYTES + extra), refs)
                errors, _sizes, _total = check_hot_layer_budget(skill_dir)
                problem = any(f"SKILL.md exceeds {MAX_SKILL_BYTES} B" in err for err in errors)
                self.assertEqual(not problem, should_pass, errors)

    def test_total_at_exact_cap_passes_and_one_over_fails(self):
        # SKILL at its cap + six 6,000 B references + the remaining total budget.
        base_refs = {rel: b"a" * 6_000 for rel in HOT_LAYER_FILES[1:-1]}
        remainder = MAX_TOTAL_BYTES - MAX_SKILL_BYTES - 6_000 * len(base_refs)
        for extra, should_pass in ((0, True), (1, False)):
            with self.subTest(byte_over=extra):
                refs = dict(base_refs)
                refs[HOT_LAYER_FILES[-1]] = b"a" * (remainder + extra)
                skill_dir = self.write_hot_layer(b"a" * MAX_SKILL_BYTES, refs)
                errors, _sizes, total = check_hot_layer_budget(skill_dir)
                problem = total > MAX_TOTAL_BYTES
                self.assertEqual(not problem, should_pass, errors)

    def test_multibyte_chinese_counts_bytes_not_characters(self):
        # The character count fits the cap; the raw UTF-8 byte count exceeds it.
        characters = MAX_SKILL_BYTES // 3 + 1
        skill_dir = self.write_hot_layer("中".encode("utf-8") * characters,
                                         {rel: b"x" for rel in HOT_LAYER_FILES[1:]})
        errors, sizes, _total = check_hot_layer_budget(skill_dir)
        self.assertEqual(sizes[SKILL_FILE], characters * 3)
        self.assertTrue(any("SKILL.md exceeds" in err for err in errors), errors)

    def test_each_hot_file_at_line_cap_passes_and_one_over_fails(self):
        for rel in HOT_LAYER_FILES:
            for extra in (0, 1):
                with self.subTest(file=rel, extra=extra):
                    refs = {name: b"x" for name in HOT_LAYER_FILES[1:]}
                    skill_dir = self.write_hot_layer(b"x", refs)
                    (skill_dir / rel).write_bytes(b"x\n" * (MAX_FILE_LINES + extra))
                    errors, _sizes, _total = check_hot_layer_budget(skill_dir)
                    self.assertEqual(bool(errors), bool(extra), errors)

    def test_missing_hot_file_fails(self):
        skill_dir = self.write_hot_layer(b"a", {rel: b"x" for rel in HOT_LAYER_FILES[1:-1]})
        errors, _sizes, _total = check_hot_layer_budget(skill_dir)
        self.assertTrue(any("missing hot-layer file" in err for err in errors), errors)

    def test_invalid_utf8_hot_file_fails(self):
        refs = {rel: b"x" for rel in HOT_LAYER_FILES[1:]}
        refs[HOT_LAYER_FILES[1]] = b"\xff\xfe invalid utf-8"
        skill_dir = self.write_hot_layer(b"a", refs)
        errors, _sizes, _total = check_hot_layer_budget(skill_dir)
        self.assertTrue(any("invalid UTF-8" in err for err in errors), errors)

    def test_manual_and_history_layer_do_not_count_toward_budget(self):
        refs = {rel: b"a" for rel in HOT_LAYER_FILES[1:]}
        skill_dir = self.write_hot_layer(b"a", refs)
        before_errors, before_sizes, before_total = check_hot_layer_budget(skill_dir)
        self.assertEqual(before_errors, [])

        (skill_dir / "references" / "manual").mkdir(parents=True, exist_ok=True)
        (skill_dir / "references" / "manual" / "delivery.md").write_bytes(b"m" * 100_000)
        (skill_dir / "references" / "history").mkdir(parents=True, exist_ok=True)
        (skill_dir / "references" / "history" / "core.md").write_bytes(b"h" * 100_000)

        after_errors, after_sizes, after_total = check_hot_layer_budget(skill_dir)
        self.assertEqual(after_errors, [])
        self.assertEqual(before_total, after_total)
        self.assertEqual(set(before_sizes), set(after_sizes))


if __name__ == "__main__":
    unittest.main()
