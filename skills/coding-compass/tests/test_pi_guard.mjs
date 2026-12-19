/**
 * Unit tests for compass-guard.ts decision logic using Node.js test runner.
 */

import test from "node:test";
import assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { execFileSync } from "node:child_process";
import {
  default as installGuard,
  captureChangedBaseline,
  countLines,
  evaluatePath,
  checkHumanSummary,
  recordApprovalRequest,
  isPathInside,
  isReadOnlyRun,
  resolveLineLimit,
  scanChangedLines,
} from "../scripts/pi_guard/compass-guard.ts";

test("tool guard denies worker git writes and allows reads in both shells", async () => {
  const handlers = new Map();
  installGuard({ on: (name, handler) => handlers.set(name, handler) });
  const toolCall = handlers.get("tool_call");
  const cases = [
    ["git commit -am done", true],
    ["git add -A", true],
    ["git merge main", true],
    ["git stash", true],
    ["git -C workspace commit -m done", true],
    ["git.exe commit -m done", true],
    ["git --no-pager commit", true],
    ['git -C "C:/my repo" commit', true],
    ['& "git.exe" commit', true],
    ["git --no-pager add -A", true],
    ["git --no-optional-locks stash", true],
    ["git --no-pager merge main", true],
    ["& 'git.exe' 'stash'", true],
    ['"git" "add" -A', true],
    ["git log --grep commit", true],
    ["git status", false],
    ["git status --short", false],
    ["git diff", false],
    ["git diff add.py", false],
    ["git log -1", false],
    ["git commit-tree", false],
    ["notgit commit", false],
    ["git-helper commit", false],
  ];
  for (const separator of ["\n", ";", "|", "&&", "||"]) {
    cases.push([`git status${separator}git commit -m done`, true]);
    cases.push([`git status${separator}echo commit`, false]);
  }
  for (const toolName of ["bash", "powershell"]) {
    for (const [command, denied] of cases) {
      const result = await toolCall({ toolName, input: { command } }, {});
      assert.equal(result?.block, denied ? true : undefined, `${toolName}: ${command}`);
      if (denied) {
        assert.match(result.reason, /pi workers never run git add\/commit\/merge\/stash; the runner commits/);
      }
    }
  }
});

test("evaluatePath allows workspace files", () => {
  const cwd = "C:\\test\\workspace";
  const res = evaluatePath("src\\index.ts", cwd, [cwd]);
  assert.equal(res.allowed, true);
});

test("evaluatePath rejects sensitive files", () => {
  const cwd = "C:\\test\\workspace";
  const res1 = evaluatePath("settings.json", cwd, [cwd]);
  assert.equal(res1.allowed, false);
  assert.match(res1.reason || "", /sensitive/i);

  const res2 = evaluatePath(".env", cwd, [cwd]);
  assert.equal(res2.allowed, false);

  const res3 = evaluatePath("credentials.json", cwd, [cwd]);
  assert.equal(res3.allowed, false);
});

test("evaluatePath rejects out-of-bounds absolute paths", () => {
  const cwd = "C:\\test\\workspace";
  const outPath = "D:\\other\\secret.txt";
  const res = evaluatePath(outPath, cwd, [cwd]);
  assert.equal(res.allowed, false);
  assert.match(res.reason || "", /outside/i);
});

test("checkHumanSummary validates clean summary", () => {
  const valid = `
## Summary for humans
Asked: 做一个测试
Why: 验证功能
Did: 写了测试用例
Result: 测试通过
Left: 没有遗留
`;
  const issues = checkHumanSummary(valid);
  assert.deepEqual(issues, []);
});

test("checkHumanSummary catches missing fields and jargon", () => {
  const missingField = `
## Summary for humans
Asked: 做一个测试
Why: 验证功能
Result: 测试通过
Left: 没有遗留
`;
  const issues1 = checkHumanSummary(missingField);
  assert.ok(issues1.includes("missing_field:did"));

  const withJargon = `
## Summary for humans
Asked: 做一个测试
Why: 验证功能
Did: 改造了 API 和 endpoint
Result: 跑过了 unit test
Left: 无
`;
  const issues2 = checkHumanSummary(withJargon);
  assert.ok(issues2.some((i) => i.startsWith("jargon:api")));
  assert.ok(issues2.some((i) => i.startsWith("jargon:endpoint")));
  assert.ok(issues2.some((i) => i.startsWith("jargon:unit_test")));
});

test("recordApprovalRequest writes approval_request.json", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pi_guard_test_"));
  try {
    process.env.AGY_TASK_RUN_ID = "test-run-1";
    process.env.AGY_TASK_RUNS_DIR = tmpDir;

    recordApprovalRequest("write", "C:\\outside\\forbidden.txt");

    const reqFile = path.join(tmpDir, "test-run-1", "approval_request.json");
    assert.ok(fs.existsSync(reqFile));
    const data = JSON.parse(fs.readFileSync(reqFile, "utf-8"));
    assert.equal(data.type, "path_out_of_bounds");
    assert.equal(data.tool, "write");
    assert.equal(data.target, "C:\\outside\\forbidden.txt");
  } finally {
    delete process.env.AGY_TASK_RUN_ID;
    delete process.env.AGY_TASK_RUNS_DIR;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("isReadOnlyRun recognizes review, roundtable, and investigation groups", () => {
  const prevGroup = process.env.AGY_TASK_GROUP;
  try {
    process.env.AGY_TASK_GROUP = "roundtable";
    assert.equal(isReadOnlyRun(), true);
    process.env.AGY_TASK_GROUP = "worker";
    assert.equal(isReadOnlyRun(), false);
  } finally {
    if (prevGroup === undefined) delete process.env.AGY_TASK_GROUP;
    else process.env.AGY_TASK_GROUP = prevGroup;
  }
});

test("scanChangedLines skips untouched and non-grown snapshot files while flagging grown files", () => {
  const tmpRepo = fs.mkdtempSync(path.join(os.tmpdir(), "pi_guard_git_"));
  try {
    execFileSync("git", ["init"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.email", "test@example.com"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.name", "Test"], { cwd: tmpRepo });
    const skillDir = path.join(tmpRepo, "skills", "coding-compass");
    fs.mkdirSync(skillDir, { recursive: true });
    fs.writeFileSync(path.join(skillDir, "untouched.py"), Array(650).fill("x").join("\n"));
    fs.writeFileSync(path.join(skillDir, "baseline.py"), Array(640).fill("x").join("\n"));
    fs.writeFileSync(path.join(skillDir, "small.py"), "x\n");
    execFileSync("git", ["add", "."], { cwd: tmpRepo });
    execFileSync("git", ["commit", "-m", "init"], { cwd: tmpRepo });

    const snapShrink = path.join(skillDir, "snap_shrink.py");
    fs.writeFileSync(snapShrink, Array(640).fill("x").join("\n"));
    const baseline = captureChangedBaseline(tmpRepo);

    fs.writeFileSync(snapShrink, Array(638).fill("x").join("\n"));
    fs.writeFileSync(path.join(skillDir, "baseline.py"), Array(645).fill("x").join("\n"));
    fs.writeFileSync(path.join(skillDir, "small.py"), Array(602).fill("x").join("\n"));
    const flagged = scanChangedLines(tmpRepo, baseline).map((o) => o.file).sort();
    assert.deepEqual(flagged, ["skills/coding-compass/baseline.py", "skills/coding-compass/small.py"]);
  } finally {
    fs.rmSync(tmpRepo, { recursive: true, force: true });
  }
});

test("countLines matches Python splitlines for empty and trailing newlines", () => {
  assert.equal(countLines(""), 0);
  assert.equal(countLines("a\nb\nc"), 3);
  assert.equal(countLines("a\nb\nc\n"), 3);
  assert.equal(countLines(Array(350).fill("x").join("\n") + "\n"), 350);
  assert.equal(countLines(Array(351).fill("x").join("\n") + "\n"), 351);
});

test("scanChangedLines ignores pre-existing untouched 650-line untracked file and flags 600->601 baseline", () => {
  const tmpRepo = fs.mkdtempSync(path.join(os.tmpdir(), "pi_guard_boundary_"));
  try {
    execFileSync("git", ["init"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.email", "test@example.com"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.name", "Test"], { cwd: tmpRepo });
    const skillDir = path.join(tmpRepo, "skills", "coding-compass");
    fs.mkdirSync(skillDir, { recursive: true });
    const exactFile = path.join(skillDir, "exact600.py");
    fs.writeFileSync(exactFile, Array(600).fill("x").join("\n") + "\n");
    execFileSync("git", ["add", "."], { cwd: tmpRepo });
    execFileSync("git", ["commit", "-m", "init"], { cwd: tmpRepo });

    fs.writeFileSync(path.join(skillDir, "preexisting_650.py"), Array(650).fill("x").join("\n") + "\n");
    const baseline = captureChangedBaseline(tmpRepo);
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), []);

    fs.writeFileSync(exactFile, Array(601).fill("x").join("\n") + "\n");
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), [
      { file: "skills/coding-compass/exact600.py", count: 601 },
    ]);
  } finally {
    fs.rmSync(tmpRepo, { recursive: true, force: true });
  }
});

test("installGuard captures turn baseline and skips untouched 650-line file while flagging 600->601", async () => {
  const tmpRepo = fs.mkdtempSync(path.join(os.tmpdir(), "pi_guard_hook_"));
  const prevCwd = process.cwd();
  const prevBaselineEnv = process.env.AGY_TASK_LINE_LIMIT_BASELINE;
  delete process.env.AGY_TASK_LINE_LIMIT_BASELINE;
  try {
    execFileSync("git", ["init"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.email", "test@example.com"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.name", "Test"], { cwd: tmpRepo });
    const skillDir = path.join(tmpRepo, "skills", "coding-compass");
    fs.mkdirSync(skillDir, { recursive: true });
    const exactFile = path.join(skillDir, "exact600.py");
    fs.writeFileSync(exactFile, Array(600).fill("x").join("\n") + "\n");
    execFileSync("git", ["add", "."], { cwd: tmpRepo });
    execFileSync("git", ["commit", "-m", "init"], { cwd: tmpRepo });

    fs.writeFileSync(path.join(skillDir, "preexisting_650.py"), Array(650).fill("x").join("\n") + "\n");
    process.chdir(tmpRepo);
    const handlers = new Map();
    installGuard({ on: (name, handler) => handlers.set(name, handler) });
    const settle = handlers.get("agent_before_settle");

    assert.equal(await settle(), undefined);

    // Without pyproject max_file_lines: 601 lines injects advisory reminder without blocking
    fs.writeFileSync(exactFile, Array(601).fill("x").join("\n") + "\n");
    const advisoryRes = await settle();
    assert.notEqual(advisoryRes?.continue, true);
    const advisoryMsg = advisoryRes?.entries?.[0]?.content || "";
    assert.match(advisoryMsg, /exact600\.py: 601 lines \(limit 600\)/);
    assert.match(advisoryMsg, /advisory, non-blocking/i);
    assert.match(advisoryMsg, /responsibilities/i);
    assert.doesNotMatch(advisoryMsg, /must be split/i);
    assert.doesNotMatch(advisoryMsg, /preexisting_650\.py/);

    // Configured 350 and 700 enforce exact cap with continue: true and responsibility guidance
    const cfgPath = path.join(tmpRepo, "pyproject.toml");
    for (const limit of [350, 700]) {
      fs.writeFileSync(cfgPath, `[tool.python-package-development]\nmax_file_lines = ${limit}\n`);
      fs.writeFileSync(exactFile, Array(limit).fill("x").join("\n") + "\n");
      assert.equal(await settle(), undefined);
      fs.writeFileSync(exactFile, Array(limit + 1).fill("x").join("\n") + "\n");
      const res = await settle();
      assert.equal(res?.continue, true);
      const msg = res?.entries?.[0]?.content || "";
      assert.match(msg, new RegExp(`exact600\\.py: ${limit + 1} lines \\(limit ${limit}\\)`));
      assert.match(msg, /responsibilities/i);
      assert.doesNotMatch(msg, /must be split/i);
      assert.doesNotMatch(msg, /preexisting_650\.py/);
    }

    // Valid alternative TOML forms match Python tomllib (inline table, single quotes, dotted, underscores)
    for (const toml of [
      "[tool]\npython-package-development = { max_file_lines = 700 }\n",
      "['tool'.'python-package-development']\nmax_file_lines = 7_00\n",
      "[tool]\n\"python-package-development\".max_file_lines = 700\n",
    ]) {
      fs.writeFileSync(cfgPath, toml);
      assert.deepEqual(resolveLineLimit(tmpRepo), { limit: 700, enforced: true });
    }

    // Invalid max_file_lines, missing python3, timeout, and malformed JSON fail explicitly
    fs.writeFileSync(cfgPath, '[tool.python-package-development]\nmax_file_lines = "bad"\n');
    const errRes = await settle();
    assert.equal(errRes?.continue, true);
    assert.match(errRes?.entries?.[0]?.content || "", /Invalid line-limit configuration/);
    assert.match(resolveLineLimit(tmpRepo, { pythonBin: "nonexistent-python3-bin-xyz" }).error || "", /not found/);
    assert.match(
      resolveLineLimit(tmpRepo, { pythonBin: process.execPath, scriptPath: "-e", timeoutMs: 30 }).error || "",
      /Failed to resolve line-limit config/
    );
    const badJson = path.join(tmpRepo, "bad_json.py");
    fs.writeFileSync(badJson, "print('not-json')\n");
    assert.match(resolveLineLimit(tmpRepo, { scriptPath: badJson }).error || "", /Invalid JSON/);
    const slowPy = path.join(tmpRepo, "slow.py");
    fs.writeFileSync(slowPy, "import time; time.sleep(0.5)\n");
    assert.match(resolveLineLimit(tmpRepo, { scriptPath: slowPy, timeoutMs: 25 }).error || "", /timed out/);
  } finally {
    process.chdir(prevCwd);
    if (prevBaselineEnv !== undefined) process.env.AGY_TASK_LINE_LIMIT_BASELINE = prevBaselineEnv;
    fs.rmSync(tmpRepo, { recursive: true, force: true });
  }
});

test("scanChangedLines allows pure rename of 601-line file (unstaged/staged) and flags +1 line", () => {
  const tmpRepo = fs.mkdtempSync(path.join(os.tmpdir(), "pi_guard_rename_"));
  try {
    execFileSync("git", ["init"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.email", "test@example.com"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.name", "Test"], { cwd: tmpRepo });
    const skillDir = path.join(tmpRepo, "skills", "coding-compass");
    fs.mkdirSync(skillDir, { recursive: true });
    const orig = path.join(skillDir, "big_601.py");
    const renamed = path.join(skillDir, "big_601_renamed.py");
    const text601 = Array.from({ length: 601 }, (_, i) => `line ${i}`).join("\n") + "\n";
    fs.writeFileSync(orig, text601);
    execFileSync("git", ["add", "."], { cwd: tmpRepo });
    execFileSync("git", ["commit", "-m", "601"], { cwd: tmpRepo });

    const baseline = captureChangedBaseline(tmpRepo);
    fs.renameSync(orig, renamed);
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), []);

    execFileSync("git", ["add", "-A"], { cwd: tmpRepo });
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), []);

    fs.writeFileSync(renamed, text601 + "line 601\n");
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), [
      { file: "skills/coding-compass/big_601_renamed.py", count: 602 },
    ]);

    execFileSync("git", ["add", "-A"], { cwd: tmpRepo });
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), [
      { file: "skills/coding-compass/big_601_renamed.py", count: 602 },
    ]);

    execFileSync("git", ["reset", "--hard", "HEAD"], { cwd: tmpRepo });
    fs.rmSync(renamed, { force: true });
    fs.renameSync(orig, renamed);
    fs.writeFileSync(renamed, text601 + "line 601\n");
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), [
      { file: "skills/coding-compass/big_601_renamed.py", count: 602 },
    ]);
  } finally {
    fs.rmSync(tmpRepo, { recursive: true, force: true });
  }
});

test("scanChangedLines allows consecutive renames (RD + ??) and snapshot rename, flags +1 line", () => {
  const tmpRepo = fs.mkdtempSync(path.join(os.tmpdir(), "pi_guard_chain_rename_"));
  try {
    execFileSync("git", ["init"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.email", "test@example.com"], { cwd: tmpRepo });
    execFileSync("git", ["config", "user.name", "Test"], { cwd: tmpRepo });
    const skillDir = path.join(tmpRepo, "skills", "coding-compass");
    fs.mkdirSync(skillDir, { recursive: true });
    const orig = path.join(skillDir, "big.py");
    const middle = path.join(skillDir, "middle.py");
    const finalFile = path.join(skillDir, "final.py");
    const text601 = Array.from({ length: 601 }, (_, i) => `line ${i}`).join("\n") + "\n";
    fs.writeFileSync(orig, text601);
    execFileSync("git", ["add", "."], { cwd: tmpRepo });
    execFileSync("git", ["commit", "-m", "601"], { cwd: tmpRepo });

    const snapSrc = path.join(skillDir, "snap_601.py");
    const snapMid = path.join(skillDir, "snap_mid.py");
    const snapEnd = path.join(skillDir, "snap_end.py");
    fs.writeFileSync(snapSrc, text601.replace("line 0", "snap 0"));
    const baseline = captureChangedBaseline(tmpRepo);

    execFileSync("git", ["mv", "skills/coding-compass/big.py", "skills/coding-compass/middle.py"], { cwd: tmpRepo });
    fs.renameSync(middle, finalFile);
    fs.renameSync(snapSrc, snapMid);
    fs.renameSync(snapMid, snapEnd);
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), []);

    execFileSync("git", ["add", "-A"], { cwd: tmpRepo });
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), []);

    fs.writeFileSync(finalFile, text601 + "line 601\n");
    assert.deepEqual(scanChangedLines(tmpRepo, baseline), [
      { file: "skills/coding-compass/final.py", count: 602 },
    ]);
  } finally {
    fs.rmSync(tmpRepo, { recursive: true, force: true });
  }
});
