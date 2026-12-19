"""Board title fallback when the ticket title has not been synced yet."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BOARD_HTML = Path(__file__).resolve().parent.parent / "board" / "index.html"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TitleFallbackTest(unittest.TestCase):
    def test_display_title_uses_repo_name_then_ticket_label(self):
        tmp = Path(tempfile.mkdtemp(prefix="board-title-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        script = tmp / "title.js"
        script.write_text(
            f"""
const fs = require("fs");
const src = fs.readFileSync({str(BOARD_HTML)!r}, "utf8");
function extract(name) {{
  const start = src.indexOf("function " + name + "(");
  if (start < 0) throw new Error("missing " + name);
  const open = src.indexOf("{{", start);
  let depth = 0;
  for (let i = open; i < src.length; i++) {{
    if (src[i] === "{{") depth++;
    if (src[i] === "}}") {{ depth--; if (depth === 0) return src.slice(start, i + 1); }}
  }}
  throw new Error("unbalanced " + name);
}}
const txt = v => v == null ? "" : String(v).trim();
const safeUrl = u => {{ const s = String(u ?? "").trim(); return /^https?:\\/\\//i.test(s) ? s : ""; }};
eval(extract("displayTitle"));
console.log(JSON.stringify([
  displayTitle({{url: "https://github.com/example/repo/issues/1115"}}, "#1115"),
  displayTitle({{}}, "#7"),
  displayTitle({{}}, "—"),
  displayTitle({{title: "已同步"}}),
]));
""",
            encoding="utf-8",
        )
        result = subprocess.run(
            ["node", str(script)], check=False, capture_output=True, text=True, timeout=20
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            ["repo #1115", "Ticket #7", "—", "已同步"],
        )
