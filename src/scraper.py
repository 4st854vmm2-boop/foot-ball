#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""竞彩足球在售赛程与官方 SP 抓取、清洗、落盘。

数据源改为 500 彩票网竞彩足球公开投注页（海外 IP 可访问），
不再请求会被 567 拦截的 webapi.sporttery.cn。
仅解析竞彩足球页面，不含篮球及其他彩种。
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
import requests

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

BEIJING = ZoneInfo("Asia/Shanghai")

# 500 彩票网竞彩足球「胜平负/让球」公开页（playid=269），同一行含 nspf+spf
# 实测本机 HTTP 200；官网 webapi.sporttery.cn 在同环境为 567
SOURCE_URL = "https://trade.500.com/jczq/?playid=269&g=2"
SOURCE_NAME = "500.com jczq playid=269"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.500.com/",
    "Connection": "keep-alive",
    "Cache-Control": "no-cache",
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

# 读回 CSV 时强制为字符串，避免 handicap 的 +1 被当成数字 1
CSV_DTYPE = {col: "string" for col in COLUMNS}

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
HISTORY_CSV = DATA_DIR / "football_history.csv"
DAILY_DIR = DATA_DIR / "daily"

ROW_RE = re.compile(
    r'<tr([^>]*class="[^"]*\bbet-tb-tr\b[^"]*"[^>]*)>([\s\S]*?)</tr>',
    re.IGNORECASE,
)
ATTR_RE = re.compile(r'(data-[\w-]+)="([^"]*)"')
# 500：nspf=胜平负，spf=让球胜平负；value 3=胜 1=平 0=负
BETBTN_RE = re.compile(
    r'<[^>]+class="[^"]*\bbetbtn\b[^"]*"[^>]*>',
    re.IGNORECASE,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("sporttery_football")


# ---------------------------------------------------------------------------
# 网络
# ---------------------------------------------------------------------------

def fetch_html(session: Optional[requests.Session] = None) -> str:
    """请求 500 竞彩足球页，最多重试 MAX_RETRIES 次，返回解码后的 HTML。"""
    sess = session or requests.Session()
    last_err: Optional[Exception] = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            log.info("GET %s (attempt %s/%s)", SOURCE_URL, attempt, MAX_RETRIES)
            resp = sess.get(SOURCE_URL, headers=HEADERS, timeout=TIMEOUT)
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

            # 页面声明 gbk/gb2312
            text = resp.content.decode("gbk", errors="replace")
            if "bet-tb-tr" not in text and "竞彩足球" not in text:
                log.error(
                    "响应不像竞彩足球投注页, body_head=%r",
                    text[:300],
                )
                last_err = RuntimeError("unexpected html payload")
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_SLEEP * attempt)
                continue
            return text

        except requests.RequestException as e:
            log.error("请求异常 (attempt %s/%s): %s", attempt, MAX_RETRIES, e)
            last_err = e
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_SLEEP * attempt)

    raise RuntimeError(
        f"{SOURCE_NAME} 在 {MAX_RETRIES} 次重试后仍失败: {last_err}"
    )


# ---------------------------------------------------------------------------
# 清洗 / 解析
# ---------------------------------------------------------------------------

def to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        return float(value)
    s = str(value).strip()
    if not s or s.lower() in {"null", "none", "nan", "-", "--"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def format_handicap(value: Any) -> Optional[str]:
    """将让球盘口规范为 -1 / +1（保留正号，避免 CSV 读回变 1）。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "<na>", "nat"}:
        return None
    try:
        f = float(s)
    except ValueError:
        return s
    if abs(f - round(f)) < 1e-9:
        n = int(round(f))
        return f"+{n}" if n > 0 else str(n)
    text = f"{f:g}"
    if f > 0 and not text.startswith("+"):
        text = "+" + text
    return text


def parse_bet_buttons(body: str) -> Dict[str, Dict[str, float]]:
    """从行内 betbtn 提取 nspf/spf 的胜平负 SP。

    返回 {"nspf": {"3": win, "1": draw, "0": lose}, "spf": {...}}
    """
    pools: Dict[str, Dict[str, float]] = {"nspf": {}, "spf": {}}
    for tag in BETBTN_RE.findall(body):
        attrs = dict(ATTR_RE.findall(tag))
        pool = (attrs.get("data-type") or "").lower()
        if pool not in pools:
            continue
        sp = to_float(attrs.get("data-sp"))
        code = (attrs.get("data-value") or "").strip()
        if sp is None or code not in {"3", "1", "0"}:
            continue
        pools[pool][code] = sp
    return pools


def is_on_sale(attrs: Dict[str, str], now_bj: datetime) -> bool:
    """判断是否仍在售：data-isend!=1，且 buyendtime（若有）晚于当前北京时间。"""
    if str(attrs.get("data-isend", "0")).strip() == "1":
        return False
    buyend = (attrs.get("data-buyendtime") or "").strip()
    if buyend:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                end = datetime.strptime(buyend, fmt).replace(tzinfo=BEIJING)
                if now_bj >= end:
                    return False
                break
            except ValueError:
                continue
    return True


def parse_matches(
    html: str,
    scrape_time: str,
    *,
    include_ended: bool = False,
    now_bj: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """解析 500 竞彩足球 HTML。

    字段来源（页面 data-* / betbtn，非猜测）：
      match_date   <- data-matchdate
      match_num    <- data-matchnum（如 周三004）
      league       <- data-simpleleague
      kickoff_time <- data-matchdate + data-matchtime（站点展示为北京时间）
      home_team    <- data-homesxname
      away_team    <- data-awaysxname
      win/draw/lose_sp <- betbtn data-type=nspf, data-value 3/1/0 的 data-sp
      handicap     <- data-rangqiu
      rq_*_sp      <- betbtn data-type=spf, data-value 3/1/0 的 data-sp
    """
    now = now_bj or datetime.now(BEIJING)
    rows: List[Dict[str, Any]] = []

    for m in ROW_RE.finditer(html):
        attr_blob, body = m.group(1), m.group(2)
        attrs = dict(ATTR_RE.findall(attr_blob))

        match_num = (attrs.get("data-matchnum") or "").strip()
        match_date = (attrs.get("data-matchdate") or "").strip()
        if not match_num or not match_date:
            continue
        # 编号形如 周三001；异常行跳过
        if not re.match(r"^[周星期][一二三四五六日天]\d{3}$", match_num):
            continue

        if not include_ended and not is_on_sale(attrs, now):
            continue

        match_time = (attrs.get("data-matchtime") or "").strip()
        if match_time:
            if len(match_time) == 5:
                match_time = match_time + ":00"
            kickoff_time = f"{match_date} {match_time}"
        else:
            kickoff_time = match_date

        pools = parse_bet_buttons(body)
        nspf = pools.get("nspf") or {}
        spf = pools.get("spf") or {}

        row = {
            "match_date": match_date,
            "match_num": match_num,
            "league": (attrs.get("data-simpleleague") or "").strip(),
            "kickoff_time": kickoff_time,
            "home_team": (attrs.get("data-homesxname") or "").strip(),
            "away_team": (attrs.get("data-awaysxname") or "").strip(),
            "win_sp": nspf.get("3"),
            "draw_sp": nspf.get("1"),
            "lose_sp": nspf.get("0"),
            "handicap": format_handicap(attrs.get("data-rangqiu")),
            "rq_win_sp": spf.get("3"),
            "rq_draw_sp": spf.get("1"),
            "rq_lose_sp": spf.get("0"),
            "scrape_time": scrape_time,
        }
        rows.append(row)

    return rows


def rows_to_dataframe(rows: List[Dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLUMNS)
    if not df.empty:
        df = df.drop_duplicates(subset=["match_date", "match_num"], keep="last")
        df = df.sort_values(["match_date", "match_num"]).reset_index(drop=True)
        # 落盘前再次规范化 handicap，保证 + 号
        df["handicap"] = df["handicap"].map(format_handicap)
    return df


def read_csv_safe(path: Path) -> pd.DataFrame:
    """读取已有 CSV：全列按字符串，避免 handicap +1 -> 1。"""
    df = pd.read_csv(path, dtype=CSV_DTYPE, keep_default_na=False)
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = pd.NA
    df = df[COLUMNS]
    df["handicap"] = df["handicap"].map(format_handicap)
    # SP 列转回可空浮点，便于与新数据 concat
    for col in (
        "win_sp",
        "draw_sp",
        "lose_sp",
        "rq_win_sp",
        "rq_draw_sp",
        "rq_lose_sp",
    ):
        df[col] = df[col].map(to_float)
    return df


def dataframe_for_csv(df: pd.DataFrame) -> pd.DataFrame:
    """写出前统一 handicap 文本，空值写空字符串。"""
    out = df.copy()
    out["handicap"] = out["handicap"].map(format_handicap)
    # 保持列顺序
    out = out[COLUMNS]
    return out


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
        old = read_csv_safe(HISTORY_CSV)
        merged = pd.concat([old, df], ignore_index=True)
        merged = merged.drop_duplicates(
            subset=["match_date", "match_num", "scrape_time"], keep="last"
        )
    else:
        merged = df.copy()

    dataframe_for_csv(merged).to_csv(
        HISTORY_CSV, index=False, encoding="utf-8-sig"
    )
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
        old = read_csv_safe(out)
        merged = pd.concat([old, df], ignore_index=True)
    else:
        merged = df.copy()

    merged = merged.sort_values("scrape_time")
    merged = merged.drop_duplicates(
        subset=["match_date", "match_num"], keep="last"
    )
    merged = merged.sort_values(["match_date", "match_num"]).reset_index(
        drop=True
    )
    dataframe_for_csv(merged).to_csv(out, index=False, encoding="utf-8-sig")
    log.info("已写入当日快照 %s（%s 场）", out, len(merged))
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run(*, include_ended: bool = False, html_file: Optional[Path] = None) -> pd.DataFrame:
    now = datetime.now(BEIJING)
    scrape_time = now.strftime("%Y-%m-%d %H:%M:%S")
    scrape_day = now.strftime("%Y-%m-%d")

    if html_file:
        log.info("离线模式读取 HTML %s", html_file)
        html = html_file.read_text(encoding="utf-8", errors="replace")
        # 若是原始 gbk 另存，尝试再解码无意义；默认按 utf-8 文本读
    else:
        html = fetch_html()

    rows = parse_matches(
        html,
        scrape_time=scrape_time,
        include_ended=include_ended,
        now_bj=now,
    )
    df = rows_to_dataframe(rows)
    log.info(
        "解析得到场次: %s（include_ended=%s, source=%s）",
        len(df),
        include_ended,
        SOURCE_NAME,
    )

    append_history(df)
    write_daily_snapshot(df, scrape_day=scrape_day)
    return df


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="竞彩足球在售赛程与 SP 抓取（500.com 公开页）"
    )
    parser.add_argument(
        "--include-ended",
        action="store_true",
        help="包含已停售但仍在页面中的场次（默认只保留在售）",
    )
    parser.add_argument(
        "--html-file",
        type=Path,
        default=None,
        help="使用本地 HTML 做解析测试，跳过网络请求",
    )
    args = parser.parse_args(argv)

    try:
        df = run(include_ended=args.include_ended, html_file=args.html_file)
    except Exception as e:
        log.exception("抓取失败: %s", e)
        return 1

    if df.empty:
        log.warning("完成，但无数据行（若在深夜停售窗口属正常）")
    else:
        log.info("样例:\n%s", df.head(5).to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
