import tempfile
import unittest
from pathlib import Path

from scripts import screener


class TestStockBoardScreenerV2(unittest.TestCase):
    def test_stage1_eligible_common_stock(self):
        mgmt = {"999990"}
        self.assertTrue(screener.is_eligible_common_stock("011200", "HMM", "stock", "TRADING", mgmt))
        self.assertTrue(screener.is_eligible_common_stock("047040", "대우건설", "stock", "TRADING", mgmt))
        # 우선주 (끝자리 != 0)
        self.assertFalse(screener.is_eligible_common_stock("005935", "삼성전자우", "stock", "TRADING", mgmt))
        # ETF / ETN (stockEndType != stock)
        self.assertFalse(screener.is_eligible_common_stock("069500", "KODEX 200", "etf", "TRADING", mgmt))
        # 거래정지 (tradeStopType != TRADING)
        self.assertFalse(screener.is_eligible_common_stock("011200", "HMM", "stock", "SUSPENDED", mgmt))
        # 관리종목
        self.assertFalse(screener.is_eligible_common_stock("999990", "테스트기업", "stock", "TRADING", mgmt))
        # 스팩 ("스팩", "○호") / 리츠 / 인프라
        self.assertFalse(screener.is_eligible_common_stock("450050", "미래에셋비전스팩3호", "stock", "TRADING", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("450060", "유진기업인수10호", "stock", "TRADING", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("395400", "SK리츠", "stock", "TRADING", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("088980", "맥쿼리인프라", "stock", "TRADING", mgmt))

    def test_fchart_xml_parsing(self):
        sample = (
            '<?xml version="1.0" encoding="EUC-KR"?>'
            '<protocol><chartdata symbol="005930">'
            '<item data="20261204|207500|210500|188400|190900|26210588"/>'
            '<item data="20261207|193000|193700|183100|186100|15615814"/>'
            "</chartdata></protocol>"
        ).encode("euc-kr")
        bars = screener.parse_fchart_xml(sample)
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[-1]["date"], "2026-12-07")
        self.assertEqual(bars[-1]["close"], 186100)

    def test_stage2_primary_filter_v2(self):
        # 정상 25거래일 상승 추세
        bars = [
            {"date": f"2026-11-{i + 1:02d}", "open": 20000 + i * 100, "high": 20200 + i * 100, "low": 19900 + i * 100, "close": 20000 + i * 100, "volume": 1_000_000}
            for i in range(25)
        ]
        passed, meta = screener.passes_primary_filter_v2(bars)
        self.assertTrue(passed)
        self.assertLess(meta["ret_5d"], 25.0)

        # 25거래일 미만 제외
        self.assertFalse(screener.passes_primary_filter_v2(bars[:24])[0])
        # 거래량 0 제외
        zero_vol = [dict(b) for b in bars]
        zero_vol[-1]["volume"] = 0
        self.assertFalse(screener.passes_primary_filter_v2(zero_vol)[0])
        # 당일 10% 이상 제외
        jump = [dict(b) for b in bars]
        jump[-1]["close"] = int(jump[-2]["close"] * 1.12)
        self.assertFalse(screener.passes_primary_filter_v2(jump)[0])
        # 5일 누적 25% 이상 제외
        hot5 = [dict(b) for b in bars]
        hot5[-6]["close"] = 17000
        self.assertFalse(screener.passes_primary_filter_v2(hot5)[0])

    def test_stage3_scoring_v2(self):
        bars = []
        for i in range(25):
            c = 20000 + i * 100
            bars.append(
                {
                    "date": f"2026-11-{i + 1:02d}",
                    "open": c - 200,
                    "high": c + 50,
                    "low": c - 400,
                    "close": c,
                    "volume": 1_000_000 if i < 24 else 1_500_000,
                }
            )
        # 수급 확정: 6점 만점
        score, max_score, _, _ = screener.score_candidate_v2(bars, foreign_net=100, inst_net=50)
        self.assertEqual(score, 6)
        self.assertEqual(max_score, 6)

        # 수급 미집계: 3점 만점
        score3, max_score3, bd3, _ = screener.score_candidate_v2(bars, foreign_net=None, inst_net=None)
        self.assertEqual(score3, 3)
        self.assertEqual(max_score3, 3)
        self.assertIsNone(bd3["foreign_buy"]["passed"])

        # 고가 == 저가이면 종가 위치 0.5 (기준 0.7 미달)
        flat_candle = [dict(b) for b in bars]
        flat_candle[-1]["high"] = flat_candle[-1]["low"] = flat_candle[-1]["close"]
        _, _, bd_flat, m_flat = screener.score_candidate_v2(flat_candle, foreign_net=None, inst_net=None)
        self.assertAlmostEqual(m_flat["close_pos_ratio"], 0.5)
        self.assertFalse(bd_flat["high_close"]["passed"])

    def test_stage4_market_filter_and_verdict(self):
        lim, _ = screener.market_filter_max_recs({"KOSPI": {"change_pct": -4.0}, "KOSDAQ": {"change_pct": -2.0}})
        self.assertEqual(lim, 0)

        # 상승 / 하락 / 보합 3-way 판정
        ohlcv_flat = [
            {"date": "2026-12-01", "open": 10000, "high": 10500, "low": 9900, "close": 10000, "volume": 100000},
            {"date": "2026-12-02", "open": 10100, "high": 10600, "low": 9950, "close": 10000, "volume": 100000},
        ]
        ev_flat = screener.evaluate_record_against_ohlcv("2026-12-01", 10000, ohlcv_flat)
        self.assertEqual(ev_flat["result"], "보합")
        self.assertEqual(ev_flat["return_pct"], 0.0)

        # KB금융 하락 판정
        ohlcv_down = [
            {"date": "2026-12-01", "open": 149000, "high": 153000, "low": 148200, "close": 151000, "volume": 932915},
            {"date": "2026-12-02", "open": 149200, "high": 151100, "low": 147200, "close": 149200, "volume": 676114},
        ]
        ev_down = screener.evaluate_record_against_ohlcv("2026-12-01", 151000, ohlcv_down)
        self.assertEqual(ev_down["result"], "하락")
        self.assertAlmostEqual(ev_down["return_pct"], -1.19, places=2)

    def test_reason_auto_generated_from_fields(self):
        cand = {
            "score": 6,
            "max_score": 6,
            "foreign_net": 1278148,
            "inst_net": 206608,
            "trading_value_eok": 557,
            "volume_ratio": 1.92,
            "close_pos": 96,
        }
        verif = {
            "related_keywords": ["터미널"],
            "headlines": [{"type": "뉴스", "title": "실제 수집 헤드라인"}],
        }
        reason = screener.build_reason_from_fields(cand, verif)
        self.assertIn("6/6점", reason)
        self.assertIn("거래량 1.92배", reason)
        self.assertIn("종가위치 96%", reason)
        self.assertIn("거래대금 557억", reason)
        self.assertIn("관련 키워드: 터미널", reason)
        self.assertIn("실제 수집 헤드라인", reason)

    def test_risk_relief_and_caution_and_confidence(self):
        # 1) 투자경고 해제 / 거래정지 해제는 악재로 잡지 않음
        relief_items = [
            {"type": "공시", "title": "대한광통신(주) 투자경고종목 지정해제", "date": "2026-12-07"},
            {"type": "공시", "title": "테스트(주) 매매거래정지 해제 안내", "date": "2026-12-07"},
        ]
        v_relief = screener.verify_news_and_disclosures_v2(relief_items, "2026-12-07")
        self.assertEqual(v_relief["status"], "PASS")

        # 2) 보호예수 해제는 오버행 리스크이므로 여전히 REJECT
        overhang = [{"type": "공시", "title": "최대주주 보호예수 해제 예정", "date": "2026-12-07"}]
        v_over = screener.verify_news_and_disclosures_v2(overhang, "2026-12-07")
        self.assertEqual(v_over["status"], "REJECT")
        self.assertEqual(v_over["primary_risk"]["keyword"], "보호예수 해제")

        # 3) 실제 매매거래정지 예고는 단일 키워드 + 제목으로 REJECT
        stop_items = [
            {"type": "공시", "title": "대한광통신(주) 매매거래정지 예고", "date": "2026-12-07"},
            {"type": "공시", "title": "대한광통신(주) 투자경고종목지정", "date": "2026-11-24"},
        ]
        v_stop = screener.verify_news_and_disclosures_v2(stop_items, "2026-12-07")
        self.assertEqual(v_stop["status"], "REJECT")
        self.assertEqual(v_stop["risk_flags"], ["매매거래정지"])
        self.assertEqual(v_stop["primary_risk"]["title"], "대한광통신(주) 매매거래정지 예고")

        # 4) 가격제한폭 확대요건은 호재가 아니라 시장 조치 주의(CAUTION)
        posco_items = [
            {"type": "공시", "title": "(주)포스코디엑스 주식선물ㆍ주식옵션 2단계 가격제한폭 확대요건 도달(상승)", "date": "2026-11-24"},
        ]
        v_posco = screener.verify_news_and_disclosures_v2(posco_items, "2026-12-07")
        self.assertEqual(v_posco["status"], "CAUTION")
        self.assertEqual(v_posco["related_keywords"], [])
        self.assertEqual(v_posco["primary_caution"]["keyword"], "가격제한폭 확대요건")

        # 5) 제목에 부정 표현("하락" 등)이 있으면 호재 태그 금지 + 주의(CAUTION) 분류
        neg_items = [
            {"type": "뉴스", "title": "내년 컨테이너 운임 30% 하락 전망…HMM, 벌크 키운다", "body": "HMM", "date": "2026-12-07"},
        ]
        v_neg = screener.verify_news_and_disclosures_v2(neg_items, "2026-12-07", stock_name="HMM")
        self.assertEqual(v_neg["status"], "CAUTION")
        self.assertEqual(v_neg["related_keywords"], [])

        # 6) 방향을 알 수 없는 잠정 실적 공시는 중립("실적 공시") 표시
        neutral_items = [
            {"type": "공시", "title": "에이치디한국조선해양(주) 영업(잠정)실적(공정공시)", "date": "2026-12-01"},
        ]
        v_neu = screener.verify_news_and_disclosures_v2(neutral_items, "2026-12-07", stock_name="HD한국조선해양")
        self.assertEqual(v_neu["status"], "PASS")
        self.assertEqual(v_neu["related_keywords"], ["실적 공시"])

        # 7) 확신도: 6점+PASS=상, 6점+CAUTION=중, 5점+PASS=중, 4점=하 (관련 키워드 미사용)
        self.assertEqual(screener.evaluate_confidence_v2(6, 8.0, "PASS"), "상")
        self.assertEqual(screener.evaluate_confidence_v2(6, 8.0, "CAUTION"), "중")
        self.assertEqual(screener.evaluate_confidence_v2(5, 5.0, "PASS"), "중")
        self.assertEqual(screener.evaluate_confidence_v2(4, 5.0, "PASS"), "하")

    def test_unrelated_news_filtered_by_stock_name(self):
        items = [
            {
                "type": "뉴스",
                "title": "\"웃돈 주고 지분 100% 사야 한다니…누가 M&A 하겠나\"",
                "body": "상법 개정안과 의무공개매수 제도 관련 일반 기사",
                "date": "2026-12-07",
                "url": "https://example.com/1",
            },
            {
                "type": "뉴스",
                "title": "HMM, 美 터미널 투자 확대…하역 능력 50% 키운다",
                "body": "HMM이 미국 서안 터미널 투자를 확대한다",
                "date": "2026-12-05",
                "url": "https://example.com/2",
            },
        ]
        verif = screener.verify_news_and_disclosures_v2(items, "2026-12-07", stock_name="HMM")
        self.assertEqual(len(verif["headlines"]), 1)
        self.assertIn("HMM", verif["headlines"][0]["title"])
        self.assertIn("투자 확대", verif["related_keywords"])

    def test_sync_embedded_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "index.html"
            f.write_text(f"{screener.EMBED_START}<script></script>{screener.EMBED_END}", encoding="utf-8")
            self.assertTrue(screener.sync_embedded_html({"meta": {"title": "익일 상승 종목 보드"}}, html_path=f))


if __name__ == "__main__":
    unittest.main()
