#!/usr/bin/env python3
"""
국내 주식 "익일 상승 종목 보드 (지침 v4)" 자동 스크리너
- 대상: 네이버 증권 코스피·코스닥 시가총액 5,000억 원 이상 보통주
- 데이터 소스: 네이버 증권 공식 JSON API (m.stock.naver.com/api/...) + 업종 정보
- 절차: 1차 필터 -> 일봉/수급 수집 -> 6점 채점 -> 공시·뉴스 검증 -> 이전 추천 T+1 자동 판정 -> JSON & 단일 HTML 동기화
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

# 비보통주 제외 키워드 (ETF/ETN/스팩/리츠/펀드)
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

# 공시·뉴스 치명적 악재 키워드 (자동 제외)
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

# 공시·뉴스 주의 키워드 (경고 배지 표시)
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

# 호재·모멘텀 키워드 (촉매 태그 추출)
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
    "인수": "M&A 모멘텀",
    "FDA": "FDA/신약",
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
    """보통주 여부 판별 (6자리 숫자 끝자리 0, 우선주/스팩/ETF/ETN/리츠 제외)."""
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


def passes_primary_filter(stock: dict[str, Any]) -> bool:
    """지침 v4 1차 필터."""
    if not is_common_stock(stock.get("code", ""), stock.get("name", "")):
        return False
    market_cap_eok = float(stock.get("market_cap_eok", 0))
    price = float(stock.get("price", 0))
    volume = float(stock.get("volume", 0))
    change_pct = float(stock.get("change_pct", 0))
    trading_value_eok = float(stock.get("trading_value_eok") or ((price * volume) / 1e8))

    if market_cap_eok < 5000:
        return False
    if price < 3000:
        return False
    if volume <= 0 or trading_value_eok < 100:
        return False
    if not (0.5 <= change_pct <= 18.0):
        return False
    return True


def determine_session_label(now_kst: datetime) -> str:
    hm = now_kst.hour * 60 + now_kst.minute
    if 13 * 60 + 20 <= hm <= 14 * 60 + 30:
        return f"장중 1차 스캔 ({now_kst.strftime('%H:%M')} KST)"
    if 15 * 60 + 50 <= hm <= 17 * 60 + 15:
        return f"장마감 잠정 스캔 ({now_kst.strftime('%H:%M')} KST)"
    if 18 * 60 <= hm <= 19 * 60 + 30:
        return f"수급·공시 최종 확정 ({now_kst.strftime('%H:%M')} KST)"
    return f"자동/수동 갱신 ({now_kst.strftime('%H:%M')} KST)"


def format_shares_kor(qty: int) -> str:
    sign = "+" if qty > 0 else ""
    abs_q = abs(qty)
    if abs_q >= 10000:
        return f"{sign}{qty / 10000:.1f}만주"
    return f"{sign}{qty:,}주"


class NaverFinanceClient:
    """네이버 증권 공식 JSON API (m.stock.naver.com/api/...) 클라이언트 (외부 의존성 없음)."""

    def __init__(self, delay: float = 0.08, timeout: int = 12) -> None:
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
                time.sleep(0.5 * (attempt + 1))
        return None

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any | None:
        res = self._get_bytes(url, params)
        if not res:
            return None
        raw, _ = res
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            logger.warning("JSON 파싱 실패 (%s): %s", url, exc)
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

    def fetch_index_history(self, index_code: str, page_size: int = 20) -> dict[str, dict[str, float]]:
        data = self.get_json(
            f"https://m.stock.naver.com/api/index/{index_code}/price",
            {"pageSize": page_size, "page": 1},
        )
        out: dict[str, dict[str, float]] = {}
        if not isinstance(data, list):
            return out
        for row in data:
            iso = str(row.get("localTradedAt") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
                continue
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
                latest_d = max(hist.keys())
                result[code] = hist[latest_d]
        return result

    def fetch_universe(self, min_market_cap_eok: int = 5000) -> list[dict[str, Any]]:
        """코스피·코스닥 시가총액 5,000억 원 이상 보통주 유니버스 수집."""
        universe: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        min_cap_krw = min_market_cap_eok * 100_000_000

        for market_name in ("KOSPI", "KOSDAQ"):
            for page in range(1, 20):
                payload = self.get_json(
                    f"https://m.stock.naver.com/api/stocks/marketValue/{market_name}",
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
                    if cap_raw <= 0:
                        # marketValue 필드는 억원 단위 문자열(예: "10,879,924")
                        cap_eok = int(parse_number(item.get("marketValue")))
                    else:
                        cap_eok = int(round(cap_raw / 1e8))

                    if cap_raw > 0 and cap_raw < min_cap_krw:
                        reached_below = True
                        break
                    if cap_eok < min_market_cap_eok:
                        reached_below = True
                        break

                    code = str(item.get("itemCode") or "").strip()
                    name = str(item.get("stockName") or "").strip()
                    if item.get("stockEndType") != "stock":
                        continue
                    stop_code = (item.get("tradeStopType") or {}).get("code")
                    if stop_code and str(stop_code) != "1":
                        # "1" == 정상 거래 (정지 종목 제외)
                        continue
                    if code in seen_codes or not is_common_stock(code, name):
                        continue
                    seen_codes.add(code)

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
                            "market": market_name,
                            "market_cap_eok": cap_eok,
                            "price": price,
                            "change_pct": change_pct,
                            "volume": volume,
                            "trading_value_eok": trading_value_eok,
                            "per": 0.0,
                            "roe": 0.0,
                        }
                    )

                if reached_below:
                    break

        logger.info("시총 %d억+ 보통주 유니버스 수집 완료: %d종목", min_market_cap_eok, len(universe))
        return universe

    def fetch_daily_ohlcv(self, code: str, page_size: int = 40) -> list[dict[str, Any]]:
        """최근 일봉 시세(오래된 날짜 -> 최신 날짜 순) 반환."""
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
            open_p = int(parse_number(row.get("openPrice")))
            high = int(parse_number(row.get("highPrice")))
            low = int(parse_number(row.get("lowPrice")))
            vol = int(parse_number(row.get("accumulatedTradingVolume")))
            chg = round(parse_number(row.get("fluctuationsRatio")), 2)
            if close <= 0:
                continue
            records[iso] = {
                "date": iso,
                "open": open_p,
                "high": high,
                "low": low,
                "close": close,
                "volume": vol,
                "change_pct": chg,
            }
        return [records[d] for d in sorted(records.keys())]

    def fetch_investor_supply(self, code: str, page_size: int = 15) -> list[dict[str, Any]]:
        """외국인·기관 최근 순매매량(최신순)."""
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

    def fetch_stock_meta(self, code: str) -> dict[str, Any]:
        """업종명, 시가총액(억원), PER/ROE 등 기본 지표 수집."""
        sector = "기타"
        market_cap_eok = 0
        per = 0.0
        roe = 0.0

        integ = self.get_json(f"https://m.stock.naver.com/api/stock/{code}/integration")
        if isinstance(integ, dict):
            for info in integ.get("totalInfos") or []:
                c = info.get("code")
                val = info.get("value")
                if c == "marketValue" and val:
                    # 예: "57조 9,308억원"
                    m_jo = re.search(r"([\d,]+)\s*조", str(val))
                    m_eok = re.search(r"조\s*([\d,]+)", str(val))
                    if m_jo:
                        jo = int(m_jo.group(1).replace(",", ""))
                        rem = int(m_eok.group(1).replace(",", "")) if m_eok else 0
                        market_cap_eok = jo * 10000 + rem
                    else:
                        market_cap_eok = int(parse_number(val))
                elif c == "per":
                    per = round(parse_number(val), 2)
                elif c == "roe":
                    roe = round(parse_number(val), 2)

        main_html = self.get_text("https://finance.naver.com/item/main.naver", {"code": code})
        if main_html:
            m_sec = re.search(r'<h4 class="h_sub sub_tit7">.*?<a[^>]*>(.*?)</a>', main_html, flags=re.S)
            if m_sec:
                parsed_sector = strip_tags(m_sec.group(1))
                if parsed_sector:
                    sector = parsed_sector

        return {
            "sector": sector,
            "market_cap_eok": market_cap_eok,
            "per": per,
            "roe": roe,
        }

    def fetch_news_and_disclosures(self, code: str) -> list[dict[str, str]]:
        """종목 공시 및 뉴스 최신 헤드라인 수집."""
        items: list[dict[str, str]] = []

        # 1) 공시
        disclosures = self.get_json(
            f"https://m.stock.naver.com/api/stock/{code}/disclosure",
            {"pageSize": 8, "page": 1},
        )
        if isinstance(disclosures, list):
            for row in disclosures[:8]:
                title = html.unescape(str(row.get("title") or "")).strip()
                dt_raw = str(row.get("datetime") or "")[:10]
                if not title:
                    continue
                items.append(
                    {
                        "type": "공시",
                        "title": title,
                        "date": dt_raw,
                        "url": f"https://m.stock.naver.com/domestic/stock/{code}/notice",
                    }
                )

        # 2) 뉴스
        news_groups = self.get_json(
            f"https://m.stock.naver.com/api/news/stock/{code}",
            {"pageSize": 8, "page": 1},
        )
        if isinstance(news_groups, list):
            news_added = 0
            for group in news_groups:
                for art in group.get("items") or []:
                    title = html.unescape(str(art.get("title") or "")).strip()
                    dt_raw = str(art.get("datetime") or "")
                    d_iso = (
                        f"{dt_raw[:4]}-{dt_raw[4:6]}-{dt_raw[6:8]}"
                        if len(dt_raw) >= 8 and dt_raw[:8].isdigit()
                        else ""
                    )
                    oid = art.get("officeId")
                    aid = art.get("articleId")
                    url = (
                        f"https://n.news.naver.com/mnews/article/{oid}/{aid}"
                        if oid and aid
                        else f"https://m.stock.naver.com/domestic/stock/{code}/news"
                    )
                    if not title:
                        continue
                    items.append(
                        {
                            "type": "뉴스",
                            "title": title,
                            "date": d_iso,
                            "url": url,
                        }
                    )
                    news_added += 1
                    if news_added >= 8:
                        break
                if news_added >= 8:
                    break

        return items


def verify_news_and_disclosures(
    code: str,
    items: list[dict[str, str]],
    ref_date_iso: str,
    lookback_days: int = 14,
) -> dict[str, Any]:
    """공시·뉴스 악재 및 촉매(호재) 자동 검증 (ref_date_iso 기준 과거 lookback_days 이내)."""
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
                item_dt = datetime.strptime(d_str, "%Y-%m-%d")
                delta = (ref_dt - item_dt).days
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
        summary = f"치명적 악재 감지({', '.join(critical_hits[:3])}) — 지침 v4에 따라 자동 제외"
    elif caution_hits:
        status = "CAUTION"
        summary = f"주의 키워드 감지({', '.join(caution_hits[:3])}) — 공시·뉴스 확인 필요"
    else:
        status = "PASS"
        if catalysts:
            summary = f"호재 모멘텀({', '.join(catalysts[:3])}) 확인 · 특이 악재 공시 없음"
        else:
            summary = "최근 14일 공시·뉴스 점검 완료 — 특이 희석·악재 리스크 미검출"

    top_headlines = recent_items[:3]
    if not top_headlines:
        top_headlines = [
            {
                "type": "공시",
                "title": "최근 14일 특이 악재 공시 없음 (네이버 증권 공시 바로가기)",
                "date": ref_date_iso,
                "url": f"https://m.stock.naver.com/domestic/stock/{code}/notice",
            }
        ]

    return {
        "status": status,
        "risk_flags": critical_hits + caution_hits,
        "catalysts": catalysts[:4],
        "summary": summary,
        "headlines": top_headlines,
    }


def score_candidate(
    stock: dict[str, Any],
    ohlcv: list[dict[str, Any]],
    supply: list[dict[str, Any]],
    benchmark_change_pct: float,
) -> tuple[int, dict[str, dict[str, Any]], dict[str, Any]]:
    """지침 v4 — 6점 정량 채점."""
    if not ohlcv:
        return 0, {}, {}

    latest = ohlcv[-1]
    close = latest["close"]
    high = latest["high"]
    low = latest["low"]
    volume = latest["volume"]

    closes = [bar["close"] for bar in ohlcv]
    volumes = [bar["volume"] for bar in ohlcv]
    highs = [bar["high"] for bar in ohlcv]

    ma5 = sum(closes[-5:]) / min(5, len(closes))
    ma20 = sum(closes[-20:]) / min(20, len(closes))
    prev_vols = volumes[-21:-1] if len(volumes) > 1 else volumes
    avg_vol_20 = (sum(prev_vols) / len(prev_vols)) if prev_vols else max(volume, 1)
    volume_ratio = round(volume / max(avg_vol_20, 1), 2)

    high_20 = max(highs[-20:]) if highs else high
    disparity_20 = round((close / ma20) * 100.0, 1) if ma20 > 0 else 100.0

    day_range = max(high - low, 1)
    close_strength = round((close - low) / day_range, 2) if high > low else 1.0
    upper_wick = round((high - close) / day_range, 2) if high > low else 0.0

    if len(closes) >= 4 and closes[-4] > 0:
        ret_3d = round(((close - closes[-4]) / closes[-4]) * 100.0, 2)
    else:
        ret_3d = float(stock.get("change_pct", 0.0))

    foreign_net = supply[0]["foreign_net"] if supply else 0
    inst_net = supply[0]["inst_net"] if supply else 0
    recent_3d_combined = sum(r["foreign_net"] + r["inst_net"] for r in supply[:3]) if supply else 0

    # 1) 수급 강도
    is_twin_buy = foreign_net > 0 and inst_net > 0
    supply_passed = is_twin_buy or ((foreign_net + inst_net) > 0 and recent_3d_combined > 0)
    if is_twin_buy:
        supply_detail = f"외국인 {format_shares_kor(foreign_net)} / 기관 {format_shares_kor(inst_net)} 쌍끌이"
        supply_summary = "외국인·기관 쌍끌이 순매수"
    elif supply_passed:
        supply_detail = f"외국인 {format_shares_kor(foreign_net)} / 기관 {format_shares_kor(inst_net)} (3일 누적 순매수)"
        supply_summary = "외국인·기관 합산 순매수 우위"
    else:
        supply_detail = f"외국인 {format_shares_kor(foreign_net)} / 기관 {format_shares_kor(inst_net)} (수급 혼조)"
        supply_summary = "수급 혼조 또는 매도 우위"

    # 2) 거래대금·거래량 돌파
    trading_value_eok = round((close * volume) / 1e8, 1)
    volume_passed = trading_value_eok >= 300.0 and volume_ratio >= 1.5
    volume_detail = f"거래대금 {trading_value_eok:,.0f}억 · 20일 평균 대비 {volume_ratio:.2f}배"

    # 3) 추세 정배열·돌파
    aligned = close > ma5 > ma20
    near_20d_high = high_20 > 0 and close >= high_20 * 0.97
    trend_passed = aligned or near_20d_high
    if aligned and near_20d_high:
        trend_detail = "5·20일선 정배열 · 20일 고가권 돌파"
    elif aligned:
        trend_detail = "5·20일선 단기·중기 정배열 유지"
    elif near_20d_high:
        trend_detail = "최근 20거래일 고가(97%↑) 돌파·근접"
    else:
        trend_detail = "이평선 정배열 및 20일 고가 돌파 미충족"

    # 4) 캔들 마감 강도
    candle_passed = close_strength >= 0.65 and upper_wick <= 0.30
    candle_detail = f"종가강도 {int(close_strength * 100)}% · 윗꼬리 {int(upper_wick * 100)}%"

    # 5) 시장 대비 초과강세
    change_pct = float(stock.get("change_pct", 0.0))
    excess_ret = round(change_pct - benchmark_change_pct, 2)
    rs_passed = excess_ret >= 1.5
    market_name = stock.get("market", "KOSPI")
    rs_detail = f"{market_name} 대비 {excess_ret:+.2f}%p 초과강세"

    # 6) 과열 미달·안정성
    roe = float(stock.get("roe", 0.0))
    per = float(stock.get("per", 0.0))
    fundamental_ok = (roe > 0) or (per > 0) or (roe == 0 and per == 0)
    stability_passed = (100.0 <= disparity_20 <= 118.0) and (ret_3d <= 25.0) and fundamental_ok
    stability_detail = f"20일 이격도 {disparity_20:.1f}% · 3일 누적 {ret_3d:+.1f}%"

    breakdown = {
        "supply": {"passed": supply_passed, "detail": supply_detail},
        "volume": {"passed": volume_passed, "detail": volume_detail},
        "trend": {"passed": trend_passed, "detail": trend_detail},
        "candle": {"passed": candle_passed, "detail": candle_detail},
        "relative_strength": {"passed": rs_passed, "detail": rs_detail},
        "stability": {"passed": stability_passed, "detail": stability_detail},
    }
    total_score = sum(1 for item in breakdown.values() if item["passed"])
    metrics = {
        "price": close,
        "trading_value_eok": round(trading_value_eok),
        "volume_ratio": volume_ratio,
        "foreign_net": foreign_net,
        "inst_net": inst_net,
        "supply_summary": supply_summary,
        "close_strength": close_strength,
        "disparity_20": disparity_20,
    }
    return total_score, breakdown, metrics


def evaluate_pick_against_ohlcv(
    rec_date: str,
    entry_price: int,
    ohlcv: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """추천일(rec_date) 종가 대비 직후 거래일(T+1) 종가 기준 익일 상승 자동 판정."""
    if not ohlcv:
        return None

    exact_entry = entry_price
    for bar in ohlcv:
        if bar["date"] == rec_date and bar["close"] > 0:
            exact_entry = bar["close"]
            break

    next_bar = next((bar for bar in ohlcv if bar["date"] > rec_date), None)
    if not next_bar or exact_entry <= 0:
        return None

    open_ret = round(((next_bar["open"] - exact_entry) / exact_entry) * 100.0, 2)
    high_ret = round(((next_bar["high"] - exact_entry) / exact_entry) * 100.0, 2)
    close_ret = round(((next_bar["close"] - exact_entry) / exact_entry) * 100.0, 2)

    if close_ret > 0.0:
        status = "SUCCESS"
        note = f"익일 종가 {close_ret:+.2f}% 상승 적중 (장중 고가 {high_ret:+.2f}%)"
    else:
        status = "FAIL"
        note = f"익일 종가 {close_ret:+.2f}% 하락·보합 미달 (장중 고가 {high_ret:+.2f}%)"

    return {
        "status": status,
        "eval_date": next_bar["date"],
        "entry_price": exact_entry,
        "next_open": next_bar["open"],
        "next_high": next_bar["high"],
        "next_low": next_bar["low"],
        "next_close": next_bar["close"],
        "open_return_pct": open_ret,
        "high_return_pct": high_ret,
        "close_return_pct": close_ret,
        "verdict_note": note,
    }


def evaluate_history(
    client: NaverFinanceClient,
    history: list[dict[str, Any]],
    force_reeval: bool = False,
) -> int:
    """이전 추천 종목을 네이버 증권 실일봉으로 자동 판정."""
    evaluated_now = 0
    ohlcv_cache: dict[str, list[dict[str, Any]]] = {}

    for day_record in history:
        rec_date = day_record.get("date", "")
        for pick in day_record.get("picks", []):
            ev = pick.get("evaluation") or {}
            if not force_reeval and ev.get("status") in ("SUCCESS", "FAIL") and ev.get("eval_date"):
                continue
            code = pick.get("code", "")
            if not re.fullmatch(r"\d{6}", code):
                continue
            if code not in ohlcv_cache:
                ohlcv_cache[code] = client.fetch_daily_ohlcv(code, page_size=40)
            entry_price = int(ev.get("entry_price") or pick.get("price") or 0)
            result = evaluate_pick_against_ohlcv(rec_date, entry_price, ohlcv_cache[code])
            if result:
                pick["evaluation"] = result
                evaluated_now += 1
                logger.info(
                    "이전 추천 자동 판정 완료: [%s] %s(%s) -> %s (%s)",
                    rec_date,
                    pick.get("name"),
                    code,
                    result["status"],
                    result["verdict_note"],
                )
    return evaluated_now


def backfill_history_from_naver(board_data: dict[str, Any]) -> dict[str, Any]:
    """기존 history 기록(2026-12-01, 2026-12-07 등)을 네이버 증권 공식 실데이터로 정확히 보정."""
    client = NaverFinanceClient()
    kospi_hist = client.fetch_index_history("KOSPI", page_size=20)
    kosdaq_hist = client.fetch_index_history("KOSDAQ", page_size=20)

    if kospi_hist:
        board_data["meta"]["benchmarks"]["KOSPI"] = kospi_hist[max(kospi_hist.keys())]
    if kosdaq_hist:
        board_data["meta"]["benchmarks"]["KOSDAQ"] = kosdaq_hist[max(kosdaq_hist.keys())]

    board_data["guideline_v4"]["evaluation_rule"] = (
        "추천일(T) 종가 기준 익일(T+1) 종가 상승(>0%) 시 적중(SUCCESS), "
        "하락·보합(≤0%) 시 미달(FAIL) 자동 판정 (장중 고가 수익률 참고 표기)"
    )

    ohlcv_cache: dict[str, list[dict[str, Any]]] = {}
    supply_cache: dict[str, list[dict[str, Any]]] = {}
    meta_cache: dict[str, dict[str, Any]] = {}
    news_cache: dict[str, list[dict[str, str]]] = {}

    for day in board_data.get("history", []):
        rec_date = day["date"]
        if rec_date in kospi_hist and rec_date in kosdaq_hist:
            day["benchmarks"] = {
                "KOSPI": kospi_hist[rec_date]["change_pct"],
                "KOSDAQ": kosdaq_hist[rec_date]["change_pct"],
            }

        for pick in day.get("picks", []):
            code = pick["code"]
            if code not in ohlcv_cache:
                ohlcv_cache[code] = client.fetch_daily_ohlcv(code, page_size=40)
            if code not in supply_cache:
                supply_cache[code] = client.fetch_investor_supply(code, page_size=20)
            if code not in meta_cache:
                meta_cache[code] = client.fetch_stock_meta(code)
            if code not in news_cache:
                news_cache[code] = client.fetch_news_and_disclosures(code)

            all_bars = ohlcv_cache[code]
            bars_up_to = [b for b in all_bars if b["date"] <= rec_date]
            if not bars_up_to:
                continue

            rec_bar = bars_up_to[-1]
            chg_pct = rec_bar.get("change_pct")
            if chg_pct is None and len(bars_up_to) >= 2 and bars_up_to[-2]["close"] > 0:
                chg_pct = round(
                    ((rec_bar["close"] - bars_up_to[-2]["close"]) / bars_up_to[-2]["close"]) * 100.0,
                    2,
                )

            sup_list = [s for s in supply_cache[code] if s["date"] <= rec_date][:5]
            meta = meta_cache[code]
            bm_chg = day.get("benchmarks", {}).get(pick.get("market", "KOSPI"), 0.0)

            stock_info = {
                "code": code,
                "name": pick["name"],
                "market": pick.get("market", "KOSPI"),
                "change_pct": chg_pct,
                "per": meta.get("per", 0.0),
                "roe": meta.get("roe", 0.0),
            }
            score, breakdown, metrics = score_candidate(stock_info, bars_up_to, sup_list, bm_chg)

            if meta.get("sector") and meta["sector"] != "기타":
                pick["sector"] = meta["sector"]
            if meta.get("market_cap_eok"):
                pick["market_cap_eok"] = meta["market_cap_eok"]
            pick["price"] = rec_bar["close"]
            pick["change_pct"] = chg_pct
            pick["trading_value_eok"] = metrics["trading_value_eok"]
            pick["volume_ratio"] = metrics["volume_ratio"]
            pick["foreign_net"] = metrics["foreign_net"]
            pick["inst_net"] = metrics["inst_net"]
            pick["supply_summary"] = metrics["supply_summary"]
            pick["close_strength"] = metrics["close_strength"]
            pick["disparity_20"] = metrics["disparity_20"]
            pick["score"] = score
            pick["score_breakdown"] = breakdown
            pick["verification"] = verify_news_and_disclosures(code, news_cache[code], rec_date)

            ev = evaluate_pick_against_ohlcv(rec_date, rec_bar["close"], all_bars)
            if ev:
                pick["evaluation"] = ev
            else:
                pick["evaluation"] = {
                    "status": "PENDING",
                    "eval_date": None,
                    "entry_price": rec_bar["close"],
                    "next_open": None,
                    "next_high": None,
                    "next_low": None,
                    "next_close": None,
                    "open_return_pct": None,
                    "high_return_pct": None,
                    "close_return_pct": None,
                    "verdict_note": "익일 시세 반영 후 자동 판정 예정",
                }
            logger.info(
                "[%s] %s(%s) 실데이터 보정: 종가 %s원(%+.2f%%) | %d/6점 | 익일 %s (종가 %s%%)",
                rec_date,
                pick["name"],
                code,
                f"{rec_bar['close']:,}",
                chg_pct,
                score,
                pick["evaluation"]["status"],
                pick["evaluation"]["close_return_pct"],
            )

        day["picks"].sort(
            key=lambda p: (
                p["score"],
                1 if (p["foreign_net"] > 0 and p["inst_net"] > 0) else 0,
                p["trading_value_eok"],
            ),
            reverse=True,
        )
        for idx, p in enumerate(day["picks"], start=1):
            p["rank"] = idx

    board_data["stats"] = recompute_stats(board_data.get("history", []))
    DATA_PATH.write_text(
        json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sync_embedded_html(board_data)
    return board_data


def recompute_stats(history: list[dict[str, Any]]) -> dict[str, Any]:
    """전체 이력 기반 누적 승률·평균 수익률·최고 종목 통계 재산출."""
    total_picks = 0
    evaluated_picks = 0
    pending_picks = 0
    win_count = 0
    loss_count = 0
    high_returns: list[float] = []
    close_returns: list[float] = []
    best_pick: dict[str, Any] | None = None

    for day in history:
        rec_date = day.get("date", "")
        for pick in day.get("picks", []):
            total_picks += 1
            ev = pick.get("evaluation") or {}
            st = ev.get("status", "PENDING")
            if st in ("SUCCESS", "FAIL"):
                evaluated_picks += 1
                if st == "SUCCESS":
                    win_count += 1
                else:
                    loss_count += 1
                h_ret = ev.get("high_return_pct")
                c_ret = ev.get("close_return_pct")
                if h_ret is not None:
                    high_returns.append(float(h_ret))
                if c_ret is not None:
                    close_returns.append(float(c_ret))
                if c_ret is not None and (
                    best_pick is None or float(c_ret) > float(best_pick["close_return_pct"])
                ):
                    best_pick = {
                        "date": rec_date,
                        "name": pick.get("name", ""),
                        "code": pick.get("code", ""),
                        "high_return_pct": round(float(h_ret or 0.0), 2),
                        "close_return_pct": round(float(c_ret), 2),
                    }
            else:
                pending_picks += 1

    win_rate = round((win_count / evaluated_picks) * 100.0, 1) if evaluated_picks > 0 else 0.0
    avg_high = round(sum(high_returns) / len(high_returns), 2) if high_returns else 0.0
    avg_close = round(sum(close_returns) / len(close_returns), 2) if close_returns else 0.0

    return {
        "total_picks": total_picks,
        "evaluated_picks": evaluated_picks,
        "pending_picks": pending_picks,
        "win_count": win_count,
        "loss_count": loss_count,
        "win_rate": win_rate,
        "avg_high_return": avg_high,
        "avg_close_return": avg_close,
        "best_pick": best_pick,
    }


def sync_embedded_html(data: dict[str, Any], html_path: Path = HTML_PATH) -> bool:
    """단일 HTML 파일(index.html) 내부 임베드 데이터 블록을 최신 JSON과 동기화."""
    if not html_path.exists():
        logger.warning("index.html 파일을 찾을 수 없어 임베드 동기화를 건너뜁니다: %s", html_path)
        return False

    html_text = html_path.read_text(encoding="utf-8")
    if EMBED_START not in html_text or EMBED_END not in html_text:
        logger.warning("index.html에 임베드 마커가 없습니다.")
        return False

    safe_json = json.dumps(data, ensure_ascii=False, indent=2).replace("</script>", "<\\/script>")
    replacement = (
        f"{EMBED_START}\n"
        f'<script id="embedded-board-data" type="application/json">\n'
        f"{safe_json}\n"
        f"</script>\n"
        f"{EMBED_END}"
    )

    pattern = re.compile(
        re.escape(EMBED_START) + r".*?" + re.escape(EMBED_END),
        flags=re.DOTALL,
    )
    updated_html, count = pattern.subn(lambda _: replacement, html_text, count=1)
    if count == 0:
        return False
    html_path.write_text(updated_html, encoding="utf-8")
    logger.info("index.html 내장 데이터 동기화 완료")
    return True


def run_screening(
    max_candidates: int = 40,
    top_k: int = 5,
    min_score: int = 4,
    sync_only: bool = False,
    backfill_history: bool = False,
) -> dict[str, Any]:
    if DATA_PATH.exists():
        board_data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    else:
        raise FileNotFoundError(f"기본 보드 데이터 파일이 없습니다: {DATA_PATH}")

    if sync_only:
        board_data["stats"] = recompute_stats(board_data.get("history", []))
        DATA_PATH.write_text(
            json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        sync_embedded_html(board_data)
        return board_data

    if backfill_history:
        return backfill_history_from_naver(board_data)

    now_kst = datetime.now(KST)
    today_iso = now_kst.strftime("%Y-%m-%d")
    session_label = determine_session_label(now_kst)
    client = NaverFinanceClient()

    logger.info("=== 지침 v4 스크리닝 시작 (%s / %s) ===", today_iso, session_label)

    # 1. 이전 추천 자동 판정
    history: list[dict[str, Any]] = board_data.get("history", [])
    evaluate_history(client, history)

    # 2. 시장 벤치마크 & 시총 5천억+ 보통주 유니버스 수집
    benchmarks = client.fetch_benchmarks()
    universe = client.fetch_universe(min_market_cap_eok=5000)
    if not universe:
        logger.warning("유니버스 수집 결과가 비어 있어 기존 보드 데이터를 유지합니다.")
        board_data["stats"] = recompute_stats(history)
        DATA_PATH.write_text(
            json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        sync_embedded_html(board_data)
        return board_data

    # 3. 1차 필터
    filtered = [s for s in universe if passes_primary_filter(s)]
    filtered.sort(
        key=lambda s: (s["trading_value_eok"] ** 0.5) * (1.0 + s["change_pct"] / 10.0),
        reverse=True,
    )
    candidates = filtered[:max_candidates]
    logger.info("1차 필터 통과: %d종목 (정밀 분석 대상: %d종목)", len(filtered), len(candidates))

    # 4. 일봉·수급 수집 -> 6점 채점 -> 공시·뉴스 검증
    selected_picks: list[dict[str, Any]] = []
    excluded_by_risk: list[dict[str, str]] = []
    latest_market_date = today_iso

    for stock in candidates:
        code = stock["code"]
        ohlcv = client.fetch_daily_ohlcv(code, page_size=40)
        if len(ohlcv) < 5:
            continue
        latest_market_date = ohlcv[-1]["date"]
        supply = client.fetch_investor_supply(code, page_size=10)
        meta = client.fetch_stock_meta(code)
        stock["per"] = meta.get("per", 0.0)
        stock["roe"] = meta.get("roe", 0.0)

        bm_chg = benchmarks.get(stock["market"], {}).get("change_pct", 0.0)
        score, breakdown, metrics = score_candidate(stock, ohlcv, supply, bm_chg)
        if score < min_score:
            continue

        news_items = client.fetch_news_and_disclosures(code)
        verification = verify_news_and_disclosures(code, news_items, latest_market_date)
        if verification["status"] == "REJECT":
            excluded_by_risk.append(
                {
                    "code": code,
                    "name": stock["name"],
                    "reason": verification["summary"],
                }
            )
            continue

        selected_picks.append(
            {
                "rank": 0,
                "code": code,
                "name": stock["name"],
                "market": stock["market"],
                "sector": meta.get("sector", "기타"),
                "market_cap_eok": stock["market_cap_eok"],
                "price": metrics["price"],
                "change_pct": stock["change_pct"],
                "trading_value_eok": metrics["trading_value_eok"],
                "volume_ratio": metrics["volume_ratio"],
                "foreign_net": metrics["foreign_net"],
                "inst_net": metrics["inst_net"],
                "supply_summary": metrics["supply_summary"],
                "close_strength": metrics["close_strength"],
                "disparity_20": metrics["disparity_20"],
                "score": score,
                "max_score": 6,
                "score_breakdown": breakdown,
                "verification": verification,
                "evaluation": {
                    "status": "PENDING",
                    "eval_date": None,
                    "entry_price": metrics["price"],
                    "next_open": None,
                    "next_high": None,
                    "next_low": None,
                    "next_close": None,
                    "open_return_pct": None,
                    "high_return_pct": None,
                    "close_return_pct": None,
                    "verdict_note": "익일 시세 반영 후 자동 판정 예정",
                },
            }
        )

    selected_picks.sort(
        key=lambda p: (
            p["score"],
            1 if (p["foreign_net"] > 0 and p["inst_net"] > 0) else 0,
            p["trading_value_eok"],
            p["close_strength"],
        ),
        reverse=True,
    )
    final_picks = selected_picks[:top_k]
    for idx, pick in enumerate(final_picks, start=1):
        pick["rank"] = idx

    record_date = latest_market_date
    new_day_record = {
        "date": record_date,
        "session_label": session_label,
        "updated_at_kst": now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "benchmarks": {
            "KOSPI": benchmarks["KOSPI"]["change_pct"],
            "KOSDAQ": benchmarks["KOSDAQ"]["change_pct"],
        },
        "scan_summary": {
            "universe_count": len(universe),
            "primary_filtered_count": len(filtered),
            "risk_excluded_count": len(excluded_by_risk),
            "final_selected_count": len(final_picks),
        },
        "picks": final_picks,
        "excluded_by_risk": excluded_by_risk[:10],
    }

    existing_idx = next((i for i, d in enumerate(history) if d.get("date") == record_date), None)
    if existing_idx is not None:
        if final_picks:
            history[existing_idx] = new_day_record
    else:
        history.append(new_day_record)

    history.sort(key=lambda d: d.get("date", ""), reverse=True)

    board_data["meta"]["last_updated_kst"] = now_kst.strftime("%Y-%m-%d %H:%M KST")
    board_data["meta"]["last_session_label"] = session_label
    board_data["meta"]["active_date"] = history[0]["date"] if history else record_date
    board_data["meta"]["benchmarks"] = benchmarks
    board_data["meta"]["scan_summary"] = new_day_record["scan_summary"]
    board_data["history"] = history
    board_data["stats"] = recompute_stats(history)

    DATA_PATH.write_text(
        json.dumps(board_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    sync_embedded_html(board_data)
    logger.info(
        "=== 완료: %s 기준 최종 %d종목 선정 (누적 승률 %.1f%%) ===",
        record_date,
        len(final_picks),
        board_data["stats"]["win_rate"],
    )
    return board_data


def main() -> int:
    parser = argparse.ArgumentParser(description="익일 상승 종목 보드 (지침 v4) 자동 스크리너")
    parser.add_argument("--max-candidates", type=int, default=40, help="정밀 분석할 1차 필터 상위 종목 수")
    parser.add_argument("--top-k", type=int, default=5, help="최종 보드 선정 최대 종목 수")
    parser.add_argument("--min-score", type=int, default=4, help="선정 최소 점수 (6점 만점)")
    parser.add_argument(
        "--sync-only",
        action="store_true",
        help="네트워크 스크래핑 없이 board_data.json 통계 재계산 및 index.html 동기화만 수행",
    )
    parser.add_argument(
        "--backfill-history",
        action="store_true",
        help="기존 history 기록(2026-12-01, 2026-12-07 등)을 네이버 증권 공식 실데이터로 보정",
    )
    args = parser.parse_args()

    try:
        run_screening(
            max_candidates=args.max_candidates,
            top_k=args.top_k,
            min_score=args.min_score,
            sync_only=args.sync_only,
            backfill_history=args.backfill_history,
        )
        return 0
    except Exception as exc:
        logger.exception("스크리너 실행 중 오류 발생: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
