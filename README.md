# 익일 상승 종목 보드 (기준 v4)

국내 주식 익일 상승 후보를 KRX 정규장 시세(다음 금융)와 네이버 증권 데이터로 자동 스크리닝·판정하고, 단일 HTML 대시보드로 GitHub Pages에 자동 배포하는 저장소입니다.

- **대시보드 주소**: https://metrozoonin-hub.github.io/stock-board/
- **선정 기준 원본 (유일한 기준서)**: [CRITERIA.md](./CRITERIA.md)
- **작업 규칙 (에이전트 지침)**: [AGENTS.md](./AGENTS.md)

## 자동 갱신 스케줄 (GitHub Actions)

평일(월~금) KST 기준 하루 3회 자동 실행 후 GitHub Pages로 배포됩니다. 필요 시 Actions 탭의 **Run workflow** 버튼으로 즉시 갱신할 수 있습니다.

| 실행 시각 (KST) | Cron (UTC) | 역할 |
| --- | --- | --- |
| **13:45** | `45 4 * * 1-5` | 장중 1차 후보 미리보기 (`records` 미저장) |
| **16:20** | `20 7 * * 1-5` | 장마감 잠정 후보 미리보기 (`records` 미저장) |
| **18:20** | `20 9 * * 1-5` | 종가·수급 최종 확정 및 추천 기록(`records`) 저장 |

## 로컬 실행

```bash
# 전체 스크리닝 실행 (Python 3 표준 라이브러리 사용)
python3 scripts/screener.py

# 기존 JSON 기준 통계 재계산 및 index.html 내장 데이터 동기화
python3 scripts/screener.py --sync-only

# 단위 테스트
python3 -m unittest discover -s tests -v
```
