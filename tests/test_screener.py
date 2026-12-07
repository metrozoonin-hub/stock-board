import tempfile
import unittest
from pathlib import Path

from scripts import screener


class TestStockBoardScreenerV4(unittest.TestCase):
    def test_is_common_stock(self):
        self.assertTrue(screener.is_common_stock("105560", "KB금융"))
        self.assertTrue(screener.is_common_stock("011200", "HMM"))
        self.assertTrue(screener.is_common_stock("047040", "대우건설"))
        self.assertFalse(screener.is_common_stock("005935", "삼성전자우"))
        self.assertFalse(screener.is_common_stock("00088K", "한화3우B"))
        self.assertFalse(screener.is_common_stock("069500", "KODEX 200"))
        self.assertFalse(screener.is_common_stock("395400", "SK리츠"))
        self.assertFalse(screener.is_common_stock("450050", "미래에셋비전스팩3호"))

    def test_primary_filter_v4(self):
        stock = {
            "code": "011200",
            "name": "HMM",
            "market_cap_eok": 232500,
            "price": 24650,
            "volume": 3_880_000,
            "change_pct": 5.57,
        }
        ohlcv = [
            {"date": f"2026-11-{i + 1:02d}", "open": 22000 + i * 100, "high": 22300 + i * 100, "low": 21800 + i * 100, "close": 22100 + i * 100, "volume": 1_000_000}
            for i in range(25)
        ]
        passed, meta = screener.passes_full_primary_filter(stock, ohlcv)
        self.assertTrue(passed)
        self.assertLessEqual(meta["ret_5d"], 20.0)

        # 당일 10% 이상 상승 제외
        self.assertFalse(screener.passes_quick_filter(dict(stock, change_pct=10.5)))
        # 시총 5천억 미만 제외
        self.assertFalse(screener.passes_quick_filter(dict(stock, market_cap_eok=4500)))
        # 거래대금 100억 미만 제외
        self.assertFalse(screener.passes_quick_filter(dict(stock, volume=100_000)))

    def test_six_point_scoring_v4(self):
        ohlcv = []
        for i in range(25):
            c = 22000 + i * 100
            ohlcv.append(
                {
                    "date": f"2026-11-{i + 1:02d}",
                    "open": c - 300,
                    "high": c + 50,
                    "low": c - 500,
                    "close": c,
                    "volume": 1_000_000 if i < 24 else 2_500_000,
                    "change_pct": 4.2,
                }
            )
        # 정배열 + 고가 마감 + 거래량 증가 + 외국인 + 기관 + 동반 순매수 = 6점
        score, breakdown, _ = screener.score_candidate_v4(ohlcv, foreign_net=100000, inst_net=50000)
        self.assertEqual(score, 6)
        self.assertTrue(all(v["passed"] for v in breakdown.values()))

        # 장중 수급 미집계(None)일 때는 3점
        score_intraday, _, _ = screener.score_candidate_v4(ohlcv, foreign_net=None, inst_net=None)
        self.assertEqual(score_intraday, 3)

    def test_news_and_disclosure_verification(self):
        risk = [{"type": "공시", "title": "주요사항보고서(유상증자 결정)", "date": "2026-12-07", "url": "https://example.com"}]
        self.assertEqual(screener.verify_news_and_disclosures("000000", risk, "2026-12-07")["status"], "REJECT")

        good = [{"type": "공시", "title": "단일판매·공급계약체결(대형 수주)", "date": "2026-12-07", "url": "https://example.com"}]
        res = screener.verify_news_and_disclosures("009540", good, "2026-12-07")
        self.assertEqual(res["status"], "PASS")
        self.assertIn("대형 수주", res["catalysts"])

    def test_previous_record_evaluation(self):
        # 삼성생명: 12/01 276,500 -> 12/02 277,000 (+0.18%, 상승)
        ohlcv_up = [
            {"date": "2026-12-01", "open": 263500, "high": 278000, "low": 263500, "close": 276500, "volume": 332844},
            {"date": "2026-12-02", "open": 277500, "high": 286500, "low": 275000, "close": 277000, "volume": 347380},
        ]
        ev_up = screener.evaluate_record_against_ohlcv("2026-12-01", 276500, ohlcv_up)
        self.assertEqual(ev_up["result"], "상승")
        self.assertAlmostEqual(ev_up["return_pct"], 0.18, places=2)

        # KB금융: 12/01 151,000 -> 12/02 149,200 (-1.19%, 하락)
        ohlcv_down = [
            {"date": "2026-12-01", "open": 149000, "high": 153000, "low": 148200, "close": 151000, "volume": 932915},
            {"date": "2026-12-02", "open": 149200, "high": 151100, "low": 147200, "close": 149200, "volume": 676114},
        ]
        ev_down = screener.evaluate_record_against_ohlcv("2026-12-01", 151000, ohlcv_down)
        self.assertEqual(ev_down["result"], "하락")
        self.assertAlmostEqual(ev_down["return_pct"], -1.19, places=2)

    def test_sync_embedded_html(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "index.html"
            f.write_text(f"{screener.EMBED_START}<script></script>{screener.EMBED_END}", encoding="utf-8")
            self.assertTrue(screener.sync_embedded_html({"meta": {"title": "익일 상승 종목 보드"}}, html_path=f))
            self.assertIn("익일 상승 종목 보드", f.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
