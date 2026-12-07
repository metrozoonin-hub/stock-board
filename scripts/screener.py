#!/usr/bin/env python3
"""
국내 주식 "익일 상승 종목 보드 (지침 v4)" 자동 스크리너
- 대상: 네이버 증권 코스피·코스닥 시가총액 5,000억 원 이상 보통주
- 1차 필터: 시총 5천억↑, 거래대금 100억↑, 20일선 위, 당일 상승이면서 10% 미만, 5일 과열(20% 초과) 제외
- 6점 채점 (각 1점): 정배열, 고가 부근 마감(70%↑), 거래량 증가(1.2배↑), 외국인 순매수, 기관 순매수, 동반 순매수
- 공시·뉴스 검증: 최근 14일 치명적 악재(유상증자·CB/BW·횡령/배임·거래정지·불성실공시 등) 자동 제외
- 이전 추천 자동 판정: 추천일(T) 종가 vs 다음 거래일(T+1) 종가 비교 (상승 / 하락 / 판정 대기)
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT_DIR / "data" / "board_data.json"
HTML_PATH = ROOT_DIR / "index.html"

EMBED_START = "<!-- BOARD_DATA_START -->"
EMBED_END = "<!-- BOARD_DATA_END -->"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

NON_COMMON_KEYWORDS = (
    "스팩",
    "SPAC",
    "ETF",
    "ETN",
    "리츠",
    "REIT",
    "인프라",
    "선박투자",
    "KODEX",
    "TIGER",
    "ACE ",
    "RISE ",
    "SOL ",
    "HANARO",
    "PLUS ",
    "KIWOOM ",
    "ARIRANG",
    "KOSEF",
    "KBSTAR",
    "TIMEFOLIO",
    "인버스",
    "레버리지",
    "채권",
    "선물",
)
PREFERRED_SUFFIX_RE = re.compile(r"(?:\d*우[A-Z]?)$")

CRITICAL_RISK_KEYWORDS = (
    "유상증자",
    "전환사채",
    "신주인수권부사채",
    "교환사채",
    "횡령",
    "배임",
    "감사의견 거절",
    "감사의견 한정",
    "상장폐지",
    "거래정지",
    "매매거래정지",
    "불성실공시",
    "압수수색",
    "검찰 기소",
    "회생절차",
    "관리종목",
    "자본잠식",
)

CAUTION_KEYWORDS = (
    "블록딜",
    "시간외 대량매매",
    "단기과열",
    "투자경고",
    "투자위험",
    "적자전환",
    "실적 부진",
    "어닝 쇼크",
    "목표가 하향",
    "영업손실",
    "소송 제기",
)

CATALYST_MAP: dict[str, str] = {
    "수주": "대형 수주",
    "공급계약": "공급계약",
    "어닝 서프라이즈": "실적 서프라이즈",
    "호실적": "실적 개선",
    "흑자전환": "흑자전환",
    "자사주": "자사주 매입/소각",
    "자기주식": "자사주 매입/소각",
    "소각": "주주환원",
    "배당": "배당 확대",
    "밸류업": "밸류업",
    "기업가치 제고": "밸류업",
    "목표가 상향": "목표가 상향",
    "신고가": "신고가 돌파",
    "수출": "수출 확대",
    "운임": "운임 반등",
    "반덤핑": "반덤핑 모멘텀",
    "터미널": "인프라 투자",
    "AI": "AI 수혜",
}

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("stock-board-v4")


def parse_number(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = re.sub(r"[^0-9.\-]", "", str(value).replace(",", ""))
    if not cleaned or cleaned in ("-", ".", "-."):
        return default
    try:
        return float(cleaned)
    except ValueError:
        return default


def strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def is_common_stock(code: str, name: str) -> bool:
    """보통주 여부 판별 (6자리 끝자리 0, 우선주/스팩/ETF/ETN/리츠 제외)."""
    code = (code or "").strip()
    name = (name or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return False
    if not code.endswith("0"):
        return False
    if PREFERRED_SUFFIX_RE.search(name):
        return False
    upper_name = name.upper()
    for kw in NON_COMMON_KEYWORDS:
        if kw.upper() in upper_name:
            return False
    return True


def passes_quick_filter(stock: dict[str, Any]) -> bool:
    """유니버스 단계 빠른 1차 필터 (시총 5천억↑, 거래대금 100억↑, 당일 상승 & 10% 미만)."""
    if not is_common_stock(stock.get("code", ""), stock.get("name", "")):
        return False
    market_cap_eok = float(stock.get("market_cap_eok", 0))
    price = float(stock.get("price", 0))
    volume = float(stock.get("volume", 0))
    change_pct = float(stock.get("change_pct", 0))
    trading_value_eok = float(stock.get("trading_value_eok") or ((price * volume) / 1e8))

    if market_cap_eok < 5000:
        return False
    if price <= 0 or volume <= 0 or trading_value_eok < 100:
        return False
    if not (0.0 < change_pct < 10.0):
        return False
    return True


def passes_full_primary_filter(
    stock: dict[str, Any],
    ohlcv: list[dict[str, Any]],
) -> tuple[bool, dict[str, float]]:
    """지침 v4 전체 1차 필터: 시총 5천억↑, 거래대금 100억↑, 20일선 위, 당일 상승(<10%), 5일 과열(20% 초과) 제외."""
    if not passes_quick_filter(stock) or len(ohlcv) < 6:
        return False, {}

    closes = [b["close"] for b in ohlcv]
    latest = ohlcv[-1]
    close = latest["close"]
    ma20 = sum(closes[-20:]) / min(20, len(closes))
    base_5d = closes[-6] if len(closes) >= 6 else closes[0]
    ret_5d = round(((close - base_5d) / base_5d) * 100.0, 1) if base_5d > 0 else 0.0

    # 20일선 위 & 5일 과열(20% 초과) 제외
    above_ma20 = close > ma20
    not_overheated_5d = ret_5d <= 20.0
    metrics = {"ma20": round(ma20, 1), "ret_5d": ret_5d}
    return (above_ma20 and not_overheated_5d), metrics


def is_intraday_session(now_kst: datetime) -> bool:
    """15:30 정규장 마감 전(예: 13:45 스캔) 여부 판별."""
    hm = now_kst.hour * 60 + now_kst.minute
    return 8 * 60 + 30 <= hm < 15 * 60 + 40


def determine_session_label(now_kst: datetime) -> str:
    hm = now_kst.hour * 60 + now_kst.minute
    if 13 * 60 + 15 <= hm <= 14 * 60 + 30:
        return f"장중 1차 스냅샷 ({now_kst.strftime('%H:%M')} KST)"
    if 15 * 60 + 50 <= hm <= 17 * 60 + 15:
        return f"장마감 잠정 스캔 ({now_kst.strftime('%H:%M')} KST)"
    if 18 * 60 <= hm <= 19 * 60 + 30:
        return f"종가·수급 최종 확정 ({now_kst.strftime('%H:%M')} KST)"
    return f"자동/수동 갱신 ({now_kst.strftime('%H:%M')} KST)"


def format_net_shares(qty: int | None) -> str:
    if qty is None:
        return "미집계"
    sign = "+" if qty > 0 else ""
    abs_q = abs(qty)
    if abs_q >= 10000:
        return f"{sign}{qty / 10000:.1f}만주"
    return f"{sign}{qty:,}주"


class NaverFinanceClient:
    """네이버 증권 공식 JSON API (m.stock.naver.com/api/...) 클라이언트."""

    def __init__(self, delay: float = 0.06, timeout: int = 12) -> None:
        self.delay = delay
        self.timeout = timeout
        self.headers = {
            "User-Agent": USER_AGENT,
            "Referer": "https://m.stock.naver.com/",
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }

    def _get_bytes(self, url: str, params: dict[str, Any] | None = None) -> tuple[bytes, str] | None:
        full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
        for attempt in range(3):
            try:
                req = urllib.request.Request(full_url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read()
                    ct = (resp.headers.get("Content-Type") or "").lower()
                time.sleep(self.delay)
                return raw, ct
            except Exception as exc:
                logger.warning("요청 실패 (%s, 시도 %d/3): %s", full_url, attempt + 1, exc)
                time.sleep(0.4 * (attempt + 1))
        return None

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any | None:
        res = self._get_bytes(url, params)
        if not res:
            return None
        try:
            return json.loads(res[0].decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return None

    def get_text(self, url: str, params: dict[str, Any] | None = None) -> str | None:
        res = self._get_bytes(url, params)
        if not res:
            return None
        raw, ct = res
        if "utf-8" in ct or "utf8" in ct:
            return raw.decode("utf-8", errors="replace")
        try:
            return raw.decode("cp949")
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace")

    def fetch_index_history(self, index_code: str, page_size: int = 10) -> dict[str, dict[str, float]]:
        data = self.get_json(
            f"https://m.stock.naver.com/api/index/{index_code}/price",
            {"pageSize": page_size, "page": 1},
        )
        out: dict[str, dict[str, float]] = {}
        if not isinstance(data, list):
            return out
        for row in data:
            iso = str(row.get("localTradedAt") or "")[:10]
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
                out[iso] = {
                    "close": round(parse_number(row.get("closePrice")), 2),
                    "change_pct": round(parse_number(row.get("fluctuationsRatio")), 2),
                }
        return out

    def fetch_benchmarks(self) -> dict[str, dict[str, float]]:
        result = {
            "KOSPI": {"close": 0.0, "change_pct": 0.0},
            "KOSDAQ": {"close": 0.0, "change_pct": 0.0},
        }
        for code in ("KOSPI", "KOSDAQ"):
            hist = self.fetch_index_history(code, page_size=5)
            if hist:
                result[code] = hist[max(hist.keys())]
        return result

    def fetch_management_codes(self) -> set[str]:
        """코스피·코스닥 관리종목 코드 목록 수집."""
        excluded: set[str] = set()
        for market_code in ("KOSPI", "KOSDAQ"):
            payload = self.get_json(
                f"https://m.stock.naver.com/api/stocks/management/{market_code}",
                {"page": 1, "pageSize": 100},
            )
            if not isinstance(payload, dict):
                continue
            for item in payload.get("stocks") or []:
                code = str(item.get("itemCode") or "").strip()
                if code:
                    excluded.add(code)
        return excluded

    def fetch_universe(self, min_market_cap_eok: int = 5000) -> list[dict[str, Any]]:
        """코스피·코스닥 시가총액 5,000억 원 이상 보통주 유니버스 수집 (관리·거래정지 종목 제외)."""
        universe: list[dict[str, Any]] = []
        seen: set[str] = set()
        management_codes = self.fetch_management_codes()
        min_cap_krw = min_market_cap_eok * 100_000_000

        for market_code, market_kr in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
            for page in range(1, 20):
                payload = self.get_json(
                    f"https://m.stock.naver.com/api/stocks/marketValue/{market_code}",
                    {"page": page, "pageSize": 100},
                )
                if not isinstance(payload, dict):
                    break
                stocks = payload.get("stocks") or []
                if not stocks:
                    break

                reached_below = False
                for item in stocks:
                    cap_raw = parse_number(item.get("marketValueRaw"))
                    cap_eok = (
                        int(round(cap_raw / 1e8))
                        if cap_raw > 0
                        else int(parse_number(item.get("marketValue")))
                    )
                    if (cap_raw > 0 and cap_raw < min_cap_krw) or cap_eok < min_market_cap_eok:
                        reached_below = True
                        break

                    code = str(item.get("itemCode") or "").strip()
                    name = str(item.get("stockName") or "").strip()
                    if item.get("stockEndType") != "stock":
                        continue
                    stop_code = (item.get("tradeStopType") or {}).get("code")
                    if stop_code and str(stop_code) != "1":
                        continue
                    if code in seen or code in management_codes or not is_common_stock(code, name):
                        continue
                    seen.add(code)

                    price = int(parse_number(item.get("closePriceRaw") or item.get("closePrice")))
                    change_pct = round(parse_number(item.get("fluctuationsRatio")), 2)
                    volume = int(
                        parse_number(
                            item.get("accumulatedTradingVolumeRaw")
                            or item.get("accumulatedTradingVolume")
                        )
                    )
                    tv_raw = parse_number(item.get("accumulatedTradingValueRaw"))
                    trading_value_eok = (
                        round(tv_raw / 1e8, 1) if tv_raw > 0 else round((price * volume) / 1e8, 1)
                    )
                    universe.append(
                        {
                            "code": code,
                            "name": name,
                            "market": market_code,
                            "market_kr": market_kr,
                            "market_cap_eok": cap_eok,
                            "price": price,
                            "change_pct": change_pct,
                            "volume": volume,
                            "trading_value_eok": trading_value_eok,
                        }
                    )
                if reached_below:
                    break

        logger.info("시총 %d억+ 보통주 유니버스 수집 완료: %d종목", min_market_cap_eok, len(universe))
        return universe

    def fetch_daily_ohlcv(self, code: str, page_size: int = 40) -> list[dict[str, Any]]:
        data = self.get_json(
            f"https://m.stock.naver.com/api/stock/{code}/price",
            {"pageSize": page_size, "page": 1},
        )
        records: dict[str, dict[str, Any]] = {}
        if not isinstance(data, list):
            return []
        for row in data:
            iso = str(row.get("localTradedAt") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
                continue
            close = int(parse_number(row.get("closePrice")))
            if close <= 0:
                continue
            records[iso] = {
                "date": iso,
                "open": int(parse_number(row.get("openPrice"))),
                "high": int(parse_number(row.get("highPrice"))),
                "low": int(parse_number(row.get("lowPrice"))),
                "close": close,
                "volume": int(parse_number(row.get("accumulatedTradingVolume"))),
                "change_pct": round(parse_number(row.get("fluctuationsRatio")), 2),
            }
        return [records[d] for d in sorted(records.keys())]

    def fetch_investor_supply(self, code: str, page_size: int = 15) -> list[dict[str, Any]]:
        data = self.get_json(
            f"https://m.stock.naver.com/api/stock/{code}/trend",
            {"pageSize": page_size, "page": 1},
        )
        out: list[dict[str, Any]] = []
        if not isinstance(data, list):
            return out
        for row in data:
            biz = str(row.get("bizdate") or "").strip()
            if not re.fullmatch(r"\d{8}", biz):
                continue
            iso = f"{biz[:4]}-{biz[4:6]}-{biz[6:8]}"
            out.append(
                {
                    "date": iso,
                    "inst_net": int(parse_number(row.get("organPureBuyQuant"))),
                    "foreign_net": int(parse_number(row.get("foreignerPureBuyQuant"))),
                }
            )
        return out

    def fetch_sector_name(self, code: str) -> str:
        main_html = self.get_text("https://finance.naver.com/item/main.naver", {"code": code})
        if main_html:
            m_sec = re.search(r'<h4 class="h_sub sub_tit7">.*?<a[^>]*>(.*?)</a>', main_html, flags=re.S)
            if m_sec:
                sec = strip_tags(m_sec.group(1))
                if sec:
                    return sec
        return "기타"

    def fetch_news_and_disclosures(self, code: str) -> list[dict[str, str]]:
        items: list[dict[str, str]] = []
        disclosures = self.get_json(
            f"https://m.stock.naver.com/api/stock/{code}/disclosure",
            {"pageSize": 8, "page": 1},
        )
        if isinstance(disclosures, list):
            for row in disclosures[:8]:
                title = html.unescape(str(row.get("title") or "")).strip()
                dt_raw = str(row.get("datetime") or "")[:10]
                if title:
                    items.append(
                        {
                            "type": "공시",
                            "title": title,
                            "date": dt_raw,
                            "url": f"https://m.stock.naver.com/domestic/stock/{code}/notice",
                        }
                    )

        news_groups = self.get_json(
            f"https://m.stock.naver.com/api/news/stock/{code}",
            {"pageSize": 8, "page": 1},
        )
        if isinstance(news_groups, list):
            added = 0
            for group in news_groups:
                for art in group.get("items") or []:
                    title = html.unescape(str(art.get("title") or "")).strip()
                    dt_raw = str(art.get("datetime") or "")
                    d_iso = (
                        f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}"
                        if len(dt_raw) >= 8 and dt_raw[:8].isdigit()
                        else ""
                    )
                    oid, aid = art.get("officeId"), art.get("articleId")
                    url = (
                        f"https://n.news.naver.com/mnews/article/{oid}/{aid}"
                        if oid and aid
                        else f"https://m.stock.naver.com/domestic/stock/{code}/news"
                    )
                    if title:
                        items.append({"type": "뉴스", "title": title, "date": d_iso, "url": url})
                        added += 1
                    if added >= 8:
                        break
                if added >= 8:
                    break
        return items


def verify_news_and_disclosures(
    code: str,
    items: list[dict[str, str]],
    ref_date_iso: str,
    lookback_days: int = 14,
) -> dict[str, Any]:
    """공시·뉴스 악재 차단 및 촉매(호재) 추출."""
    try:
        ref_dt = datetime.strptime(ref_date_iso, "%Y-%m-%d")
    except ValueError:
        ref_dt = datetime.now(KST).replace(tzinfo=None)

    recent_items: list[dict[str, str]] = []
    for item in items:
        d_str = item.get("date", "")
        keep = True
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d_str):
            try:
                delta = (ref_dt - datetime.strptime(d_str, "%Y-%m-%d")).days
                if delta < 0 or delta > lookback_days:
                    keep = False
            except ValueError:
                pass
        if keep:
            recent_items.append(item)

    critical_hits: list[str] = []
    caution_hits: list[str] = []
    catalysts: list[str] = []
    for item in recent_items:
        title = item.get("title", "")
        for kw in CRITICAL_RISK_KEYWORDS:
            if kw in title and kw not in critical_hits:
                critical_hits.append(kw)
        for kw in CAUTION_KEYWORDS:
            if kw in title and kw not in caution_hits:
                caution_hits.append(kw)
        for kw, tag in CATALYST_MAP.items():
            if kw in title and tag not in catalysts:
                catalysts.append(tag)

    if critical_hits:
        status = "REJECT"
        summary = f"치명적 악재 감지({', '.join(critical_hits[:3])}) — 자동 제외"
    elif caution_hits:
        status = "CAUTION"
        summary = f"주의 키워드({', '.join(caution_hits[:3])}) — 공시 확인 필요"
    else:
        status = "PASS"
        if catalysts:
            summary = f"{', '.join(catalysts[:3])} 모멘텀 · 악재 공시 없음"
        else:
            summary = "최근 14일 공시·뉴스 점검 완료 — 악재 미검출"

    return {
        "status": status,
        "risk_flags": critical_hits + caution_hits,
        "catalysts": catalysts[:4],
        "summary": summary,
        "headlines": recent_items[:3],
    }


def score_candidate_v4(
    ohlcv: list[dict[str, Any]],
    foreign_net: int | None,
    inst_net: int | None,
) -> tuple[int, dict[str, dict[str, Any]], dict[str, Any]]:
    """
    지침 v4 정확한 6점 채점 (각 1점):
      1. 정배열 (현재가 > 5일선 > 20일선)
      2. 고가 부근 마감 (종가 위치 >= 70%)
      3. 거래량 증가 (20일 평균 대비 1.2배 이상)
      4. 외국인 순매수 (foreign_net > 0)
      5. 기관 순매수 (inst_net > 0)
      6. 동반 순매수 (foreign_net > 0 and inst_net > 0)
    """
    latest = ohlcv[-1]
    close = latest["close"]
    high = latest["high"]
    low = latest["low"]
    volume = latest["volume"]

    closes = [b["close"] for b in ohlcv]
    volumes = [b["volume"] for b in ohlcv]
    ma5 = sum(closes[-5:]) / min(5, len(closes))
    ma20 = sum(closes[-20:]) / min(20, len(closes))

    prev_vols = volumes[-21:-1] if len(volumes) > 1 else volumes
    avg_vol_20 = (sum(prev_vols) / len(prev_vols)) if prev_vols else max(volume, 1)
    volume_ratio = round(volume / max(avg_vol_20, 1), 2)

    day_range = max(high - low, 1)
    close_pos = round(((close - low) / day_range) * 100.0) if high > low else 100

    base_5d = closes[-6] if len(closes) >= 6 else closes[0]
    ret_5d = round(((close - base_5d) / base_5d) * 100.0, 1) if base_5d > 0 else 0.0
    trading_value_eok = round((close * volume) / 1e8)

    c_aligned = close > ma5 > ma20
    c_high_close = close_pos >= 70
    c_vol_up = volume_ratio >= 1.2
    c_foreign = (foreign_net is not None) and (foreign_net > 0)
    c_inst = (inst_net is not None) and (inst_net > 0)
    c_both = c_foreign and c_inst

    breakdown = {
        "aligned": {
            "label": "정배열",
            "passed": c_aligned,
            "detail": f"종가 {close:,} / 5일 {ma5:,.0f} / 20일 {ma20:,.0f}",
        },
        "high_close": {
            "label": "고가 부근 마감",
            "passed": c_high_close,
            "detail": f"종가 위치 {close_pos}% (기준 70%↑)",
        },
        "volume_up": {
            "label": "거래량 증가",
            "passed": c_vol_up,
            "detail": f"20일 평균 대비 {volume_ratio:.2f}배 (기준 1.2배↑)",
        },
        "foreign_buy": {
            "label": "외국인 순매수",
            "passed": c_foreign,
            "detail": format_net_shares(foreign_net),
        },
        "inst_buy": {
            "label": "기관 순매수",
            "passed": c_inst,
            "detail": format_net_shares(inst_net),
        },
        "twin_buy": {
            "label": "동반 순매수",
            "passed": c_both,
            "detail": "외국인·기관 쌍끌이" if c_both else ("미집계" if foreign_net is None else "단독/혼조"),
        },
    }
    score = sum(1 for v in breakdown.values() if v["passed"])
    metrics = {
        "price": close,
        "change_pct": latest.get("change_pct", 0.0),
        "ret_5d": ret_5d,
        "trading_value_eok": trading_value_eok,
        "volume_ratio": volume_ratio,
        "close_pos": int(close_pos),
        "foreign_net": foreign_net,
        "inst_net": inst_net,
    }
    return score, breakdown, metrics


def confidence_from_score(score: int) -> str:
    if score >= 6:
        return "상"
    if score >= 5:
        return "중"
    return "하"


def evaluate_record_against_ohlcv(
    rec_date: str,
    rec_close: int,
    ohlcv: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """추천일(T) 종가와 다음 거래일(T+1) 종가를 비교해 상승/하락 자동 판정."""
    if not ohlcv:
        return None
    exact_rec_close = rec_close
    for b in ohlcv:
        if b["date"] == rec_date and b["close"] > 0:
            exact_rec_close = b["close"]
            break
    next_bar = next((b for b in ohlcv if b["date"] > rec_date), None)
    if not next_bar or exact_rec_close <= 0:
        return None
    next_close = next_bar["close"]
    ret_pct = round(((next_close - exact_rec_close) / exact_rec_close) * 100.0, 2)
    high_ret_pct = round(((next_bar["high"] - exact_rec_close) / exact_rec_close) * 100.0, 2)
    result = "상승" if ret_pct > 0 else "하락"
    return {
        "rec_close": exact_rec_close,
        "next_date": next_bar["date"],
        "next_close": next_close,
        "return_pct": ret_pct,
        "high_return_pct": high_ret_pct,
        "result": result,
    }


def evaluate_all_records(client: NaverFinanceClient, records: list[dict[str, Any]]) -> int:
    """추천 기록 중 판정 대기 건을 다음 거래일 종가로 자동 판정."""
    updated = 0
    cache: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec.get("result") in ("상승", "하락") and rec.get("next_close"):
            continue
        code = rec.get("code", "")
        if not re.fullmatch(r"\d{6}", code):
            continue
        if code not in cache:
            cache[code] = client.fetch_daily_ohlcv(code, page_size=40)
        ev = evaluate_record_against_ohlcv(rec["rec_date"], int(rec.get("rec_close") or 0), cache[code])
        if ev:
            rec["rec_close"] = ev["rec_close"]
            rec["next_date"] = ev["next_date"]
            rec["next_close"] = ev["next_close"]
            rec["return_pct"] = ev["return_pct"]
            rec["high_return_pct"] = ev["high_return_pct"]
            rec["result"] = ev["result"]
            updated += 1
            logger.info(
                "자동 판정: [%s] %s(%s) %s -> %s (%+.2f%% %s)",
                rec["rec_date"],
                rec["name"],
                code,
                f"{ev['rec_close']:,}",
                f"{ev['next_close']:,}",
                ev["return_pct"],
                ev["result"],
            )
    return updated


def recompute_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    evaluated = [r for r in records if r.get("result") in ("상승", "하락")]
    wins = [r for r in evaluated if r.get("result") == "상승"]
    losses = [r for r in evaluated if r.get("result") == "하락"]
    pending = [r for r in records if r.get("result") not in ("상승", "하락")]
    returns = [float(r["return_pct"]) for r in evaluated if r.get("return_pct") is not None]

    win_rate = round((len(wins) / len(evaluated)) * 100.0, 1) if evaluated else 0.0
    avg_return = round(sum(returns) / len(returns), 2) if returns else 0.0

    # 시간순(오래된 것 -> 최신) 30칸 잔디 매트릭스용 타임라인
    ordered = sorted(records, key=lambda r: (r.get("rec_date", ""), r.get("code", "")))
    timeline = [
        {
            "name": r["name"],
            "code": r["code"],
            "rec_date": r["rec_date"],
            "return_pct": r.get("return_pct"),
            "result": r.get("result", "대기"),
        }
        for r in ordered[-30:]
    ]
    return {
        "evaluated_count": len(evaluated),
        "win_count": len(wins),
        "loss_count": len(losses),
        "pending_count": len(pending),
        "win_rate": win_rate,
        "avg_return_pct": avg_return,
        "timeline": timeline,
    }


def sync_embedded_html(data: dict[str, Any], html_path: Path = HTML_PATH) -> bool:
    if not html_path.exists():
        return False
    html_text = html_path.read_text(encoding="utf-8")
    if EMBED_START not in html_text or EMBED_END not in html_text:
        return False
    safe_json = json.dumps(data, ensure_ascii=False, indent=2).replace("</script>", "<\\/script>")
    replacement = (
        f"{EMBED_START}\n"
        f'<script id="embedded-board-data" type="application/json">\n'
        f"{safe_json}\n"
        f"</script>\n"
        f"{EMBED_END}"
    )
    pattern = re.compile(re.escape(EMBED_START) + r".*?" + re.escape(EMBED_END), flags=re.DOTALL)
    updated_html, count = pattern.subn(lambda _: replacement, html_text, count=1)
    if count == 0:
        return False
    html_path.write_text(updated_html, encoding="utf-8")
    logger.info("index.html 내장 데이터 동기화 완료")
    return True


def run_screening(
    top_candidates: int = 10,
    max_recommendations: int = 3,
    min_rec_score: int = 4,
    sync_only: bool = False,
    preserve_today_recs: bool = False,
) -> dict[str, Any]:
    board_data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    records: list[dict[str, Any]] = board_data.get("records", [])

    if sync_only:
        board_data["stats"] = recompute_stats(records)
        DATA_PATH.write_text(
            json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        sync_embedded_html(board_data)
        return board_data

    now_kst = datetime.now(KST)
    intraday = is_intraday_session(now_kst)
    session_label = determine_session_label(now_kst)
    client = NaverFinanceClient()

    logger.info("=== 지침 v4 스크리닝 시작 (%s / intraday=%s) ===", session_label, intraday)

    # 1. 이전 추천 자동 판정
    evaluate_all_records(client, records)

    # 2. 시장 지수 & 시총 5천억+ 보통주 유니버스 수집
    benchmarks = client.fetch_benchmarks()
    universe = client.fetch_universe(min_market_cap_eok=5000)
    if not universe:
        logger.warning("유니버스 수집 실패 — 기존 데이터를 유지합니다.")
        board_data["stats"] = recompute_stats(records)
        DATA_PATH.write_text(
            json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        sync_embedded_html(board_data)
        return board_data

    quick_passed = [s for s in universe if passes_quick_filter(s)]
    # 거래대금·상승률 복합 상위 65종목 일봉 정밀 확인 (전체 1차 통과 종목 추출)
    quick_passed.sort(
        key=lambda s: (s["trading_value_eok"] ** 0.5) * (1.0 + s["change_pct"] / 10.0),
        reverse=True,
    )
    logger.info("빠른 필터 통과: %d종목 (일봉·수급 정밀 검증 진행)", len(quick_passed))

    full_candidates: list[dict[str, Any]] = []
    excluded_by_risk: list[dict[str, str]] = []
    latest_trade_date = now_kst.strftime("%Y-%m-%d")

    for stock in quick_passed[:75]:
        code = stock["code"]
        ohlcv = client.fetch_daily_ohlcv(code, page_size=35)
        passed_primary, _ = passes_full_primary_filter(stock, ohlcv)
        if not passed_primary:
            continue
        latest_trade_date = ohlcv[-1]["date"]

        # 장 마감 이후(또는 수급 데이터 존재 시) 당일 외국인·기관 순매수 반영
        foreign_net: int | None = None
        inst_net: int | None = None
        if not intraday:
            sup_rows = client.fetch_investor_supply(code, page_size=5)
            today_sup = next((r for r in sup_rows if r["date"] == latest_trade_date), None)
            if today_sup:
                foreign_net = today_sup["foreign_net"]
                inst_net = today_sup["inst_net"]

        score, breakdown, metrics = score_candidate_v4(ohlcv, foreign_net, inst_net)
        full_candidates.append(
            {
                "code": code,
                "name": stock["name"],
                "market": stock["market"],
                "market_kr": stock["market_kr"],
                "market_cap_eok": stock["market_cap_eok"],
                "score": score,
                "max_score": 6,
                "price": metrics["price"],
                "change_pct": stock["change_pct"],
                "ret_5d": metrics["ret_5d"],
                "trading_value_eok": metrics["trading_value_eok"],
                "volume_ratio": metrics["volume_ratio"],
                "close_pos": metrics["close_pos"],
                "foreign_net": foreign_net,
                "inst_net": inst_net,
                "score_breakdown": breakdown,
            }
        )

    full_candidates.sort(
        key=lambda c: (c["score"], c["trading_value_eok"], c["close_pos"]),
        reverse=True,
    )
    primary_passed_count = len(full_candidates)
    top10 = full_candidates[:top_candidates]
    logger.info(
        "유니버스 %d종목 중 1차 통과 %d종목 (상위 %d종목 보드 반영)",
        len(universe),
        primary_passed_count,
        len(top10),
    )

    # 3. 공시·뉴스 검증 및 오늘의 확정 추천 생성 (장 마감 후 확정 실행 시)
    today_recs: list[dict[str, Any]] = []
    if not intraday and not preserve_today_recs:
        for cand in top10:
            if cand["score"] < min_rec_score:
                continue
            news_items = client.fetch_news_and_disclosures(cand["code"])
            verif = verify_news_and_disclosures(cand["code"], news_items, latest_trade_date)
            if verif["status"] == "REJECT":
                excluded_by_risk.append(
                    {
                        "code": cand["code"],
                        "name": cand["name"],
                        "reason": verif["summary"],
                    }
                )
                continue

            sector = client.fetch_sector_name(cand["code"])
            supply_txt = (
                "외국인·기관 동반 순매수"
                if (cand["foreign_net"] or 0) > 0 and (cand["inst_net"] or 0) > 0
                else (
                    "외국인 순매수 우위"
                    if (cand["foreign_net"] or 0) > 0
                    else ("기관 순매수 우위" if (cand["inst_net"] or 0) > 0 else "수급 확인")
                )
            )
            reason = (
                f"{supply_txt}, {cand['score']}/6점"
                f" · 거래량 {cand['volume_ratio']:.2f}배 · 종가위치 {cand['close_pos']}%"
                f" ({verif['summary']})"
            )
            rec_obj = {
                "code": cand["code"],
                "name": cand["name"],
                "market": cand["market"],
                "market_kr": cand["market_kr"],
                "sector": sector,
                "rec_date": latest_trade_date,
                "rec_close": cand["price"],
                "change_pct": cand["change_pct"],
                "score": cand["score"],
                "max_score": 6,
                "trading_value_eok": cand["trading_value_eok"],
                "volume_ratio": cand["volume_ratio"],
                "close_pos": cand["close_pos"],
                "foreign_net": cand["foreign_net"],
                "inst_net": cand["inst_net"],
                "score_breakdown": cand["score_breakdown"],
                "verification": verif,
                "confidence": confidence_from_score(cand["score"]),
                "reason": reason,
                "next_date": None,
                "next_close": None,
                "return_pct": None,
                "high_return_pct": None,
                "result": "대기",
            }
            today_recs.append(rec_obj)
            if len(today_recs) >= max_recommendations:
                break

        # 오늘 추천 기록을 전체 records에 반영 (기존 다른 날짜 기록 보존)
        if today_recs:
            records = [r for r in records if r.get("rec_date") != latest_trade_date]
            records = today_recs + records
    elif preserve_today_recs:
        # 지정된 오늘 추천 목록 유지하되 최신 실종가/수급/공시 보정
        today_recs = [r for r in records if r.get("rec_date") == latest_trade_date]

    records.sort(key=lambda r: (r.get("rec_date", ""), r.get("score", 0)), reverse=True)

    board_data["meta"].update(
        {
            "as_of_kst": now_kst.strftime("%Y-%m-%d %H:%M"),
            "trade_date": latest_trade_date,
            "is_intraday": intraday,
            "session_label": session_label,
            "benchmarks": benchmarks,
            "universe_count": len(universe),
            "primary_passed_count": primary_passed_count,
            "risk_excluded_count": len(excluded_by_risk),
        }
    )
    board_data["today_recommendations"] = today_recs
    board_data["screener_candidates"] = top10
    board_data["excluded_by_risk"] = excluded_by_risk
    board_data["records"] = records
    board_data["stats"] = recompute_stats(records)

    DATA_PATH.write_text(
        json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sync_embedded_html(board_data)
    logger.info(
        "=== 완료: %s | 후보 Top %d | 오늘 추천 %d | 적중률 %.1f%% (%d승 %d패) ===",
        latest_trade_date,
        len(top10),
        len(today_recs),
        board_data["stats"]["win_rate"],
        board_data["stats"]["win_count"],
        board_data["stats"]["loss_count"],
    )
    return board_data


def main() -> int:
    parser = argparse.ArgumentParser(description="익일 상승 종목 보드 (지침 v4) 자동 스크리너")
    parser.add_argument("--top-candidates", type=int, default=10, help="스크리너 후보 표 표시 종목 수")
    parser.add_argument("--max-recs", type=int, default=3, help="오늘의 확정 추천 최대 종목 수")
    parser.add_argument("--min-score", type=int, default=4, help="확정 추천 최소 점수 (6점 만점)")
    parser.add_argument("--sync-only", action="store_true", help="네트워크 없이 통계/HTML 동기화만 수행")
    parser.add_argument(
        "--preserve-today-recs",
        action="store_true",
        help="오늘의 추천 목록은 유지하면서 실스크리너 후보 Top 10 및 이전 추천 판정만 최신화",
    )
    args = parser.parse_args()

    try:
        run_screening(
            top_candidates=args.top_candidates,
            max_recommendations=args.max_recs,
            min_rec_score=args.min_score,
            sync_only=args.sync_only,
            preserve_today_recs=args.preserve_today_recs,
        )
        return 0
    except Exception as exc:
        logger.exception("스크리너 실행 오류: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
