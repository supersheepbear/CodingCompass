"""CNY price book management and cost estimation for agent-stats."""

from __future__ import annotations

from datetime import datetime
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import tempfile
import tomllib
from typing import Any

from .agent_stats_report import MISSING, render_table
from .agent_stats_streams import parse_iso_timestamp

DEFAULT_CURRENCY = "CNY"


def get_default_pricing_path() -> Path:
    """Return pricing.json path, honoring CODING_COMPASS_PRICING override."""
    override = os.environ.get("CODING_COMPASS_PRICING", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "coding-compass" / "pricing.json"


def validate_date_str(raw: str | None) -> str:
    """Validate optional YYYY-MM-DD effective date; empty means always effective."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"无效日期 '{raw}'，请使用 YYYY-MM-DD 格式。") from exc
    return text


def _normalize_entry(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("价格条目必须是 JSON 对象。")
    in_p = float(raw.get("input_per_1m") or 0.0)
    cached_raw = raw.get("cached_per_1m")
    cached_p = float(cached_raw) if cached_raw is not None else in_p
    out_p = float(raw.get("output_per_1m") or 0.0)
    mult_raw = raw.get("multiplier")
    mult = float(mult_raw) if mult_raw is not None else 1.0
    if min(in_p, cached_p, out_p, mult) < 0:
        raise ValueError("单价与倍率不能为负数。")
    return {
        "from": validate_date_str(raw.get("from")),
        "input_per_1m": in_p,
        "cached_per_1m": cached_p,
        "output_per_1m": out_p,
        "multiplier": mult,
    }


def load_pricing(path: Path | None = None) -> dict[str, Any]:
    """Load pricing.json; returns an empty CNY price book if file does not exist."""
    target = path or get_default_pricing_path()
    if not target.is_file():
        return {"currency": DEFAULT_CURRENCY, "channels": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"读取价格配置失败 ({target}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"价格配置文件格式错误 ({target})：顶层必须是 JSON 对象。")
    raw_channels = data.get("channels") or {}
    if not isinstance(raw_channels, dict):
        raise ValueError(f"价格配置文件格式错误 ({target})：channels 必须是对象。")
    channels: dict[str, list[dict[str, Any]]] = {}
    for pat, entries in raw_channels.items():
        name = str(pat).strip()
        if not name:
            continue
        seq = [entries] if isinstance(entries, dict) else entries
        if not isinstance(seq, list):
            raise ValueError(f"渠道 '{name}' 的价格必须是列表或对象。")
        normed = sorted((_normalize_entry(item) for item in seq), key=lambda e: e["from"])
        if normed:
            channels[name] = normed
    return {"currency": str(data.get("currency") or DEFAULT_CURRENCY), "channels": channels}


def save_pricing(book: dict[str, Any], path: Path | None = None) -> Path:
    """Atomically write pricing.json."""
    target = path or get_default_pricing_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"currency": DEFAULT_CURRENCY, "channels": book.get("channels", {})},
        indent=2, ensure_ascii=False,
    ) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=target.parent, prefix=f".{target.name}.", suffix=".tmp",
            delete=False, encoding="utf-8",
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(payload)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def upsert_channel_price(
    pattern: str,
    *,
    input_per_1m: float,
    cached_per_1m: float | None,
    output_per_1m: float,
    multiplier: float = 1.0,
    effective_from: str | None = None,
    path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Insert or update one price entry for a channel pattern."""
    clean_pat = pattern.strip()
    if not clean_pat:
        raise ValueError("渠道名或通配规则不能为空。")
    entry = _normalize_entry({
        "from": effective_from,
        "input_per_1m": input_per_1m,
        "cached_per_1m": cached_per_1m,
        "output_per_1m": output_per_1m,
        "multiplier": multiplier,
    })
    book = load_pricing(path)
    existing = [e for e in book["channels"].get(clean_pat, []) if e["from"] != entry["from"]]
    existing.append(entry)
    book["channels"][clean_pat] = sorted(existing, key=lambda e: e["from"])
    saved_path = save_pricing(book, path)
    return saved_path, entry


def remove_channel_price(
    pattern: str, *, effective_from: str | None = None, path: Path | None = None,
) -> tuple[Path, bool]:
    """Remove a channel pattern or one dated entry; return (path, removed_anything)."""
    clean_pat = pattern.strip()
    book = load_pricing(path)
    channels = book["channels"]
    if clean_pat not in channels:
        return (path or get_default_pricing_path()), False
    if effective_from is None:
        del channels[clean_pat]
        return save_pricing(book, path), True
    target_date = validate_date_str(effective_from)
    kept = [e for e in channels[clean_pat] if e["from"] != target_date]
    if len(kept) == len(channels[clean_pat]):
        return (path or get_default_pricing_path()), False
    if kept:
        channels[clean_pat] = kept
    else:
        del channels[clean_pat]
    return save_pricing(book, path), True


def _has_glob(pat: str) -> bool:
    return any(ch in pat for ch in "*?[]")


def _pattern_specificity(pat: str) -> tuple[int, int, int, str]:
    lit = sum(1 for ch in pat if ch not in "*?[]")
    return (0 if _has_glob(pat) else 1, lit, len(pat), pat)


def match_price_entry(
    channel: str | None, date_str: str | None, book: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve the active price entry for (channel, YYYY-MM-DD) from book."""
    if not channel or not book:
        return None, None
    channels: dict[str, list[dict[str, Any]]] = book.get("channels") or {}
    matched_pat: str | None = None
    if channel in channels:
        matched_pat = channel
    else:
        globs = [pat for pat in channels if _has_glob(pat) and fnmatchcase(channel, pat)]
        if globs:
            matched_pat = max(globs, key=_pattern_specificity)
    if matched_pat is None:
        return None, None
    entries = channels[matched_pat]
    if date_str:
        eligible = [e for e in entries if not e["from"] or e["from"] <= date_str]
    else:
        eligible = list(entries)
    if not eligible:
        return matched_pat, None
    return matched_pat, max(eligible, key=lambda e: e["from"])


def compute_run_cost_cny(run: dict[str, Any], book: dict[str, Any] | None) -> float | None:
    """Compute estimated CNY cost for one run record, or None when unpriced or tokenless."""
    if not book or not book.get("channels"):
        return None
    in_tok = run.get("input_tokens")
    out_tok = run.get("output_tokens")
    if in_tok is None and out_tok is None:
        return None
    dt = parse_iso_timestamp(run.get("started_at"))
    date_str = dt.astimezone().strftime("%Y-%m-%d") if dt is not None else None
    _, entry = match_price_entry(run.get("channel"), date_str, book)
    if entry is None:
        return None
    in_val = max(0, int(in_tok or 0))
    cached_raw = max(0, int(run.get("cached_tokens") or 0))
    cached_used = min(in_val, cached_raw) if in_tok is not None else cached_raw
    uncached_in = max(0, in_val - cached_used)
    out_val = max(0, int(out_tok or 0))
    raw_cny = (
        uncached_in * entry["input_per_1m"]
        + cached_used * entry["cached_per_1m"]
        + out_val * entry["output_per_1m"]
    ) / 1_000_000.0
    return raw_cny * entry["multiplier"]


_CODEX_RESERVED_STEMS = frozenset({"config", "failover", "auth", "default"})


def discover_codex_api_channels(codex_dir: Path | None = None) -> list[str]:
    """Return sorted channel names managed by codex_api (*.config.toml and failover fallback_profiles)."""
    base = codex_dir or (Path.home() / ".codex")
    names: set[str] = set()
    if base.is_dir():
        for p in base.glob("*.config.toml"):
            stem = p.name[:-len(".config.toml")]
            if stem and stem not in _CODEX_RESERVED_STEMS and p.is_file():
                names.add(stem)
        fpath = base / "failover.toml"
        if fpath.is_file():
            try:
                fdata = tomllib.loads(fpath.read_text(encoding="utf-8"))
                profs = fdata.get("fallback_profiles")
                if isinstance(profs, list):
                    for item in profs:
                        if isinstance(item, str) and item.strip():
                            names.add(item.strip())
            except Exception:
                pass
    return sorted(names)


def find_unpriced_channels(runs: list[dict[str, Any]], book: dict[str, Any] | None) -> list[str]:
    """Return sorted distinct channel names present in runs that have no matching price rule."""
    seen: set[str] = set()
    for r in runs:
        ch = r.get("channel")
        if not ch or (r.get("input_tokens") is None and r.get("output_tokens") is None):
            continue
        dt = parse_iso_timestamp(r.get("started_at"))
        date_str = dt.astimezone().strftime("%Y-%m-%d") if dt is not None else None
        _, entry = match_price_entry(str(ch), date_str, book)
        if entry is None:
            seen.add(str(ch))
    return sorted(seen)


def latest_entry_for_display(entries: list[dict[str, Any]], today_str: str) -> dict[str, Any]:
    """Pick currently active entry as of today_str (falling back to earliest future entry)."""
    eligible = [e for e in entries if not e["from"] or e["from"] <= today_str]
    return max(eligible, key=lambda e: e["from"]) if eligible else entries[0]


def format_pricing_table(
    book: dict[str, Any], *, pricing_path: Path, unpriced_recent: list[str] | None = None,
) -> str:
    """Render configured channel prices and unpriced recent channels."""
    channels = book.get("channels") or {}
    lines = [f"价格文件: {pricing_path}（单位: 元 / 百万 tokens）"]
    if not channels:
        lines.append("当前未配置任何渠道价格。可用 `agent-stats price set <渠道> --in ... --cached ... --out ...` 添加。")
    else:
        today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
        headers = ["渠道/规则", "当前生效", "输入(非缓存)", "缓存命中", "输出", "倍率", "版本数"]
        rows: list[list[str]] = []
        for pat in sorted(channels):
            entries = channels[pat]
            cur = latest_entry_for_display(entries, today_str)
            rows.append([
                pat,
                cur["from"] or "全部日期",
                f"{cur['input_per_1m']:g}",
                f"{cur['cached_per_1m']:g}",
                f"{cur['output_per_1m']:g}",
                f"{cur['multiplier']:g}",
                str(len(entries)),
            ])
        lines.append(render_table(headers, rows))
    if unpriced_recent:
        lines.append(f"近 7 天出现但尚未定价的渠道: {', '.join(unpriced_recent)}")
    lines.append(
        "常用提示: 配价/改价用 `agent-stats price set` (直接运行可按提示交互填写); "
        "删价用 `agent-stats price remove`; 看每日账单用 `agent-stats usage --by day,channel`。"
    )
    return "\n".join(lines)
