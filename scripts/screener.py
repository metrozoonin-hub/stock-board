#!/usr/bin/env python3
"""
국내 주식 "익일 상승 종목 보드 (선정 기준 v4)" 자동 스크리너
- 기준 원본: CRITERIA.md / 작업 규칙: AGENTS.md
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
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT_DIR / "data" / "board_data.json"
HTML_PATH = ROOT_DIR / "index.html"

EMBED_START = "<!-- BOARD_DATA_START -->"
EMBED_END = "<!-- BOARD_DATA_END -->"

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"

# 1단계 제외 패턴: 스팩("스팩", "○호"), 리츠, 인프라펀드 등
SPAC_OR_FUND_KEYWORDS = (
    "스팩",
    "SPAC",
    "리츠",
    "REIT",
    "맥쿼리인프라",
    "인프라",
    "선박투자",
    "ETF",
    "ETN",
    "인버스",
    "레버리지",
)
SPAC_NUM_RE = re.compile(r"\d+호$")
PREFERRED_SUFFIX_RE = re.compile(r"(?:\d*우[A-Z]?)$")

# 4단계 제외 조건 키워드 (긴 키워드를 앞에 두어 구체적 키워드 1개만 매칭)
EXCLUDE_RISK_KEYWORDS = (
    "매매거래정지",
    "거래정지",
    "투자경고",
    "투자위험",
    "관리종목",
    "상장폐지",
    "유상증자",
    "보호예수 해제",
    "의무보유 해제",
    "시간외 대량매매",
    "블록딜",
    "신주인수권부사채",
    "전환사채",
    "교환사채",
    "감사의견 거절",
    "감사의견 한정",
    "불성실공시",
    "횡령",
    "배임",
    "압수수색",
    "검찰 기소",
    "회생절차",
    "자본잠식",
    "어닝 쇼크",
    "실적 부진",
    "적자전환",
)

# 악재 해소/해제 문구 (단, 보호예수 해제·의무보유 해제는 오버행 리스크이므로 제외)
RISK_RELIEF_KEYWORDS = (
    "해제",
    "종료",
    "철회",
    "기각",
    "무혐의",
    "해소",
    "취소",
)
OVERHANG_RELEASE_KEYWORDS = ("보호예수 해제", "의무보유 해제")

# 시장 조치성 주의 공시/뉴스 키워드 (호재로 분류 금지, 주의로 표시)
MARKET_MEASURE_CAUTION_KEYWORDS = (
    "가격제한폭 확대요건",
    "가격제한폭 확대",
    "단기과열",
    "투자주의",
    "변동성완화장치",
    "현저한 시황변동",
    "조회공시",
    "공매도 과열",
)

# 제목 부정 표현 (호재 태그 금지, 주의로 분류)
NEGATIVE_TITLE_KEYWORDS = (
    "하락",
    "급락",
    "감소",
    "부진",
    "악화",
    "둔화",
    "적자",
    "우려",
)

# 방향을 알 수 없는 중립 공시 키워드 (호재/악재 단정 금지, 중립 표시)
NEUTRAL_DISCLOSURE_MAP: dict[str, str] = {
    "영업(잠정)실적": "실적 공시",
    "잠정실적": "실적 공시",
    "매출액또는손익구조": "실적 공시",
    "분기보고서": "정기 공시",
    "반기보고서": "정기 공시",
    "사업보고서": "정기 공시",
}

# 관련 키워드 추출 (참고 표시용, 확신도 계산 미사용)
RELATED_KEYWORD_MAP: dict[str, str] = {
    "호실적": "호실적",
    "어닝 서프라이즈": "어닝 서프라이즈",
    "흑자전환": "흑자전환",
    "수주": "수주",
    "공급계약": "공급계약",
    "정책": "정책",
    "밸류업": "밸류업",
    "자사주": "자사주",
    "자기주식": "자사주",
    "소각": "소각",
    "배당": "배당",
    "운임": "운임",
    "수출": "수출",
    "투자 확대": "투자 확대",
    "터미널": "터미널",
    "반덤핑": "반덤핑",
    "목표가 상향": "목표가 상향",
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


def is_eligible_common_stock(
    code: str,
    name: str,
    stock_end_type: str = "stock",
    trade_stop_name: str = "TRADING",
    management_codes: set[str] | None = None,
) -> bool:
    """1단계 대상 종목 판별 (보통주, ETF/ETN/스팩/○호/리츠/인프라/거래정지/관리종목 제외)."""
    code = (code or "").strip()
    name = (name or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return False
    # 우선주 제외: 종목코드 끝자리가 0이 아님
    if not code.endswith("0"):
        return False
    if PREFERRED_SUFFIX_RE.search(name):
        return False
    # ETF/ETN 제외: 종목 구분이 stock이 아님
    if stock_end_type != "stock":
        return False
    # 거래정지 제외: 거래 상태가 TRADING이 아님
    if trade_stop_name and trade_stop_name != "TRADING":
        return False
    # 관리종목 제외
    if management_codes and code in management_codes:
        return False
    # 스팩("○호", "스팩"), 리츠, 인프라펀드 제외
    if SPAC_NUM_RE.search(name):
        return False
    upper_name = name.upper()
    for kw in SPAC_OR_FUND_KEYWORDS:
        if kw.upper() in upper_name:
            return False
    return True


def parse_daum_days(payload: Any, code: str) -> list[dict[str, Any]]:
    """
    다음 금융(KRX 정규장 기준) 일봉 응답 파싱 (오래된 날짜 -> 최신 날짜 순).
    - 거래량은 정규장 거래량(accTradeVolume)만 사용한다. (대체거래소 합산값 totalAccTradeVolume 은 쓰지 않는다.)
    - 응답이 비었거나 형식이 다르면 예외를 발생시킨다. (조용히 빈 값으로 대체하지 않음)
    """
    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise RuntimeError(f"다음 금융 일봉 응답 오류 ({code}): {str(payload)[:120]}")
    rows = payload.get("data")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError(f"다음 금융 일봉 데이터가 비어 있습니다 ({code})")
    bars: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            iso = str(row["date"])[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
                raise ValueError(f"날짜 형식 오류: {row['date']}")
            close_p = int(round(float(row["tradePrice"])))
            open_p = int(round(float(row["openingPrice"])))
            high_p = int(round(float(row["highPrice"])))
            low_p = int(round(float(row["lowPrice"])))
            vol = int(row["accTradeVolume"])
            prev_close = int(round(float(row["prevClosingPrice"])))
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"다음 금융 일봉 파싱 실패 ({code}): {exc}") from exc
        if close_p <= 0:
            continue
        bars[iso] = {
            "date": iso,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "volume": vol,
            "prev_close": prev_close,
        }
    return [bars[d] for d in sorted(bars.keys())]


def prev_close_of(ohlcv: list[dict[str, Any]]) -> int:
    """당일 등락 계산용 전일 종가: 일봉이 제공하는 정규장 기준가(prevClosingPrice) 우선, 없으면 직전 일봉 종가."""
    pc = int(ohlcv[-1].get("prev_close") or 0)
    return pc if pc > 0 else int(ohlcv[-2]["close"])


def passes_primary_filter_v4(ohlcv: list[dict[str, Any]]) -> tuple[bool, dict[str, float]]:
    """
    2단계 1차 필터 (4가지 모두 충족 + 데이터 부족 제외):
      - 일봉 25거래일 미만 제외, 당일 거래량 0 제외
      - 거래대금: 당일 종가 × 당일 거래량 >= 100억 원
      - 당일 등락: 0% 초과, 10% 미만
      - 단기 과열: 5거래일 누적 25% 미만
      - 추세: 당일 종가 > 최근 20거래일 종가 평균
    """
    if len(ohlcv) < 25:
        return False, {}

    latest = ohlcv[-1]
    prev = ohlcv[-2]
    bar_5d_ago = ohlcv[-6]

    close = latest["close"]
    vol = latest["volume"]
    prev_close = prev_close_of(ohlcv)
    if close <= 0 or vol <= 0 or prev_close <= 0 or bar_5d_ago["close"] <= 0:
        return False, {}

    trading_value = close * vol
    change_pct = ((close / prev_close) - 1.0) * 100.0
    ret_5d = ((close / bar_5d_ago["close"]) - 1.0) * 100.0
    ma20 = sum(b["close"] for b in ohlcv[-20:]) / 20.0

    passed = (
        trading_value >= 10_000_000_000
        and (0.0 < change_pct < 10.0)
        and (ret_5d < 25.0)
        and (close > ma20)
    )
    return passed, {
        "trading_value_eok": round(trading_value / 1e8),
        "change_pct": round(change_pct, 2),
        "ret_5d": round(ret_5d, 1),
        "ma20": round(ma20, 1),
    }


def score_candidate_v4(
    ohlcv: list[dict[str, Any]],
    foreign_net: int | None,
    inst_net: int | None,
) -> tuple[int, int, dict[str, dict[str, Any]], dict[str, Any]]:
    """
    3단계 점수 (6점 만점; 당일 수급 미집계 시 3점 만점):
      1. 정배열: 최근 5거래일 종가 평균 > 최근 20거래일 종가 평균
      2. 고가 부근 마감: (종가 - 저가) / (고가 - 저가) >= 0.7 (고가==저가이면 0.5)
      3. 거래량 증가: 당일 거래량 / 직전 20거래일 평균 거래량 >= 1.2 (당일 제외)
      4. 외국인 순매수: foreign_net > 0
      5. 기관 순매수: inst_net > 0
      6. 동반 순매수: foreign_net > 0 and inst_net > 0
    """
    latest = ohlcv[-1]
    prev = ohlcv[-2]
    bar_5d_ago = ohlcv[-6]
    close = latest["close"]
    high = latest["high"]
    low = latest["low"]
    vol = latest["volume"]

    ma5 = sum(b["close"] for b in ohlcv[-5:]) / 5.0
    ma20 = sum(b["close"] for b in ohlcv[-20:]) / 20.0

    # 직전 20거래일 평균 거래량 (당일 제외)
    prev_20_vols = [b["volume"] for b in ohlcv[-21:-1]]
    avg_vol_20 = sum(prev_20_vols) / max(len(prev_20_vols), 1)
    volume_ratio = round(vol / max(avg_vol_20, 1.0), 2)

    close_pos_ratio = 0.5 if high == low else (close - low) / (high - low)
    close_pos_pct = round(close_pos_ratio * 100.0)

    change_pct = round(((close / prev_close_of(ohlcv)) - 1.0) * 100.0, 2)
    ret_5d = round(((close / bar_5d_ago["close"]) - 1.0) * 100.0, 1)
    trading_value_eok = round((close * vol) / 1e8)

    c_aligned = ma5 > ma20
    c_high_close = close_pos_ratio >= 0.7
    c_vol_up = volume_ratio >= 1.2

    supply_available = (foreign_net is not None) and (inst_net is not None)
    max_score = 6 if supply_available else 3

    c_foreign = supply_available and (foreign_net > 0)
    c_inst = supply_available and (inst_net > 0)
    c_both = c_foreign and c_inst

    breakdown = {
        "aligned": {
            "label": "정배열",
            "passed": c_aligned,
            "detail": f"5일선 {ma5:,.0f} {'>' if c_aligned else '≤'} 20일선 {ma20:,.0f}",
        },
        "high_close": {
            "label": "고가 부근 마감",
            "passed": c_high_close,
            "detail": f"종가 위치 {close_pos_ratio:.2f} (기준 0.70↑)",
        },
        "volume_up": {
            "label": "거래량 증가",
            "passed": c_vol_up,
            "detail": f"직전 20일 평균 대비 {volume_ratio:.2f}배 (기준 1.2배↑)",
        },
        "foreign_buy": {
            "label": "외국인 순매수",
            "passed": c_foreign if supply_available else None,
            "detail": format_net_shares(foreign_net),
        },
        "inst_buy": {
            "label": "기관 순매수",
            "passed": c_inst if supply_available else None,
            "detail": format_net_shares(inst_net),
        },
        "twin_buy": {
            "label": "동반 순매수",
            "passed": c_both if supply_available else None,
            "detail": "동반 순매수" if c_both else ("미집계" if not supply_available else "단독/혼조"),
        },
    }

    score = sum(1 for v in breakdown.values() if v["passed"] is True)
    metrics = {
        "price": close,
        "change_pct": change_pct,
        "ret_5d": ret_5d,
        "trading_value_eok": trading_value_eok,
        "volume_ratio": volume_ratio,
        "close_pos": int(close_pos_pct),
        "close_pos_ratio": round(close_pos_ratio, 2),
        "foreign_net": foreign_net if supply_available else None,
        "inst_net": inst_net if supply_available else None,
        "supply_available": supply_available,
    }
    return score, max_score, breakdown, metrics


def format_net_shares(qty: int | None) -> str:
    if qty is None:
        return "미집계"
    sign = "+" if qty > 0 else ""
    abs_q = abs(qty)
    if abs_q >= 10000:
        return f"{sign}{qty / 10000:.1f}만주"
    return f"{sign}{qty:,}주"


def is_final_commit_session(now_kst: datetime) -> bool:
    """추천 기록(records) 확정 여부: 18:00 KST 이후 최종 실행에서만 기록, 13:45·16:20은 후보 미리보기 전용."""
    hm = now_kst.hour * 60 + now_kst.minute
    return hm >= 18 * 60 or hm < 8 * 60 + 30


def determine_session_label(now_kst: datetime) -> str:
    hm = now_kst.hour * 60 + now_kst.minute
    if 13 * 60 + 15 <= hm <= 14 * 60 + 30:
        return f"장중 1차 미리보기 ({now_kst.strftime('%H:%M')} KST)"
    if 15 * 60 + 50 <= hm <= 17 * 60 + 15:
        return f"장마감 잠정 미리보기 ({now_kst.strftime('%H:%M')} KST)"
    if 18 * 60 <= hm <= 19 * 60 + 30:
        return f"종가·수급 최종 확정 ({now_kst.strftime('%H:%M')} KST)"
    return f"자동/수동 갱신 ({now_kst.strftime('%H:%M')} KST)"


def market_filter_max_recs(benchmarks: dict[str, dict[str, float]], default_max: int = 3) -> tuple[int, str]:
    """4단계 시장 필터: 지수 급락 또는 과도한 변동성 시 추천 수 축소 또는 추천 없음."""
    kospi_chg = float((benchmarks.get("KOSPI") or {}).get("change_pct", 0.0))
    kosdaq_chg = float((benchmarks.get("KOSDAQ") or {}).get("change_pct", 0.0))
    worst = min(kospi_chg, kosdaq_chg)
    max_abs = max(abs(kospi_chg), abs(kosdaq_chg))

    if worst <= -3.5:
        return 0, f"시장 급락(KOSPI {kospi_chg:+.2f}%, KOSDAQ {kosdaq_chg:+.2f}%)으로 추천 없음 처리"
    if worst <= -2.0 or max_abs >= 3.0:
        return min(1, default_max), f"시장 변동성 확대(KOSPI {kospi_chg:+.2f}%, KOSDAQ {kosdaq_chg:+.2f}%)로 보수적 선별(최대 1종목)"
    return default_max, f"시장 정상(KOSPI {kospi_chg:+.2f}%, KOSDAQ {kosdaq_chg:+.2f}%)"


def is_risk_relief_title(title: str, keyword: str) -> bool:
    """투자경고 해제·거래정지 해제 등 악재 해소를 뜻하는 제목 여부 판별."""
    if keyword in OVERHANG_RELEASE_KEYWORDS:
        return False
    return any(rel in title for rel in RISK_RELIEF_KEYWORDS)


def matches_stock_name(stock_name: str, title: str, body: str = "") -> bool:
    """뉴스 제목 또는 본문 요약에 종목명이 실제로 포함되어 있는지 확인."""
    name = (stock_name or "").strip()
    if not name:
        return True
    haystack = f"{title} {body}".lower()
    if name.lower() in haystack:
        return True
    # 공백 제거 비교 (예: "HD 한국조선해양" 등)
    compact_name = re.sub(r"\s+", "", name).lower()
    compact_hay = re.sub(r"\s+", "", haystack)
    return compact_name in compact_hay


def verify_news_and_disclosures_v4(
    items: list[dict[str, str]],
    ref_date_iso: str,
    lookback_days: int = 14,
    stock_name: str = "",
) -> dict[str, Any]:
    """
    4단계 뉴스·공시 확인 (실제로 받은 제목만 사용):
      - 뉴스 기사는 제목 또는 본문 요약(body)에 종목명이 포함된 기사만 관련 헤드라인·재료로 인정
      - 악재 해소("해제", "종료", "철회" 등) 제목은 악재로 잡지 않음 (보호예수/의무보유 해제 제외)
      - 제외 사유는 실제 걸린 대표 키워드 1개 + 해당 공시·기사 제목을 함께 기록
      - 시장 조치성 공시(가격제한폭 확대요건, 단기과열, 투자주의 등)는 호재로 분류하지 않고 주의(CAUTION)로 표시
    """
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
        if not keep:
            continue
        # 뉴스 기사는 제목 또는 본문 요약에 종목명이 없는 무관 기사 제외
        if item.get("type") == "뉴스" and stock_name:
            if not matches_stock_name(stock_name, item.get("title", ""), item.get("body", "")):
                continue
        recent_items.append(item)

    # 최신 날짜 항목을 우선 점검하여 가장 최근·구체적 리스크를 대표로 기록
    sorted_items = sorted(recent_items, key=lambda x: x.get("date", ""), reverse=True)

    matched_risks: list[dict[str, str]] = []
    caution_items: list[dict[str, str]] = []
    catalysts: list[str] = []

    for item in sorted_items:
        title = item.get("title", "")

        # 1) 제외 리스크 검사 (해소 제목 제외, 한 제목당 가장 구체적인 키워드 1개)
        for kw in EXCLUDE_RISK_KEYWORDS:
            if kw in title and not is_risk_relief_title(title, kw):
                matched_risks.append(
                    {
                        "keyword": kw,
                        "type": item.get("type", "공시"),
                        "date": item.get("date", ""),
                        "title": title,
                    }
                )
                break

        # 2) 시장 조치성 주의 공시/뉴스 검사 (호재 분류 금지)
        caution_kw = next((ck for ck in MARKET_MEASURE_CAUTION_KEYWORDS if ck in title), None)
        if caution_kw and not is_risk_relief_title(title, caution_kw):
            caution_items.append(
                {
                    "keyword": caution_kw,
                    "type": item.get("type", "공시"),
                    "date": item.get("date", ""),
                    "title": title,
                }
            )
            continue

        # 3) 제목에 부정 표현이 있으면 호재 태그 금지, 주의로 분류
        neg_kw = next((nk for nk in NEGATIVE_TITLE_KEYWORDS if nk in title), None)
        if neg_kw:
            caution_items.append(
                {
                    "keyword": f"부정 표현({neg_kw})",
                    "type": item.get("type", "뉴스"),
                    "date": item.get("date", ""),
                    "title": title,
                }
            )
            continue

        # 4) 방향을 알 수 없는 중립 공시 표시
        neutral_tag = next((label for kw, label in NEUTRAL_DISCLOSURE_MAP.items() if kw in title), None)
        if neutral_tag:
            if neutral_tag not in catalysts:
                catalysts.append(neutral_tag)
            continue

        # 5) 일반 공시/뉴스에서 관련 키워드 추출 (참고 표시용)
        for kw, tag in RELATED_KEYWORD_MAP.items():
            if kw in title and tag not in catalysts:
                catalysts.append(tag)

    primary_risk = matched_risks[0] if matched_risks else None
    primary_caution = caution_items[0] if caution_items else None

    if primary_risk:
        status = "REJECT"
    elif primary_caution:
        status = "CAUTION"
    else:
        status = "PASS"

    clean_headlines = [
        {
            "type": h.get("type", "뉴스"),
            "title": h.get("title", ""),
            "date": h.get("date", ""),
            "url": h.get("url", ""),
        }
        for h in sorted_items[:3]
    ]

    return {
        "status": status,
        "risk_flags": [primary_risk["keyword"]] if primary_risk else [],
        "primary_risk": primary_risk,
        "caution_items": caution_items[:3],
        "primary_caution": primary_caution,
        "related_keywords": catalysts[:4],
        "headlines": clean_headlines,
    }


def evaluate_confidence_v4(
    score: int,
    ret_5d: float,
    verification_status: str = "PASS",
) -> str:
    """
    4단계 확신도 (상/중/하) — 관련 키워드(재료 태그)는 확신도 계산에 쓰지 않음:
      - 상: 6점이면서 리스크·주의(CAUTION/REJECT) 없고 단기 과열 아님
      - 중: 5점(리스크 없음), 또는 6점이지만 주의 공시·과열 조짐 존재
      - 하: 4점 이하, 또는 5점이면서 주의 공시·단기 과열(5일 >= 15%) 존재
    """
    has_caution = verification_status != "PASS"
    overheated = ret_5d >= 15.0

    if score >= 6 and (not has_caution) and (not overheated):
        return "상"
    if score >= 6:
        return "중"
    if score == 5 and (not has_caution) and (not overheated):
        return "중"
    return "하"


def evaluate_record_against_ohlcv(
    rec_date: str,
    rec_close: int,
    ohlcv: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """결과 판정: 추천일 종가 vs 다음 거래일 종가 (상승 / 하락 / 보합; 장중 고가는 참고값)."""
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

    if next_close > exact_rec_close:
        result = "상승"
    elif next_close < exact_rec_close:
        result = "하락"
    else:
        result = "보합"

    return {
        "rec_close": exact_rec_close,
        "next_date": next_bar["date"],
        "next_close": next_close,
        "return_pct": ret_pct,
        "high_return_pct": high_ret_pct,
        "result": result,
    }


class NaverFinanceClient:
    """데이터 클라이언트: 종목 시세·일봉은 다음 금융(KRX 정규장), 종목 목록·수급·지수·뉴스·공시는 네이버 증권 (동시성 제한/재시도)."""

    def __init__(self, timeout: int = 12, max_workers: int = 8) -> None:
        self.timeout = timeout
        self.max_workers = max_workers
        self.headers = {
            "User-Agent": USER_AGENT,
            "Referer": "https://m.stock.naver.com/",
            "Accept": "application/json, application/xml, text/xml, */*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        self.daum_headers = {
            "User-Agent": USER_AGENT,
            "Referer": "https://finance.daum.net/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }

    def _get_bytes(self, url: str, params: dict[str, Any] | None = None) -> bytes | None:
        full_url = f"{url}?{urllib.parse.urlencode(params)}" if params else url
        for attempt in range(3):
            try:
                req = urllib.request.Request(full_url, headers=self.headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.read()
            except Exception as exc:
                logger.warning("요청 실패 (%s, 시도 %d/3): %s", full_url, attempt + 1, exc)
                time.sleep(0.5 * (attempt + 1))
        return None

    def get_json(self, url: str, params: dict[str, Any] | None = None) -> Any | None:
        raw = self._get_bytes(url, params)
        if raw is None:
            return None
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return None

    def fetch_benchmarks(self) -> dict[str, dict[str, Any]]:
        """지수 시세: m.stock.naver.com/api/index/{KOSPI|KOSDAQ}/basic."""
        result: dict[str, dict[str, Any]] = {}
        for code in ("KOSPI", "KOSDAQ"):
            data = self.get_json(f"https://m.stock.naver.com/api/index/{code}/basic")
            if not isinstance(data, dict) or not data.get("closePrice"):
                raise RuntimeError(f"네이버 증권 {code} 지수 시세를 가져오지 못했습니다.")
            result[code] = {
                "close": round(parse_number(data.get("closePrice")), 2),
                "change_pct": round(parse_number(data.get("fluctuationsRatio")), 2),
                "market_status": data.get("marketStatus"),
                "traded_at": str(data.get("localTradedAt") or ""),
            }
        return result

    def fetch_management_codes(self) -> set[str]:
        """관리종목 목록: m.stock.naver.com/api/stocks/management/{KOSPI|KOSDAQ}."""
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
        """1단계: 코스피·코스닥 시가총액 5,000억 원 이상 대상 보통주 수집."""
        management_codes = self.fetch_management_codes()
        universe: list[dict[str, Any]] = []
        seen: set[str] = set()

        for market_code, market_kr in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
            for page in range(1, 20):
                payload = self.get_json(
                    f"https://m.stock.naver.com/api/stocks/marketValue/{market_code}",
                    {"page": page, "pageSize": 100},
                )
                if not isinstance(payload, dict):
                    raise RuntimeError(f"네이버 증권 시가총액 순위({market_code} p.{page})를 가져오지 못했습니다.")
                stocks = payload.get("stocks") or []
                if not stocks:
                    break

                reached_below = False
                for item in stocks:
                    # 시가총액은 억 원 단위 문자열(쉼표 포함)
                    cap_eok = int(parse_number(item.get("marketValue")))
                    if cap_eok < min_market_cap_eok:
                        reached_below = True
                        break

                    code = str(item.get("itemCode") or "").strip()
                    name = str(item.get("stockName") or "").strip()
                    end_type = str(item.get("stockEndType") or "")
                    stop_name = str((item.get("tradeStopType") or {}).get("name") or "")

                    if code in seen or not is_eligible_common_stock(
                        code, name, end_type, stop_name, management_codes
                    ):
                        continue
                    seen.add(code)

                    universe.append(
                        {
                            "code": code,
                            "name": name,
                            "market": market_code,
                            "market_kr": market_kr,
                            "market_cap_eok": cap_eok,
                        }
                    )
                if reached_below:
                    break

        if not universe:
            raise RuntimeError("1단계 대상 종목 수집 결과가 비어 있습니다.")
        logger.info("1단계 대상 종목 수집 완료: %d종목 (관리종목 %d개 제외)", len(universe), len(management_codes))
        return universe

    def fetch_daily_ohlcv_krx(self, code: str, count: int = 60) -> list[dict[str, Any]]:
        """
        일봉 60거래일 (KRX 정규장 기준): 다음 금융 finance.daum.net/api/quote/A{code}/days.
        네이버 일봉(fchart)·시세 API는 20:00 이후 대체거래소(NXT) 합산값으로 바뀌므로 쓰지 않는다.
        받지 못하면 예외를 발생시켜 실행을 중단한다. (NXT 값으로 대체하지 않음)
        """
        sym = f"A{code}"
        url = f"https://finance.daum.net/api/quote/{sym}/days"
        params = {"symbolCode": sym, "page": 1, "perPage": count, "pagination": "true"}
        full_url = f"{url}?{urllib.parse.urlencode(params)}"
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                req = urllib.request.Request(full_url, headers=self.daum_headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                return parse_daum_days(payload, code)
            except Exception as exc:
                last_exc = exc
                logger.warning("다음 일봉 요청 실패 (%s, 시도 %d/5): %s", code, attempt + 1, exc)
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"다음 금융(KRX 정규장) 일봉을 가져오지 못했습니다 ({code}): {last_exc}")

    def fetch_investor_supply_for_date(self, code: str, target_date_iso: str) -> tuple[int | None, int | None]:
        """외국인·기관 순매매: 날짜가 일봉 기준일과 같을 때만 당일 수급 인정, 다르면 미집계(None)."""
        data = self.get_json(
            f"https://m.stock.naver.com/api/stock/{code}/trend",
            {"pageSize": 5, "page": 1},
        )
        if not isinstance(data, list):
            return None, None
        target_biz = target_date_iso.replace("-", "")
        for row in data:
            if str(row.get("bizdate") or "").strip() == target_biz:
                f_raw = row.get("foreignerPureBuyQuant")
                o_raw = row.get("organPureBuyQuant")
                if f_raw is None or o_raw is None or str(f_raw).strip() == "" or str(o_raw).strip() == "":
                    return None, None
                return int(parse_number(f_raw)), int(parse_number(o_raw))
        return None, None

    def fetch_news_and_disclosures(self, code: str) -> list[dict[str, str]]:
        """4단계 종목별 뉴스 + 공시 (실제 받은 제목만 수집)."""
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
            {"pageSize": 10, "page": 1},
        )
        if isinstance(news_groups, list):
            added = 0
            for group in news_groups:
                for art in group.get("items") or []:
                    title = html.unescape(str(art.get("title") or "")).strip()
                    body = html.unescape(str(art.get("body") or "")).strip()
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
                        items.append(
                            {
                                "type": "뉴스",
                                "title": title,
                                "body": body,
                                "date": d_iso,
                                "url": url,
                            }
                        )
                        added += 1
                    if added >= 10:
                        break
                if added >= 10:
                    break
        return items


def reconcile_records_with_krx(client: "NaverFinanceClient", records: list[dict[str, Any]]) -> int:
    """
    기존 추천 기록의 가격 필드를 KRX 정규장 일봉으로 맞춘다. (값을 새로 지어내지 않고 일봉에서 계산한 값만 덮어씀)
      - 추천일 종가(rec_close), 등락률(change_pct), 거래대금(trading_value_eok), 거래량 배수(volume_ratio), 종가 위치(close_pos)
      - 다음 거래일 종가(next_close)·수익률·장중 고가 수익률·판정 (다음 거래일 일봉이 있을 때)
    일봉(최근 60거래일)에 추천일이 없는 오래된 기록은 건드리지 않고 경고만 남긴다.
    점수·수급·근거 문장은 바꾸지 않는다.
    """
    changed = 0
    cache: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        code = rec.get("code", "")
        rec_date = rec.get("rec_date", "")
        if not re.fullmatch(r"\d{6}", code) or not rec_date:
            continue
        if code not in cache:
            cache[code] = client.fetch_daily_ohlcv_krx(code, count=60)
        bars = cache[code]
        idx = next((i for i, b in enumerate(bars) if b["date"] == rec_date), None)
        if idx is None:
            logger.warning("KRX 일봉에 추천일 %s 이(가) 없어 기록을 보정하지 못했습니다: %s(%s)", rec_date, rec.get("name"), code)
            continue
        bar = bars[idx]
        prev_close = int(bar.get("prev_close") or 0) or (bars[idx - 1]["close"] if idx > 0 else 0)
        new: dict[str, Any] = {"rec_close": bar["close"]}
        if prev_close > 0:
            new["change_pct"] = round(((bar["close"] / prev_close) - 1.0) * 100.0, 2)
        new["trading_value_eok"] = round((bar["close"] * bar["volume"]) / 1e8)
        prior_vols = [b["volume"] for b in bars[max(0, idx - 20):idx]]
        if len(prior_vols) == 20:
            new["volume_ratio"] = round(bar["volume"] / max(sum(prior_vols) / 20.0, 1.0), 2)
        new["close_pos"] = int(round((0.5 if bar["high"] == bar["low"] else (bar["close"] - bar["low"]) / (bar["high"] - bar["low"])) * 100.0))
        nxt = next((b for b in bars if b["date"] > rec_date), None)
        if nxt:
            ev = evaluate_record_against_ohlcv(rec_date, bar["close"], bars)
            if ev:
                new.update(
                    next_date=ev["next_date"],
                    next_close=ev["next_close"],
                    return_pct=ev["return_pct"],
                    high_return_pct=ev["high_return_pct"],
                    result=ev["result"],
                )
        diffs = {k: (rec.get(k), v) for k, v in new.items() if rec.get(k) != v}
        if diffs:
            logger.info("KRX 정규장 기준으로 기록 보정: [%s] %s(%s) %s", rec_date, rec.get("name"), code, diffs)
            rec.update(new)
            changed += 1
    return changed


def evaluate_all_records(client: NaverFinanceClient, records: list[dict[str, Any]]) -> int:
    """추천 기록 중 판정 대기 건을 다음 거래일 종가로 자동 판정."""
    updated = 0
    cache: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        if rec.get("result") in ("상승", "하락", "보합") and rec.get("next_close"):
            continue
        code = rec.get("code", "")
        if not re.fullmatch(r"\d{6}", code):
            continue
        if code not in cache:
            cache[code] = client.fetch_daily_ohlcv_krx(code, count=60)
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
    evaluated = [r for r in records if r.get("result") in ("상승", "하락", "보합")]
    wins = [r for r in evaluated if r.get("result") == "상승"]
    losses = [r for r in evaluated if r.get("result") == "하락"]
    flats = [r for r in evaluated if r.get("result") == "보합"]
    pending = [r for r in records if r.get("result") not in ("상승", "하락", "보합")]
    returns = [float(r["return_pct"]) for r in evaluated if r.get("return_pct") is not None]

    win_rate = round((len(wins) / len(evaluated)) * 100.0, 1) if evaluated else 0.0
    avg_return = round(sum(returns) / len(returns), 2) if returns else 0.0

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
        "flat_count": len(flats),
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


def build_reason_from_fields(cand: dict[str, Any], verif: dict[str, Any]) -> str:
    """추천 근거 문장을 실제 필드 값에서만 자동 생성 (수동 작성 금지)."""
    f_net = cand.get("foreign_net")
    i_net = cand.get("inst_net")
    if (f_net or 0) > 0 and (i_net or 0) > 0:
        supply_txt = f"외국인({format_net_shares(f_net)})·기관({format_net_shares(i_net)}) 동반 순매수"
    elif (f_net or 0) > 0:
        supply_txt = f"외국인({format_net_shares(f_net)}) 순매수"
    elif (i_net or 0) > 0:
        supply_txt = f"기관({format_net_shares(i_net)}) 순매수"
    else:
        supply_txt = f"외국인 {format_net_shares(f_net)} · 기관 {format_net_shares(i_net)}"

    parts = [
        f"{cand['score']}/{cand['max_score']}점",
        supply_txt,
        f"거래대금 {cand['trading_value_eok']:,}억",
        f"거래량 {cand['volume_ratio']:.2f}배",
        f"종가위치 {cand['close_pos']}%",
    ]
    # 만점 미달(예: 5/6점) 시 어느 항목이 미달인지 명시
    breakdown = cand.get("score_breakdown") or {}
    missed = [
        f"{item.get('label', k)}({item.get('detail', '')})" if item.get("detail") else str(item.get("label", k))
        for k, item in breakdown.items()
        if item.get("passed") is False
    ]
    if missed:
        parts.append(f"미달 항목: {', '.join(missed)}")
    primary_caution = verif.get("primary_caution")
    if primary_caution:
        parts.append(f"주의({primary_caution['keyword']}): {primary_caution['title']}")
    related_keywords = verif.get("related_keywords") or []
    if related_keywords:
        parts.append(f"관련 키워드: {', '.join(related_keywords[:2])}")
    headlines = verif.get("headlines") or []
    if headlines and (not primary_caution or headlines[0]["title"] != primary_caution["title"]):
        parts.append(f"관련: {headlines[0]['title']}")
    return " · ".join(parts)


def run_screening(
    top_candidates: int = 10,
    max_recommendations: int = 3,
    min_rec_score: int = 4,
    sync_only: bool = False,
    preview_only: bool | None = None,
) -> dict[str, Any]:
    board_data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    records: list[dict[str, Any]] = board_data.get("records", [])

    # 기준 v4 메타데이터 동기화 (구 guideline 키 제거)
    board_data.pop("guideline_v3", None)
    board_data.pop("guideline_v2", None)
    board_data["meta"]["version"] = "기준 v4"
    board_data["guideline_v4"] = {
        "primary_filters": [
            "1단계: 코스피·코스닥 시가총액 5,000억 원 이상 보통주 (우선주·ETF·ETN·스팩/○호·리츠·인프라·거래정지·관리종목 제외)",
            "2단계 거래대금: 당일 종가 × 당일 거래량 ≥ 100억 원 (일봉 25거래일 미만·거래량 0 제외)",
            "2단계 당일 등락: 0% 초과, 10% 미만",
            "2단계 단기 과열: 5거래일 누적 상승률 25% 미만",
            "2단계 추세: 당일 종가 > 최근 20거래일 종가 평균",
        ],
        "scoring_criteria": [
            {"key": "aligned", "label": "정배열", "desc": "최근 5거래일 종가 평균 > 최근 20거래일 종가 평균"},
            {"key": "high_close", "label": "고가 부근 마감", "desc": "(종가 − 저가) ÷ (고가 − 저가) ≥ 0.7 (고가=저가 시 0.5)"},
            {"key": "volume_up", "label": "거래량 증가", "desc": "당일 거래량 ÷ 직전 20거래일 평균 거래량(당일 제외) ≥ 1.2배"},
            {"key": "foreign_buy", "label": "외국인 순매수", "desc": "당일 외국인 순매수량 > 0 (일봉 기준일 일치 시만 인정)"},
            {"key": "inst_buy", "label": "기관 순매수", "desc": "당일 기관 순매수량 > 0 (일봉 기준일 일치 시만 인정)"},
            {"key": "twin_buy", "label": "동반 순매수", "desc": "외국인·기관 모두 순매수 (미집계 시 수급 항목 제외, 3점 만점)"},
        ],
        "evaluation_rule": "추천일 종가와 다음 거래일 종가를 비교해 상승(>0%) / 하락(<0%) / 보합(=0%)을 판정합니다. 장중 고가는 참고 값으로만 기록하며, 적중률 = 상승 건수 ÷ 판정 완료 건수입니다.",
    }

    if sync_only:
        board_data["stats"] = recompute_stats(records)
        DATA_PATH.write_text(
            json.dumps(board_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        sync_embedded_html(board_data)
        return board_data

    now_kst = datetime.now(KST)
    is_preview = (not is_final_commit_session(now_kst)) if preview_only is None else preview_only
    session_label = determine_session_label(now_kst)
    client = NaverFinanceClient(max_workers=8)

    logger.info("=== 선정 기준 v4 스크리닝 시작 (%s / preview_only=%s) ===", session_label, is_preview)

    # 0. 지수 시세 조회 (실패 시 예외 발생하여 중단) & 이전 추천 자동 판정
    benchmarks = client.fetch_benchmarks()
    market_cap_limit, market_note = market_filter_max_recs(benchmarks, default_max=max_recommendations)
    reconcile_records_with_krx(client, records)
    evaluate_all_records(client, records)

    # 1단계: 대상 종목 전체 수집
    universe = client.fetch_universe(min_market_cap_eok=5000)

    # 2단계: 전체 대상 종목 일봉 60거래일 조회(동시 8개 제한) → 1차 필터 적용
    latest_bar_dates: list[str] = []

    def inspect_ohlcv(stock: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        # KRX 정규장 일봉 (받지 못하면 예외 -> 실행 중단, NXT 값으로 대체하지 않음)
        ohlcv = client.fetch_daily_ohlcv_krx(stock["code"], count=60)
        if ohlcv:
            latest_bar_dates.append(ohlcv[-1]["date"])
        passed, _ = passes_primary_filter_v4(ohlcv)
        if not passed:
            return None
        return stock, ohlcv

    passed_pairs: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    with ThreadPoolExecutor(max_workers=client.max_workers) as pool:
        futures = [pool.submit(inspect_ohlcv, s) for s in universe]
        for fut in as_completed(futures):
            res = fut.result()
            if res is not None:
                passed_pairs.append(res)

    # 기준일(전 종목 최신 일봉 날짜 중 최댓값)보다 오래된 일봉(당일 거래 없음)은 당일 정규장 데이터가 아니므로 제외
    if latest_bar_dates:
        reference_date = max(latest_bar_dates)
        stale = [st["code"] for st, ohlcv in passed_pairs if ohlcv[-1]["date"] != reference_date]
        if stale:
            logger.warning("기준일 %s 일봉이 없는 종목 %d개 제외: %s", reference_date, len(stale), ", ".join(stale))
            passed_pairs = [(st, ohlcv) for st, ohlcv in passed_pairs if ohlcv[-1]["date"] == reference_date]

    primary_passed_count = len(passed_pairs)
    latest_trade_date = (
        max(ohlcv[-1]["date"] for _, ohlcv in passed_pairs)
        if passed_pairs
        else now_kst.strftime("%Y-%m-%d")
    )
    logger.info("2단계 1차 필터 통과: %d종목 (기준일 %s)", primary_passed_count, latest_trade_date)

    # 3단계: 수급 조회(동시 8개 제한, 날짜 일치 시만 인정) + 6점(또는 3점) 채점
    def score_one(pair: tuple[dict[str, Any], list[dict[str, Any]]]) -> dict[str, Any]:
        stock, ohlcv = pair
        bar_date = ohlcv[-1]["date"]
        f_net, i_net = client.fetch_investor_supply_for_date(stock["code"], bar_date)
        score, max_score, breakdown, metrics = score_candidate_v4(ohlcv, f_net, i_net)
        return {
            "code": stock["code"],
            "name": stock["name"],
            "market": stock["market"],
            "market_kr": stock["market_kr"],
            "market_cap_eok": stock["market_cap_eok"],
            "score": score,
            "max_score": max_score,
            "price": metrics["price"],
            "change_pct": metrics["change_pct"],
            "ret_5d": metrics["ret_5d"],
            "trading_value_eok": metrics["trading_value_eok"],
            "volume_ratio": metrics["volume_ratio"],
            "close_pos": metrics["close_pos"],
            "foreign_net": metrics["foreign_net"],
            "inst_net": metrics["inst_net"],
            "score_breakdown": breakdown,
        }

    scored_candidates: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=client.max_workers) as pool:
        futures = [pool.submit(score_one, pair) for pair in passed_pairs]
        for fut in as_completed(futures):
            scored_candidates.append(fut.result())

    # 점수 내림차순 → 동점 시 거래대금 큰 순 → 상위 10개
    scored_candidates.sort(key=lambda c: (c["score"], c["trading_value_eok"]), reverse=True)
    top10 = scored_candidates[:top_candidates]
    supply_collected = any(c["max_score"] == 6 for c in top10)

    # 4단계: 18:20 최종 확정 실행(not is_preview & 수급 집계 완료)에서만 추천 확정 및 records 저장
    #        13:45·16:20 실행은 화면의 스크리너 후보(top10) 미리보기만 갱신하고 records는 건드리지 않음
    today_recs: list[dict[str, Any]] = []
    excluded_by_risk: list[dict[str, Any]] = []

    if (not is_preview) and supply_collected:
        if market_cap_limit == 0:
            for idx, cand in enumerate(top10[:max_recommendations], start=1):
                if cand["score"] >= min_rec_score:
                    excluded_by_risk.append(
                        {
                            "rank": idx,
                            "code": cand["code"],
                            "name": cand["name"],
                            "score": cand["score"],
                            "max_score": cand["max_score"],
                            "reason": market_note,
                        }
                    )
        else:
            verified_pool: list[tuple[int, dict[str, Any]]] = []
            for idx, cand in enumerate(top10, start=1):
                if cand["score"] < min_rec_score:
                    continue
                news_items = client.fetch_news_and_disclosures(cand["code"])
                verif = verify_news_and_disclosures_v4(
                    news_items, latest_trade_date, stock_name=cand["name"]
                )
                if verif["status"] == "REJECT":
                    pr = verif.get("primary_risk") or {}
                    kw = pr.get("keyword") or (verif["risk_flags"][0] if verif["risk_flags"] else "리스크")
                    doc_type = pr.get("type", "공시")
                    doc_date = pr.get("date", "")
                    doc_title = pr.get("title", "")
                    date_part = f" {doc_date}" if doc_date else ""
                    reason_txt = (
                        f"{kw} — [{doc_type}{date_part}] {doc_title}"
                        if doc_title
                        else f"리스크 제외 ({kw})"
                    )
                    excluded_by_risk.append(
                        {
                            "rank": idx,
                            "code": cand["code"],
                            "name": cand["name"],
                            "score": cand["score"],
                            "max_score": cand["max_score"],
                            "keyword": kw,
                            "title": doc_title,
                            "date": doc_date,
                            "reason": reason_txt,
                        }
                    )
                    continue
                cand_copy = dict(cand)
                cand_copy["verification"] = verif
                verified_pool.append((idx, cand_copy))

            # 점수 최우선 -> 동점 시 주의 없음(PASS) 우선 -> 관련 키워드 유무 -> 거래대금 큰 순
            verified_pool.sort(
                key=lambda item: (
                    item[1]["score"],
                    1 if item[1]["verification"]["status"] == "PASS" else 0,
                    1 if item[1]["verification"]["related_keywords"] else 0,
                    item[1]["trading_value_eok"],
                ),
                reverse=True,
            )

            chosen_codes: set[str] = set()
            for _, cand in verified_pool[:market_cap_limit]:
                chosen_codes.add(cand["code"])
                verif = cand["verification"]
                conf = evaluate_confidence_v4(
                    cand["score"],
                    cand["ret_5d"],
                    verif["status"],
                )
                rec_obj = {
                    "code": cand["code"],
                    "name": cand["name"],
                    "market": cand["market"],
                    "market_kr": cand["market_kr"],
                    "rec_date": latest_trade_date,
                    "rec_close": cand["price"],
                    "change_pct": cand["change_pct"],
                    "score": cand["score"],
                    "max_score": cand["max_score"],
                    "trading_value_eok": cand["trading_value_eok"],
                    "volume_ratio": cand["volume_ratio"],
                    "close_pos": cand["close_pos"],
                    "foreign_net": cand["foreign_net"],
                    "inst_net": cand["inst_net"],
                    "score_breakdown": cand["score_breakdown"],
                    "verification": verif,
                    "confidence": conf,
                    "reason": build_reason_from_fields(cand, verif),
                    "next_date": None,
                    "next_close": None,
                    "return_pct": None,
                    "high_return_pct": None,
                    "result": "대기",
                }
                today_recs.append(rec_obj)

            # 시장 필터 축소 등으로 상위 후보 중 빠진 종목이 있으면 제외 사유 기록
            if market_cap_limit < max_recommendations:
                for idx, cand in verified_pool[market_cap_limit:max_recommendations]:
                    excluded_by_risk.append(
                        {
                            "rank": idx,
                            "code": cand["code"],
                            "name": cand["name"],
                            "score": cand["score"],
                            "max_score": cand["max_score"],
                            "reason": market_note,
                        }
                    )

            # 오늘 날짜 기록을 새로 선별된 추천으로 교체 (과거 날짜 기록은 보존)
            records = [r for r in records if r.get("rec_date") != latest_trade_date]
            records = today_recs + records

    records.sort(key=lambda r: (r.get("rec_date", ""), r.get("score", 0)), reverse=True)

    board_data["meta"].update(
        {
            "as_of_kst": now_kst.strftime("%Y-%m-%d %H:%M"),
            "trade_date": latest_trade_date,
            "is_intraday": is_preview or (not supply_collected),
            "preview_only": is_preview,
            "supply_collected": supply_collected,
            "session_label": session_label,
            "market_filter_note": market_note,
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

    # 최종 검증 로그: 지수 및 대표 종목 종가 출력
    sample_check = ", ".join(f"{c['name']}({c['code']})={c['price']:,}원" for c in top10[:2])
    logger.info(
        "검증 로그 | KOSPI %.2f(%+.2f%%) · KOSDAQ %.2f(%+.2f%%) | 대표종목: %s",
        benchmarks["KOSPI"]["close"],
        benchmarks["KOSPI"]["change_pct"],
        benchmarks["KOSDAQ"]["close"],
        benchmarks["KOSDAQ"]["change_pct"],
        sample_check or "없음",
    )
    logger.info(
        "=== 완료: %s | 대상 %d -> 1차 %d -> 후보 %d | 오늘 추천 %d | 적중률 %.1f%% ===",
        latest_trade_date,
        len(universe),
        primary_passed_count,
        len(top10),
        len(today_recs),
        board_data["stats"]["win_rate"],
    )
    return board_data


def main() -> int:
    parser = argparse.ArgumentParser(description="익일 상승 종목 보드 (선정 기준 v4) 자동 스크리너")
    parser.add_argument("--top-candidates", type=int, default=10, help="상위 후보 수 (기본 10)")
    parser.add_argument("--max-recs", type=int, default=3, help="최대 추천 수 (기본 3)")
    parser.add_argument("--min-score", type=int, default=4, help="추천 최소 점수 (기본 4)")
    parser.add_argument("--sync-only", action="store_true", help="네트워크 없이 통계/HTML 동기화만 수행")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--preview-only",
        action="store_true",
        help="13:45·16:20용: 스크리너 후보 미리보기만 갱신하고 추천 기록(records)은 저장하지 않음",
    )
    mode_group.add_argument(
        "--commit-records",
        action="store_true",
        help="18:20 최종 확정용: 오늘 추천을 확정하고 추천 기록(records)에 저장",
    )
    args = parser.parse_args()

    preview_flag: bool | None = None
    if args.preview_only:
        preview_flag = True
    elif args.commit_records:
        preview_flag = False

    try:
        run_screening(
            top_candidates=args.top_candidates,
            max_recommendations=args.max_recs,
            min_rec_score=args.min_score,
            sync_only=args.sync_only,
            preview_only=preview_flag,
        )
        return 0
    except Exception as exc:
        logger.exception("스크리너 실행 실패: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
