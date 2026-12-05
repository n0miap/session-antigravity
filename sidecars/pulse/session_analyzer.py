#!/usr/bin/env python3
"""Standalone per-session transcript analyzer for Session Pulse.

Reads only the open conversation's transcript.jsonl (stdlib-only, zero billing/currency).
Supports optional config-driven project sync/build guardrails via guardrails.local.json
(or SESSION_PULSE_GUARDRAILS / --guardrails).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
from typing import Any

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL | re.IGNORECASE)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

BG_LAUNCH_RE = re.compile(r"Tool is running as a background task with task id:\s*([^\s]+)", re.I)
TASK_DESC_RE = re.compile(r"Task Description:\s*(.+)", re.I)
TASK_FINISH_RE = re.compile(r'Task id "([^"]+)" finished with result:', re.I)
SYNC_EXIT_RE = re.compile(r"Command exited with code (\d+)\.", re.I)

CTX_WARN = 150_000
CTX_COMPACT = 200_000
CTX_AUTO = 500_000
BURN_OUT_WEIGHT = 4

MEDIA_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".pdf")
DEFAULT_GUARDRAILS_PATH = pathlib.Path(__file__).resolve().parent.parent.parent / "guardrails.local.json"
GUARDRAILS_ENV = "SESSION_PULSE_GUARDRAILS"


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _truncate(text: str, max_len: int = 120) -> str:
    return text if len(text) <= max_len else text[: max_len - 3].rstrip() + "..."


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _fmt_num(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(int(round(n)))


def _parse_iso(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


def _clean_path_str(raw: Any) -> str:
    s = str(raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    return s.replace("\\", "/")


def _join_clean_path(cwd: str, path_val: str) -> str:
    c = _clean_path_str(cwd)
    p = _clean_path_str(path_val)
    if not p:
        return c
    if not c:
        return p
    if p.startswith("/") or (len(p) >= 2 and p[1] == ":"):
        return p
    return f"{c.rstrip('/')}/{p.lstrip('/')}"


def _extract_user_request(content: Any) -> str:
    if content is None:
        return ""
    raw = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    m = USER_REQUEST_RE.search(raw)
    return _collapse_ws(m.group(1)) if m else _collapse_ws(raw)


def _extract_tool_calls_raw(tool_calls: Any) -> list[tuple[str, dict[str, Any] | None, str]]:
    """Return list of (name, parsed_args_dict_or_none, summary)."""
    if not isinstance(tool_calls, list):
        return []
    out: list[tuple[str, dict[str, Any] | None, str]] = []
    for tc in tool_calls:
        if isinstance(tc, dict):
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = tc.get("name") or tc.get("tool_name") or fn.get("name")
            if not name:
                continue
            raw_args = tc.get("args") or tc.get("arguments") or fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = None
            args_dict = raw_args if isinstance(raw_args, dict) else None
            summary = ""
            if args_dict is not None:
                if args_dict.get("toolSummary"):
                    summary = str(args_dict["toolSummary"])
                elif args_dict.get("focus"):
                    summary = str(args_dict["focus"])
                elif args_dict.get("Role"):
                    summary = f"{args_dict.get('TypeName', '')}: {args_dict['Role']}".strip(": ")
                elif args_dict.get("Path"):
                    summary = pathlib.PureWindowsPath(str(args_dict["Path"]).replace("/", "\\")).name or str(args_dict["Path"])
                elif args_dict.get("ToolName"):
                    srv = args_dict.get("ServerName", "")
                    summary = f"{srv}.{args_dict['ToolName']}".strip(".")
                elif args_dict.get("query"):
                    summary = str(args_dict["query"])
                elif args_dict.get("CommandLine"):
                    summary = _collapse_ws(str(args_dict["CommandLine"]))
            out.append((str(name), args_dict, _truncate(_collapse_ws(summary), 80)))
        elif isinstance(tc, str) and tc:
            out.append((tc, None, ""))
    return out


def _load_guardrails_config(guardrails_path: pathlib.Path | None = None) -> dict[str, Any] | None:
    """Load optional guardrails config without crashing if missing or malformed."""
    target: pathlib.Path | None = guardrails_path
    if target is None:
        env_path = os.environ.get(GUARDRAILS_ENV, "").strip()
        target = pathlib.Path(env_path) if env_path else DEFAULT_GUARDRAILS_PATH
    try:
        if not target.exists():
            return None
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _detect_repo_from_text(text: str, projects_cfg: dict[str, Any]) -> str | None:
    low = _clean_path_str(text).lower()
    if not low:
        return None
    for pid, pcfg in projects_cfg.items():
        if not isinstance(pcfg, dict):
            continue
        patterns = pcfg.get("match") or []
        for pat in patterns:
            p_low = str(pat or "").strip().lower()
            if p_low and p_low in low:
                return pid
    return None


def _analyze_health(
    token_steps: list[dict[str, Any]],
    peak_ctx: int,
    overall_cache_pct: float,
    user_turns: int,
    media_after_warn: int,
    recent_errors: int,
    total_errors: int,
) -> dict[str, Any]:
    n = len(token_steps)
    if n >= 2:
        c_curr = max(token_steps[-1]["input_tokens"], token_steps[-2]["input_tokens"])
    elif n == 1:
        c_curr = token_steps[0]["input_tokens"]
    else:
        c_curr = peak_ctx

    ctx_pct = (c_curr or peak_ctx or 0) / CTX_COMPACT
    auto_pct = (c_curr or peak_ctx or 0) / CTX_AUTO

    durs_all = [s["duration_ms"] / 1000.0 for s in token_steps if s.get("duration_ms", 0) > 0]
    mean_sec = (sum(durs_all) / len(durs_all)) if durs_all else 0.0

    if n < 4 or (n < 6 and c_curr < 50_000):
        turn_txt = f" ({user_turns} lượt hỏi)" if user_turns > 0 else ""
        return {
            "state": "fresh",
            "label": "Mới bắt đầu",
            "score": 100,
            "action": "Phiên mới khởi động, cứ làm tiếp thoải mái.",
            "current_context": c_curr,
            "ctx_pct": round(ctx_pct * 100, 1),
            "auto_compact_pct": round(auto_pct * 100, 1),
            "recent_cache_pct": round(overall_cache_pct, 1),
            "delta_uncached": 0,
            "recent_avg_sec": round(mean_sec, 1),
            "reasons": [f"Mới {n} bước{turn_txt}, ngữ cảnh {_fmt_num(c_curr)} ({round(ctx_pct * 100)}% mốc /compact 200K)."],
            "tips": [],
        }

    w_ser = min(n, max(3, round(n / 4)))
    start_idx = max(1 if n > 1 else 0, n - w_ser)
    recent = token_steps[start_idx:]
    sum_in = sum(s["input_tokens"] for s in recent)
    sum_cached = sum(s["cached_tokens"] for s in recent)
    sum_uncached = sum(s["uncached_input_tokens"] for s in recent)
    r_cache = _clamp(sum_cached / sum_in, 0.0, 1.0) if sum_in > 0 else _clamp(overall_cache_pct / 100.0, 0.0, 1.0)
    delta_u = sum_uncached / max(1, len(recent))
    recent_cache_pct = r_cache * 100.0

    u = _clamp((c_curr - 30_000) / (CTX_COMPACT - 30_000), 0.0, 1.35)
    p_ctx = _clamp(u ** 1.55, 0.0, 1.0)
    if c_curr > 300_000:
        p_ctx = max(p_ctx, _clamp(0.78 + 0.22 * ((c_curr - 300_000) / (CTX_AUTO - 300_000)), 0.78, 1.0))

    s_ctx = 0.0 if c_curr <= 25_000 else _clamp(c_curr / 50_000, 0.2, 1.0)
    p_miss = _clamp((0.90 - r_cache) / 0.50, 0.0, 1.0)
    p_creep = _clamp((delta_u - 6_000) / 34_000, 0.0, 1.0)
    p_drop = 0.0
    drop_step = 0
    for age, s in enumerate(reversed(token_steps[-3:])):
        if s.get("cache_drop"):
            p_drop = (1.0, 0.7, 0.4)[age]
            drop_step = s.get("step_index", 0)
            break
    p_cache = s_ctx * _clamp(0.48 * p_miss + 0.32 * p_creep + 0.25 * p_drop, 0.0, 1.0)

    recent_durs = [s["duration_ms"] / 1000.0 for s in recent if s.get("duration_ms", 0) > 0]
    recent_avg_sec = (sum(recent_durs) / len(recent_durs)) if recent_durs else mean_sec
    p_lat = _clamp((recent_avg_sec - 10.0) / 50.0, 0.0, 1.0)
    if media_after_warn > 0:
        p_lat = _clamp(p_lat + min(0.35, media_after_warn * 0.15), 0.0, 1.0)

    err_ratio = total_errors / max(1, n)
    p_err = _clamp(max(recent_errors / 4.0, err_ratio / 0.25), 0.0, 1.0)
    p_depth = _clamp(max((n - 35.0) / 115.0, (user_turns - 12.0) / 18.0), 0.0, 1.0)

    w_total = 0.36 * p_ctx + 0.24 * p_cache + 0.16 * p_lat + 0.12 * p_err + 0.12 * p_depth
    p_total = max(w_total, (p_ctx ** 1.15) if c_curr >= CTX_WARN else 0.0)
    score = max(0, round(100 * (1.0 - _clamp(p_total, 0.0, 1.0))))

    if score >= 60:
        state, label = "ok", "Khỏe · Tiếp tục"
        action = "Phiên đang chạy mượt, cache giữ tốt — cứ tiếp tục."
    elif score >= 35:
        state, label = "compact", "Nên /compact"
        action = "Ngữ cảnh hoặc độ trễ bắt đầu tăng — nên gõ /compact trước lượt lớn tiếp theo."
    else:
        state, label = "new", "Nên tạo phiên mới"
        action = "Ngữ cảnh quá nặng hoặc cache sập liên tục — nên mở chat mới để nhanh và đỡ tốn quota."

    reasons: list[str] = []
    if c_curr >= CTX_AUTO * 0.85:
        reasons.append(f"Ngữ cảnh {_fmt_num(c_curr)} sắp chạm trần auto-compact 500K.")
    elif c_curr >= CTX_COMPACT:
        reasons.append(f"Ngữ cảnh {_fmt_num(c_curr)} đã vượt mốc /compact 200K ({round(ctx_pct * 100)}%).")
    elif c_curr >= CTX_WARN:
        reasons.append(f"Ngữ cảnh {_fmt_num(c_curr)} ({round(ctx_pct * 100)}% mốc 200K), bắt đầu chậm.")
    else:
        reasons.append(f"Ngữ cảnh {_fmt_num(c_curr)} ({round(ctx_pct * 100)}% mốc 200K).")

    if p_drop > 0:
        reasons.append(f"Vừa sập cache ở bước #{drop_step} (cache gần đây {recent_cache_pct:.0f}%).")
    elif recent_cache_pct >= 90 and delta_u <= 6_000:
        reasons.append(f"Cache rất tốt ({recent_cache_pct:.0f}%, chỉ nạp thêm ~{_fmt_num(delta_u)} tok mới/bước).")
    else:
        reasons.append(f"Cache gần đây {recent_cache_pct:.0f}% (+{_fmt_num(delta_u)} tok mới/bước).")

    if recent_avg_sec > 0:
        reasons.append(f"Độ trễ gần đây TB {recent_avg_sec:.1f}s/bước.")

    tips: list[str] = []
    if media_after_warn > 0:
        tips.append(f"Có {media_after_warn} lượt đọc ảnh/PDF khi ngữ cảnh ≥150K → dễ phình context và chậm phản hồi.")
    if recent_errors >= 2:
        tips.append(f"Có {recent_errors} lỗi gần đây → kiểm tra lỗi lặp lại trước khi chạy tiếp.")
    if c_curr >= CTX_COMPACT and score < 60:
        tips.append("Gõ /compact để nén lịch sử hoặc tách sang phiên mới nếu chuyển sang task khác.")

    return {
        "state": state,
        "label": label,
        "score": score,
        "action": action,
        "current_context": c_curr,
        "ctx_pct": round(ctx_pct * 100, 1),
        "auto_compact_pct": round(auto_pct * 100, 1),
        "recent_cache_pct": round(recent_cache_pct, 1),
        "delta_uncached": round(delta_u),
        "recent_avg_sec": round(recent_avg_sec, 1),
        "reasons": reasons,
        "tips": tips,
    }


def _analyze_trends(token_steps: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(token_steps)
    if n == 0:
        return {
            "ctx_slope_per_step": 0.0,
            "burn_change_pct": 0.0,
            "trend_state": "flat",
            "trend_label": "Chưa đủ bước",
            "first_half_burn_avg": 0.0,
            "second_half_burn_avg": 0.0,
            "first_half_sec": 0.0,
            "second_half_sec": 0.0,
            "summary": "Chưa có bước gọi model nào.",
        }

    ctxs = [float(s["input_tokens"]) for s in token_steps]
    burns = [float(s["burn_tokens"]) for s in token_steps]
    durs = [float(s["duration_ms"]) / 1000.0 for s in token_steps]

    if n >= 2:
        x_mean = (n - 1) / 2.0
        c_mean = sum(ctxs) / n
        num = sum((i - x_mean) * (c - c_mean) for i, c in enumerate(ctxs))
        den = sum((i - x_mean) ** 2 for i in range(n))
        ctx_slope = num / den if den > 0 else 0.0
    else:
        ctx_slope = 0.0

    mid = max(1, n // 2)
    b1 = burns[:mid]
    b2 = burns[mid:] or burns
    b1_avg = sum(b1) / len(b1)
    b2_avg = sum(b2) / len(b2)
    burn_change_pct = round(((b2_avg - b1_avg) / b1_avg) * 100.0, 1) if b1_avg > 1e-6 else 0.0

    d1 = [x for x in durs[:mid] if x > 0]
    d2 = [x for x in (durs[mid:] or durs) if x > 0]
    d1_sec = round(sum(d1) / len(d1), 1) if d1 else 0.0
    d2_sec = round(sum(d2) / len(d2), 1) if d2 else 0.0

    if n < 4:
        t_state, t_label = "flat", "Chưa đủ bước"
    elif burn_change_pct >= 30.0:
        t_state, t_label = "up_fast", "Đốt quota tăng nhanh"
    elif burn_change_pct >= 12.0:
        t_state, t_label = "up", "Tăng nhẹ"
    elif burn_change_pct <= -15.0:
        t_state, t_label = "down", "Đang giảm"
    else:
        t_state, t_label = "flat", "Ổn định"

    sign = "+" if ctx_slope >= 0 else "-"
    pct_sign = "+" if burn_change_pct >= 0 else ""
    summary = (
        f"Burn nửa sau {pct_sign}{burn_change_pct:.0f}% · "
        f"Ngữ cảnh {sign}{_fmt_num(abs(ctx_slope))}/bước · "
        f"Độ trễ {d1_sec:.1f}s → {d2_sec:.1f}s."
    )

    return {
        "ctx_slope_per_step": round(ctx_slope, 1),
        "burn_change_pct": burn_change_pct,
        "trend_state": t_state,
        "trend_label": t_label,
        "first_half_burn_avg": round(b1_avg),
        "second_half_burn_avg": round(b2_avg),
        "first_half_sec": d1_sec,
        "second_half_sec": d2_sec,
        "summary": summary,
    }


def _collect_paths_from_tool(name: str, args_dict: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Return (read_or_search_paths, edited_paths) from a single tool call."""
    reads: list[str] = []
    edits: list[str] = []
    if not isinstance(args_dict, dict):
        return reads, edits

    low_name = name.lower()
    if low_name == "read_file":
        p = _clean_path_str(args_dict.get("Path") or args_dict.get("path"))
        if p:
            reads.append(p)
    elif low_name in ("edit_file", "write_file"):
        p = _clean_path_str(args_dict.get("Path") or args_dict.get("path"))
        if p:
            edits.append(p)
    elif "apply_edits" in low_name:
        cwd = _clean_path_str(args_dict.get("cwd"))
        raw_edits = args_dict.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except Exception:
                raw_edits = None
        if isinstance(raw_edits, list):
            for item in raw_edits:
                if isinstance(item, dict):
                    ep = _join_clean_path(cwd, str(item.get("path") or item.get("Path") or ""))
                    if ep:
                        edits.append(ep)
    elif "batch_search" in low_name:
        cwd = _clean_path_str(args_dict.get("cwd"))
        if cwd:
            reads.append(cwd)
        for q in args_dict.get("queries") if isinstance(args_dict.get("queries"), list) else []:
            if isinstance(q, dict) and q.get("path"):
                reads.append(_join_clean_path(cwd, str(q["path"])))
    elif low_name == "run_command":
        cmd = str(args_dict.get("CommandLine") or "")
        if cmd:
            reads.append(cmd)
    elif "run_checks" in low_name:
        cwd = _clean_path_str(args_dict.get("cwd"))
        if cwd:
            reads.append(cwd)
        for c in args_dict.get("commands") if isinstance(args_dict.get("commands"), list) else []:
            if isinstance(c, dict):
                if c.get("cwd"):
                    reads.append(_clean_path_str(c["cwd"]))
                if c.get("command"):
                    reads.append(str(c["command"]))

    return reads, edits


def _analyze_guardrails(events: list[dict[str, Any]], config: dict[str, Any] | None) -> dict[str, Any]:
    """Evaluate config-driven project sync, version-bump, and build guardrails."""
    if not config:
        return {
            "active_projects": [],
            "has_ecosystem": False,
            "project_labels": {},
            "builds": {},
            "checks": [],
        }

    projects_cfg = config.get("projects") if isinstance(config.get("projects"), dict) else {}
    study_cfg = config.get("study_badge") if isinstance(config.get("study_badge"), dict) else None
    sync_pairs = config.get("sync_pairs") if isinstance(config.get("sync_pairs"), list) else []
    bump_rules = config.get("version_bump_rules") if isinstance(config.get("version_bump_rules"), list) else []

    active_projects: set[str] = set()
    study_hits = 0

    proj_file_steps: dict[str, dict[str, int]] = {pid: {} for pid in projects_cfg}
    proj_ext_edits: dict[str, list[tuple[str, int]]] = {pid: [] for pid in projects_cfg}

    builds: dict[str, dict[str, Any]] = {}
    for pid, pcfg in projects_cfg.items():
        if isinstance(pcfg, dict) and str(pcfg.get("build_tool") or "").lower() == "pio":
            builds[pid] = {
                "last_edit_step": 0,
                "last_build_launch_step": 0,
                "last_build_step": 0,
                "status": "none",
                "pass_count": 0,
                "fail_count": 0,
            }

    pending_bg_tasks: dict[str, tuple[str, int]] = {}
    pending_sync_pio: list[tuple[str, int]] = []
    pending_run_checks: list[tuple[list[str], int]] = []

    def _record_build_result(repo: str, launch_step: int, finish_step: int, exit_code: int) -> None:
        b = builds.get(repo)
        if not b:
            return
        b["last_build_launch_step"] = max(b["last_build_launch_step"], launch_step)
        b["last_build_step"] = max(b["last_build_step"], finish_step)
        if exit_code == 0:
            b["status"] = "pass"
            b["pass_count"] += 1
        else:
            b["status"] = "fail"
            b["fail_count"] += 1

    study_exts = tuple(str(e).lower() for e in (study_cfg.get("exts") or []) if e) if study_cfg else ()
    study_kws = tuple(str(k).lower() for k in (study_cfg.get("keywords") or []) if k) if study_cfg else ()

    def _is_study_path(path_low: str) -> bool:
        if not study_cfg:
            return False
        return (bool(study_exts) and any(path_low.endswith(ext) for ext in study_exts)) or (
            bool(study_kws) and any(kw in path_low for kw in study_kws)
        )

    for ev in events:
        si = ev["step_index"]
        stype = ev["type"]
        content_str = ev["content_str"]

        if stype == "SYSTEM_MESSAGE" and content_str:
            m_fin = TASK_FINISH_RE.search(content_str)
            if m_fin:
                tid = m_fin.group(1)
                m_code = SYNC_EXIT_RE.search(content_str)
                if m_code:
                    code = int(m_code.group(1))
                elif "[FAILED]" in content_str or "FAILED" in content_str.splitlines()[-3:]:
                    code = 1
                else:
                    code = 0
                if tid in pending_bg_tasks:
                    repo, lstep = pending_bg_tasks.pop(tid)
                    _record_build_result(repo, lstep, si, code)

        if stype == "GENERIC" and content_str:
            m_bg = BG_LAUNCH_RE.search(content_str)
            if m_bg:
                tid = m_bg.group(1)
                m_desc = TASK_DESC_RE.search(content_str)
                desc = m_desc.group(1) if m_desc else ""
                if "pio" in desc.lower() and "run" in desc.lower():
                    repo = _detect_repo_from_text(desc, projects_cfg)
                    if not repo and pending_sync_pio:
                        repo, _ = pending_sync_pio.pop(0)
                    elif pending_sync_pio:
                        pending_sync_pio.pop(0)
                    if repo in builds:
                        pending_bg_tasks[tid] = (repo, si)
                        builds[repo]["status"] = "running"
                        builds[repo]["last_build_launch_step"] = si
                        builds[repo]["last_build_step"] = si
                continue

            if pending_sync_pio:
                m_exit = SYNC_EXIT_RE.search(content_str)
                if m_exit and (
                    "pio" in content_str.lower()
                    or "platformio" in content_str.lower()
                    or "processing" in content_str.lower()
                    or "command exited" in content_str.lower()
                ):
                    repo, lstep = pending_sync_pio.pop(0)
                    _record_build_result(repo, lstep, si, int(m_exit.group(1)))
                    continue

            if pending_run_checks:
                repos_chk, lstep = pending_run_checks.pop(0)
                for repo in repos_chk:
                    low_out = content_str.lower()
                    if "[fail]" in low_out or "exited with code 1" in low_out or ("error" in low_out and "[pass]" not in low_out):
                        _record_build_result(repo, lstep, si, 1)
                    else:
                        _record_build_result(repo, lstep, si, 0)
                continue

        for name, args_dict, _ in ev["tool_calls_raw"]:
            reads, edits = _collect_paths_from_tool(name, args_dict)
            for rp in reads:
                repo = _detect_repo_from_text(rp, projects_cfg)
                if repo:
                    active_projects.add(repo)
                elif _is_study_path(rp.lower()):
                    study_hits += 1

            for ep in edits:
                low_ep = ep.lower()
                fname = low_ep.rsplit("/", 1)[-1]
                repo = _detect_repo_from_text(ep, projects_cfg)
                if repo:
                    active_projects.add(repo)
                    fmap = proj_file_steps.setdefault(repo, {})
                    fmap[fname] = max(fmap.get(fname, 0), si)
                    proj_ext_edits.setdefault(repo, []).append((fname, si))
                    pcfg = projects_cfg.get(repo) or {}
                    build_exts = tuple(str(e).lower() for e in (pcfg.get("build_exts") or []) if e)
                    if repo in builds and (not build_exts or any(low_ep.endswith(ext) for ext in build_exts)):
                        builds[repo]["last_edit_step"] = max(builds[repo]["last_edit_step"], si)
                elif _is_study_path(low_ep):
                    study_hits += 1

            if name.lower() == "run_command" and isinstance(args_dict, dict):
                cmd = str(args_dict.get("CommandLine") or "")
                low_cmd = cmd.lower()
                if "pio" in low_cmd and re.search(r"\brun\b", low_cmd):
                    repo = _detect_repo_from_text(cmd, projects_cfg)
                    if repo in builds:
                        active_projects.add(repo)
                        pending_sync_pio.append((repo, si))
            elif "run_checks" in name.lower() and isinstance(args_dict, dict):
                cwd = _clean_path_str(args_dict.get("cwd"))
                chk_repos: list[str] = []
                for c in args_dict.get("commands") if isinstance(args_dict.get("commands"), list) else []:
                    if not isinstance(c, dict):
                        continue
                    c_cmd = str(c.get("command") or "")
                    c_cwd = _clean_path_str(c.get("cwd")) or cwd
                    if "pio" in c_cmd.lower() and re.search(r"\brun\b", c_cmd.lower()):
                        repo = _detect_repo_from_text(c_cmd, projects_cfg) or _detect_repo_from_text(c_cwd, projects_cfg)
                        if repo in builds and repo not in chk_repos:
                            active_projects.add(repo)
                            chk_repos.append(repo)
                if chk_repos:
                    pending_run_checks.append((chk_repos, si))

        if ev["media_count"] > 0 and study_cfg and not active_projects:
            study_hits += 1

    has_ecosystem = bool(active_projects)
    study_id = str(study_cfg.get("id") or "") if study_cfg else ""
    if study_id and study_hits >= 2 and not active_projects:
        active_projects.add(study_id)

    checks: list[dict[str, str]] = []

    for pair in sync_pairs:
        if not isinstance(pair, dict):
            continue
        cid = str(pair.get("id") or "").strip()
        title = str(pair.get("title") or cid)
        l_proj = str(pair.get("left_project") or "")
        r_proj = str(pair.get("right_project") or "")
        l_files = [str(f).lower() for f in (pair.get("left_files") or []) if f]
        r_files = [str(f).lower() for f in (pair.get("right_files") or []) if f]
        l_step = max((proj_file_steps.get(l_proj, {}).get(fn, 0) for fn in l_files), default=0)
        r_step = max((proj_file_steps.get(r_proj, {}).get(fn, 0) for fn in r_files), default=0)
        if not (l_step or r_step):
            continue
        l_lbl = str((projects_cfg.get(l_proj) or {}).get("label") or l_proj)
        r_lbl = str((projects_cfg.get(r_proj) or {}).get("label") or r_proj)
        if l_step and r_step:
            checks.append({
                "id": cid,
                "title": title,
                "status": "ok",
                "detail": f"Đã chạm cả 2 phía ({l_lbl} #{l_step}, {r_lbl} #{r_step}).",
            })
        else:
            edited_lbl = l_lbl if l_step else r_lbl
            missing_lbl = r_lbl if l_step else l_lbl
            missing_files = ", ".join(r_files if l_step else l_files)
            step_num = l_step or r_step
            checks.append({
                "id": cid,
                "title": title,
                "status": "warn",
                "detail": f"Mới sửa {edited_lbl} (#{step_num}) — kiểm tra {missing_lbl} ({missing_files}) cho khớp.",
            })

    for rule in bump_rules:
        if not isinstance(rule, dict):
            continue
        cid = str(rule.get("id") or "").strip()
        title = str(rule.get("title") or cid)
        proj = str(rule.get("project") or "")
        bump_file = str(rule.get("bump_file") or "").lower()
        watch_exts = tuple(str(e).lower() for e in (rule.get("watch_exts") or []) if e)
        bump_step = proj_file_steps.get(proj, {}).get(bump_file, 0)
        asset_step = max(
            (
                st
                for fn, st in proj_ext_edits.get(proj, [])
                if fn != bump_file and (not watch_exts or any(fn.endswith(ext) for ext in watch_exts))
            ),
            default=0,
        )
        if not asset_step:
            continue
        if bump_step >= asset_step:
            checks.append({
                "id": cid,
                "title": title,
                "status": "ok",
                "detail": f"Đã cập nhật {bump_file} (#{bump_step}) sau lần sửa (#{asset_step}).",
            })
        else:
            checks.append({
                "id": cid,
                "title": title,
                "status": "warn",
                "detail": f"Đã sửa file (#{asset_step}) nhưng chưa cập nhật {bump_file}.",
            })

    for pid, b in builds.items():
        if b["last_edit_step"] == 0 and b["last_build_step"] == 0:
            continue
        pcfg = projects_cfg.get(pid) or {}
        cid = str(pcfg.get("build_check_id") or f"pio_{pid}")
        label = str(pcfg.get("build_title") or f"Build PlatformIO ({pcfg.get('label') or pid})")
        if b["status"] == "running":
            checks.append({
                "id": cid,
                "title": label,
                "status": "running",
                "detail": f"Đang chạy pio run (từ bước #{b['last_build_launch_step']}).",
            })
        elif b["status"] == "fail":
            checks.append({
                "id": cid,
                "title": label,
                "status": "fail",
                "detail": f"Lần build gần nhất lỗi (#{b['last_build_step']}; pass {b['pass_count']} / fail {b['fail_count']}).",
            })
        elif b["last_edit_step"] > b["last_build_launch_step"]:
            msg = (
                f"Đã sửa firmware (#{b['last_edit_step']}) sau lần build trước (#{b['last_build_step']}) — nên pio run lại."
                if b["last_build_step"] > 0
                else f"Đã sửa firmware (#{b['last_edit_step']}) nhưng chưa chạy pio run."
            )
            checks.append({
                "id": cid,
                "title": label,
                "status": "warn",
                "detail": msg,
            })
        else:
            checks.append({
                "id": cid,
                "title": label,
                "status": "ok",
                "detail": f"Build PASS ở bước #{b['last_build_step']} sau lần sửa cuối (#{b['last_edit_step']}).",
            })

    ordered_projects = [pid for pid in projects_cfg.keys() if pid in active_projects]
    if study_id and study_id in active_projects and study_id not in ordered_projects:
        ordered_projects.append(study_id)

    project_labels = {
        pid: str(pc.get("label") or pid)
        for pid, pc in projects_cfg.items()
        if isinstance(pc, dict)
    }
    if study_id:
        project_labels[study_id] = str(study_cfg.get("label") or study_id)

    return {
        "active_projects": ordered_projects,
        "has_ecosystem": has_ecosystem,
        "project_labels": project_labels,
        "builds": {
            k: {
                "last_edit_step": v["last_edit_step"],
                "last_build_step": v["last_build_step"],
                "status": v["status"],
                "pass_count": v["pass_count"],
                "fail_count": v["fail_count"],
            }
            for k, v in builds.items()
        },
        "checks": checks,
    }


def analyze_transcript(
    transcript_path: pathlib.Path,
    session_id: str,
    guardrails_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    guardrails_cfg = _load_guardrails_config(guardrails_path)

    title = ""
    last_prompt = ""
    user_turn_count = 0
    tool_call_count = 0
    error_count = 0
    api_error_count = 0
    tool_error_count = 0
    recent_errors: list[dict[str, Any]] = []

    first_ts = 0
    last_ts = 0
    last_token_ts = 0
    last_model = ""
    last_explicit_model = ""
    model_switch_count = 0
    prev_dt: dt.datetime | None = None
    prev_ctx = 0

    total_uncached_in = 0
    total_cached_in = 0
    total_out = 0
    total_burn = 0
    peak_ctx = 0

    media_step_count = 0
    media_item_count = 0
    media_after_warn = 0
    media_high_ctx_steps: list[int] = []
    cache_drop_count = 0
    edit_retry_count = 0

    switched_since_prev_token = False
    media_since_prev_token = False
    pending_media_items = 0
    pending_media_steps: list[int] = []

    read_counts: dict[tuple[str, int | None, int | None], dict[str, Any]] = {}
    recent_edited_rev: list[str] = []

    models_map: dict[str, dict[str, Any]] = {}
    tools_map: dict[str, int] = {}
    turns_map: dict[int, dict[str, Any]] = {}
    steps: list[dict[str, Any]] = []
    token_steps: list[dict[str, Any]] = []
    model_steps: list[dict[str, Any]] = []
    events_for_guardrails: list[dict[str, Any]] = []

    cum_burn = 0

    for line_no, raw_line in enumerate(lines):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            step = json.loads(raw_line)
        except Exception:
            continue

        step_idx = step.get("step_index")
        if not isinstance(step_idx, int):
            step_idx = line_no

        step_type = str(step.get("type") or "")
        status_str = str(step.get("status") or "DONE").upper()
        content = step.get("content")
        content_str = content if isinstance(content, str) else (json.dumps(content, ensure_ascii=False) if content is not None else "")

        err_raw = step.get("error")
        err_text = err_raw if isinstance(err_raw, str) else (json.dumps(err_raw, ensure_ascii=False) if err_raw is not None else "")
        is_err = status_str == "ERROR" or bool(err_text) or step_type == "ERROR_MESSAGE"
        if is_err:
            error_count += 1
            msg_check = f"{err_text} {content_str}".lower()
            if step_type == "ERROR_MESSAGE" or "request failed" in msg_check or "streamgeneratecontent" in msg_check:
                api_error_count += 1
            else:
                tool_error_count += 1
            err_msg = err_text or content_str
            if err_msg:
                recent_errors.append({"step_index": step_idx, "message": _truncate(_collapse_ws(err_msg), 160)})
            if (
                "target content not found" in msg_check
                or "no match" in msg_check
                or "must exactly match existing file text" in msg_check
                or "edits failed" in msg_check
            ):
                edit_retry_count += 1

        raw_model = str(step.get("model") or "").strip()
        switched_here = False
        if raw_model:
            if last_explicit_model and raw_model != last_explicit_model:
                model_switch_count += 1
                switched_here = True
                switched_since_prev_token = True
            last_explicit_model = raw_model
            last_model = raw_model
        model_used = raw_model or last_model or "unknown"

        step_dt = _parse_iso(str(step.get("created_at") or ""))
        ts_sec = int(step_dt.timestamp()) if step_dt is not None else 0
        if ts_sec > 0:
            if first_ts == 0 or ts_sec < first_ts:
                first_ts = ts_sec
            if ts_sec > last_ts:
                last_ts = ts_sec

        duration_ms = 0
        if step_dt is not None and prev_dt is not None:
            diff = int((step_dt - prev_dt).total_seconds() * 1000)
            if 0 < diff <= 600_000:
                duration_ms = diff
        if step_dt is not None:
            prev_dt = step_dt

        tc_raw = _extract_tool_calls_raw(step.get("tool_calls"))
        tool_details = [{"name": n, "summary": s} for n, _, s in tc_raw]
        tool_names = [n for n, _, _ in tc_raw]
        if tool_names:
            tool_call_count += len(tool_names)
            for tn in tool_names:
                tools_map[tn] = tools_map.get(tn, 0) + 1

        raw_media = step.get("media")
        step_media_items = len(raw_media) if isinstance(raw_media, list) else (1 if raw_media else 0)
        for tn, args_dict, _ in tc_raw:
            low_tn = tn.lower()
            if low_tn == "read_file" and isinstance(args_dict, dict):
                fpath = _clean_path_str(args_dict.get("Path") or args_dict.get("path"))
                low_fp = fpath.lower()
                if any(low_fp.endswith(ext) for ext in MEDIA_EXTS):
                    step_media_items += 1
                if fpath:
                    s_line = args_dict.get("StartLine")
                    e_line = args_dict.get("EndLine")
                    rkey = (low_fp, s_line if isinstance(s_line, int) else None, e_line if isinstance(e_line, int) else None)
                    rec = read_counts.setdefault(rkey, {
                        "file": fpath.rsplit("/", 1)[-1] or fpath,
                        "path": fpath,
                        "count": 0,
                        "steps": [],
                    })
                    rec["count"] += 1
                    rec["steps"].append(step_idx)
            _, edited_list = _collect_paths_from_tool(tn, args_dict)
            for ep in edited_list:
                bname = ep.rsplit("/", 1)[-1] or ep
                if bname:
                    if bname in recent_edited_rev:
                        recent_edited_rev.remove(bname)
                    recent_edited_rev.append(bname)
        if step_media_items > 0:
            media_step_count += 1
            media_item_count += step_media_items
            media_since_prev_token = True

        events_for_guardrails.append({
            "step_index": step_idx,
            "type": step_type,
            "content_str": content_str,
            "tool_calls_raw": tc_raw,
            "media_count": step_media_items,
        })

        if step_type == "USER_INPUT":
            user_turn_count += 1
            prompt_text = _extract_user_request(content)
            if prompt_text:
                if not title:
                    title = _truncate(prompt_text, 120)
                last_prompt = prompt_text
            turns_map[user_turn_count] = {
                "turn_index": user_turn_count,
                "step_index": step_idx,
                "timestamp": ts_sec,
                "text": _truncate(prompt_text, 200),
                "step_count": 0,
                "tool_calls": 0,
                "input_tokens": 0,
                "uncached_input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "burn_tokens": 0,
                "peak_context": 0,
                "duration_ms": 0,
                "media_count": step_media_items,
            }
            preview = _truncate(prompt_text, 160)
        else:
            preview = _truncate(_collapse_ws(content_str), 160)
            if step_media_items > 0 and user_turn_count in turns_map:
                turns_map[user_turn_count]["media_count"] += step_media_items

        uncached_in = int(step.get("input_tokens") or 0)
        cached_in = int(step.get("cache_read_tokens") or 0)
        out_tok = int(step.get("output_tokens") or 0)
        total_in = uncached_in + cached_in
        total_tok = total_in + out_tok
        burn_tok = (uncached_in + BURN_OUT_WEIGHT * out_tok) if total_tok > 0 else 0

        if total_tok > 0:
            if (pending_media_items + step_media_items) > 0 and max(prev_ctx, total_in) >= CTX_WARN:
                media_after_warn += pending_media_items + step_media_items
                for ms in pending_media_steps:
                    if ms not in media_high_ctx_steps:
                        media_high_ctx_steps.append(ms)
                if step_media_items > 0 and step_idx not in media_high_ctx_steps:
                    media_high_ctx_steps.append(step_idx)
            pending_media_items = 0
            pending_media_steps = []
        elif step_media_items > 0:
            if prev_ctx >= CTX_WARN:
                media_after_warn += step_media_items
                if step_idx not in media_high_ctx_steps:
                    media_high_ctx_steps.append(step_idx)
            else:
                pending_media_items += step_media_items
                if step_idx not in pending_media_steps:
                    pending_media_steps.append(step_idx)

        delta_ctx = 0
        cache_drop = False
        cache_drop_cause = ""
        if total_tok > 0:
            delta_ctx = (total_in - prev_ctx) if prev_ctx > 0 else total_in
            if len(token_steps) > 0 and total_in > 30_000 and cached_in < 0.25 * total_in:
                cache_drop = True
                cache_drop_count += 1
                if switched_since_prev_token:
                    cache_drop_cause = "model_switch"
                elif media_since_prev_token:
                    cache_drop_cause = "media"
                else:
                    cache_drop_cause = "ttl_or_invalidate"
            prev_ctx = total_in
            if total_in > peak_ctx:
                peak_ctx = total_in
            switched_since_prev_token = False
            media_since_prev_token = False

            if ts_sec > last_token_ts:
                last_token_ts = ts_sec
            total_uncached_in += uncached_in
            total_cached_in += cached_in
            total_out += out_tok
            total_burn += burn_tok
            cum_burn += burn_tok

        is_model_step = total_tok > 0 or (step_type == "PLANNER_RESPONSE" and bool(raw_model))
        if is_model_step:
            m = models_map.setdefault(model_used, {
                "model": model_used,
                "steps": 0,
                "token_steps": 0,
                "input_tokens": 0,
                "uncached_input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "burn_tokens": 0,
                "duration_ms": 0,
                "max_duration_ms": 0,
                "timed_steps": 0,
                "cache_drop_count": 0,
                "unmetered_steps": 0,
            })
            m["steps"] += 1
            if duration_ms > 0:
                m["duration_ms"] += duration_ms
                m["timed_steps"] += 1
                if duration_ms > m["max_duration_ms"]:
                    m["max_duration_ms"] = duration_ms
            if total_tok > 0:
                m["token_steps"] += 1
                m["input_tokens"] += total_in
                m["uncached_input_tokens"] += uncached_in
                m["cached_tokens"] += cached_in
                m["output_tokens"] += out_tok
                m["burn_tokens"] += burn_tok
                if cache_drop:
                    m["cache_drop_count"] += 1
            else:
                m["unmetered_steps"] += 1

            if user_turn_count in turns_map:
                t = turns_map[user_turn_count]
                t["step_count"] += 1
                t["tool_calls"] += len(tool_names)
                t["duration_ms"] += duration_ms
                if total_tok > 0:
                    t["input_tokens"] += total_in
                    t["uncached_input_tokens"] += uncached_in
                    t["cached_tokens"] += cached_in
                    t["output_tokens"] += out_tok
                    t["burn_tokens"] += burn_tok
                    if total_in > t["peak_context"]:
                        t["peak_context"] = total_in

        step_obj = {
            "step_index": step_idx,
            "turn_index": user_turn_count,
            "timestamp": ts_sec,
            "type": step_type,
            "status": status_str,
            "model": model_used,
            "switched_model": switched_here,
            "has_usage": total_tok > 0,
            "input_tokens": total_in,
            "uncached_input_tokens": uncached_in,
            "cached_tokens": cached_in,
            "output_tokens": out_tok,
            "total_tokens": total_tok,
            "burn_tokens": burn_tok,
            "cum_burn_tokens": cum_burn,
            "delta_context": delta_ctx,
            "cache_hit_rate": round((cached_in / total_in) * 100.0, 1) if total_in > 0 else 0.0,
            "cache_drop": cache_drop,
            "cache_drop_cause": cache_drop_cause,
            "media_count": step_media_items,
            "duration_ms": duration_ms,
            "tool_details": tool_details,
            "preview": preview,
            "error": _truncate(_collapse_ws(err_text), 240) if err_text else "",
        }
        steps.append(step_obj)
        if total_tok > 0:
            token_steps.append(step_obj)
        if is_model_step:
            model_steps.append(step_obj)

    total_in_all = total_uncached_in + total_cached_in
    total_all = total_in_all + total_out
    cache_hit_pct = round((total_cached_in / total_in_all) * 100.0, 1) if total_in_all > 0 else 0.0

    models_list: list[dict[str, Any]] = []
    for m in models_map.values():
        m_in = m["input_tokens"]
        t_cnt = m["token_steps"]
        models_list.append({
            "model": m["model"],
            "steps": m["steps"],
            "input_tokens": m_in,
            "uncached_input_tokens": m["uncached_input_tokens"],
            "cached_tokens": m["cached_tokens"],
            "output_tokens": m["output_tokens"],
            "burn_tokens": m["burn_tokens"],
            "burn_share_pct": round((m["burn_tokens"] / total_burn) * 100.0, 1) if total_burn > 0 else 0.0,
            "cache_hit_pct": round((m["cached_tokens"] / m_in) * 100.0, 1) if m_in > 0 else 0.0,
            "cache_drop_count": m["cache_drop_count"],
            "avg_duration_ms": round(m["duration_ms"] / m["timed_steps"]) if m["timed_steps"] > 0 else 0,
            "max_duration_ms": m["max_duration_ms"],
            "avg_context": round(m_in / t_cnt) if t_cnt > 0 else 0,
            "unmetered_steps": m["unmetered_steps"],
        })
    models_list.sort(key=lambda x: (-x["burn_tokens"], -x["steps"]))
    primary_model = models_list[0]["model"] if models_list else (last_model or "unknown")
    metered_models = [m for m in models_list if m["input_tokens"] > 0 or m["output_tokens"] > 0]
    model_comparison: dict[str, Any] | None = None
    if len(metered_models) >= 2:
        timed_models = [m for m in metered_models if m["avg_duration_ms"] > 0]
        fastest = min(timed_models, key=lambda x: x["avg_duration_ms"])["model"] if timed_models else ""
        cache_models = [m for m in metered_models if m["input_tokens"] > 0]
        best_cache = max(cache_models, key=lambda x: x["cache_hit_pct"])["model"] if cache_models else ""
        drop_models = [m for m in metered_models if m["cache_drop_count"] > 0]
        most_drops = max(drop_models, key=lambda x: x["cache_drop_count"])["model"] if drop_models else ""
        model_comparison = {
            "fastest_model": fastest,
            "best_cache_model": best_cache,
            "most_drops_model": most_drops,
        }
    tools_list = [{"name": k, "count": v} for k, v in sorted(tools_map.items(), key=lambda kv: (-kv[1], kv[0]))]
    turns_list = [turns_map[k] for k in sorted(turns_map.keys())]

    durs_ms = sorted(s["duration_ms"] for s in token_steps if s["duration_ms"] > 0)
    total_wait_ms = sum(s["duration_ms"] for s in token_steps)
    avg_step_ms = round(sum(durs_ms) / len(durs_ms)) if durs_ms else 0
    p90_step_ms = durs_ms[min(len(durs_ms) - 1, int(len(durs_ms) * 0.9))] if durs_ms else 0
    slowest_raw = max((s for s in token_steps if s["duration_ms"] > 0), key=lambda x: x["duration_ms"], default=None)
    slowest_step = (
        {
            "step_index": slowest_raw["step_index"],
            "duration_ms": slowest_raw["duration_ms"],
            "model": slowest_raw["model"],
            "input_tokens": slowest_raw["input_tokens"],
            "tools": [td["name"] for td in slowest_raw["tool_details"][:4]],
        }
        if slowest_raw
        else None
    )

    recent_err_window = sum(1 for s in steps[-10:] if s["status"] == "ERROR" or s["error"] or s["type"] == "ERROR_MESSAGE")
    health = _analyze_health(
        token_steps=token_steps,
        peak_ctx=peak_ctx,
        overall_cache_pct=cache_hit_pct,
        user_turns=user_turn_count,
        media_after_warn=media_after_warn,
        recent_errors=recent_err_window,
        total_errors=error_count,
    )
    trends = _analyze_trends(token_steps)
    guardrails = _analyze_guardrails(events_for_guardrails, guardrails_cfg)

    # Efficiency / redundant operation detector
    redundant_all = [
        {
            "file": rec["file"],
            "path": rec["path"],
            "count": rec["count"],
            "extra": rec["count"] - 1,
            "steps": rec["steps"],
        }
        for rec in read_counts.values()
        if rec["count"] >= 2
    ]
    redundant_all.sort(key=lambda x: (-x["extra"], -x["count"], x["file"]))
    redundant_read_total = sum(x["extra"] for x in redundant_all)
    redundant_reads = redundant_all[:5]

    eff_warnings: list[str] = []
    if redundant_read_total > 0:
        eff_warnings.append(
            f"Đọc lặp {redundant_read_total} lần trên {len(redundant_all)} file "
            f"(nhiều nhất: {redundant_reads[0]['file']} ×{redundant_reads[0]['count']})."
        )
    if media_high_ctx_steps:
        step_tags = ", ".join(f"#{x}" for x in media_high_ctx_steps[:4])
        eff_warnings.append(f"Nạp media/PDF {media_after_warn} lần khi ngữ cảnh ≥150K (bước {step_tags}).")
    if edit_retry_count > 0:
        eff_warnings.append(f"{edit_retry_count} lần sửa file bị trượt Target (edit retry).")

    if redundant_read_total >= 3:
        health["tips"].append(
            f"Có {redundant_read_total} lần đọc lặp cùng vùng file → nên đọc 1 lần đủ dải dòng hoặc dùng outline."
        )

    efficiency = {
        "redundant_read_total": redundant_read_total,
        "redundant_reads": redundant_reads,
        "media_high_ctx_steps": media_high_ctx_steps,
        "edit_retry_count": edit_retry_count,
        "warnings": eff_warnings,
    }

    # 1-click /compact & new-session handoff prompts (basenames only, no raw local paths)
    recent_edited_files = list(reversed(recent_edited_rev))[:8]
    active_proj_labels = [guardrails["project_labels"].get(p, p) for p in guardrails["active_projects"]]
    pending_checks = [c for c in guardrails["checks"] if c["status"] in ("warn", "fail")]

    compact_parts = ["mục tiêu chính"]
    if recent_edited_files:
        compact_parts.append(f"các file vừa sửa ({', '.join(recent_edited_files[:5])})")
    else:
        compact_parts.append("trạng thái hiện tại")
    if pending_checks:
        compact_parts.append(f"các mục chưa xong ({', '.join(c['title'] for c in pending_checks[:3])})")
    else:
        compact_parts.append("các quyết định kỹ thuật đã chốt")
    compact_prompt = f"/compact Giữ lại: {', '.join(compact_parts)}. Bỏ bớt log đọc file cũ."

    handoff_lines = [f"Tiếp tục task: {title or f'Session {session_id[:8]}'}"]
    if active_proj_labels:
        handoff_lines.append(f"Project: {', '.join(active_proj_labels)}")
    if last_prompt:
        handoff_lines.append(f"Yêu cầu gần nhất: {_truncate(last_prompt, 180)}")
    if recent_edited_files:
        handoff_lines.append(f"File vừa sửa: {', '.join(recent_edited_files)}")
    if pending_checks:
        pending_txt = "; ".join(f"{c['title']} ({c['detail']})" for c in pending_checks[:4])
        handoff_lines.append(f"Cần kiểm tra tiếp: {pending_txt}")
    handoff_lines.append("Hãy tiếp tục trực tiếp từ trạng thái trên, không cần đọc lại toàn bộ lịch sử cũ.")

    handoff = {
        "recent_edited_files": recent_edited_files,
        "compact_prompt": compact_prompt,
        "new_session_prompt": "\n".join(handoff_lines),
    }

    return {
        "session_id": session_id,
        "title": title or f"Session {session_id[:8]}",
        "last_prompt": _truncate(last_prompt, 160),
        "primary_model": primary_model,
        "last_model": last_model or primary_model,
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "last_step_timestamp": last_token_ts or last_ts,
        "duration_seconds": max(0, last_ts - first_ts) if first_ts and last_ts else 0,
        "user_turn_count": user_turn_count,
        "token_step_count": len(token_steps),
        "model_step_count": len(model_steps),
        "total_step_count": len(steps),
        "tool_call_count": tool_call_count,
        "error_count": error_count,
        "totals": {
            "input_tokens": total_in_all,
            "uncached_input_tokens": total_uncached_in,
            "cached_tokens": total_cached_in,
            "output_tokens": total_out,
            "total_tokens": total_all,
            "burn_tokens": total_burn,
            "burn_out_weight": BURN_OUT_WEIGHT,
            "burn_per_turn": round(total_burn / user_turn_count) if user_turn_count > 0 else total_burn,
            "burn_per_step": round(total_burn / len(token_steps)) if token_steps else 0,
            "cache_hit_pct": cache_hit_pct,
            "peak_context": peak_ctx,
            "current_context": health["current_context"],
            "ctx_warn": CTX_WARN,
            "ctx_compact": CTX_COMPACT,
            "ctx_auto": CTX_AUTO,
        },
        "radar": {
            "total_wait_ms": total_wait_ms,
            "avg_step_ms": avg_step_ms,
            "p90_step_ms": p90_step_ms,
            "slowest_step": slowest_step,
            "cache_drop_count": cache_drop_count,
            "model_switch_count": model_switch_count,
            "media_step_count": media_step_count,
            "media_item_count": media_item_count,
            "media_after_warn": media_after_warn,
            "error_count": error_count,
            "api_error_count": api_error_count,
            "tool_error_count": tool_error_count,
            "recent_errors": recent_errors[-5:],
        },
        "health": health,
        "trends": trends,
        "guardrails": guardrails,
        "efficiency": efficiency,
        "handoff": handoff,
        "model_comparison": model_comparison,
        "models": models_list,
        "tools": tools_list,
        "turns": turns_list,
        "steps": model_steps,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze a single Antigravity transcript session (no billing)")
    parser.add_argument("--transcript", required=True, help="Path to transcript.jsonl")
    parser.add_argument("--session-id", required=True, help="Conversation UUID")
    parser.add_argument("--guardrails", required=False, help="Optional path to guardrails JSON config")
    args = parser.parse_args()

    tp = pathlib.Path(args.transcript)
    if not tp.exists():
        print(json.dumps({"error": "no-transcript"}))
        return 0
    gp = pathlib.Path(args.guardrails) if args.guardrails else None
    result = analyze_transcript(tp, args.session_id, guardrails_path=gp)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
