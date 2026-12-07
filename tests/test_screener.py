import tempfile
import unittest
from pathlib import Path

from scripts import screener


class TestStockBoardScreenerV3(unittest.TestCase):
    def test_stage1_eligible_common_stock(self):
        mgmt = {"999990"}
        self.assertTrue(screener.is_eligible_common_stock("011200", "HMM", "stock", "TRADING", mgmt))
        self.assertTrue(screener.is_eligible_common_stock("047040", "대우건설", "stock", "TRADING", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("005935", "삼성전자우", "stock", "TRADING", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("069500", "KODEX 200", "etf", "TRADING", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("011200", "HMM", "stock", "SUSPENDED", mgmt))
        self.assertFalse(screener.is_eligible_common_stock("999990", "테스트기업", "stock", "TRADING", mgmt))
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

    def test_stage2_primary_filter_v3(self):
        bars = [
            {"date": f"2026-11-{i + 1:02d}", "open": 20000 + i * 100, "high": 20200 + i * 100, "low": 19900 + i * 100, "close": 20000 + i * 100, "volume": 1_000_000}
            for i in range(25)
        ]
        passed, meta = screener.passes_primary_filter_v3(bars)
        self.assertTrue(passed)
        self.assertLess(meta["ret_5d"], 25.0)

        self.assertFalse(screener.passes_primary_filter_v3(bars[:24])[0])
        zero_vol = [dict(b) for b in bars]
        zero_vol[-1]["volume"] = 0
        self.assertFalse(screener.passes_primary_filter_v3(zero_vol)[0])
        jump = [dict(b) for b in bars]
        jump[-1]["close"] = int(jump[-2]["close"] * 1.12)
        self.assertFalse(screener.passes_primary_filter_v3(jump)[0])
        hot5 = [dict(b) for b in bars]
        hot5[-6]["close"] = 17000
        self.assertFalse(screener.passes_primary_filter_v3(hot5)[0])

    def test_stage3_scoring_v3(self):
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
        score, max_score, _, _ = screener.score_candidate_v3(bars, foreign_net=100, inst_net=50)
        self.assertEqual(score, 6)
        self.assertEqual(max_score, 6)

        score3, max_score3, bd3, _ = screener.score_candidate_v3(bars, foreign_net=None, inst_net=None)
        self.assertEqual(score3, 3)
        self.assertEqual(max_score3, 3)
        self.assertIsNone(bd3["foreign_buy"]["passed"])

        flat_candle = [dict(b) for b in bars]
        flat_candle[-1]["high"] = flat_candle[-1]["low"] = flat_candle[-1]["close"]
        _, _, bd_flat, m_flat = screener.score_candidate_v3(flat_candle, foreign_net=None, inst_net=None)
        self.assertAlmostEqual(m_flat["close_pos_ratio"], 0.5)
        self.assertFalse(bd_flat["high_close"]["passed"])

    def test_stage4_market_filter_and_verdict(self):
        lim, _ = screener.market_filter_max_recs({"KOSPI": {"change_pct": -4.0}, "KOSDAQ": {"change_pct": -2.0}})
        self.assertEqual(lim, 0)

        ohlcv_flat = [
            {"date": "2026-12-01", "open": 10000, "high": 10500, "low": 9900, "close": 10000, "volume": 100000},
            {"date": "2026-12-02", "open": 10100, "high": 10600, "low": 9950, "close": 10000, "volume": 100000},
        ]
        ev_flat = screener.evaluate_record_against_ohlcv("2026-12-01", 10000, ohlcv_flat)
        self.assertEqual(ev_flat["result"], "보합")
        self.assertEqual(ev_flat["return_pct"], 0.0)

        ohlcv_down = [
            {"date": "2026-12-01", "open": 149000, "high": 153000, "low": 148200, "close": 151000, "volume": 932915},
            {"date": "2026-12-02", "open": 149200, "high": 151100, "low": 147200, "close": 149200, "volume": 676114},
        ]
        ev_down = screener.evaluate_record_against_ohlcv("2026-12-01", 151000, ohlcv_down)
        self.assertEqual(ev_down["result"], "하락")
        self.assertAlmostEqual(ev_down["return_pct"], -1.19, places=2)

    def test_reason_auto_generated_with_missed_criterion(self):
        cand = {
            "score": 5,
            "max_score": 6,
            "foreign_net": 24363,
            "inst_net": 13148,
            "trading_value_eok": 469,
            "volume_ratio": 1.10,
            "close_pos": 76,
            "score_breakdown": {
                "aligned": {"label": "정배열", "passed": True, "detail": "5일선 > 20일선"},
                "high_close": {"label": "고가 부근 마감", "passed": True, "detail": "종가 위치 0.76"},
                "volume_up": {"label": "거래량 증가", "passed": False, "detail": "직전 20일 평균 대비 1.10배 (기준 1.2배↑)"},
                "foreign_buy": {"label": "외국인 순매수", "passed": True, "detail": "+2.4만주"},
                "inst_buy": {"label": "기관 순매수", "passed": True, "detail": "+1.3만주"},
                "twin_buy": {"label": "동반 순매수", "passed": True, "detail": "동반 순매수"},
            },
        }
        verif = {
            "related_keywords": ["수주"],
            "headlines": [{"type": "뉴스", "title": "실제 수집 헤드라인"}],
        }
        reason = screener.build_reason_from_fields(cand, verif)
        self.assertIn("5/6점", reason)
        self.assertIn("거래량 1.10배", reason)
        self.assertIn("미달 항목: 거래량 증가(직전 20일 평균 대비 1.10배 (기준 1.2배↑))", reason)
        self.assertIn("관련 키워드: 수주", reason)

    def test_risk_relief_and_caution_and_confidence(self):
        relief_items = [
            {"type": "공시", "title": "대한광통신(주) 투자경고종목 지정해제", "date": "2026-12-07"},
            {"type": "공시", "title": "테스트(주) 매매거래정지 해제 안내", "date": "2026-12-07"},
        ]
        self.assertEqual(screener.verify_news_and_disclosures_v3(relief_items, "2026-12-07")["status"], "PASS")

        overhang = [{"type": "공시", "title": "최대주주 보호예수 해제 예정", "date": "2026-12-07"}]
        v_over = screener.verify_news_and_disclosures_v3(overhang, "2026-12-07")
        self.assertEqual(v_over["status"], "REJECT")
        self.assertEqual(v_over["primary_risk"]["keyword"], "보호예수 해제")

        stop_items = [
            {"type": "공시", "title": "대한광통신(주) 매매거래정지 예고", "date": "2026-12-07"},
            {"type": "공시", "title": "대한광통신(주) 투자경고종목지정", "date": "2026-11-24"},
        ]
        v_stop = screener.verify_news_and_disclosures_v3(stop_items, "2026-12-07")
        self.assertEqual(v_stop["status"], "REJECT")
        self.assertEqual(v_stop["risk_flags"], ["매매거래정지"])

        posco_items = [
            {"type": "공시", "title": "(주)포스코디엑스 주식선물ㆍ주식옵션 2단계 가격제한폭 확대요건 도달(상승)", "date": "2026-11-24"},
        ]
        v_posco = screener.verify_news_and_disclosures_v3(posco_items, "2026-12-07")
        self.assertEqual(v_posco["status"], "CAUTION")
        self.assertEqual(v_posco["related_keywords"], [])

        neg_items = [
            {"type": "뉴스", "title": "내년 컨테이너 운임 30% 하락 전망…HMM, 벌크 키운다", "body": "HMM", "date": "2026-12-07"},
        ]
        v_neg = screener.verify_news_and_disclosures_v3(neg_items, "2026-12-07", stock_name="HMM")
        self.assertEqual(v_neg["status"], "CAUTION")
        self.assertEqual(v_neg["related_keywords"], [])

        neutral_items = [
            {"type": "공시", "title": "에이치디한국조선해양(주) 영업(잠정)실적(공정공시)", "date": "2026-12-01"},
        ]
        v_neu = screener.verify_news_and_disclosures_v3(neutral_items, "2026-12-07", stock_name="HD한국조선해양")
        self.assertEqual(v_neu["status"], "PASS")
        self.assertEqual(v_neu["related_keywords"], ["실적 공시"])

        self.assertEqual(screener.evaluate_confidence_v3(6, 8.0, "PASS"), "상")
        self.assertEqual(screener.evaluate_confidence_v3(6, 8.0, "CAUTION"), "중")
        self.assertEqual(screener.evaluate_confidence_v3(5, 5.0, "PASS"), "중")
        self.assertEqual(screener.evaluate_confidence_v3(4, 5.0, "PASS"), "하")

    def test_unrelated_news_filtered_by_stock_name(self):
        items = [
            {"type": "뉴스", "title": "\"웃돈 주고 지분 100% 사야 한다니…누가 M&A 하겠나\"", "body": "상법 개정안 일반 기사", "date": "2026-12-07", "url": "https://example.com/1"},
            {"type": "뉴스", "title": "HMM, 美 터미널 투자 확대…하역 능력 50% 키운다", "body": "HMM이 미국 서안 터미널 투자를 확대한다", "date": "2026-12-05", "url": "https://example.com/2"},
        ]
        verif = screener.verify_news_and_disclosures_v3(items, "2026-12-07", stock_name="HMM")
        self.assertEqual(len(verif["headlines"]), 1)
        self.assertIn("HMM", verif["headlines"][0]["title"])
        self.assertIn("투자 확대", verif["related_keywords"])

    def test_session_commit_policy(self):
        from datetime import datetime
        # 13:45, 16:20은 미리보기 전용 (records 미저장)
        self.assertFalse(screener.is_final_commit_session(datetime(2026, 12, 7, 13, 45, tzinfo=screener.KST)))
        self.assertFalse(screener.is_final_commit_session(datetime(2026, 12, 7, 16, 20, tzinfo=screener.KST)))
        # 18:20 이후 최종 실행만 records 저장
        self.assertTrue(screener.is_final_commit_session(datetime(2026, 12, 7, 18, 20, tzinfo=screener.KST)))

    def test_sync_embedded_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "index.html"
            f.write_text(f"{screener.EMBED_START}<script></script>{screener.EMBED_END}", encoding="utf-8")
            self.assertTrue(screener.sync_embedded_html({"meta": {"title": "익일 상승 종목 보드"}}, html_path=f))


if __name__ == "__main__":
    unittest.main()
