/**
 * compass-guard.ts - Safety guard extension for Pi headless runs in coding-compass.
 *
 * Enforces:
 * 1. Path boundaries for write/edit tools (blocks out-of-bounds writes -> approval_request.json & exit 4).
 * 2. Prohibited & dangerous git commands in bash/powershell.
 * 3. In-scope file line limits at agent_before_settle (enforces configured project max_file_lines; advisory 600 if unset).
 * 4. Deterministic "## Summary for humans" checks at agent_before_settle.
 */

import { execFileSync, spawnSync } from "child_process";
import * as crypto from "crypto";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { fileURLToPath } from "url";

const DEFAULT_LINE_LIMIT = 600;
const LINE_LIMIT_SCRIPT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "line_limit.py");
const IN_SCOPE_EXTENSIONS = new Set([".py", ".html", ".css", ".js"]);
const IN_SCOPE_SKILLS = ["skills/coding-compass"];
const EXCLUDED_PARTS = new Set(["__pycache__", "fixtures", "node_modules", ".git"]);
const READ_ONLY_GROUPS = new Set(["review", "roundtable", "investigation"]);

const SENSITIVE_PATTERNS = [
  /(?:^|[/\\])settings\.json$/i,
  /(?:^|[/\\])hooks\.json$/i,
  /\.gemini[/\\]config/i,
  /(?:^|[/\\])\.env(?:\.[a-zA-Z0-9_-]+)?$/i,
  /(?:^|[/\\])credentials(?:\.[a-zA-Z0-9_-]+)?$/i,
];

const GIT_DANGEROUS = [
  /\bgit\s+push\b/i,
  /\bgit\s+reset\s+.*--hard\b/i,
  /\bgit\s+reset\s+--hard\b/i,
  /\bgit\s+clean\b/i,
  /\bgit\s+branch\s+.*-D\b/i,
  /\bgit\s+.*(?:\s|^)(?:--force|-f|--force-with-lease)(?:\s|$)/i,
];

// Deliberately coarse: even `git log --grep commit` is denied for workers.
const WORKER_GIT_WRITE = /(?:^|[\s&])(?:git(?:\.exe)?|"git(?:\.exe)?"|'git(?:\.exe)?')(?=\s)[\s\S]*?[\s"'](?:add|commit|merge|stash)(?=[\s"']|$)/i;

const PROHIBITED_COMMANDS = [
  /\baswap\s+(?:switch|run|exec)\b/i,
  /--dangerously-skip-permissions\b/i,
];

const JARGON_PATTERNS: [string, RegExp][] = [
  ["api", /\bapi\b/i],
  ["endpoint", /\bendpoints?\b/i],
  ["refactor", /\brefactor(?:ing|ed|s)?\b/i],
  ["regex", /\bregex(?:p)?\b/i],
  ["devtools", /\bdevtools\b/i],
  ["cdp", /\bcdp\b/i],
  ["unit_test", /\bunit[\s_-]*tests?\b/i],
  ["fast_set", /\bfast[\s_-]*set\b/i],
  ["worktree", /\bworktrees?\b/i],
  ["commit_sha", /\bcommit[\s_-]*sha\b/i],
  ["backticks", /`/],
  ["file_path", new RegExp("(?:[a-zA-Z]:[\\\\/][^ \\t\\r\\n]+|/(?:[\\w.-]+/)+[\\w.-]+|[\\w.-]+[\\\\/][^ \\t\\r\\n]+\\.\\w+|\\b\\w+\\.(?:py|js|ts|json|md|html|css|txt|sh|ndjson|vbs|yml|yaml)\\b)")],
];

const FIELD_PATTERNS: Record<string, RegExp> = {
  asked: /^[-*]?\s*(?:\*\*)?asked(?:\*\*)?:\s*(.*)/im,
  why: /^[-*]?\s*(?:\*\*)?why(?:\*\*)?:\s*(.*)/im,
  did: /^[-*]?\s*(?:\*\*)?did(?:\*\*)?:\s*(.*)/im,
  result: /^[-*]?\s*(?:\*\*)?result(?:\*\*)?:\s*(.*)/im,
  left: /^[-*]?\s*(?:\*\*)?left(?:\*\*)?:\s*(.*)/im,
};

export function isPathInside(target: string, allowedRoots: string[]): boolean {
  const normTarget = path.resolve(target).toLowerCase();
  for (const root of allowedRoots) {
    const normRoot = path.resolve(root).toLowerCase();
    if (normTarget === normRoot || normTarget.startsWith(normRoot.replace(/[/\\]+$/, "") + path.sep.toLowerCase())) {
      return true;
    }
  }
  return false;
}

export function getAllowedDirectories(cwd: string): string[] {
  const allowed = [path.resolve(cwd)];
  const envAllowed = process.env.AGY_GUARD_ALLOWED_DIRS;
  if (envAllowed) {
    for (const p of envAllowed.split(path.delimiter)) {
      if (p.trim()) allowed.push(path.resolve(p.trim()));
    }
  }
  const tempDir = process.env.TEMP || process.env.TMP || os.tmpdir();
  if (tempDir) allowed.push(path.resolve(tempDir));
  allowed.push(path.resolve(os.homedir(), ".agent-runs"));
  allowed.push(path.resolve(os.homedir(), ".agent-specs"));

  const runId = process.env.AGY_TASK_RUN_ID;
  const runsDir = process.env.AGY_TASK_RUNS_DIR;
  if (runId && runsDir) {
    allowed.push(path.resolve(runsDir, runId));
  }
  return allowed;
}

export function evaluatePath(
  targetFile: string,
  cwd: string,
  allowedDirs?: string[]
): { allowed: boolean; reason?: string } {
  for (const pat of SENSITIVE_PATTERNS) {
    if (pat.test(targetFile)) {
      return { allowed: false, reason: `Guard: modifying sensitive file is forbidden: ${targetFile}` };
    }
  }
  const roots = allowedDirs || getAllowedDirectories(cwd);
  const resolved = path.isAbsolute(targetFile) ? path.resolve(targetFile) : path.resolve(cwd, targetFile);
  if (!isPathInside(resolved, roots)) {
    return { allowed: false, reason: `Guard: target file is outside workspace and allowed directories: ${targetFile}` };
  }
  return { allowed: true };
}

export function recordApprovalRequest(toolName: string, targetPath: string): void {
  const runId = process.env.AGY_TASK_RUN_ID;
  const runsDir = process.env.AGY_TASK_RUNS_DIR;
  if (!runId || !runsDir) return;
  const reqFile = path.resolve(runsDir, runId, "approval_request.json");
  const data = {
    type: "path_out_of_bounds",
    tool: toolName || "write",
    target: targetPath,
    timestamp: new Date().toISOString(),
  };
  try {
    fs.mkdirSync(path.dirname(reqFile), { recursive: true });
    fs.writeFileSync(reqFile, JSON.stringify(data, null, 2), "utf-8");
  } catch (err) {
    process.stderr.write(`Failed to write approval_request.json: ${err}\n`);
  }
}

export function isReadOnlyRun(): boolean {
  const envGroup = (process.env.AGY_TASK_GROUP || "").trim().toLowerCase();
  if (READ_ONLY_GROUPS.has(envGroup)) return true;
  const runId = process.env.AGY_TASK_RUN_ID;
  const runsDir = process.env.AGY_TASK_RUNS_DIR;
  if (runId && runsDir) {
    try {
      const runJsonPath = path.resolve(runsDir, runId, "run.json");
      if (fs.existsSync(runJsonPath)) {
        const data = JSON.parse(fs.readFileSync(runJsonPath, "utf-8"));
        const group = String(data?.group || "").trim().toLowerCase();
        if (READ_ONLY_GROUPS.has(group)) return true;
      }
    } catch {}
  }
  return false;
}

export interface BaselineEntry {
  sha256: string;
  lines: number;
}

export interface ChangedBaseline {
  repo_root: string;
  files: Record<string, BaselineEntry>;
}

export function countLines(content: string): number {
  if (!content) return 0;
  return content.replace(/(?:\r\n|\n|\r)$/, "").split(/\r\n|\n|\r/).length;
}

function getGitTopLevel(workspace: string): string | null {
  try {
    const out = execFileSync("git", ["rev-parse", "--show-toplevel"], {
      cwd: workspace,
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    return out || null;
  } catch {
    return null;
  }
}

function isInScope(relPosix: string, skillFilter: boolean): boolean {
  const parts = relPosix.split("/");
  if (parts.some((p) => EXCLUDED_PARTS.has(p))) return false;
  if (!IN_SCOPE_EXTENSIONS.has(path.extname(relPosix).toLowerCase())) return false;
  if (skillFilter && !IN_SCOPE_SKILLS.some((s) => relPosix.includes(s))) return false;
  return true;
}

interface FileFingerprint extends BaselineEntry {
  size: number;
}

function fingerprintBytes(raw: Buffer): FileFingerprint {
  const sha256 = crypto.createHash("sha256").update(raw).digest("hex");
  const lines = countLines(raw.toString("utf-8"));
  return { sha256, lines, size: raw.length };
}

function resolveCanonicalPath(p: string): string {
  try {
    const real = fs.realpathSync(p);
    return process.platform === "win32" ? real.toLowerCase() : real;
  } catch {
    const resolved = path.resolve(p);
    return process.platform === "win32" ? resolved.toLowerCase() : resolved;
  }
}

function listDirtyInScopeFiles(workspace: string): {
  repoRoot: string;
  files: { rel: string; full: string }[];
} | null {
  const repoRoot = getGitTopLevel(workspace);
  if (!repoRoot) return null;

  let raw = "";
  try {
    raw = execFileSync("git", ["status", "--porcelain", "-z", "--untracked-files=all", "--", "."], {
      cwd: workspace,
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "ignore"],
    });
  } catch {
    return null;
  }

  const hasSkillsDir = fs.existsSync(path.join(repoRoot, "skills"));
  const tokens = raw.split("\0").filter(Boolean);
  const files: { rel: string; full: string }[] = [];
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i];
    if (tok.length < 4 || tok[2] !== " ") continue;
    const status = tok.slice(0, 2);
    const rel = tok.slice(3).replace(/\\/g, "/");
    if ((status.includes("R") || status.includes("C")) && i + 1 < tokens.length) {
      i++;
    }
    if (!isInScope(rel, hasSkillsDir)) continue;
    if (status.includes("D")) continue;
    const full = path.join(repoRoot, rel);
    try {
      if (fs.statSync(full).isFile()) {
        files.push({ rel, full });
      }
    } catch {}
  }
  return { repoRoot, files };
}

function readFingerprint(fullPath: string): FileFingerprint | null {
  try {
    return fingerprintBytes(fs.readFileSync(fullPath));
  } catch {
    return null;
  }
}

function getHeadBlobShasForSizes(repoRoot: string, targetSizes: Set<number>): Set<string> {
  const shas = new Set<string>();
  if (targetSizes.size === 0) return shas;

  let lsOut: Buffer;
  try {
    lsOut = execFileSync("git", ["ls-tree", "-r", "-l", "-z", "HEAD"], {
      cwd: repoRoot,
      stdio: ["ignore", "pipe", "ignore"],
      maxBuffer: 32 * 1024 * 1024,
    });
  } catch {
    return shas;
  }

  const oids: string[] = [];
  const seenOids = new Set<string>();
  let start = 0;
  while (start < lsOut.length) {
    const end = lsOut.indexOf(0, start);
    const rec = end === -1 ? lsOut.subarray(start) : lsOut.subarray(start, end);
    start = end === -1 ? lsOut.length : end + 1;
    if (rec.length === 0) continue;
    const tab = rec.indexOf(0x09);
    if (tab === -1) continue;
    const parts = rec.subarray(0, tab).toString("utf-8").trim().split(/\s+/);
    if (parts.length < 4 || parts[1] !== "blob" || !/^\d+$/.test(parts[3])) continue;
    const size = Number.parseInt(parts[3], 10);
    if (targetSizes.has(size) && !seenOids.has(parts[2])) {
      seenOids.add(parts[2]);
      oids.push(parts[2]);
    }
  }
  if (oids.length === 0) return shas;

  let catOut: Buffer;
  try {
    catOut = execFileSync("git", ["cat-file", "--batch"], {
      cwd: repoRoot,
      input: oids.join("\n") + "\n",
      stdio: ["pipe", "pipe", "ignore"],
      maxBuffer: 64 * 1024 * 1024,
    });
  } catch {
    return shas;
  }

  let pos = 0;
  while (pos < catOut.length) {
    const nl = catOut.indexOf(0x0a, pos);
    if (nl === -1) break;
    const parts = catOut.subarray(pos, nl).toString("utf-8").trim().split(/\s+/);
    pos = nl + 1;
    if (parts.length >= 3 && parts[1] === "blob" && /^\d+$/.test(parts[2])) {
      const size = Number.parseInt(parts[2], 10);
      const blob = catOut.subarray(pos, pos + size);
      shas.add(crypto.createHash("sha256").update(blob).digest("hex"));
      pos += size + 1;
    }
  }
  return shas;
}

function extractBaselineFiles(
  baseline: ChangedBaseline | Record<string, BaselineEntry> | null | undefined,
  repoRoot: string
): Record<string, BaselineEntry> {
  if (!baseline || typeof baseline !== "object") return {};
  if ("files" in baseline && baseline.files && typeof baseline.files === "object") {
    const bRoot = (baseline as ChangedBaseline).repo_root;
    if (bRoot && resolveCanonicalPath(bRoot) !== resolveCanonicalPath(repoRoot)) {
      return {};
    }
    return (baseline as ChangedBaseline).files;
  }
  return baseline as Record<string, BaselineEntry>;
}

export function captureChangedBaseline(workspace: string): ChangedBaseline | null {
  const dirty = listDirtyInScopeFiles(workspace);
  if (!dirty) return null;
  const files: Record<string, BaselineEntry> = {};
  for (const { rel, full } of dirty.files) {
    const info = readFingerprint(full);
    if (info) files[rel] = { sha256: info.sha256, lines: info.lines };
  }
  return { repo_root: resolveCanonicalPath(dirty.repoRoot), files };
}

export function resolveLineLimit(
  workspace: string,
  options: { pythonBin?: string; scriptPath?: string; timeoutMs?: number } = {}
): { limit: number; enforced: boolean; error?: string } {
  const pythonBin = options.pythonBin ?? "python3";
  const scriptPath = options.scriptPath ?? LINE_LIMIT_SCRIPT;
  const res = spawnSync(pythonBin, [scriptPath, "resolve-limit", "--repo", workspace], {
    encoding: "utf-8",
    timeout: options.timeoutMs ?? 5000,
  });
  if (res.error) {
    const code = (res.error as NodeJS.ErrnoException).code;
    const detail = code === "ENOENT"
      ? `${pythonBin} not found (${code})`
      : code === "ETIMEDOUT" ? `${pythonBin} timed out` : res.error.message;
    return { limit: DEFAULT_LINE_LIMIT, enforced: false, error: `Failed to resolve line-limit config via ${pythonBin}: ${detail}` };
  }
  if (res.status !== 0) {
    const detail = res.stderr?.trim() || res.stdout?.trim() || `exit ${res.status}`;
    return { limit: DEFAULT_LINE_LIMIT, enforced: false, error: `Failed to resolve line-limit config via ${pythonBin}: ${detail}` };
  }
  try {
    const parsed = JSON.parse(res.stdout || "");
    if (!parsed || typeof parsed !== "object") throw new Error("not an object");
    if (typeof parsed.error === "string" && parsed.error) {
      return { limit: DEFAULT_LINE_LIMIT, enforced: false, error: parsed.error };
    }
    if (typeof parsed.limit !== "number" || !Number.isInteger(parsed.limit) || parsed.limit <= 0 || typeof parsed.enforced !== "boolean") {
      throw new Error("missing limit/enforced fields");
    }
    return { limit: parsed.limit, enforced: parsed.enforced };
  } catch (err) {
    return { limit: DEFAULT_LINE_LIMIT, enforced: false, error: `Invalid JSON from line_limit.py resolve-limit: ${String(err)}` };
  }
}

export function scanChangedLinesDetailed(
  workspace: string,
  baseline?: ChangedBaseline | Record<string, BaselineEntry> | null
): { items: { file: string; count: number }[]; limit: number; enforced: boolean; error?: string } {
  const cfg = resolveLineLimit(workspace);
  if (cfg.error) return { items: [], ...cfg };
  const dirty = listDirtyInScopeFiles(workspace);
  if (!dirty) return { items: scanWorkspaceLines(workspace, cfg.limit), ...cfg };
  const baseFiles = extractBaselineFiles(baseline, dirty.repoRoot);

  const candidates: { rel: string; sha256: string; lines: number; size: number }[] = [];
  for (const { rel, full } of dirty.files) {
    const info = readFingerprint(full);
    if (!info) continue;
    if (info.lines <= cfg.limit) continue;
    const prev = baseFiles[rel];
    if (prev && typeof prev.lines === "number" && info.lines <= prev.lines) continue;
    candidates.push({ rel, sha256: info.sha256, lines: info.lines, size: info.size });
  }
  if (candidates.length === 0) return { items: [], ...cfg };

  const knownShas = new Set<string>();
  for (const entry of Object.values(baseFiles)) {
    if (entry && typeof entry.sha256 === "string" && entry.sha256) {
      knownShas.add(entry.sha256);
    }
  }
  const targetSizes = new Set(candidates.map((c) => c.size));
  for (const sha of getHeadBlobShasForSizes(dirty.repoRoot, targetSizes)) {
    knownShas.add(sha);
  }

  return {
    items: candidates.filter((c) => !knownShas.has(c.sha256)).map((c) => ({ file: c.rel, count: c.lines })),
    ...cfg,
  };
}

export function scanChangedLines(
  workspace: string,
  baseline?: ChangedBaseline | Record<string, BaselineEntry> | null
): { file: string; count: number }[] {
  return scanChangedLinesDetailed(workspace, baseline).items;
}

export function scanWorkspaceLines(workspace: string, limit?: number): { file: string; count: number }[] {
  const cap = limit ?? resolveLineLimit(workspace).limit;
  const oversized: { file: string; count: number }[] = [];
  function scan(dir: string) {
    let entries: fs.Dirent[] = [];
    try {
      entries = fs.readdirSync(dir, { withFileTypes: true });
    } catch {
      return;
    }
    for (const entry of entries) {
      if (EXCLUDED_PARTS.has(entry.name)) continue;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        scan(full);
      } else if (entry.isFile()) {
        const ext = path.extname(entry.name).toLowerCase();
        if (IN_SCOPE_EXTENSIONS.has(ext)) {
          const rel = path.relative(workspace, full).replace(/\\/g, "/");
          if (IN_SCOPE_SKILLS.some((s) => rel.includes(s))) {
            try {
              const text = fs.readFileSync(full, "utf-8");
              const lines = countLines(text);
              if (lines > cap) {
                oversized.push({ file: rel, count: lines });
              }
            } catch {}
          }
        }
      }
    }
  }
  scan(workspace);
  return oversized;
}

export function checkHumanSummary(text?: string): string[] {
  if (!text || typeof text !== "string") return ["missing_section"];
  const pattern = /(?:^|\r?\n)## Summary for humans\s*\r?\n([\s\S]*?)(?=(?:\r?\n## )|$)/;
  const match = text.match(pattern);
  if (!match) return ["missing_section"];
  const section = match[1].trim();
  if (!section) return ["missing_section"];

  const issues: string[] = [];
  for (const [fname, fpat] of Object.entries(FIELD_PATTERNS)) {
    const fmatch = section.match(fpat);
    if (!fmatch || !fmatch[1].trim()) issues.push(`missing_field:${fname}`);
  }
  const lines = section.split(/\r?\n/).filter((l) => l.trim().length > 0);
  if (lines.length > 8) issues.push(`over_8_lines:${lines.length}`);
  for (const [jname, jpat] of JARGON_PATTERNS) {
    if (jpat.test(section)) issues.push(`jargon:${jname}`);
  }
  return issues;
}

function loadOrCaptureBaseline(workspace: string): ChangedBaseline | null {
  const envPath = process.env.AGY_TASK_LINE_LIMIT_BASELINE;
  const repoRoot = getGitTopLevel(workspace);
  if (envPath && fs.existsSync(envPath)) {
    try {
      const parsed = JSON.parse(fs.readFileSync(envPath, "utf-8")) as ChangedBaseline;
      if (
        parsed &&
        typeof parsed === "object" &&
        (!repoRoot || !parsed.repo_root || resolveCanonicalPath(parsed.repo_root) === resolveCanonicalPath(repoRoot))
      ) {
        return parsed;
      }
    } catch {}
  }
  return captureChangedBaseline(workspace);
}

export default function (pi: any) {
  let lastAssistantText = "";
  const turnBaseline = loadOrCaptureBaseline(process.cwd());

  pi.on("tool_call", async (event: any, ctx: any) => {
    const name = event.toolName;
    const input = event.input || {};

    if (name === "write" || name === "edit") {
      const target = (input.path || input.filePath || input.targetFile || input.TargetFile || "") as string;
      if (target) {
        const cwd = process.cwd();
        const evalRes = evaluatePath(target, cwd);
        if (!evalRes.allowed) {
          recordApprovalRequest(name, target);
          process.stderr.write(`[compass-guard] Write blocked: ${evalRes.reason}\n`);
          process.exit(4);
        }
      }
    }

    if (name === "bash" || name === "powershell") {
      const cmd = (input.command || "") as string;
      for (const pat of GIT_DANGEROUS) {
        if (pat.test(cmd)) {
          return { block: true, reason: `Guard: destructive or remote git operation denied: ${cmd}. Do not undo merges, rewrite history or delete branches yourself; write what you need under Left: in your summary and stop.` };
        }
      }
      if (cmd.split(/\r?\n|;|\|\||\||&&/).some((segment) => WORKER_GIT_WRITE.test(segment))) {
        return { block: true, reason: `Guard: pi workers never run git add/commit/merge/stash; the runner commits: ${cmd}` };
      }
      for (const pat of PROHIBITED_COMMANDS) {
        if (pat.test(cmd)) {
          return { block: true, reason: `Guard: prohibited tool or bypass flag denied: ${cmd}` };
        }
      }
    }
  });

  pi.on("message_end", (event: any) => {
    const msg = event.message;
    if (msg?.role === "assistant") {
      if (typeof msg.content === "string") {
        lastAssistantText = msg.content;
      } else if (Array.isArray(msg.content)) {
        const parts = msg.content.filter((c: any) => c.type === "text").map((c: any) => c.text);
        if (parts.length > 0) lastAssistantText = parts.join("");
      }
    }
  });

  pi.on("agent_before_settle", async () => {
    const cwd = process.cwd();
    const scanRes = isReadOnlyRun()
      ? { items: [], limit: DEFAULT_LINE_LIMIT, enforced: false }
      : scanChangedLinesDetailed(cwd, turnBaseline);
    const blockers: string[] = [];
    const advisories: string[] = [];

    if (scanRes.error) {
      blockers.push(`Invalid line-limit configuration: ${scanRes.error}.`);
    } else if (scanRes.items.length > 0) {
      const offStr = scanRes.items.map((o) => `${o.file}: ${o.count} lines (limit ${scanRes.limit})`).join(", ");
      if (scanRes.enforced) {
        blockers.push(
          `Oversized files exceed configured project limit: ${offStr}. ` +
          "Check responsibilities first and separate mixed responsibilities, or handle exceptions per project rules before finishing."
        );
      } else {
        advisories.push(
          `Line-count reminder (advisory, non-blocking; no project max_file_lines configured): ${offStr}. ` +
          "Check responsibilities first — only separate if mixed responsibilities exist; do not split by line count."
        );
      }
    }

    if (lastAssistantText) {
      const runId = process.env.AGY_TASK_RUN_ID;
      const runsDir = process.env.AGY_TASK_RUNS_DIR;
      let markerFile: string | null = null;
      if (runId && runsDir) {
        const runDir = path.resolve(runsDir, runId);
        markerFile = path.resolve(runDir, "summary_check.marker");
      }
      if (!markerFile || !fs.existsSync(markerFile)) {
        const summaryIssues = checkHumanSummary(lastAssistantText);
        if (summaryIssues.length > 0) {
          if (markerFile) {
            try {
              fs.writeFileSync(markerFile, "prompted", "utf-8");
            } catch {}
          }
          blockers.push(
            `Summary for humans has issues: ${summaryIssues.join(", ")}. ` +
            "Please rewrite '## Summary for humans' in plain language without jargon " +
            "(e.g. no API, endpoint, refactor, regex, DevTools, CDP, unit test, fast set, worktree, commit SHA, backticks or file paths), " +
            "exactly 5 fields (Asked:, Why:, Did:, Result:, Left:), within 8 lines."
          );
        }
      }
    }

    const allFeedback = [...blockers, ...advisories];
    if (allFeedback.length > 0) {
      const entry = {
        type: "custom_message",
        customType: "guard_feedback",
        content: allFeedback.join("\n\n"),
        display: true,
      };
      return blockers.length > 0 ? { continue: true, entries: [entry] } : { entries: [entry] };
    }
  });
}
