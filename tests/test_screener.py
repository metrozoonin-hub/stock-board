import json
import tempfile
import unittest
from pathlib import Path

from scripts import screener


class TestStockBoardScreenerV4(unittest.TestCase):
    def test_is_common_stock(self):
        # 정상 보통주
        self.assertTrue(screener.is_common_stock("105560", "KB금융"))
        self.assertTrue(screener.is_common_stock("009540", "HD한국조선해양"))
        self.assertTrue(screener.is_common_stock("047040", "대우건설"))
        # 우선주 / ETF / 스팩 / 리츠 제외
        self.assertFalse(screener.is_common_stock("005935", "삼성전자우"))
        self.assertFalse(screener.is_common_stock("00088K", "한화3우B"))
        self.assertFalse(screener.is_common_stock("069500", "KODEX 200"))
        self.assertFalse(screener.is_common_stock("395400", "SK리츠"))
        self.assertFalse(screener.is_common_stock("450050", "미래에셋비전스팩3호"))

    def test_primary_filter(self):
        valid = {
            "code": "011200",
            "name": "HMM",
            "market_cap_eok": 176400,
            "price": 19850,
            "volume": 6_000_000,
            "change_pct": 3.93,
        }
        self.assertTrue(screener.passes_primary_filter(valid))

        # 시총 5천억 미만 제외
        small_cap = dict(valid, market_cap_eok=4999)
        self.assertFalse(screener.passes_primary_filter(small_cap))

        # 과열 급등(+18% 초과) 제외
        overheated = dict(valid, change_pct=21.5)
        self.assertFalse(screener.passes_primary_filter(overheated))

        # 거래대금 100억 미만 제외
        low_liq = dict(valid, volume=100_000)
        self.assertFalse(screener.passes_primary_filter(low_liq))

    def test_six_point_scoring(self):
        stock = {
            "code": "009540",
            "name": "HD한국조선해양",
            "market": "KOSPI",
            "change_pct": 4.61,
            "roe": 12.5,
            "per": 15.0,
        }
        ohlcv = []
        base_price = 195000
        for i in range(25):
            c = base_price + i * 800
            ohlcv.append(
                {
                    "date": f"2026-11-{i + 1:02d}",
                    "open": c - 1500,
                    "high": c + 500,
                    "low": c - 2500,
                    "close": c,
                    "volume": 300_000 if i < 24 else 700_000,
                }
            )
        supply = [
            {"date": "2026-11-25", "inst_net": 95000, "foreign_net": 140000},
            {"date": "2026-11-24", "inst_net": 20000, "foreign_net": 50000},
        ]
        score, breakdown, metrics = screener.score_candidate(stock, ohlcv, supply, benchmark_change_pct=0.68)
        self.assertEqual(score, 6)
        self.assertTrue(all(v["passed"] for v in breakdown.values()))
        self.assertGreater(metrics["volume_ratio"], 2.0)

    def test_news_and_disclosure_verification(self):
        risk_items = [
            {"type": "공시", "title": "주요사항보고서(유상증자 결정)", "date": "2026-12-07", "url": "https://example.com"}
        ]
        v_reject = screener.verify_news_and_disclosures("000000", risk_items, "2026-12-07")
        self.assertEqual(v_reject["status"], "REJECT")
        self.assertIn("유상증자", v_reject["risk_flags"])

        good_items = [
            {"type": "공시", "title": "단일판매·공급계약체결(대형 수주)", "date": "2026-12-07", "url": "https://example.com"},
            {"type": "뉴스", "title": "밸류업 자사주 소각 기대감 확대", "date": "2026-12-06", "url": "https://example.com"},
        ]
        v_pass = screener.verify_news_and_disclosures("009540", good_items, "2026-12-07")
        self.assertEqual(v_pass["status"], "PASS")
        self.assertIn("대형 수주", v_pass["catalysts"])

    def test_previous_pick_evaluation(self):
        # 익일 종가 상승 -> SUCCESS
        ohlcv = [
            {"date": "2026-12-01", "open": 265000, "high": 276000, "low": 264000, "close": 274500, "volume": 500000},
            {"date": "2026-12-02", "open": 275000, "high": 282000, "low": 273000, "close": 280000, "volume": 600000},
        ]
        ev = screener.evaluate_pick_against_ohlcv("2026-12-01", 274500, ohlcv)
        self.assertIsNotNone(ev)
        self.assertEqual(ev["status"], "SUCCESS")
        self.assertEqual(ev["eval_date"], "2026-12-02")
        self.assertAlmostEqual(ev["close_return_pct"], 2.00, places=2)

        # 익일 종가 하락(장중 고가가 일시 상승했더라도) -> FAIL
        ohlcv_down = [
            {"date": "2026-12-01", "open": 146000, "high": 151000, "low": 145500, "close": 150100, "volume": 1000000},
            {"date": "2026-12-02", "open": 150500, "high": 153000, "low": 147800, "close": 148300, "volume": 1100000},
        ]
        ev_fail = screener.evaluate_pick_against_ohlcv("2026-12-01", 150100, ohlcv_down)
        self.assertIsNotNone(ev_fail)
        self.assertEqual(ev_fail["status"], "FAIL")
        self.assertLess(ev_fail["close_return_pct"], 0)

        # 익일 데이터 없는 경우 None 반환
        ev_pending = screener.evaluate_pick_against_ohlcv("2026-12-02", 280000, ohlcv)
        self.assertIsNone(ev_pending)

    def test_sync_embedded_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            html_file = Path(tmp) / "index.html"
            html_file.write_text(
                f"<html><body>{screener.EMBED_START}\n<script></script>\n{screener.EMBED_END}</body></html>",
                encoding="utf-8",
            )
            payload = {"meta": {"version": "v4.0"}, "history": []}
            ok = screener.sync_embedded_html(payload, html_path=html_file)
            self.assertTrue(ok)
            content = html_file.read_text(encoding="utf-8")
            self.assertIn('"version": "v4.0"', content)


if __name__ == "__main__":
    unittest.main()
