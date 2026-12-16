#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""竞彩足球在售赛程与官方 SP 抓取、清洗、落盘。

仅请求体彩官方足球网关 getMatchListV1，不包含篮球或其他彩种。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import requests

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

BEIJING = ZoneInfo("Asia/Shanghai")

# 官方公开 JSON（竞彩足球 uniform/football 网关，clientCode=3001 为官网 PC 端）
API_URL = (
    "https://webapi.sporttery.cn/gateway/uniform/football/"
    "getMatchListV1.qry?clientCode=3001"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.sporttery.cn/",
    "Origin": "https://www.sporttery.cn",
    "Connection": "keep-alive",
}

TIMEOUT = 30
MAX_RETRIES = 3
RETRY_SLEEP = 2.0

COLUMNS = [
    "match_date",
    "match_num",
    "league",
    "kickoff_time",
    "home_team",
    "away_team",
    "win_sp",
    "draw_sp",
    "lose_sp",
    "handicap",
    "rq_win_sp",
    "rq_draw_sp",
    "rq_lose_sp",
    "scrape_time",
]

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
HISTORY_CSV = DATA_DIR / "football_history.csv"
DAILY_DIR = DATA_DIR / "daily"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("sporttery_football")


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------

def fetch_match_list(session: Optional[requests.Session] = None) -> Dict[str, Any]:
    """请求官方 getMatchListV1，最多重试 MAX_RETRIES 次。"""
    sess = session or requests.Session()
    last_err: Optional[Exception] = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            log.info("GET %s (attempt %s/%s)", API_URL, attempt, MAX_RETRIES)
            resp = sess.get(API_URL, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code != 200:
                log.error(
                    "接口异常: HTTP %s, body_head=%r",
                    resp.status_code,
                    resp.text[:300],
                )
                last_err = RuntimeError(f"HTTP {resp.status_code}")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_SLEEP * attempt)
                continue

            try:
                data = resp.json()
            except ValueError as e:
                log.error("JSON 解析失败: %s, body_head=%r", e, resp.text[:300])
                last_err = e
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_SLEEP * attempt)
                continue

            if not data.get("success"):
                log.error(
                    "业务失败: errorCode=%s errorMessage=%s",
                    data.get("errorCode"),
                    data.get("errorMessage"),
                )
                last_err = RuntimeError(
                    f"success=false code={data.get('errorCode')}"
                )
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_SLEEP * attempt)
                continue

            return data

        except requests.RequestException as e:
            log.error("请求异常 (attempt %s/%s): %s", attempt, MAX_RETRIES, e)
            last_err = e
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_SLEEP * attempt)

    raise RuntimeError(f"getMatchListV1 在 {MAX_RETRIES} 次重试后仍失败: {last_err}")


def load_offline_json(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("离线 JSON 顶层必须是对象")
    return data


# ---------------------------------------------------------------------------
# 清洗 / 解析
# ---------------------------------------------------------------------------

def to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if pd.isna(value):
            return None
        return float(value)
    s = str(value).strip()
    if not s or s.lower() in {"null", "none", "nan", "-"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def format_handicap(value: Any) -> Optional[str]:
    """将 goalLine（如 -1.00 / +1 / 1）规范为 -1 / +1。"""
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "null", "<na>", "-"}:
        return None
    try:
        f = float(s)
    except ValueError:
        return s
    if pd.isna(f):
        return None
    if abs(f - round(f)) < 1e-9:
        n = int(round(f))
        return f"+{n}" if n > 0 else str(n)
    # 非整数盘口少见，保留去尾零形式并补 +
    text = f"{f:g}"
    if f > 0 and not text.startswith("+"):
        text = "+" + text
    return text


def odds_by_pool(odds_list: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(odds_list, list):
        return out
    for item in odds_list:
        if not isinstance(item, dict):
            continue
        code = str(item.get("poolCode") or "").upper()
        if code in {"HAD", "HHAD"}:
            out[code] = item
    return out


def parse_matches(payload: Dict[str, Any], scrape_time: str) -> List[Dict[str, Any]]:
    """从 getMatchListV1 响应提取在售足球场次。

    字段映射依据官方 JSON：
      match_date   <- matchDate / businessDate
      match_num    <- matchNumStr（如 周三001）
      league       <- leagueAbbName（无则 leagueAllName）
      kickoff_time <- matchDate + matchTime（体彩官网时间为北京时间）
      home_team    <- homeTeamAllName（无则 homeTeamAbbName）
      away_team    <- awayTeamAllName（无则 awayTeamAbbName）
      win/draw/lose_sp <- oddsList[poolCode=HAD].h/d/a
      handicap / rq_*  <- oddsList[poolCode=HHAD].goalLine 与 h/d/a
    """
    value = payload.get("value") or {}
    match_info_list = value.get("matchInfoList") or []
    rows: List[Dict[str, Any]] = []

    for day_block in match_info_list:
        if not isinstance(day_block, dict):
            continue
        sub_list = day_block.get("subMatchList") or []
        for m in sub_list:
            if not isinstance(m, dict):
                continue

            # 只要在售；接口本身已是 football 网关
            status = str(m.get("matchStatus") or "")
            if status and status != "Selling":
                continue

            match_date = (m.get("matchDate") or m.get("businessDate") or "").strip()
            match_num = (m.get("matchNumStr") or "").strip()
            if not match_date or not match_num:
                continue

            match_time = (m.get("matchTime") or "").strip()
            # 统一 kickoff_time 为北京时间字符串 YYYY-MM-DD HH:MM:SS
            if match_time:
                if len(match_time) == 5:  # HH:MM
                    match_time = match_time + ":00"
                kickoff_time = f"{match_date} {match_time}"
            else:
                kickoff_time = match_date

            pools = odds_by_pool(m.get("oddsList"))
            had = pools.get("HAD") or {}
            hhad = pools.get("HHAD") or {}
            # 部分响应在顶层带 had/hhad 对象（计算器同源结构），作兜底
            if not had and isinstance(m.get("had"), dict):
                had = m["had"]
            if not hhad and isinstance(m.get("hhad"), dict):
                hhad = m["hhad"]

            handicap_raw = hhad.get("goalLine") or hhad.get("goalLineValue")

            row = {
                "match_date": match_date,
                "match_num": match_num,
                "league": (m.get("leagueAbbName") or m.get("leagueAllName") or "").strip(),
                "kickoff_time": kickoff_time,
                "home_team": (
                    m.get("homeTeamAllName") or m.get("homeTeamAbbName") or ""
                ).strip(),
                "away_team": (
                    m.get("awayTeamAllName") or m.get("awayTeamAbbName") or ""
                ).strip(),
                "win_sp": to_float(had.get("h")),
                "draw_sp": to_float(had.get("d")),
                "lose_sp": to_float(had.get("a")),
                "handicap": format_handicap(handicap_raw),
                "rq_win_sp": to_float(hhad.get("h")),
                "rq_draw_sp": to_float(hhad.get("d")),
                "rq_lose_sp": to_float(hhad.get("a")),
                "scrape_time": scrape_time,
            }
            rows.append(row)

    return rows


def rows_to_dataframe(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLUMNS)
    # 同一次抓取内按场次去重，保留最后一条
    if not df.empty:
        df = df.drop_duplicates(subset=["match_date", "match_num"], keep="last")
        df = df.sort_values(["match_date", "match_num"]).reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DAILY_DIR.mkdir(parents=True, exist_ok=True)


def append_history(df: pd.DataFrame) -> None:
    """追加历史总表：保留每次快照；同场同 scrape_time 不重复。"""
    ensure_dirs()
    if df.empty:
        log.warning("本轮无在售场次，跳过 history 追加")
        return

    if HISTORY_CSV.exists() and HISTORY_CSV.stat().st_size > 0:
        old = pd.read_csv(HISTORY_CSV, dtype=str)
        # 对齐列
        for col in COLUMNS:
            if col not in old.columns:
                old[col] = pd.NA
        old = old[COLUMNS]
        merged = pd.concat([old, df], ignore_index=True)
        merged = merged.drop_duplicates(
            subset=["match_date", "match_num", "scrape_time"], keep="last"
        )
    else:
        merged = df.copy()

    merged["handicap"] = merged["handicap"].map(format_handicap)
    for col in ("win_sp", "draw_sp", "lose_sp", "rq_win_sp", "rq_draw_sp", "rq_lose_sp"):
        merged[col] = merged[col].map(to_float)
    merged.to_csv(HISTORY_CSV, index=False, encoding="utf-8-sig")
    log.info("已写入历史总表 %s（共 %s 行）", HISTORY_CSV, len(merged))


def write_daily_snapshot(df: pd.DataFrame, scrape_day: str) -> Path:
    """按北京时间抓取日更新当日快照；同场保留最新 scrape_time。"""
    ensure_dirs()
    out = DAILY_DIR / f"{scrape_day}.csv"

    if df.empty:
        if not out.exists():
            pd.DataFrame(columns=COLUMNS).to_csv(
                out, index=False, encoding="utf-8-sig"
            )
        log.warning("本轮无在售场次，daily 文件保持/创建为空表: %s", out)
        return out

    if out.exists() and out.stat().st_size > 0:
        old = pd.read_csv(out, dtype=str)
        for col in COLUMNS:
            if col not in old.columns:
                old[col] = pd.NA
        old = old[COLUMNS]
        merged = pd.concat([old, df], ignore_index=True)
    else:
        merged = df.copy()

    # 按 scrape_time 排序后保留每场最新
    merged = merged.sort_values("scrape_time")
    merged = merged.drop_duplicates(subset=["match_date", "match_num"], keep="last")
    merged = merged.sort_values(["match_date", "match_num"]).reset_index(drop=True)
    merged["handicap"] = merged["handicap"].map(format_handicap)
    for col in ("win_sp", "draw_sp", "lose_sp", "rq_win_sp", "rq_draw_sp", "rq_lose_sp"):
        merged[col] = merged[col].map(to_float)
    merged.to_csv(out, index=False, encoding="utf-8-sig")
    log.info("已写入当日快照 %s（%s 场）", out, len(merged))
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run(offline_json: Optional[Path] = None) -> pd.DataFrame:
    now = datetime.now(BEIJING)
    scrape_time = now.strftime("%Y-%m-%d %H:%M:%S")
    scrape_day = now.strftime("%Y-%m-%d")

    if offline_json:
        log.info("离线模式读取 %s", offline_json)
        payload = load_offline_json(offline_json)
    else:
        payload = fetch_match_list()

    rows = parse_matches(payload, scrape_time=scrape_time)
    df = rows_to_dataframe(rows)
    log.info("解析得到在售场次: %s", len(df))

    append_history(df)
    write_daily_snapshot(df, scrape_day=scrape_day)
    return df


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="竞彩足球在售赛程与官方 SP 抓取")
    parser.add_argument(
        "--offline-json",
        type=Path,
        default=None,
        help="使用本地官方 JSON 做解析测试，跳过网络请求",
    )
    args = parser.parse_args(argv)

    try:
        df = run(offline_json=args.offline_json)
    except Exception as e:
        log.exception("抓取失败: %s", e)
        return 1

    if df.empty:
        log.warning("完成，但无在售数据行")
    else:
        log.info("样例:\n%s", df.head(5).to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
