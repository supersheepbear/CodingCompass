"""Public tests for the redesigned board page and sync warning paths."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
COMPASS_DIR = TESTS_DIR.parent
BOARD_PY = COMPASS_DIR / "scripts" / "board.py"
BOARD_HTML = COMPASS_DIR / "board" / "index.html"


@unittest.skipIf(sys.platform == "win32", "board.py keeps POSIX fcntl file locking")
class TestBoardRows(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="board-rows-"))
        self.addCleanup(shutil.rmtree, self.tmpdir, ignore_errors=True)
        self.runs_dir = self.tmpdir / "runs"
        self.gh_log = self.tmpdir / "gh.log"
        self.gh_log.write_text("", encoding="utf-8")
        self.gh_cases = self.tmpdir / "gh-cases.json"
        self.gh_cases.write_text("{}", encoding="utf-8")
        self.make_fake_gh()

    def make_fake_gh(self):
        bindir = self.tmpdir / "bin"
        bindir.mkdir()
        script = bindir / "gh"
        script.write_text(
            f"""#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
log = Path({str(self.gh_log)!r})
cases = json.loads(Path({str(self.gh_cases)!r}).read_text())
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")
if "api" in args:
    path = args[args.index("api") + 1].split("?", 1)[0]
    parts = path.split("/")
    repo = "/".join(parts[1:3]) if len(parts) >= 3 else ""
    repo_case = cases.get("repo:" + repo, {{}})
    if repo_case.get("marker"):
        Path(repo_case["marker"]).write_text("x", encoding="utf-8")
    time.sleep(float(repo_case.get("sleep", 0)))
    if repo_case.get("api_fail"):
        sys.stderr.write(repo_case.get("stderr", "synthetic milestone list failure\\n"))
        raise SystemExit(1)
    print(json.dumps(repo_case.get("milestones", [])))
    raise SystemExit(0)
if "view" in args:
    number = args[args.index("view") + 1]
elif "edit" in args:
    number = args[args.index("edit") + 1]
else:
    number = ""
case = cases.get(number, {{"mode": "fail"}})
if case.get("marker"):
    Path(case["marker"]).write_text("x", encoding="utf-8")
time.sleep(float(case.get("sleep", 0)))
if "edit" in args:
    if case.get("edit_fail"):
        sys.stderr.write(case.get("edit_stderr", "synthetic label failure\\n"))
        raise SystemExit(1)
    print(json.dumps({{"ok": True}}))
    raise SystemExit(0)
if case.get("mode") == "fail":
    sys.stderr.write(case.get("stderr", "synthetic gh failure\\n"))
    raise SystemExit(1)
milestone = case.get("milestone")
payload = {{"state": "CLOSED" if case.get("mode") == "closed" else "OPEN",
           "closedAt": case.get("closedAt"),
           "milestone": {{"title": milestone}} if milestone else None,
           "title": case.get("title", "")}}
if not case.get("body_missing"):
    payload["body"] = case.get("body", "")
print(json.dumps(payload))
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def new_board(self, name, repositories=None):
        home = self.tmpdir / name / "home"
        home.mkdir(parents=True)
        root = self.tmpdir / name / "board"
        config_dir = home / ".config" / "compass"
        config_dir.mkdir(parents=True)
        section = {
            "directory": str(root),
            "url": "http://example.test:8443/",
            "ticket_repositories": repositories
            if repositories is not None
            else {"#": "owner/repo"},
        }
        (config_dir / "local.json").write_text(
            json.dumps({"schema_version": 1, "board": section}), encoding="utf-8"
        )
        return home, root

    def env(self, home, extra=None):
        tmp = self.tmpdir / "tmp"
        tmp.mkdir(exist_ok=True)
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "USERPROFILE": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_STATE_HOME": str(home / ".local" / "state"),
                "TMPDIR": str(tmp),
                "PATH": str(self.tmpdir / "bin") + os.pathsep + env.get("PATH", ""),
                "AGY_TASK_RUNS_DIR": str(self.runs_dir),
                "CODING_COMPASS_TEST": "1",
            }
        )
        for name in (
            "PYTHONPATH",
            "AGY_TASK_RUN_ID",
            "AGY_TASK_GH_BIN",
            "CODING_COMPASS_SUITE_RUNS_DIR",
        ):
            env.pop(name, None)
        env.update(extra or {})
        return env

    def run_board(self, home, *args, extra=None, timeout=60):
        return subprocess.run(
            [sys.executable, str(BOARD_PY), *args],
            check=False,
            env=self.env(home, extra),
            cwd=str(self.tmpdir),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def write_row(self, root, row_id, row):
        rows = root / "data" / "rows"
        rows.mkdir(parents=True, exist_ok=True)
        (rows / f"{row_id}.json").write_text(
            json.dumps(row, ensure_ascii=False), encoding="utf-8"
        )

    def row(self, root, row_id):
        return json.loads(
            (root / "data" / "rows" / f"{row_id}.json").read_text(encoding="utf-8")
        )

    def set_cases(self, cases):
        self.gh_cases.write_text(json.dumps(cases), encoding="utf-8")

    def timeline_file(self, repo, number):
        owner, name = repo.split("/", 1)
        return (
            self.runs_dir
            / "_panel"
            / "board_timelines"
            / f"{owner}__{name}__{number}.json"
        )
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_page_redesign_overview_stage_timeline_and_stall(self):
        script = self.tmpdir / "page_redesign_probe.js"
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
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
const pad = n => String(n).padStart(2, "0");
const STALL_MS = 5*60*60*1000;
const safeUrl = u => {{ const s = String(u ?? "").trim(); return /^https?:\\/\\//i.test(s) ? s : ""; }};
const STATUS_RUN = "进行中", STATUS_STANDBY = "待命", STATUS_WAIT = "等你拍板";
const PHASES = ["计划","写代码","审查","完整测试","开 PR","合并"];
const LABELS = ["Plan","Write code","Review","Full test","PR","Merge"];
const STATUS_QUEUED = "排队";
const ACTIVE_STATUSES = ["进行中","等你拍板",STATUS_QUEUED];
const FILTERS = [{{id:"all",label:"All"}},{{id:"doing",label:"In progress"}},{{id:"ask",label:"Awaiting decision"}}];
const ROLE_NAMES = {{worker:"Worker",reviewer:"Reviewer",pre_reviewer:"Pre-reviewer",architecture_reviewer:"Architecture reviewer",pr_writer:"PR writer",supervisor:"Supervisor"}};
const MODEL_NAMES = {{"gpt-6.2-sol":"GPT-6.2 Sol"}};
for (const name of ["fmtTime","fmtRelTime","fmtDur","prInfo","durText","liveStatus","waitingReason","ownerSessionText","stalledInfo","stateText","stageIndex","stageBarHtml","timelineHtml","overviewHtml","ticketInfo","displayTitle","summaryText","matchesFilter","projectOf","projectName","milestoneOf","compareMilestones","groupByMilestone","githubRepo","githubLinksHtml","renderLegacy","boardMode","activeRowsFor","workerName","currentWork","nextStepText","blockerText","cardDetails","renderCard","renderAttentionCard","rowKey","renderMilestones","projectTabs"]) {{
  eval(extract(name));
}}
const uiState={{f:"all",tab:"",r:{{}}}};
const boardMeta={{mode:"github",repo:"owner/repo"}};
const lastRows=[{{}}];
function saveState(){{}}
const renderCalls=[];
function renderBoard(rows,mode,repo){{renderCalls.push({{mode,repo}});}}
eval(extract("applyFilter"));
applyFilter("doing");
const now = Date.parse("2026-01-10T12:00:00Z");
const rows = [
  {{status: "进行中", live_status: "进行中", project: "owner/SampleRepo", milestone: "3.8", last_activity_at: "2026-01-10T11:00:00Z", updated: "2026-01-10T11:00:00Z", url: "https://github.com/owner/SampleRepo/issues/1"}},
  {{status: "进行中", live_status: "待命", waiting_reason: "等主管派审查", stage_key: "写代码", project: "owner/SampleRepo", milestone: "未分", last_activity_at: "2026-01-10T06:00:00Z", updated: "2026-01-10T07:00:00Z"}},
  {{status: "等你拍板", live_status: "等你拍板", project: "owner/Other", milestone: "未分", owner_session: "abcdef1234567890", updated: "2026-01-10T10:00:00Z", blocker: "你同意吗？"}},
  {{status: "做完了", live_status: "做完了", project: "owner/SampleRepo", title: "Old done", updated: "2026-01-09T10:00:00Z"}},
];
const elements={{filters:{{innerHTML:""}},overview:{{innerHTML:""}},ghLinks:{{innerHTML:""}},attention:{{hidden:false,innerHTML:""}},tabs:{{innerHTML:""}},board:{{innerHTML:""}}}};
const document={{getElementById:id=>elements[id]}};
eval(extract("renderBoard"));
uiState.tab="owner/SampleRepo";
renderBoard(rows,"github","owner/SampleRepo");
const out = {{
  overview: overviewHtml(rows, now),
  tabsHtml: elements.tabs.innerHTML,
  attentionHtml: elements.attention.innerHTML,
  boardHtml: elements.board.innerHTML,
  stage: stageBarHtml({{stage_bar:[{{name:"计划",state:"done"}},{{name:"写代码",state:"done"}},{{name:"审查",state:"now"}},{{name:"完整测试",state:"todo"}},{{name:"开 PR",state:"todo"}},{{name:"合并",state:"todo"}}],round:2}}),
  timelineEmpty: timelineHtml({{timeline:[]}}),
  timeline: timelineHtml({{timeline:[{{at:"2026-01-10T09:00:00Z",text:"状态：进行中"}}]}}),
  oldStalled: stalledInfo(rows[1], now),
  freshStalled: stalledInfo(rows[0], now),
  justUnderStalled: stalledInfo({{status:"进行中",last_activity_at:"2026-01-10T07:00:01Z"}}, now),
  justOverStalled: stalledInfo({{status:"进行中",last_activity_at:"2026-01-10T06:59:59Z"}}, now),
  tenHourStalled: stalledInfo({{status:"进行中",live_status:"进行中",stalled:true,last_activity_at:"2026-01-10T02:00:00Z",updated:"2026-01-10T02:00:00Z"}}, now),
  repo: githubRepo([{{url:"https://github.com/owner/repo/issues/1"}}]),
  noRepo: githubRepo([{{url:"https://example.test/custom/1"}}]),
  links: githubLinksHtml("owner/repo", now),
  legacy: renderLegacy([{{ticket:"#1",status:"进行中",title:"Local",updated:"2026-01-10T10:00:00Z"}}], now),
  githubMode: boardMode({{rows:[],mode:"github"}}),
  legacyMode: boardMode({{rows:[],mode:"legacy"}}),
  defaultMode: boardMode({{}}),
  activeCount: activeRowsFor([
    {{status:"进行中",ticket_ok:false}},
    {{status:"进行中",ticket_ok:true}},
    {{status:"做完了",ticket_ok:true}},
  ]).length,
  queuedActive: activeRowsFor([{{status:"排队",ticket_ok:true}}]).length,
  dedupQueued: activeRowsFor([
    {{status:"进行中",ticket_ok:true,project:"owner/repo",issue_number:8}},
    {{status:"排队",ticket_ok:true,project:"owner/repo",issue_number:8}},
  ]).length,
  queuedReason: stateText({{status:"排队",live_status:"待命",waiting_reason:"排队中",updated:"2026-01-10T11:00:00Z"}}, now),
  card: renderCard({{row_id:"t1",status:"进行中",title:"",summary:"",issue_summary:"",stage_key:"写代码",stage_bar:[{{name:"写代码",state:"now"}}],project:"owner/SampleRepo"}}, now),
  waitCard: renderCard(rows[2], now, true),
  work: currentWork({{status:"进行中",stage_key:"写代码",active_workers:[{{role:"worker",model:"gpt-6.2-sol"}}]}}),
  runningWork: currentWork({{status:"进行中",stage_key:"写代码",running_workers:[{{role:"worker",model:"gpt-6.2-sol"}}],active_workers:[{{role:"worker",model:"stale-model"}}]}}),
  pendingReviewWork: currentWork({{status:"进行中",stage_key:"审查",review_pending:true,running_workers:[]}}),
  suiteWork: currentWork({{status:"进行中",stage_key:"完整测试",running_workers:[{{role:"supervisor"}}]}}),
  suiteMarkerWork: currentWork({{status:"进行中",stage_key:"完整测试",full_suite_running:true}}),
  preReviewAtCode: currentWork({{status:"进行中",stage_key:"写代码",active_workers:[{{role:"pre_reviewer",model:"gpt-6.2-sol"}}]}}),
  archReviewAtPlan: currentWork({{status:"进行中",stage_key:"计划",active_workers:[{{role:"architecture_reviewer",model:"gpt-6.2-sol"}}]}}),
  passedSuite: currentWork({{status:"进行中",stage_key:"完整测试",active_workers:[],result:"完整测试通过 10/10"}}),
  openedPr: currentWork({{status:"进行中",stage_key:"合并",active_workers:[],pr_url:"https://github.com/owner/repo/pull/12"}}),
  runningSupervisor: currentWork({{status:"进行中",stage_key:"完整测试",active_workers:[{{role:"supervisor",model:""}}]}}),
  waitingWork: currentWork(rows[2]),
  standbyDetail: stateText(rows[1], now),
  runningDetail: stateText(rows[0], now),
  ownerShort: ownerSessionText({{owner_session:"abcdef1234567890"}}),
  ownerStored: ownerSessionText({{owner_session:"abcdef1234567890",owner_session_name:"主管甲"}}),
  waitingFallback: waitingReason({{live_status:"待命"}}),
  milestoneCard: renderCard({{row_id:"m1",status:"进行中",live_status:"待命",milestone:"3.8",title:"有里程碑",project:"owner/SampleRepo"}}, now),
  ownerCard: renderCard({{row_id:"o1",status:"进行中",live_status:"待命",owner_session:"abcdef1234567890",title:"有会话",project:"owner/SampleRepo"}}, now),
  attentionCard: renderAttentionCard(rows[2], now),
  nextFallback: nextStepText({{}}),
  blockerFallback: blockerText({{status:"等你拍板"}}),
  tabs: projectTabs(activeRowsFor(rows)),
  milestones: groupByMilestone(rows.filter(r=>projectOf(r)==="owner/SampleRepo"),"owner/SampleRepo").map(x=>x[0]),
  milestoneBoard: renderMilestones(rows.filter(r=>projectOf(r)==="owner/SampleRepo"),"owner/SampleRepo",now,"all"),
  filterMode: renderCalls[0].mode,
  filterRepo: renderCalls[0].repo,
}};
console.log(JSON.stringify(out));
""",
            encoding="utf-8",
        )
        result = subprocess.run(
            ["node", str(script)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIn('In progress <span class="n">1</span>', data["overview"])
        self.assertIn('Standby <span class="n">1</span>', data["overview"])
        self.assertIn('Awaiting decision <span class="n">1</span>', data["overview"])
        self.assertIn("Last updated", data["overview"])
        self.assertIn("stage-bar", data["stage"])
        self.assertIn("is-done", data["stage"])
        self.assertIn("is-now", data["stage"])
        self.assertIn("Full test", data["stage"])
        self.assertNotIn("完整测试", data["stage"])
        self.assertEqual(data["timelineEmpty"], "")
        self.assertIn('<details class="details">', data["timeline"])
        self.assertNotIn(" open", data["timeline"])
        self.assertEqual(data["oldStalled"], {"stalled": True, "text": "6 hours no activity"})
        self.assertEqual(data["freshStalled"], {"stalled": False, "text": ""})
        self.assertEqual(data["justUnderStalled"], {"stalled": False, "text": ""})
        self.assertEqual(data["justOverStalled"], {"stalled": True, "text": "5 hours no activity"})
        self.assertEqual(data["tenHourStalled"], {"stalled": True, "text": "10 hours no activity"})
        self.assertEqual(data["repo"], "owner/repo")
        self.assertEqual(data["noRepo"], "")
        self.assertIn("Queue by priority", data["links"])
        self.assertIn("Closed in last week", data["links"])
        self.assertIn("label%3AP0", data["links"])
        self.assertIn("sort%3Acreated-asc", data["links"])
        self.assertEqual(data["links"].count("<a "), 2)
        self.assertIn("Non-GitHub project", data["legacy"])
        self.assertEqual(data["githubMode"], "github")
        self.assertEqual(data["legacyMode"], "legacy")
        self.assertEqual(data["defaultMode"], "github")
        self.assertEqual(data["activeCount"], 1)
        self.assertNotIn("工单标题待同步", data["card"])
        self.assertIn("Summary pending", data["card"])
        self.assertIn("Blocker", data["card"])
        self.assertIn('<details class="card-more">', data["card"])
        self.assertNotIn('<details class="card-more" open', data["card"])
        self.assertIn('class="state-detail"', data["card"])
        self.assertIn("Other", data["waitCard"])
        self.assertIn("你同意吗？", data["waitCard"])
        self.assertIn("6 hours no activity: 等主管派审查", data["standbyDetail"])
        self.assertEqual(data["ownerShort"], "abcdef12")
        self.assertEqual(data["ownerStored"], "主管甲")
        self.assertEqual(data["waitingFallback"], "Waiting for supervisor to dispatch next step")
        self.assertIn("milestone-chip", data["milestoneCard"])
        self.assertIn("3.8", data["milestoneCard"])
        self.assertIn("Manager session: abcdef12", data["ownerCard"])
        self.assertIn("What's happening", data["attentionCard"])
        self.assertIn("Now", data["attentionCard"])
        self.assertNotIn("card-more", data["attentionCard"])
        self.assertIn("milestone-chip", data["attentionCard"])
        self.assertIn("Manager session: abcdef12", data["attentionCard"])
        self.assertIn("GPT-6.2 Sol Worker", data["work"])
        self.assertIn("GPT-6.2 Sol Worker", data["runningWork"])
        self.assertNotIn("stale-model", data["runningWork"])
        self.assertEqual(data["pendingReviewWork"], "A review seat has not submitted.")
        self.assertIn("Supervisor is running the full test suite.", data["suiteWork"])
        self.assertEqual(data["suiteMarkerWork"], "Running full test suite.")
        self.assertEqual(data["queuedActive"], 1)
        self.assertEqual(data["dedupQueued"], 1)
        self.assertIn("排队中", data["queuedReason"])
        self.assertIn("Pre-reviewer is reviewing.", data["preReviewAtCode"])
        self.assertNotIn("is editing code.", data["preReviewAtCode"])
        self.assertIn("Architecture reviewer is reviewing.", data["archReviewAtPlan"])
        self.assertNotIn("is writing the plan card.", data["archReviewAtPlan"])
        self.assertEqual(data["passedSuite"], "完整测试通过 10/10")
        self.assertEqual(data["openedPr"], "Current worker unknown.")
        self.assertIn("Supervisor is running the full test suite.", data["runningSupervisor"])
        self.assertEqual(data["waitingWork"], "Awaiting decision.")
        self.assertEqual(data["nextFallback"], "Next step pending")
        self.assertEqual(data["blockerFallback"], "Blocker pending")
        self.assertEqual(data["tabs"], ["owner/Other", "owner/SampleRepo"])
        self.assertEqual(data["tabsHtml"].count('role="tab"'), 2)
        self.assertIn("Other", data["attentionHtml"])
        self.assertIn("你同意吗？", data["attentionHtml"])
        self.assertIn("3.8", data["boardHtml"])
        self.assertIn("No milestone", data["milestoneBoard"])
        self.assertIn("3.8", data["milestoneBoard"])
        self.assertNotIn("Old done", data["boardHtml"])
        page_src = BOARD_HTML.read_text(encoding="utf-8")
        self.assertNotIn("已结束", page_src)
        self.assertNotIn("endedRowsFor", page_src)
        self.assertNotIn("renderEnded", page_src)
        self.assertEqual(data["milestones"], ["3.8", "No milestone"])
        self.assertEqual(data["filterMode"], "github")
        self.assertEqual(data["filterRepo"], "owner/repo")
        html = BOARD_HTML.read_text(encoding="utf-8")
        self.assertIn("renderBoard(data.rows,boardMeta.mode,boardMeta.repo)", html)
        self.assertIn('if(mode==="legacy")', html)
        self.assertIn("const activeRows=activeRowsFor(rows);", html)
        self.assertIn('role="tab"', html)
        self.assertIn("data-project", html)
        self.assertIn('id="attention"', html)
        self.assertNotIn("d.order", html)
        self.assertNotIn("待开单", html)
        self.assertNotIn("做完了", html)
        self.assertNotIn("放弃或已并入", html)
        self.assertEqual(html.find('id:"queue"'), -1)
        self.assertEqual(html.find('id:"backlog"'), -1)
        self.assertEqual(html.find('id:"done"'), -1)
        self.assertEqual(html.find('id:"dropped"'), -1)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_active_worker_keeps_work_text_and_adds_blocker_line(self):
        script = self.tmpdir / "active_worker_blocker_probe.js"
        script.write_text(
            f"""
const fs = require("fs");
const src = fs.readFileSync({str(BOARD_HTML)!r}, "utf8");
const fn = name => {{ const s = src.indexOf("function " + name + "("); const e = src.indexOf("\\nfunction ", s + 1); return src.slice(s, e < 0 ? src.length : e); }};
const txt = v => v == null ? "" : String(v).trim();
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}}[c]));
const STATUS_RUN = "进行中", STATUS_STANDBY = "待命", STATUS_WAIT = "等你拍板";
const ROLE_NAMES = {{worker:"Worker"}}, MODEL_NAMES = {{"gpt-6.2-sol":"GPT-6.2 Sol"}};
const liveStatus = d => txt(d.live_status) || txt(d.status), stateText = d => currentWork(d);
for (const n of ["ticketInfo","displayTitle","summaryText","stageBarHtml","cardDetails","milestoneOf","projectName","projectOf","ownerSessionText","fmtRelTime","nextStepText","blockerText"]) eval(`function ${{n}}(){{return ""}}`);
for (const n of ["workerName","currentWork","renderCard"]) eval(fn(n));
const running = {{status:"进行中",live_status:"进行中",stage_key:"写代码",
  blocker:"等 #927 合并后再派",running_workers:[{{role:"worker",model:"gpt-6.2-sol"}}]}};
console.log(JSON.stringify({{work:currentWork(running), folded:renderCard(running, Date.parse("2026-01-10T12:00:00Z"))}}));
""",
            encoding="utf-8",
        )
        result = subprocess.run(
            ["node", str(script)], check=False, capture_output=True, text=True, timeout=20
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIn("GPT-6.2 Sol Worker is editing code.", data["work"])
        self.assertNotIn("Waiting for blocker", data["work"])
        self.assertIn("state-blocker", data["folded"])
        self.assertIn("Blocker: 等 #927 合并后再派", data["folded"])
        self.assertIn("GPT-6.2 Sol Worker", data["folded"])
        self.assertNotIn('class="card block"', data["folded"])

    def test_set_summary_override_validation_and_issue_summary_ignored(self):
        home, root = self.new_board("summary-set", {"#": "owner/repo"})
        self.write_row(
            root, "t2",
            {"status": "进行中", "ticket": "#2", "title": "Row",
             "issue_summary": "旧默认摘要"},
        )
        override = self.run_board(
            home, "set", "t2", json.dumps({"summary": "  先修卡片。  "})
        )
        self.assertEqual(override.returncode, 0, override.stderr)
        self.assertEqual(self.row(root, "t2")["summary"], "先修卡片。")
        self.assertEqual(self.row(root, "t2")["issue_summary"], "旧默认摘要")
        cleared = self.run_board(home, "set", "t2", json.dumps({"summary": None}))
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertNotIn("summary", self.row(root, "t2"))
        too_long = self.run_board(home, "set", "t2", json.dumps({"summary": "长" * 121}))
        self.assertEqual(too_long.returncode, 1)
        self.assertIn("summary", too_long.stderr)
        self.assertNotIn("summary", self.row(root, "t2"))
        limit = self.run_board(home, "set", "t2", json.dumps({"summary": "长" * 120}))
        self.assertEqual(limit.returncode, 0, limit.stderr)
        self.assertEqual(len(self.row(root, "t2")["summary"]), 120)
        ignored = self.run_board(
            home, "set", "t2", json.dumps({"issue_summary": "手填"})
        )
        self.assertEqual(ignored.returncode, 0, ignored.stderr)
        self.assertEqual(self.row(root, "t2")["issue_summary"], "旧默认摘要")
        no_summary = self.run_board(
            home, "set", "t2", json.dumps({"summary": 42})
        )
        self.assertEqual(no_summary.returncode, 1)
        self.assertIn("summary", no_summary.stderr)

    def test_board_resolves_owner_session_names(self):
        home, root = self.new_board("owner-session", {"#": "owner/repo"})
        config_path = home / ".config" / "compass" / "local.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["session_names"] = {"sess-abcdef12": "主管乙"}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.write_row(
            root, "t1",
            {"status": "进行中", "ticket": "#1", "owner_session": "sess-abcdef12"},
        )
        self.write_row(
            root, "t2",
            {"status": "进行中", "ticket": "#2", "owner_session": "rawsession12345"},
        )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        items = {item["row_id"]: item for item in board["rows"]}
        self.assertEqual(items["t1"]["owner_session_name"], "主管乙")
        self.assertEqual(items["t2"]["owner_session_name"], "rawsessi")

    def test_manual_stage_recomputes_stage_key(self):
        home, root = self.new_board("manual-stage", {"#": "owner/repo"})
        self.write_row(
            root, "t2",
            {"status": "进行中", "ticket": "#2", "title": "Row",
             "stage": "写代码", "stage_key": "写代码"},
        )
        result = self.run_board(
            home, "set", "t2",
            json.dumps({"stage": "完整测试", "stage_key": "合并"}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.row(root, "t2")
        self.assertEqual(row["stage_key"], "完整测试")
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        item = next(entry for entry in board["rows"] if entry["row_id"] == "t2")
        self.assertEqual(
            [step["name"] for step in item["stage_bar"] if step["state"] == "now"],
            ["完整测试"],
        )
        result = self.run_board(
            home, "set", "t2", json.dumps({"stage": "审查"})
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.row(root, "t2")["stage_key"], "审查")

    def test_sync_metadata_refresh_keeps_old_activity_time(self):
        home, root = self.new_board("sync-old-activity", {"#": "owner/repo"})
        old_time = "2025-01-01T00:00:00-05:00"
        self.write_row(
            root, "t2",
            {"status": "进行中", "ticket": "#2", "title": "Old",
             "updated": old_time},
        )
        self.set_cases({"2": {"mode": "open", "title": "New title",
                             "body": "新摘要。", "milestone": "4.1"}})
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.row(root, "t2")
        self.assertEqual(row["last_activity_at"], old_time)
        self.assertEqual(row["title"], "New title")
        self.assertEqual(row["issue_summary"], "新摘要。")
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        item = next(entry for entry in board["rows"] if entry["row_id"] == "t2")
        self.assertTrue(item["stalled"])

    def test_sync_extracts_summary_from_first_prose_block_and_clears_empty_body(self):
        home, root = self.new_board("summary-sync", {"#": "owner/repo"})
        self.write_row(
            root, "t2",
            {"status": "进行中", "ticket": "#2", "title": "Row",
             "issue_summary": "旧默认摘要"},
        )
        body = "\n\n# 标题\n<!-- 注释 -->\n```\n代码不算\n```\n> - **修好复审状态。** 后面是验收。\n"
        self.set_cases({"2": {"mode": "open", "body": body}})
        first = self.run_board(home, "sync")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.row(root, "t2")["issue_summary"], "修好复审状态。")
        self.set_cases({"2": {"mode": "open", "body_missing": True}})
        missing = self.run_board(home, "sync")
        self.assertEqual(missing.returncode, 0, missing.stderr)
        self.assertEqual(self.row(root, "t2")["issue_summary"], "修好复审状态。")
        self.assertIn("保留原摘要", missing.stdout)
        self.set_cases({"2": {"mode": "open", "body": ""}})
        cleared = self.run_board(home, "sync")
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertNotIn("issue_summary", self.row(root, "t2"))

    def test_set_discards_milestone_from_patch_after_sync(self):
        home, root = self.new_board("milestone-set-patch", {"#": "owner/repo"})
        self.write_row(
            root, "t7",
            {"status": "进行中", "ticket": "#7", "title": "Row"},
        )
        self.set_cases({"7": {"mode": "open", "milestone": "里程碑 3.9b：易借股隔夜做空"}})
        synced = self.run_board(home, "sync")
        self.assertEqual(synced.returncode, 0, synced.stderr)
        self.assertEqual(self.row(root, "t7")["milestone"], "3.9b")
        calls_before = self.gh_log.read_text(encoding="utf-8")
        updated = self.run_board(
            home, "set", "t7", json.dumps({"stage": "审查", "milestone": "3.9"}),
        )
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertEqual(self.row(root, "t7")["milestone"], "3.9b")
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        row = next(item for item in board["rows"] if item.get("ticket") == "#7")
        self.assertEqual(row["milestone"], "3.9b")
        self.assertEqual(self.gh_log.read_text(encoding="utf-8"), calls_before)

    def test_set_does_not_query_github_or_touch_milestone(self):
        home, root = self.new_board("milestone-set-no-gh", {"#": "owner/repo"})
        self.write_row(
            root, "row",
            {"status": "进行中", "ticket": "#7", "title": "Row", "milestone": "4.1"},
        )
        self.set_cases({"7": {"mode": "fail", "stderr": "set must not call gh\n"}})
        result = self.run_board(home, "set", "row", json.dumps({"stage": "写代码"}))
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.row(root, "row")
        self.assertEqual(row["milestone"], "4.1")
        self.assertEqual(row["stage"], "写代码")
        self.assertEqual(self.gh_log.read_text(encoding="utf-8"), "")

    def test_sync_repo_milestone_query_stays_outside_the_board_lock(self):
        home, root = self.new_board("milestone-sync-lock", {"#": "owner/repo"})
        self.write_row(
            root, "one", {"status": "进行中", "ticket": "#1", "title": "One"}
        )
        marker = self.tmpdir / "sync-gh-started"
        self.set_cases({
            "1": {"mode": "open"},
            "2": {"mode": "open", "milestone": "4.2"},
            "repo:owner/repo": {"milestones": [], "sleep": 3.2, "marker": str(marker)},
        })
        process = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "sync"],
            env=self.env(home),
            cwd=str(self.tmpdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not marker.exists():
                time.sleep(0.02)
            self.assertTrue(marker.exists())
            second = self.run_board(
                home, "set", "two",
                json.dumps({"status": "进行中", "ticket": "#2", "title": "Two"}),
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            _out, err = process.communicate(timeout=20)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(self.row(root, "one")["milestone"], "repo")
        self.assertEqual(self.row(root, "two")["title"], "Two")

    def test_sync_reads_milestone_in_the_same_issue_query(self):
        home, root = self.new_board("milestone-sync", {"#": "owner/repo"})
        self.write_row(
            root, "row",
            {"status": "进行中", "ticket": "#2", "title": "Row", "milestone": "未分"},
        )
        self.set_cases({"2": {"mode": "open", "milestone": "里程碑 3.9b：易借股隔夜做空"}})
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.row(root, "row")["milestone"], "3.9b")
        calls = [
            json.loads(line)
            for line in self.gh_log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(
            calls,
            [["issue", "view", "2", "-R", "owner/repo", "--json", "state,closedAt,milestone,title,body"]],
        )

    def test_missing_issue_milestone_uses_repo_name_or_unassigned(self):
        cases = [
            ("owner/SampleRepo", [], "SampleRepo"),
            ("owner/repo", [{"title": "4.1 收尾"}], "未分"),
        ]
        for index, (repo, milestones, expected) in enumerate(cases):
            with self.subTest(repo=repo, expected=expected):
                home, root = self.new_board(f"milestone-fallback-{index}", {"#": repo})
                number = str(7 + index)
                self.write_row(
                    root, "row",
                    {"status": "进行中", "ticket": f"#{number}", "title": "Row"},
                )
                self.set_cases({
                    number: {"mode": "open"},
                    f"repo:{repo}": {"milestones": milestones},
                })
                result = self.run_board(home, "sync")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.row(root, "row")["milestone"], expected)
                calls = [
                    json.loads(line)
                    for line in self.gh_log.read_text(encoding="utf-8").splitlines()
                ]
                self.assertIn(
                    ["api", f"repos/{repo}/milestones?state=all"],
                    calls,
                )

    def test_milestone_query_failure_warns_and_keeps_original(self):
        home, root = self.new_board("milestone-fail", {"#": "owner/repo"})
        self.write_row(
            root, "row",
            {"status": "进行中", "ticket": "#9", "title": "Row", "milestone": "3.2"},
        )
        self.set_cases({"9": {"mode": "fail", "stderr": "milestone lookup failed\n"}})
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.row(root, "row")["milestone"], "3.2")
        self.assertIn("milestone lookup failed", result.stdout)

    def test_page_groups_and_labels_rows_by_milestone(self):
        html = BOARD_HTML.read_text(encoding="utf-8")
        self.assertIn("function groupByMilestone", html)
        self.assertIn('data-ms="${esc(ms)}"', html)
        self.assertIn('function milestoneOf', html)
        self.assertIn('No milestone', html)
    def test_title_is_first_forty_characters_on_set_and_sync(self):
        home, root = self.new_board("title", {"#": "owner/repo"})
        long_title = "一二三四五六七八九十" * 10
        result = self.run_board(
            home,
            "set",
            "t1",
            json.dumps({"status": "进行中", "ticket": "#1", "title": long_title}),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        row_path = root / "data" / "rows" / "t1.json"
        self.assertEqual(json.loads(row_path.read_text(encoding="utf-8"))["title"], long_title[:40])

        self.set_cases({"1": {"mode": "open", "title": long_title}})
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(row_path.read_text(encoding="utf-8"))["title"], long_title[:40])
        board = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        self.assertEqual(board["rows"][0]["title"], long_title[:40])

    def test_sync_label_failure_still_deletes_row_and_warns(self):
        home, root = self.new_board("label-fail", {"#": "owner/repo"})
        self.write_row(
            root, "closed", {"status": "进行中", "ticket": "#9", "title": "Closed"}
        )
        self.set_cases(
            {
                "9": {
                    "mode": "closed",
                    "closedAt": "2026-01-02T12:00:00Z",
                    "edit_fail": True,
                    "edit_stderr": "label remove failed\n",
                }
            }
        )
        result = self.run_board(home, "sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((root / "data" / "rows" / "closed.json").exists())
        self.assertIn("WARNING", result.stdout)
        self.assertIn("label remove failed", result.stdout)

    def test_sync_board_write_failure_still_deletes_row_and_warns(self):
        home, root = self.new_board("board-fail", {"#": "owner/repo"})
        self.write_row(
            root, "closed", {"status": "进行中", "ticket": "#4", "title": "Closed"}
        )
        self.set_cases({"4": {"mode": "closed", "closedAt": "2026-01-02T12:00:00Z"}})
        inject = self.tmpdir / "sync-inject"
        inject.mkdir()
        (inject / "sitecustomize.py").write_text(
            "import os\n_real = os.replace\ndef replace(src, dst):\n"
            "    if os.path.basename(str(dst)) == 'board.json':\n"
            "        raise OSError('synthetic sync board write failure')\n"
            "    return _real(src, dst)\nos.replace = replace\n",
            encoding="utf-8",
        )
        result = self.run_board(home, "sync", extra={"PYTHONPATH": str(inject)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((root / "data" / "rows" / "closed.json").exists())
        self.assertIn("WARNING", result.stdout)
        self.assertIn("synthetic sync board write failure", result.stdout)

    def test_set_rejects_active_row_with_pr_url_only(self):
        home, root = self.new_board("pr-only", {"#": "owner/repo"})
        result = self.run_board(
            home,
            "set",
            "pr-only",
            json.dumps(
                {
                    "status": "进行中",
                    "title": "PR only",
                    "url": "https://github.com/owner/repo/pull/9",
                }
            ),
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("工单号", result.stderr)
        self.assertFalse((root / "data" / "rows" / "pr-only.json").exists())
    def test_set_due_requires_timezone(self):
        home, root = self.new_board("due", {"#": "owner/repo"})
        self.write_row(root, "due", {"status": "进行中", "ticket": "#629", "title": "due"})
        ok = self.run_board(home, "set", "due", "{}", "--due", "2026-12-13T13:00:00-05:00")
        before = (root / "data" / "rows" / "due.json").read_bytes()
        bad = self.run_board(home, "set", "due", json.dumps({"title": "bad"}), "--due", "2026-12-13T13:00:00")
        after_bad = (root / "data" / "rows" / "due.json").read_bytes()
        kept = self.run_board(home, "set", "due", json.dumps({"title": "kept"}))
        self.assertEqual((ok.returncode, self.row(root, "due")["due"], bad.returncode, after_bad == before, kept.returncode, self.row(root, "due")["due"]), (0, "2026-12-13T13:00:00-05:00", 1, True, 0, "2026-12-13T13:00:00-05:00"), ok.stderr + bad.stderr + kept.stderr)
    def test_build_default_next_step_uses_merge_permission_rule(self):
        home, root = self.new_board("merge-next", {"#": "owner/repo"})
        cases = (
            ("open-pr", "开 PR", "申请开好后按合并许可规则合并。"),
            ("merge-stage", "合并", "按合并许可规则合并。"),
        )
        for row_id, stage, _expected in cases:
            self.write_row(
                root,
                row_id,
                {"status": "进行中", "ticket": "#5", "title": row_id, "stage": stage},
            )
        result = self.run_board(home, "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        board_data = json.loads((root / "data" / "board.json").read_text(encoding="utf-8"))
        by_id = {item["row_id"]: item for item in board_data["rows"]}
        for row_id, _stage, expected in cases:
            self.assertEqual(by_id[row_id]["next_step"], expected)
            self.assertNotIn("等你批准", by_id[row_id]["next_step"])


if __name__ == "__main__":
    unittest.main()
