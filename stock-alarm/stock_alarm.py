# -*- coding: utf-8 -*-
"""
박스권 + 기관 순매수금액 증가 종목 텔레그램 알림 (GitHub Actions용)
데이터 출처 : 저녁 main은 한국거래소 KRX 정보데이터시스템 (pykrx, KRX 회원 ID/PW 필요)
              장중 intraday는 네이버 시세 조회를 사용
  - 종목 목록 : 시장별 시가총액 상위 400 + 전체 우선주 추가 (ETF/ETN/레버리지/인버스/스팩/리츠 제외)
  - 종가/거래량/전체 거래대금/기관 순매수량/기관 순매수 거래대금
  - 저녁 조건①②③은 KRX 실제 기관 순매수 거래대금, 유동성 필터는 전체 거래대금으로 판정
알림 : 조건 ①·②·③ 표 블록별로 묶어서 텔레그램 이미지 전송 (기관 순매수 큰 순, 실패 시 글자 메시지로 대체)
저녁 : 한국시간 18:40 GitHub 예약 실행 → KRX 조회 → 검색 완료 즉시 전송 (대기 없음)
추가 정보 : 박스 안 위치 / 급증일 가격 방향 / 60일선 방향 / 눌림목 후보·반등 시도
성과 기록 : history/alerts.csv 에 알림 종목을 저장하고 5·10·20일 뒤 수익률을 자동 계산
자료 신선도 : 매 실행마다 기준일/지연 여부를 history/freshness.csv 에 기록하고, 하루 이상 늦으면 알림에 경고 표시
장중 점검 : MODE=intraday (11:30) - 전날 최종 정상 검색 후보의 현재가·박스 상태·거래대금 속도 (전체 후보 표 이미지 여러 장)
도착 점검 : MODE=probe - 네이버/KRX 에 당일 기관 수급이 도착했는지 확인 (수동 실행용, 1분 내외)
별도 알림 : 「기관 5일 순매수 금액 TOP 40」 (1~20위, 21~40위 표 이미지 2장) - 위 조건과 무관한 현황판
"""
import os
import re
import time
import html as htmllib
import datetime as dt
from zoneinfo import ZoneInfo

import requests
import numpy as np
import pandas as pd

# =====================================================================
# 설정 (필요하면 숫자만 바꾸세요)
# =====================================================================
WINDOW = 20             # 분석 기간 (거래일)
BOX_MAX_RANGE = 0.20    # 박스권: 20일 종가 (최고-최저)/최저 가 20% 이하

SIGNAL_WINDOW = 10      # 기관 순매수 검색 조건/유동성 기준: 최근 10거래일
COND1_RATIO = 0.30      # 조건1: 최근 10일 후반 5일 평균 기관 순매수금액이 전반 5일보다 30% 이상 증가
COND1_FIRST_MIN_EOK = 1.0  # 조건1: 전반 5일 평균 기관 순매수금액이 최소 +1억원일 때만 증가율 판정
COND2_RISE_DAYS = 5     # 조건2: 최근 10일 안의 전일 대비 9개 구간 중 순매수금액 증가 5회 이상(증가일 양수)
COND3_MULT = 2.0        # 조건3: 최근 10일 기관 일평균 순매수금액의 2배 이상이며
COND3_COUNT = 4         #        하루 최소 +5억원 순매수한 날이 최근 10일 중 4회 이상
MIN_INST_SPIKE_EOK = 5  # 조건3: 급증일의 기관 일별 순매수금액 최소 +5억원

MA_PERIOD = 60          # 이동평균선 기간
MA_FLAT_PCT = 2.0       # 60일선 20일 변화율이 ±2% 이내면 '횡보'
MA_STRICT_DAYS = 14     # 엄격 기준: 20일 중 60일선이 전일보다 오른(내린) 날이 14일(70%) 이상

# ⭐ 눌림목 후보: 선행 상승 → 최근 고점 뒤 단기 조정 → 이동평균선 근접
# 금액 검색 조건①②③과 별도 판정. 아래 수치는 눌림목 정의를 구현하기 위한 시험 기준값.
PULLBACK_LOOKBACK = 40         # 선행 상승을 찾을 최근 거래일 구간
PULLBACK_PEAK_LOOKBACK = 20    # 최근 고점은 마지막 20거래일 종가의 최고점
PULLBACK_RISE_MIN = 8.0       # 선행 저점 → 이후 고점 상승률 최소 +8%
PULLBACK_PEAK_DAYS_MIN = 2    # 고점 이후 2~8거래일 경과
PULLBACK_PEAK_DAYS_MAX = 8
PULLBACK_DROP_MIN = 3.0       # 해당 고점 대비 현 종가 조정률 3~10%
PULLBACK_DROP_MAX = 10.0
PULLBACK_MA_GAP = 3.0         # 종가가 20일선 또는 60일선 대비 ±3% 이내
PULLBACK_REBOUND_DAYS = 3     # 반등 시도: 전일 상승 + 직전 3일 최고 종가 돌파
PULLBACK_METHOD = "rise40_peak20_drop3to10_ma20or60_v2"

BASIS_MODE = "institution_10d_value30_cond1min1_spike4_instfilter10_v5"  # 기관 기본 필터 10일; 과거 20일 필터 성과와 분리
MIN_AVG_VALUE_EOK = 30  # 유동성: 최근 10일 전체 거래대금 일평균 30억원 이상
USE_INSTITUTION = True  # True: 기관 최근 10거래일 누적 순매수금액이 양수인 종목만
PER_MARKET_COUNT = 400  # 코스피/코스닥 각각 시가총액 상위 몇 종목을 검사할지 (우선주는 이 외에 추가)
MAX_PER_CONDITION = None  # 조건별 종목 수 제한 없음: 모바일 이미지는 8종목씩 분할 전송
REQUEST_GAP = 0.3       # 요청 간격(초) - 너무 빠르면 차단될 수 있음

SEND_PERFORMANCE = False  # 구형 장문 성과보고는 비활성 상태 유지
SEND_WEEKLY_PERFORMANCE = True  # 매주 금요일 저녁, 기존 검색 알림 전송 후 3그룹 성과 요약 발송
WEEKLY_LOOKBACK_DAYS = 180   # 최근 180일의 최초 신호를 5/10/20거래일 성과 비교에 사용
WEEKLY_COOLDOWN_SESSIONS = 20  # 동일 종목·동일 그룹에서 20거래일 이내 반복 신호 제외
WEEKLY_MIN_RELIABLE = 30   # 각 기간별 표본이 30건 미만이면 참고용으로 표시
WEEKLY_PATH = "history/weekly_performance.csv"  # 전송 완료 보고서/9개 지표 저장 및 중복 발송 방지
SEND_WEEKLY_TECH_GUIDE = True  # 기술적 판단 라벨 기준 안내는 주 1회만 전송
TECH_GUIDE_PATH = "history/weekly_tech_label_guide.csv"  # 주간 기술 라벨 안내 전송 이력
HISTORY_PATH = "history/alerts.csv"  # 성과 기록 파일
EVENING_SNAPSHOT_PATH = "history/latest_evening.csv"  # 마지막 정상 저녁 검색 전종목 스냅샷(장중 전용)
MIN_SAMPLE = 5          # 기존 장문 성과통계용 최소 표본 수

# ═══════ 실험용 매매 신호 + 성과 + 모의매매 (실제 주문 API 사용 안 함) ═══════
SIM_VERSION = "sim_v1_nextopen_20261206"
SIGNAL_EVENT_PATH = "history/signal_events.csv"
SIGNAL_OUTCOME_PATH = "history/signal_outcomes.csv"
PAPER_TRADE_PATH = "history/paper_trades.csv"
PAPER_V2_VERSION = "sim_v2_signalclose_1840_20261214"
PAPER_V2_PATH = "history/paper_trades_v2.csv"
PAPER_V2_START = "2026-12-14"  # 과거 신호 소급 진입 금지
SIGNAL_SUMMARY_PATH = "history/signal_summary.csv"
# 검증되지 않은 탐색 규칙: 2조건 이상 + 상승·횡보 60일선, 또는 명시적 눌림목 반등
SIGNAL_ENTRY_MIN_HITS = 2
SIGNAL_ENTRY_MAX_BOX_POS = 85.0   # 상단 과열 가능성 실험용 제외
PAPER_STOP_PCT = 7.0              # 모의 손절: -7%
PAPER_TAKE_PCT = 12.0             # 모의 익절: +12%
PAPER_WATCH_PCT = 5.0            # 모의 보유 중 평가손익 -5% 아래면 경계
PAPER_MAX_HOLD_SESSIONS = 10      # 최대 보유 10거래일
PAPER_NOTIONAL_KRW = 1_000_000   # 거래마다 독립 가상 원금, 실제 계좌 잔고 아님
PAPER_ROUNDTRIP_COST_PCT = 0.30  # 수수료/세금 실측 아닌 임의 총 비용 가정
PAPER_MAX_CODES_PER_RUN = 120     # API 과호출 방지, 미처리 건은 다음 실행에 처리
SIM_HORIZONS = (1, 3, 5, 10, 20)
# =====================================================================

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
FORCE = os.environ.get("FORCE", "").lower() == "true"  # 수동 실행이면 휴장 체크 생략
DATA_SOURCE = (os.environ.get("DATA_SOURCE") or "auto").strip().lower()
# auto/krx_first = KRX 먼저, 실패하면 네이버 / naver_first = 네이버 먼저, 실패하면 KRX / naver, krx = 해당 출처만
PRIMARY = {"src": "naver"}   # 이번 실행에서 실제로 쓴 출처 (60일선·성과 이력 조회 순서에 사용)
NOTES_EXTRA = {"provisional": ""}  # KRX 20시 최종 확정 전 자료일 때 표시할 안내
MODE = (os.environ.get("MODE") or "main").strip().lower()                  # main | intraday | probe
KRX_ID = os.environ.get("KRX_ID", "")   # KRX 회원 ID  (GitHub Secrets 에 저장 - 코드에 직접 쓰지 마세요)
KRX_PW = os.environ.get("KRX_PW", "")   # KRX 비밀번호 (GitHub Secrets 에 저장)
KST = ZoneInfo("Asia/Seoul")
M_BASE = "https://m.stock.naver.com"
S_BASE = "https://stock.naver.com"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                   "Mobile/15E148 Safari/604.1"),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://m.stock.naver.com/",
}
LAST_INFO = {"msg": "", "keys": ""}  # 실패 원인 기록 (진단용)
FAIL_LOG = []                        # 출처별 실패 기록 (모두 실패했을 때 알림에 사용)
FRESH = {}                           # 이번 실행의 자료 신선도 (예상 기준일 / 실제 기준일 / 지연 일수)
FRESH_PATH = "history/freshness.csv"
RAW_CAPS = {}                        # 네이버 응답의 시가총액 원본값 (TOP 40 시총 대비 %용)
TOP_AMT_EOK = {}                     # KRX 실제 '기관 순매수 거래대금' 5일 합계 (억원) - TOP 40 순위·금액에 사용
TOP_TODAY_EOK = {}                   # 기관 TOP40 당일 순매수 거래대금(억원, 최신 KRX 거래일)
PF_AMT_EOK = {}                      # KRX 실제 '연기금 순매수 거래대금' 5일 합계 (억원)
PF_TODAY_EOK = {}                    # 연기금 TOP40 당일 순매수 거래대금(억원, 최신 KRX 거래일)
PF_PANELS = {}                       # 연기금 일별 순매수 거래대금(원) 표 (연속 일수 계산용)
PF_ERR = {"msg": ""}                 # 연기금 자료 수집 실패 원인
CUR_TOP = {"who": "기관", "inv": "기관합계", "icon": "🏦"}  # TOP 40 표 이미지에 쓰는 이름 (연기금 표를 만들 때 잠시 바뀜)
KRX_PANELS = {}                      # KRX 날짜별 시장 전체 자료 (TOP 40 계산용)
CAPS_EOK = {}                        # KRX 시가총액 (억원)
SECTOR_BY_CODE = {}                  # KRX 공식 업종 분류(조회 성공한 종목만)
SECTOR_CACHE = {"base": None}        # 같은 실행에서 KRX 업종 조회 반복 방지

# 관심 테마: 수동 분류한 대표 기업만 표기. 확인되지 않은 종목은 KRX 공식 업종 우선.
# 업종·테마는 공식 지수 편입/매수 근거가 아닌 편의 분류이며, 필요 시 여기서 보완 가능.
THEME_BY_CODE = {
    "005930": "반도체", "000660": "반도체", "009150": "전자부품", "064400": "IT서비스·AI",
    "373220": "2차전지", "006400": "2차전지", "207940": "바이오",
    "068270": "바이오", "012450": "방산", "079550": "방산",
    "267260": "전력기기", "047810": "항공우주", "034020": "발전설비",
    "015760": "전력", "010140": "조선", "009540": "조선",
    "329180": "조선", "035420": "인터넷·AI", "035720": "인터넷",
    "005380": "자동차", "000270": "자동차", "298040": "전력기기",
}

TOP_N = 40              # 기관 순매수 TOP 몇 종목
TOP_DAYS = 5            # 최근 몇 거래일 기준
SEND_PF = True          # 연기금 순매수 TOP 40 + 기관·연기금 겹침 종목 메시지 전송 (KRX 출처에서만 가능)
OVERLAP_RANK = 20       # 겹침 종목: 기관 TOP N 과 연기금 TOP N 에 모두 든 종목
TOP40_SENT_PAGES = set()     # 같은 TOP40 묶음에서 이미지 전송 성공한 시작순위(0,20)
TOP_FORMAT = "image"    # TOP 40 표시 방식: image(표 이미지) / text(글자) / both  (이미지가 실패하면 자동으로 글자로 대체)
COND_FORMAT = "image"   # 조건 1·2·3 표시 방식: image(표 이미지) / text(글자) / both  (이미지가 실패하면 자동으로 글자로 대체)
COND_IMAGE_STYLE = "grouped"  # grouped: 조건 ①②③ 완결 블록을 한 장에 들어가는 만큼만 묶어 전송
MOBILE_ROWS_PER_IMAGE = 8     # 모바일 사진 1장당 종목 수 (8개 = 글씨 크기 및 가로 겹침 개선)
CODE_RE = re.compile(r"^[0-9A-Z]{6}$")
BASIS_ON = {"vol": False, "val": True}  # 기존 표 구조의 val 칸을 기관 순매수금액 지표로 재사용
BASIS_TXT = "기관 순매수금액"
VALUE_SRC = {"actual": 0, "est": 0}   # 거래대금을 거래소 제공값으로 썼는지, 종가×거래량 추정으로 썼는지 집계

# ETF/ETN/레버리지/스팩/리츠 제외용 이름 규칙
EXCLUDE_PREFIX = ("KODEX", "TIGER", "ACE ", "SOL ", "RISE ", "KBSTAR", "HANARO",
                  "ARIRANG", "KOSEF", "PLUS ", "TIMEFOLIO", "WON ", "1Q ", "KIWOOM ",
                  "TRUSTON", "마이티", "히어로즈", "파워 ", "BNK ", "HK ")
EXCLUDE_WORD = ("ETN", "ETF", "레버리지", "인버스", "선물", "커버드콜", "스팩", "SPAC",
                "리츠", "REIT")


def is_excluded(name, type_text=""):
    n = name.upper()
    if type_text.lower() in ("etf", "etn", "elw"):
        return True
    if n.startswith(tuple(p.upper() for p in EXCLUDE_PREFIX)):
        return True
    return any(w.upper() in n for w in EXCLUDE_WORD)


def is_preferred_share(name):
    """우선주 이름: 삼성전자우, 현대차2우B, 미래에셋증권2우B 등."""
    return bool(re.search(r"(?:[1-9]?우(?:[A-Z])?|우선)$", str(name).strip(), re.IGNORECASE))


def krx_preferred_codes(latest, market, strict=False):
    """KRX 우선주 목록. 저녁 main에서는 목록 오류를 부분 검색으로 숨기지 않음."""
    try:
        from pykrx.website import krx
        names = krx.get_market_ticker_and_name(latest, market)
        if names is None or not hasattr(names, "items") or len(names) == 0:
            raise ValueError("우선주 종목명 목록이 비어 있음")
        return [str(code) for code, name in names.items()
                if CODE_RE.fullmatch(str(code)) and is_preferred_share(name)
                and not is_excluded(name)]
    except Exception as exc:
        if strict:
            raise RuntimeError(f"KRX {market} 우선주 목록 검증 실패 (검색 누락 방지): "
                               f"{type(exc).__name__}: {str(exc)[:100]}") from exc
        print(f"[KRX] {market} 전체 우선주 목록 조회 불가: {type(exc).__name__}"
              " (기존 시가총액 상위 종목 안의 우선주는 계속 포함)")
        return []


# ---------------------------------------------------------------- 공통 도우미
def get_json(url, retry=3):
    for i in range(retry):
        try:
            r = requests.get(url, headers=HEADERS, timeout=15)
            time.sleep(REQUEST_GAP)
            if r.status_code == 200:
                try:
                    return r.json()
                except Exception:
                    LAST_INFO["msg"] = (f"JSON이 아닌 응답 / {url} / "
                                        + r.text[:120].replace("\n", " "))
            else:
                LAST_INFO["msg"] = (f"HTTP {r.status_code} / {url} / "
                                    + r.text[:120].replace("\n", " "))
                if r.status_code in (403, 429):  # 차단 신호 -> 재시도하지 않음
                    print("요청 실패:", LAST_INFO["msg"])
                    return None
        except Exception as e:
            LAST_INFO["msg"] = f"접속 오류 {type(e).__name__}: {str(e)[:120]} / {url}"
        print("요청 실패:", LAST_INFO["msg"])
        time.sleep(1 + i)
    return None


def find_list(obj):
    """응답 안에서 '딕셔너리 목록'을 찾아 돌려줌 (응답 모양이 조금 달라도 동작)"""
    if isinstance(obj, list):
        if obj and isinstance(obj[0], dict):
            return obj
        for v in obj:
            r = find_list(v)
            if r:
                return r
    elif isinstance(obj, dict):
        for key in ("stocks", "items", "datas", "data", "result", "list", "rows"):
            if key in obj:
                r = find_list(obj[key])
                if r:
                    return r
        for v in obj.values():
            r = find_list(v)
            if r:
                return r
    return []


def pick(d, names):
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return None


def to_num(x):
    try:
        return float(str(x).replace(",", "").replace("+", "").strip())
    except Exception:
        return float("nan")


def inst_value(d):
    """기관 순매수량 항목을 이름으로 찾음"""
    v = pick(d, ["organPureBuyQuant", "organizationPureBuyQuant",
                 "orgnPureBuyQuant", "institutionPureBuyQuant"])
    if v is not None:
        return v
    for k, val in d.items():
        kl = k.lower()
        if (("organ" in kl or "orgn" in kl or "institution" in kl)
                and ("buy" in kl or "quant" in kl or "qty" in kl)
                and "ratio" not in kl and "amount" not in kl):
            return val
    return None


# ---------------------------------------------------------------- 종목 목록
def get_universe():
    stocks, seen, skipped = [], set(), 0
    pages = (PER_MARKET_COUNT + 99) // 100
    for market in ("KOSPI", "KOSDAQ"):
        for page in range(1, pages + 1):
            data = get_json(f"{M_BASE}/api/stocks/marketValue/{market}"
                            f"?page={page}&pageSize=100")
            lst = find_list(data) if data is not None else []
            if not lst:
                LAST_INFO["msg"] = LAST_INFO["msg"] or f"종목 목록이 비어 있음 ({market} {page}페이지)"
                break
            for d in lst:
                code = str(pick(d, ["itemCode", "stockCode", "code", "symbolCode"]) or "")
                name = str(pick(d, ["stockName", "itemName", "name"]) or code)
                tp = str(pick(d, ["stockEndType", "stockType", "endType", "typeCode"]) or "")
                if not CODE_RE.match(code) or code in seen:
                    continue
                seen.add(code)
                if is_excluded(name, tp):
                    skipped += 1
                    continue
                cap_raw = pick(d, ["marketValue", "marketCap", "marketCapitalization", "marketSum"])
                if cap_raw is not None:
                    RAW_CAPS[code] = to_num(cap_raw)
                stocks.append((code, name))
    # 시총 상위 400 밖의 우선주도 추가 (기존 보통주 대상은 그대로 유지)
    preferred_added = 0
    for market in ("KOSPI", "KOSDAQ"):
        for page in range(pages + 1, 26):
            data = get_json(f"{M_BASE}/api/stocks/marketValue/{market}"
                            f"?page={page}&pageSize=100")
            lst = find_list(data) if data is not None else []
            if not lst:
                break
            for d in lst:
                code = str(pick(d, ["itemCode", "stockCode", "code", "symbolCode"]) or "")
                name = str(pick(d, ["stockName", "itemName", "name"]) or code)
                tp = str(pick(d, ["stockEndType", "stockType", "endType", "typeCode"]) or "")
                if (not CODE_RE.fullmatch(code) or code in seen
                        or not is_preferred_share(name) or is_excluded(name, tp)):
                    continue
                seen.add(code)
                cap_raw = pick(d, ["marketValue", "marketCap", "marketCapitalization", "marketSum"])
                if cap_raw is not None:
                    RAW_CAPS[code] = to_num(cap_raw)
                stocks.append((code, name))
                preferred_added += 1
    print(f"ETF/레버리지/스팩/리츠 등 제외: {skipped}개, 추가 우선주: {preferred_added}개")
    return stocks


# ---------------------------------------------------------------- 종목 데이터
VAL_KEYS = ["accumulatedTradingValue", "tradingValue", "accumulatedTradeValue",
            "accumulatedTradingAmount", "tradingAmount", "tradeAmount", "accAmount"]


def val_value(d):
    """응답에 거래대금 항목이 있으면 찾아서 돌려줌 (없으면 None)"""
    v = pick(d, VAL_KEYS)
    if v is not None:
        return v
    for k, val in d.items():
        kl = k.lower()
        if (("tradingvalue" in kl) or ("tradeamount" in kl) or ("tradingamount" in kl)) \
                and "ratio" not in kl and "rate" not in kl:
            return val
    return None


def finalize_value(df):
    """거래대금(원) 열 확정: 거래소가 준 값이 있으면 단위를 자동 보정해서 사용, 없으면 종가×거래량으로 추정"""
    est = df["close"] * df["vol"]
    if "val" in df.columns:
        v = pd.to_numeric(df["val"], errors="coerce")
        ratio = (v / est).replace([float("inf"), float("-inf")], float("nan")).dropna()
        if v.notna().sum() >= max(3, len(df) // 2) and len(ratio) >= 3:
            med = float(ratio.median())
            for f in (1, 1e3, 1e4, 1e6, 1e8):  # 원 / 천원 / 만원 / 백만원 / 억원
                if 0.5 <= med * f <= 2.0:
                    out = df.copy()
                    out["val"] = (v * f).where(v.notna() & (v > 0), est)
                    VALUE_SRC["actual"] += 1
                    return out
    out = df.copy()
    out["val"] = est
    VALUE_SRC["est"] += 1
    return out


def rows_to_df(lst):
    out = []
    for d in lst:
        date = re.sub(r"\D", "", str(pick(d, ["bizdate", "localTradedAt", "tradeDate",
                                              "date", "businessDate"]) or ""))
        out.append((date,
                    to_num(pick(d, ["closePrice", "close"])),
                    to_num(pick(d, ["accumulatedTradingVolume", "tradingVolume", "volume"])),
                    to_num(inst_value(d)),
                    to_num(val_value(d))))
    df = pd.DataFrame(out, columns=["date", "close", "vol", "inst", "val"])
    df = df[df["date"].str.len() == 8]
    return df.drop_duplicates("date").sort_values("date").reset_index(drop=True)


def get_rows(code):
    """최근 21거래일 (날짜, 종가, 거래량, 기관순매수량) -> DataFrame 또는 None"""
    need = WINDOW + 1
    urls = [f"{M_BASE}/api/stock/{code}/trend?pageSize={need}&page=1",
            f"{S_BASE}/api/domestic/detail/{code}/trend?tradeType=KRX&startIdx=0&pageSize={need}"]
    for url in urls:
        data = get_json(url, retry=2)
        lst = find_list(data) if data is not None else []
        if not lst:
            continue
        if not LAST_INFO["keys"]:
            LAST_INFO["keys"] = ", ".join(list(lst[0].keys())[:15])
        df = rows_to_df(lst)
        # 종가/거래량이 빠져 있으면 일별 시세에서 보충
        if df["close"].isna().all() or df["vol"].isna().all():
            pdata = get_json(f"{M_BASE}/api/stock/{code}/price?pageSize={need}&page=1", retry=2)
            plst = find_list(pdata) if pdata is not None else []
            if plst:
                pdf = rows_to_df(plst)[["date", "close", "vol"]]
                df = df[["date", "inst"]].merge(pdf, on="date", how="inner")
        if len(df) >= need:
            return finalize_value(df.tail(need).reset_index(drop=True))
    return None


def get_history(code, need):
    """종가 이력(오래된 날짜 -> 최신) 최소 need일치. 후보 종목에만 사용. 실패 시 None"""
    if DATA_SOURCE == "krx":
        return get_history_krx(code, need)
    if PRIMARY["src"] == "krx" and DATA_SOURCE != "naver":
        first = get_history_krx(code, need)
        if first is not None and len(first) >= need:
            return first
    rows = []
    df = None
    for page in (1, 2, 3):
        data = get_json(f"{M_BASE}/api/stock/{code}/price?pageSize=60&page={page}", retry=2)
        lst = find_list(data) if data is not None else []
        if not lst:
            break
        rows += lst
        df = rows_to_df(rows)
        df = df[df["close"].notna()]
        if len(df) >= need:
            break
    if df is None or len(df) < need:
        data = get_json(f"{M_BASE}/api/stock/{code}/trend?pageSize={need}&page=1", retry=2)
        lst = find_list(data) if data is not None else []
        if lst:
            df2 = rows_to_df(lst)
            df2 = df2[df2["close"].notna()]
            if df is None or len(df2) > len(df):
                df = df2
    if (df is None or len(df) < need) and DATA_SOURCE != "naver":
        alt = get_history_krx(code, need)  # 네이버가 부족하면 KRX로 보충
        if alt is not None and (df is None or len(alt) > len(df)):
            df = alt
    if df is None or df.empty:
        return None
    return df.sort_values("date").reset_index(drop=True)


# ---------------------------------------------------------------- KRX (한국거래소) 백업 출처
def krx_cred_hint():
    if KRX_ID and KRX_PW:
        return ""
    return " ※ KRX_ID/KRX_PW Secrets 가 비어 있습니다 (GitHub Settings > Secrets and variables > Actions 에서 등록)"


def krx_import():
    try:
        from pykrx import stock
        return stock
    except Exception as e:
        LAST_INFO["msg"] = f"pykrx 불러오기 실패: {type(e).__name__}: {str(e)[:120]}"
        return None


def krx_ohlcv(stock, d, m):
    """하루치 시장 전체 종가/거래량 (index=종목코드)"""
    for fn in ("get_market_ohlcv_by_ticker", "get_market_ohlcv"):
        f = getattr(stock, fn, None)
        if f is None:
            continue
        try:
            df = f(d, market=m)
            if df is not None and not df.empty and "종가" in df.columns:
                return df
        except Exception as e:
            LAST_INFO["msg"] = f"KRX {fn} 오류 {type(e).__name__}: {str(e)[:120]}"
    return None


def krx_net(stock, d, m):
    """하루치 시장 전체 기관 순매수량 (index=종목코드)"""
    try:
        df = stock.get_market_net_purchases_of_equities(d, d, m, "기관합계")
    except Exception as e:
        LAST_INFO["msg"] = f"KRX 기관 순매수 오류 {type(e).__name__}: {str(e)[:120]}"
        return None
    if df is None or df.empty:
        return None
    col = next((c for c in df.columns if "순매수" in str(c) and "거래량" in str(c)), None)
    if col is None:
        LAST_INFO["msg"] = f"KRX 순매수 항목을 못 찾음: {list(df.columns)[:8]}"
        return None
    return pd.to_numeric(df[col], errors="coerce")


def krx_net_both(stock, d, m, investor="기관합계"):
    """하루치 시장 전체 순매수 (수량 Series, 거래대금(원) Series). 실패하면 (None, None), 거래대금 열이 없으면 (수량, None)"""
    try:
        df = stock.get_market_net_purchases_of_equities(d, d, m, investor)
    except Exception as e:
        LAST_INFO["msg"] = f"KRX 기관 순매수 오류 {type(e).__name__}: {str(e)[:120]}"
        return None, None
    if df is None or df.empty:
        return None, None
    qcol = next((c for c in df.columns if "순매수" in str(c) and "거래량" in str(c)), None)
    vcol = next((c for c in df.columns if "순매수" in str(c) and "거래대금" in str(c)), None)
    if qcol is None:
        LAST_INFO["msg"] = f"KRX 순매수 항목을 못 찾음: {list(df.columns)[:8]}"
        return None, None
    q = pd.to_numeric(df[qcol], errors="coerce")
    v = pd.to_numeric(df[vcol], errors="coerce") if vcol else None
    return q, v


def krx_net_df(stock, d, m):
    """하루치 시장 전체 기관 순매수 표와 '순매수 거래대금' 열 이름 -> (df, col) 또는 (None, None)"""
    try:
        df = stock.get_market_net_purchases_of_equities(d, d, m, "기관합계")
    except Exception as e:
        LAST_INFO["msg"] = f"KRX 기관 순매수 오류 {type(e).__name__}: {str(e)[:120]}"
        return None, None
    if df is None or df.empty:
        return None, None
    col = next((c for c in df.columns if "순매수" in str(c) and "거래대금" in str(c)), None)
    return (df, col) if col else (None, None)


def krx_collect(stock):
    """시장 전체를 날짜별로 받아 종목별 21거래일 DataFrame 으로 정리 -> {코드: df}"""
    today = dt.datetime.now(KST).date()
    start = today - dt.timedelta(days=60)
    ref = stock.get_market_ohlcv_by_date(start.strftime("%Y%m%d"),
                                         today.strftime("%Y%m%d"), "005930")
    dates = [d.strftime("%Y%m%d") for d in ref.index]
    need = WINDOW + 1
    if len(dates) < need:
        LAST_INFO["msg"] = LAST_INFO["msg"] or f"KRX 거래일 목록이 부족함 ({len(dates)}일)"
        return None

    markets = ("KOSPI", "KOSDAQ")
    panels = {}  # 날짜 -> DataFrame(index=종목코드, close/vol/inst/val)
    market_counts = {m: [] for m in markets}  # 양 시장 별 전체 종목 수의 급격한 감소 감지
    for d in reversed(dates):  # 최신 날짜부터
        frames = []
        for m in markets:
            oh = krx_ohlcv(stock, d, m)
            if oh is None or oh.empty:
                raise RuntimeError(f"KRX 필수 시장 일봉 미수신: {d} {m} (부분 검색 차단)")
            if oh.index.has_duplicates or "거래대금" not in oh.columns:
                raise RuntimeError(f"KRX 일봉 종목 중복/거래대금 누락: {d} {m}")
            net, net_val = krx_net_both(stock, d, m)
            if net is None or net_val is None or net.empty or net_val.empty:
                raise RuntimeError(f"KRX 기관 순매수금액 미수신: {d} {m} (부분 검색 차단)")
            if net.index.has_duplicates or net_val.index.has_duplicates:
                raise RuntimeError(f"KRX 기관 자료 종목코드 중복: {d} {m}")
            # 실제 응답 행에 있는 파싱 실패/무한대 값은 절대 0원으로 보정하지 않는다.
            for label, series in (("수량", net), ("금액", net_val)):
                if not np.isfinite(pd.to_numeric(series, errors="coerce").to_numpy(dtype=float)).all():
                    raise RuntimeError(f"KRX 기관 {label} 파싱 실패: {d} {m}")
            if not (set(oh.index) & set(net_val.index)):
                raise RuntimeError(f"KRX 일봉-기관 코드 교집합 없음: {d} {m}")
            f = pd.DataFrame({"close": pd.to_numeric(oh["종가"], errors="coerce"),
                              "vol": pd.to_numeric(oh["거래량"], errors="coerce"),
                              "val": pd.to_numeric(oh["거래대금"], errors="coerce")})
            # 누락된 기관 자료 행은 실제 0원인지 수신 누락인지 확인할 수 없으므로 NaN 유지.
            # 후보 검증에서는 해당 종목을 제외하며, TOP40 합산에서도 해당 일자를 제외한다.
            f["inst"] = net.reindex(f.index)
            f["inst_val"] = net_val.reindex(f.index)
            f["mkt"] = m
            market_counts[m].append((d, len(f)))
            frames.append(f)
        panel = pd.concat(frames) if frames else None
        valid = panel is not None and not panel.empty and panel["inst"].notna().any()
        if not valid:
            if panels:  # 중간 날짜가 비면 이어 붙일 수 없음
                LAST_INFO["msg"] = LAST_INFO["msg"] or f"KRX {d} 자료가 비어 있음"
                return None
            continue    # 최신 날짜 수급이 아직 없으면 하루 전부터 사용
        panels[d] = panel
        if len(panels) >= need:
            break
    if len(panels) < need:
        LAST_INFO["msg"] = LAST_INFO["msg"] or f"KRX 자료가 부족함 ({len(panels)}일)"
        return None

    # 날짜별 시장 종목 수가 다른 날짜의 80% 미만이면 부분 API 응답으로 간주.
    for m, observations in market_counts.items():
        if len(observations) < need:
            raise RuntimeError(f"KRX {m} 시장 날짜 누락 {len(observations)}/{need}")
        typical = max(n for _, n in observations)
        for day, count in observations:
            if count < typical * 0.80:
                raise RuntimeError(f"KRX {m} 종목 수 급감: {day} {count}/{typical} (부분 데이터 전송 차단)")
    ds = sorted(panels)  # 오래된 -> 최신
    latest = ds[-1]
    # 시가총액 상위 종목 선택
    universe = []
    for m in markets:
        codes = None
        try:
            cap = stock.get_market_cap_by_ticker(latest, market=m)
            if cap is not None and not cap.empty and "시가총액" in cap.columns:
                codes = list(cap.sort_values("시가총액", ascending=False).index[:PER_MARKET_COUNT])
                for c_, v_ in cap["시가총액"].items():
                    CAPS_EOK[str(c_)] = float(v_) / 1e8  # 원 -> 억원
        except Exception as e:
            LAST_INFO["msg"] = f"KRX 시가총액 조회 오류 {type(e).__name__}: {str(e)[:100]}"
        if codes is None:  # 유동성 순위로 조용히 대체하면 검색 모집단이 달라짐
            raise RuntimeError(f"KRX {m} 시가총액 상위 종목 조회 실패 (거래대금순 대체 금지): "
                               + (LAST_INFO["msg"] or "시가총액 자료 없음"))
        preferred = krx_preferred_codes(latest, m, strict=True)
        available = set(panels[latest].index)
        extra = [code for code in preferred if code in available and code not in codes]
        print(f"[KRX] {m}: 시가총액 상위 {len(codes)}개 + 추가 우선주 {len(extra)}개")
        universe += codes + extra

    close_df = pd.DataFrame({d: panels[d]["close"] for d in ds})
    vol_df = pd.DataFrame({d: panels[d]["vol"] for d in ds})
    inst_df = pd.DataFrame({d: panels[d]["inst"] for d in ds})
    val_df = pd.DataFrame({d: panels[d]["val"] for d in ds})
    inst_val_df = pd.DataFrame({d: panels[d]["inst_val"] for d in ds})  # 실제 수급금액 1회 생성
    for market in markets:
        market_codes = panels[ds[-1]].loc[panels[ds[-1]]["mkt"] == market]
        missing = int(market_codes["inst_val"].isna().sum())
        print(f"[KRX 자료검증] {market} {ds[-1]}: 전체 {len(market_codes)}종목 / 기관 금액 미제공 {missing}종목(기본 검색 제외)")

    # TOP 40 용: 시장 전체의 '기관 순매수 거래대금(실제 체결금액)' 5일 합계 (억원)
    KRX_PANELS.clear()
    TOP_AMT_EOK.clear()
    TOP_TODAY_EOK.clear()
    KRX_PANELS.update({"ds": ds, "close": close_df, "vol": vol_df,
                       "inst": inst_df, "inst_val": inst_val_df})
    try:
        iv_df = inst_val_df
        for code, v in (iv_df[ds[-1]].dropna() / 1e8).items():
            TOP_TODAY_EOK[str(code)] = float(v)
        last = iv_df[ds[-TOP_DAYS:]]
        ok = last.notna().all(axis=1)
        for code, v in (last.sum(axis=1)[ok] / 1e8).items():
            TOP_AMT_EOK[str(code)] = float(v)
    except Exception as e:
        print("KRX 순매수 거래대금 집계 실패:", type(e).__name__, e)
    krx_collect_pf(stock, ds, markets)   # 연기금 TOP 40 용 (KRX 출처에서만)
    out = {}
    for code in dict.fromkeys(universe):
        if code not in close_df.index:
            continue
        out[code] = finalize_value(pd.DataFrame({
            "date": ds, "close": close_df.loc[code].values, "vol": vol_df.loc[code].values,
            "inst": inst_df.loc[code].values, "val": val_df.loc[code].values,
            "inst_val": inst_val_df.loc[code].values}))
    return out


def krx_collect_pf(stock, ds, markets):
    """연기금 일별 순매수 거래대금을 받아 5일 합계(억원)와 일별 표를 만든다. 실패해도 기관 TOP 40 등 다른 기능에는 영향 없음"""
    PF_AMT_EOK.clear()
    PF_TODAY_EOK.clear()
    PF_PANELS.clear()
    PF_ERR["msg"] = ""
    try:
        investor, frames = None, {}
        for n_day, d in enumerate(ds):
            parts = []
            for m in markets:
                v = None
                for inv in ([investor] if investor else ["연기금", "연기금등"]):
                    _, v = krx_net_both(stock, d, m, inv)
                    if v is not None:
                        investor = inv
                        break
                if v is not None:
                    parts.append(v)
            if len(parts) == len(markets):
                frames[d] = pd.concat(parts)
            if n_day == 0 and not frames:   # 첫 날부터 못 받으면 투자자 이름이 맞지 않는 것 -> 바로 중단
                PF_ERR["msg"] = "연기금 순매수 거래대금을 받지 못함 / " + (LAST_INFO["msg"] or "응답 없음")
                return
        if len(frames) < len(ds):
            PF_ERR["msg"] = f"연기금 자료가 {len(frames)}/{len(ds)}일만 조회됨 / " + LAST_INFO["msg"]
            return
        pf_df = pd.DataFrame({d: frames[d] for d in ds})
        last5 = pf_df[ds[-TOP_DAYS:]]
        for code, v in (pf_df[ds[-1]].dropna() / 1e8).items():
            PF_TODAY_EOK[str(code)] = float(v)
        valid5 = last5.notna().all(axis=1)
        for code, v in (last5.sum(axis=1)[valid5] / 1e8).items():
            PF_AMT_EOK[str(code)] = float(v)
        PF_PANELS["val"] = pf_df
        PF_PANELS["ds"] = ds
    except Exception as e:
        PF_AMT_EOK.clear()
        PF_TODAY_EOK.clear()
        PF_PANELS.clear()
        PF_ERR["msg"] = f"{type(e).__name__}: {str(e)[:120]}"


def krx_pf_rows(limit=80):
    """연기금 5일 순매수 상위 종목의 21거래일 자료 -> {코드: (코드, df)} (inst 열 = 연기금 일별 순매수 거래대금)"""
    P, Q = KRX_PANELS, PF_PANELS
    if not P or not Q or not PF_AMT_EOK:
        return None
    codes = sorted(PF_AMT_EOK, key=PF_AMT_EOK.get, reverse=True)[:limit]
    rows = {}
    for code in codes:
        if code in P["close"].index and code in Q["val"].index:
            rows[code] = (code, pd.DataFrame({
                "date": P["ds"], "close": P["close"].loc[code].values, "vol": P["vol"].loc[code].values,
                "inst": Q["val"].loc[code].reindex(P["ds"]).values}))
    return rows or None


def krx_top_rows(limit=80):
    """KRX 실제 순매수 거래대금 상위 종목의 21거래일 자료 -> {코드: (코드, df)}. 없으면 None"""
    P = KRX_PANELS
    if not P or not TOP_AMT_EOK:
        return None
    codes = sorted(TOP_AMT_EOK, key=TOP_AMT_EOK.get, reverse=True)[:limit]
    rows = {}
    for code in codes:
        if code in P["close"].index:
            rows[code] = (code, pd.DataFrame({
                "date": P["ds"], "close": P["close"].loc[code].values,
                "vol": P["vol"].loc[code].values, "inst": P["inst"].loc[code].values,
                "inst_val": P["inst_val"].loc[code].values}))
    return rows or None


def krx_name(stock, code):
    try:
        n = stock.get_market_ticker_name(code)
        return str(n) if isinstance(n, str) and n else code
    except Exception:
        return code


def get_history_krx(code, need):
    """KRX 종가 이력 (후보 종목 60일선/성과 계산용). 실패 시 None"""
    stock = krx_import()
    if stock is None:
        return None
    try:
        today = dt.datetime.now(KST).date()
        start = today - dt.timedelta(days=int(need * 1.6) + 15)
        df = stock.get_market_ohlcv_by_date(start.strftime("%Y%m%d"),
                                            today.strftime("%Y%m%d"), code)
        if df is None or df.empty or "종가" not in df.columns:
            return None
        out = pd.DataFrame({"date": [d.strftime("%Y%m%d") for d in df.index],
                            "close": pd.to_numeric(df["종가"], errors="coerce").values,
                            "vol": pd.to_numeric(df["거래량"], errors="coerce").values
                            if "거래량" in df.columns else float("nan"),
                            "inst": float("nan")})
        out = out[out["close"].notna() & (out["close"] > 0)]
        return out.sort_values("date").reset_index(drop=True)
    except Exception as e:
        LAST_INFO["msg"] = f"KRX 이력 조회 오류 {type(e).__name__}: {str(e)[:100]}"
        return None


# ---------------------------------------------------------------- 조건 판단
def longest_streak(flags):
    best = cur = 0
    for f in flags:
        cur = cur + 1 if f else 0
        best = max(best, cur)
    return best


def analyze(code, name):
    return analyze_rows(code, name, get_rows(code))


def basis_metrics(series21):
    """KRX 기관합계의 일별 실제 순매수 거래대금(원) 기준 조건①②③ 판정.

    ① 최근 10거래일의 후반 5일 평균이 전반 5일 평균보다 30% 이상 증가.
       전반 5일 기관 순매수 평균이 최소 +1억원 이상이며 후반 평균 양수일 때만 산정.
       순매도는 음수로 반영.
    ② 최근 10거래일 안에서 전일 대비 기관 순매수금액이 증가한 날이
       5회 이상. 10일 내부 9개 비교만 사용하며, 증가일 값이 양수여야 함.
       (예: -5억→-2억은 증가로 세지 않고 -5억→+2억은 증가로 인정.)
    ③ 최근 10일 기관 일평균 순매수금액이 양수일 때, 일별 순매수금액이
       그 평균의 2배이면서 최소 +5억원 이상인 날이 4회 이상.
    반환 mask는 기존 20일 박스권·급증일 가격방향 기능과 호환되도록
    20개 길이로 만들고 뒤쪽 10거래일에만 급증일을 표시한다.
    """
    s = pd.to_numeric(series21, errors="coerce").reset_index(drop=True)
    if len(s) < WINDOW + 1 or s.isna().any():
        raise ValueError("기관 순매수금액 시계열은 결측 없이 21거래일 필요")
    s10 = s.tail(SIGNAL_WINDOW).reset_index(drop=True)
    half = SIGNAL_WINDOW // 2
    first, last = float(s10.iloc[:half].mean()), float(s10.iloc[half:].mean())
    ratio = ((last / first - 1) * 100
             if first >= COND1_FIRST_MIN_EOK * 1e8 and last > 0 else float("nan"))
    prev, current = s10.iloc[:-1].to_numpy(), s10.iloc[1:].to_numpy()
    rise_days = int(((current > prev) & (current > 0)).sum())
    mean10 = float(s10.mean())
    threshold = max(mean10 * COND3_MULT, MIN_INST_SPIKE_EOK * 1e8)
    spike10 = (s10.to_numpy() >= threshold) if mean10 > 0 else np.zeros(SIGNAL_WINDOW, dtype=bool)
    mask = np.zeros(WINDOW, dtype=bool)
    mask[-SIGNAL_WINDOW:] = spike10
    return {"ratio": ratio, "first5_avg_eok": first / 1e8, "rise_days": rise_days,
            "spikes": int(spike10.sum()), "mask": mask,
            "spike_threshold_eok": threshold / 1e8 if mean10 > 0 else float("nan")}


def basis_hits(m):
    hits = []
    if m["ratio"] == m["ratio"] and m["ratio"] >= COND1_RATIO * 100:
        hits.append(1)
    if m["rise_days"] >= COND2_RISE_DAYS:
        hits.append(2)
    if m["spikes"] >= COND3_COUNT:
        hits.append(3)
    return hits


def inst_streak_of(inst_series):
    """가장 최근 날부터 같은 방향(순매수/순매도)이 이어진 일수 -> (방향 +1/-1/0, 일수, 전체 일수)"""
    vals = [x for x in inst_series.tolist()][::-1]
    if not vals or vals[0] != vals[0] or vals[0] == 0:
        return 0, 0, len(vals)
    sign = 1 if vals[0] > 0 else -1
    n = 0
    for x in vals:
        if x == x and x != 0 and (x > 0) == (sign > 0):
            n += 1
        else:
            break
    return sign, n, len(vals)


def inst_streak_text(r):
    n, sign, days = r.get("inst_streak", 0), r.get("inst_sign", 0), r.get("inst_days", 0)
    if not sign or not n:
        return "보합"
    plus = "+" if n >= days else ""
    return f"{n}{plus}일 {'매수' if sign > 0 else '매도'}"


def analyze_rows(code, name, d21):
    """반환: (결과dict 또는 None, 데이터상태 'ok'/'nodata', 기준일)"""
    if d21 is None:
        return None, "nodata", None
    d20 = d21.tail(WINDOW).reset_index(drop=True)
    last_date = d20["date"].iloc[-1]
    last_date = f"{last_date[:4]}-{last_date[4:6]}-{last_date[6:]}"

    # 자료 확인 (종가·거래량·거래대금이 없거나 0이면 제외)
    if (d21["vol"].isna().any() or (d21["vol"] <= 0).any() or d21["close"].isna().any()
            or d21["val"].isna().any() or (d21["val"] <= 0).any()):
        return None, "nodata", last_date

    # 박스권 (종가 기준)
    hi, lo = d20["close"].max(), d20["close"].min()
    if lo <= 0 or (hi - lo) / lo > BOX_MAX_RANGE:
        return None, "ok", last_date

    # 유동성: 최근 10거래일 전체 거래대금 평균 30억원 이상.
    # 기관 순매수금액은 이 유동성 필터에 사용하지 않는다.
    d10 = d21.tail(SIGNAL_WINDOW).reset_index(drop=True)
    avg_val = float(d10["val"].mean()) / 1e8
    if avg_val < MIN_AVG_VALUE_EOK:
        return None, "ok", last_date
    # 조건①②③에는 KRX 실제 기관 일별 순매수금액만 사용(순매도 음수).
    if "inst_val" not in d21.columns or d21["inst_val"].isna().any():
        return None, "nodata", last_date
    avg_inst_val = float(d10["inst_val"].mean()) / 1e8
    mv = {"ratio": float("nan"), "rise_days": 0, "spikes": 0,
          "mask": np.zeros(WINDOW, dtype=bool)}
    ma_ = basis_metrics(d21["inst_val"])
    hv = []
    ha = basis_hits(ma_)
    hits = sorted(set(hv + ha))
    if not hits:
        return None, "ok", last_date
    n_best = max(len(hv), len(ha))  # 한 기준에서 충족한 조건 수 (🔴🟠 표시에 사용)

    # 기관 수급
    inst_sum = d20["inst"].sum()
    inst_amt = (d20["inst"] * d20["close"]).sum() / 1e8  # 억원(추정: 순매수 수량 x 종가)
    inst_amt_est, inst_act = inst_amt, False
    inst_amt, inst_act = float(d20["inst_val"].sum()) / 1e8, True  # 억원(KRX 실제 기관 순매수 거래대금)
    # 조건①②③ 결과표의 표시·정렬 및 기관 기본 필터: 최근 10일 KRX 실제 순매수금액.
    # 성과 이력의 기존 inst_amt(20일) 계산은 비교를 위해 변경하지 않는다.
    inst_amt10 = float(d10["inst_val"].sum()) / 1e8
    # 참고 지표(검색 조건에 미사용): 최근 10일 기관 순매수금액 ÷ 최근 10일 전체 거래대금 × 100.
    # 양수/음수 순매수를 합산한 순매수 비율이며, 기관의 총매수 비중과는 다르다.
    inst_concentration_pct = (float(d10["inst_val"].sum())
                              / float(d10["val"].sum()) * 100.0)
    inst_qty10 = float(d10["inst"].sum())
    if USE_INSTITUTION:
        if d10["inst"].isna().any():
            return None, "nodata", last_date
        if inst_amt10 <= 0:
            return None, "ok", last_date

    # 기관 순매수금액 급증일의 주가 상승/하락 방향
    mask = np.zeros(WINDOW, dtype=bool)
    if BASIS_ON["vol"]:
        mask |= mv["mask"]
    if BASIS_ON["val"]:
        mask |= ma_["mask"]
    spikes = int(mask.sum())
    closes21 = d21["close"].values
    up = dn = 0
    for j in range(WINDOW):
        if mask[j]:
            if closes21[j + 1] > closes21[j]:
                up += 1
            elif closes21[j + 1] < closes21[j]:
                dn += 1
    if spikes == 0:
        spike_dir = "없음"
    elif up > dn:
        spike_dir = "매수세 우위"
    elif dn > up:
        spike_dir = "매도세 우위"
    else:
        spike_dir = "중립"

    close = float(d20["close"].iloc[-1])
    box_pos = 50.0 if hi == lo else (close - lo) / (hi - lo) * 100
    prim = ma_  # 기관 순매수금액만 판정
    i_sign, i_n, i_days = inst_streak_of(d21["inst_val"])

    return {
        "code": code, "name": name, "hits": hits, "date": last_date,
        "hits_vol": hv, "hits_val": ha, "n_best": n_best,
        "m": {"vol": {k: v for k, v in mv.items() if k != "mask"},
              "val": {k: v for k, v in ma_.items() if k != "mask"}},
        "box": (hi - lo) / lo * 100, "box_pos": box_pos, "box_hi": float(hi), "box_lo": float(lo),
        "avg_val": avg_val, "avg_inst_val": avg_inst_val, "avg_vol": float(d20["vol"].mean()),
        "ratio": prim["ratio"], "rise_days": prim["rise_days"], "spikes": spikes,
        "spike_up": up, "spike_dn": dn, "spike_dir": spike_dir,
        "close": int(close),
        "inst_qty": 0 if pd.isna(inst_sum) else inst_sum,
        "inst_amt": 0 if pd.isna(inst_amt) else inst_amt,
        "inst_qty10": 0 if pd.isna(inst_qty10) else inst_qty10,
        "inst_amt10": 0 if pd.isna(inst_amt10) else inst_amt10,
        "inst_concentration_pct": inst_concentration_pct,
        "inst_amt1": float(d10["inst_val"].iloc[-1]) / 1e8,  # 기준일 당일 실제 KRX 순매수 거래대금(억)
        "inst_amt_est": 0 if pd.isna(inst_amt_est) else inst_amt_est, "inst_amt_act": inst_act,
        "inst_sign": i_sign, "inst_streak": i_n, "inst_days": i_days,
        "ma_label": None, "ma_chg": None, "ma_up_days": None,
        "ma_dn_days": None, "ma_strict": "", "above_ma": None,
        "ma_gap": None, "ma20_gap": None, "pullback": False,
        "pullback_structure": False, "pullback_rebound": False, "rebound_signal": False,
        "pullback_stage": "", "pullback_support": "", "pullback_peak_days": None,
        "pullback_rise": None, "pullback_drop": None,
    }, "ok", last_date


# ---------------------------------------------------------------- 60일선·눌림목 분석 (후보 종목만)
def pullback_price_structure(close):
    """종가만으로 선행 상승·최근 고점·이후 단기 조정을 식별한다.

    ① 직전 20거래일 최고 종가가 2~8거래일 전에 형성되어야 한다.
    ② 고점 전에 있었던 최근 40거래일 최저 종가에서 고점까지 +8% 이상 올라야 한다.
    ③ 현재 종가는 해당 고점보다 3~10% 낮아야 한다.
    상승 추세·지지선 확인은 별도 is_pullback()에서 처리한다.
    """
    closes = pd.to_numeric(pd.Series(close), errors="coerce").reset_index(drop=True)
    if len(closes) < PULLBACK_LOOKBACK or closes.isna().any() or (closes <= 0).any():
        return None
    last20 = closes.iloc[-PULLBACK_PEAK_LOOKBACK:]
    # 현재/최근 종가가 더 높은데 과거 고점을 억지로 택하지 않도록 최근20일 '최고'를 사용.
    peak_index = int(last20.idxmax())
    days_since_peak = len(closes) - peak_index - 1
    if not PULLBACK_PEAK_DAYS_MIN <= days_since_peak <= PULLBACK_PEAK_DAYS_MAX:
        return None
    before_peak = closes.iloc[max(0, len(closes) - PULLBACK_LOOKBACK):peak_index]
    if before_peak.empty:
        return None
    trough = float(before_peak.min())
    peak = float(closes.iloc[peak_index])
    current = float(closes.iloc[-1])
    rise_pct = (peak / trough - 1) * 100
    drop_pct = (peak - current) / peak * 100
    if rise_pct < PULLBACK_RISE_MIN or not PULLBACK_DROP_MIN <= drop_pct <= PULLBACK_DROP_MAX:
        return None
    return {"pullback_peak_days": days_since_peak,
            "pullback_rise": rise_pct, "pullback_drop": drop_pct}


def enrich_ma(r):
    """기존 60일선 방향 + 20일선/60일선 지지와 눌림목 가격 구조 판정."""
    need = MA_PERIOD + WINDOW  # 60일선의 직전 20일 변화율까지 구하기 위한 80거래일
    df = get_history(r["code"], need)
    if df is None or len(df) < MA_PERIOD or "close" not in df.columns:
        r["ma_label"] = "부족"
        return
    # 과거 기준일을 강제 재검색할 때 미래 가격으로 눌림목을 오판하지 않는다.
    if "date" in df.columns and r.get("date"):
        base = str(r["date"]).replace("-", "")
        df = df[df["date"].astype(str).str.replace("-", "", regex=False) <= base]
        if df.empty or str(df["date"].iloc[-1]).replace("-", "") != base:
            r["ma_label"] = "부족"
            return
    close = pd.to_numeric(df["close"], errors="coerce").reset_index(drop=True)
    if len(close) < MA_PERIOD or close.isna().any() or (close <= 0).any():
        r["ma_label"] = "부족"
        return
    ma = close.rolling(MA_PERIOD).mean()
    ma20 = close.rolling(20).mean()
    r["above_ma"] = bool(close.iloc[-1] >= ma.iloc[-1])
    r["ma_gap"] = float((close.iloc[-1] / ma.iloc[-1] - 1) * 100)
    r["ma20_gap"] = float((close.iloc[-1] / ma20.iloc[-1] - 1) * 100)
    if len(close) < need:
        r["ma_label"] = "부족"
        return
    chg = float((ma.iloc[-1] / ma.iloc[-(WINDOW + 1)] - 1) * 100)
    diffs = ma.diff().iloc[-WINDOW:]
    up_days, dn_days = int((diffs > 0).sum()), int((diffs < 0).sum())
    r["ma_chg"], r["ma_up_days"], r["ma_dn_days"] = chg, up_days, dn_days
    if chg >= MA_FLAT_PCT:
        r["ma_label"] = "상승"
    elif chg <= -MA_FLAT_PCT:
        r["ma_label"] = "하락"
    else:
        r["ma_label"] = "횡보"
    if up_days >= MA_STRICT_DAYS:
        r["ma_strict"] = "up"
    elif dn_days >= MA_STRICT_DAYS:
        r["ma_strict"] = "down"
    # 눌림목 후보 판정의 가격 구조(선행 상승 → 고점 이후 조정)를 별도 기록.
    price_pattern = pullback_price_structure(close)
    if price_pattern is not None:
        r.update(price_pattern)
        r["pullback_structure"] = True
    # 반등 시도는 당일 종가가 전일보다 상승하고 직전 3일 최고 종가를 돌파할 때.
    r["rebound_signal"] = bool(close.iloc[-1] > close.iloc[-2]
        and close.iloc[-1] > close.iloc[-(PULLBACK_REBOUND_DAYS + 1):-1].max())


def is_pullback(r):
    """상승 추세 + 선행 상승·조정 + 20일선 또는 60일선 ±3% = 눌림목 후보."""
    if (not r.get("pullback_structure") or r.get("ma_label") != "상승"
            or r.get("ma_strict") != "up"):
        return False
    gap20, gap60 = r.get("ma20_gap"), r.get("ma_gap")
    supports = []
    if gap20 is not None and np.isfinite(gap20) and abs(gap20) <= PULLBACK_MA_GAP:
        supports.append((abs(gap20), "20일선"))
    if gap60 is not None and np.isfinite(gap60) and abs(gap60) <= PULLBACK_MA_GAP:
        supports.append((abs(gap60), "60일선"))
    if not supports:
        return False
    r["pullback_support"] = min(supports)[1]  # 더 가까운 지지선 표시
    return True


# ---------------------------------------------------------------- 성과 기록
HIST_COLS = ["base_date", "code", "name", "conds", "n_conds", "close", "box_pos",
             "ma_label", "ma_chg", "ma_strict", "above_ma", "ma_gap", "spike_dir",
             "pullback2", "basis", "conds_vol", "conds_val", "conds_inst", "avg_val", "avg_inst_val", "avg_vol", "box_hi", "box_lo",
             "inst_streak", "inst_amt", "inst_src", "inst_amt_est", "r5", "r10", "r20",
             "pullback_method", "pullback_stage", "pullback_support", "pullback_peak_days",
             "pullback_rise", "pullback_drop", "signal_group"]
NUM_COLS = ["n_conds", "close", "box_pos", "ma_chg", "ma_gap", "avg_val", "avg_inst_val", "avg_vol", "box_hi",
            "box_lo", "inst_streak", "inst_amt", "inst_amt_est", "r5", "r10", "r20",
            "pullback_peak_days", "pullback_rise", "pullback_drop"]


def load_history():
    if os.path.exists(HISTORY_PATH):
        try:
            df = pd.read_csv(HISTORY_PATH, encoding="utf-8-sig", dtype=str)
        except Exception as e:
            raise RuntimeError(f"성과 기록 손상/읽기 실패, 원본 보호: {type(e).__name__}: {str(e)[:120]}") from e
        if not df.empty and not {"base_date", "code"}.issubset(df.columns):
            raise RuntimeError("성과 기록 필수 열 누락: 원본 보호를 위해 덮어쓰기 차단")
    else:
        df = pd.DataFrame(columns=HIST_COLS)
    for c in HIST_COLS:
        if c not in df.columns:
            df[c] = ""
    df = df[HIST_COLS].copy()
    for c in NUM_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    for c in ("base_date", "code", "name", "conds", "ma_label", "ma_strict",
              "above_ma", "spike_dir", "pullback2", "basis", "conds_vol", "conds_val", "conds_inst", "inst_src",
              "pullback_method", "pullback_stage", "pullback_support", "signal_group"):
        df[c] = df[c].fillna("").astype(str)
    # 동일한 기관 검색/눌림목 기준의 이전 기록만 3그룹 복원. 구버전 기록은 섞지 않음.
    current = (df["basis"] == BASIS_MODE) & (df["pullback_method"] == PULLBACK_METHOD)
    missing = current & (df["signal_group"] == "")
    df.loc[missing & (df["pullback_stage"] == "반등 시도"), "signal_group"] = "C"
    df.loc[missing & (df["pullback_stage"] == "눌림목 후보"), "signal_group"] = "B"
    df.loc[missing & (df["pullback2"] == "N"), "signal_group"] = "A"
    # 이전(거래량 기준) 기록은 '거래량 기준으로 통과한 것'으로 간주해서 비교에 포함
    old = df["basis"] == ""
    df.loc[old, "conds_vol"] = df.loc[old, "conds"]
    df.loc[old, "basis"] = "volume"
    return df


def save_history(df):
    os.makedirs(os.path.dirname(HISTORY_PATH) or ".", exist_ok=True)
    temp = HISTORY_PATH + ".tmp"
    df.to_csv(temp, index=False, encoding="utf-8-sig")
    os.replace(temp, HISTORY_PATH)


# ── 전날 마지막 정상 검색 스냅샷: 누적 성과기록과 분리하여 관리 ──
EVENING_SNAPSHOT_COLS = ["run_at", "base_date", "source", "candidate_count", "code", "name",
                         "close", "n_conds", "pullback2", "box_hi", "box_lo", "avg_val", "avg_vol",
                         "inst_amt", "conds"]
EVENING_SNAPSHOT_NUM_COLS = ["close", "n_conds", "box_hi", "box_lo", "avg_val", "avg_vol", "inst_amt"]


def save_evening_snapshot(results, base_date, now, source, expected_date=None):
    """마지막 정상 main 검색 전 종목만 저장. 동일 기준일 재실행은 최신 목록으로 원자적 교체.

    history/alerts.csv는 성과 분석을 위해 영구 누적되므로 장중 점검에 직접 사용하지 않는다.
    자료가 낡거나 날짜가 불분명하면 최신 스냅샷을 덮어쓰지 않는다.
    """
    if expected_date is None:
        expected_date = expected_base_date(now).isoformat()
    if base_date != expected_date:
        print(f"장중 후보 갱신 건너뜀: 당일 KRX 기준일 불일치 (실제 {base_date}, 예상 {expected_date})")
        return False
    run_at = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    count = len(results)
    if len({str(r["code"]).zfill(6) for r in results}) != count:
        print("장중 후보 갱신 건너뜀: 종목코드 중복 발생")
        return False
    rows = []
    for r in results:
        if str(r.get("date")) != base_date:
            print("장중 후보 갱신 건너뜀: 종목별 기준일 불일치", r.get("code"))
            return False
        rows.append({"run_at": run_at, "base_date": base_date, "source": source,
                     "candidate_count": count, "code": str(r["code"]).zfill(6), "name": r["name"],
                     "close": r["close"], "n_conds": r.get("n_best", len(r["hits"])),
                     "pullback2": "Y" if r.get("pullback") else "N",
                     "box_hi": r["box_hi"], "box_lo": r["box_lo"],
                     "avg_val": r["avg_val"], "avg_vol": r["avg_vol"],
                     "inst_amt": r.get("inst_amt10", r["inst_amt"]),
                     "conds": ",".join(map(str, r["hits"]))})
    if not rows:
        # 정상 조회 결과가 0종목이어도 종전 후보가 오전에 되살아나면 안 된다.
        rows.append({"run_at": run_at, "base_date": base_date, "source": source,
                     "candidate_count": 0, "code": "", "name": ""})
    path = EVENING_SNAPSHOT_PATH
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        pd.DataFrame(rows, columns=EVENING_SNAPSHOT_COLS).to_csv(tmp, index=False, encoding="utf-8-sig")
        os.replace(tmp, path)
        print(f"장중 후보 스냅샷 저장: 기준일 {base_date} / 마지막 정상 검색 {run_at} / {count}종목")
        return True
    except Exception as e:
        print("장중 후보 스냅샷 저장 실패:", type(e).__name__, str(e)[:160])
        return False


def load_evening_snapshot():
    """전날 최종 검색 스냅샷 반환. 파일이 없거나 잘못되면 누적 history로 대체하지 않는다."""
    if not os.path.isfile(EVENING_SNAPSHOT_PATH):
        print("장중 후보 스냅샷 없음: 첫 정상 저녁 검색 실행 후 자동 생성됩니다.")
        return None
    try:
        df = pd.read_csv(EVENING_SNAPSHOT_PATH, encoding="utf-8-sig", dtype=str, keep_default_na=False)
        if df.empty or not set(EVENING_SNAPSHOT_COLS).issubset(df.columns):
            raise ValueError("스냅샷 내용/열 구성 오류")
        dates = set(df["base_date"])
        runs = set(df["run_at"])
        counts = set(df["candidate_count"])
        if len(dates) != 1 or len(runs) != 1 or len(counts) != 1:
            raise ValueError("서로 다른 실행 기록이 섞여 있음")
        expected_count = int(next(iter(counts)))
        df = df.loc[df["code"].str.strip() != ""].copy()
        df["code"] = df["code"].str.zfill(6)
        if len(df) != expected_count or df["code"].duplicated().any():
            raise ValueError(f"후보 개수 불일치: 기대 {expected_count} / 실제 {len(df)}")
        for col in EVENING_SNAPSHOT_NUM_COLS:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        if len(df) and df[["close", "box_hi", "box_lo", "avg_val", "avg_vol"]].isna().any().any():
            raise ValueError("후보 가격/박스/거래대금 누락")
        return next(iter(dates)), next(iter(runs)), df
    except Exception as e:
        print("장중 후보 스냅샷 읽기 실패:", type(e).__name__, str(e)[:160])
        return None


def signal_group_of(result):
    """동일한 검색신호를 A일반 / B눌림목 / C반등시도로 배타적으로 구분."""
    if result.get("pullback_rebound") or result.get("pullback_stage") == "반등 시도":
        return "C"
    if result.get("pullback") or result.get("pullback_stage") == "눌림목 후보":
        return "B"
    return "A"


def record_history(df, results):
    """오늘 알림 종목을 기록 (같은 기준일+종목은 한 번만)"""
    # 검색 기준이 변경된 경우 동일 날짜·종목이라도 새 기준으로 별도 기록한다.
    seen = set(zip(df["base_date"], df["code"], df["basis"]))
    rows = []
    for r in results:
        key = (r["date"], r["code"], BASIS_MODE)
        if key in seen:
            # 동일 검색 기준의 수동 재실행 시 '눌림목' 판정만 갱신. 기존 수익률·검색 이력은 유지.
            matches = df.index[(df["base_date"] == r["date"]) & (df["code"] == r["code"])
                               & (df["basis"] == BASIS_MODE)]
            for idx in matches:
                df.at[idx, "pullback2"] = "Y" if r.get("pullback") else "N"
                df.at[idx, "pullback_method"] = PULLBACK_METHOD
                df.at[idx, "pullback_stage"] = r.get("pullback_stage", "")
                df.at[idx, "signal_group"] = signal_group_of(r)
                df.at[idx, "pullback_support"] = r.get("pullback_support", "")
                for field in ("pullback_peak_days", "pullback_rise", "pullback_drop"):
                    df.at[idx, field] = r.get(field)
            continue
        seen.add(key)
        rows.append({
            "base_date": r["date"], "code": r["code"], "name": r["name"],
            "conds": ",".join(map(str, r["hits"])), "n_conds": r.get("n_best", len(r["hits"])),
            "basis": BASIS_MODE, "conds_vol": ",".join(map(str, r.get("hits_vol", []))),
            "conds_val": "",  # 이전의 전체 거래대금 조건과 혼동하지 않도록 분리
            "conds_inst": ",".join(map(str, r.get("hits_val", []))),
            "avg_val": round(r.get("avg_val", float("nan")), 1), "avg_inst_val": round(r.get("avg_inst_val", float("nan")), 2),
            "avg_vol": round(r.get("avg_vol", float("nan"))),
            "box_hi": round(r.get("box_hi", float("nan")), 1), "box_lo": round(r.get("box_lo", float("nan")), 1),
            "inst_streak": r.get("inst_sign", 0) * r.get("inst_streak", 0),
            "close": r["close"], "box_pos": round(r["box_pos"], 1),
            "ma_label": r["ma_label"] or "", "ma_chg": (round(r["ma_chg"], 2)
                                                        if r["ma_chg"] is not None else None),
            "ma_strict": r["ma_strict"], "above_ma": "" if r["above_ma"] is None
            else ("Y" if r["above_ma"] else "N"),
            "ma_gap": (round(r["ma_gap"], 2) if r.get("ma_gap") is not None else None),
            "spike_dir": r["spike_dir"], "pullback2": "Y" if r.get("pullback") else "N",
            "pullback_method": PULLBACK_METHOD,
            "pullback_stage": r.get("pullback_stage", ""),
            "signal_group": signal_group_of(r),
            "pullback_support": r.get("pullback_support", ""),
            "pullback_peak_days": r.get("pullback_peak_days"),
            "pullback_rise": round(r["pullback_rise"], 2) if r.get("pullback_rise") is not None else None,
            "pullback_drop": round(r["pullback_drop"], 2) if r.get("pullback_drop") is not None else None,
            "inst_amt": round(r["inst_amt"], 1),
            "inst_src": "KRX실제" if r.get("inst_amt_act") else "추정",
            "inst_amt_est": round(r.get("inst_amt_est", r["inst_amt"]), 1),
            "r5": None, "r10": None, "r20": None,
        })
    if rows:
        new_rows = pd.DataFrame(rows, columns=HIST_COLS)
        # 빈 열만 존재하는 프레임 합치기 경고 예방 및 구형 이력 컬럼 보존.
        if df.empty:
            df = new_rows
        else:
            df = pd.concat([df, new_rows], ignore_index=True)
        for c in NUM_COLS:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def update_returns(df):
    """알림일 종가 대비 5/10/20거래일 뒤 수익률을 채움 (아직 비어 있는 것만)"""
    today = dt.datetime.now(KST).date()
    pending = []
    for idx, row in df.iterrows():
        if not pd.isna(row["r20"]):
            continue
        try:
            age = (today - dt.date.fromisoformat(row["base_date"])).days
        except Exception:
            continue
        if 7 <= age <= 60:
            pending.append(idx)
    if not pending:
        return df
    for code in sorted(set(df.loc[pending, "code"])):
        hist = get_history(code, 70)
        if hist is None:
            continue
        dates, closes = list(hist["date"]), list(hist["close"])
        for idx in [i for i in pending if df.at[i, "code"] == code]:
            bd = df.at[idx, "base_date"].replace("-", "")
            if bd not in dates:
                continue
            i0 = dates.index(bd)
            base = closes[i0]
            if not base or pd.isna(base):
                continue
            for n, col in ((5, "r5"), (10, "r10"), (20, "r20")):
                if pd.isna(df.at[idx, col]) and i0 + n < len(closes):
                    df.at[idx, col] = round((closes[i0 + n] / base - 1) * 100, 2)
    return df


def stats_line(label, sub):
    parts = []
    for col, nm in (("r5", "5일"), ("r10", "10일"), ("r20", "20일")):
        s = sub[col].dropna()
        if len(s) < MIN_SAMPLE:
            parts.append(f"{nm} 표본부족({len(s)})")
        else:
            parts.append(f"{nm} {s.mean():+.1f}% (승률 {(s > 0).mean() * 100:.0f}%, n={len(s)})")
    return f"<b>{esc(label)}</b>\n   " + " | ".join(parts)


def build_performance_message(df):
    ev = df[df["r5"].notna()]
    if ev.empty:
        return None

    def has_cond(k):
        return df["conds"].apply(lambda s: str(k) in str(s).split(","))

    g = df["ma_gap"]  # 종가의 60일선 대비 거리(%)

    def has_basis(col, k=None):
        if k is None:
            return df[col].apply(lambda s: str(s).strip() != "")
        return df[col].apply(lambda s: str(k) in str(s).split(","))

    v_any, a_any = has_basis("conds_vol"), has_basis("conds_val")
    inst_any = has_basis("conds_inst")
    groups = [
        ("【신규】 기관 순매수금액 기준 통과", df[inst_any]),
        ("조건1 · 기관 순매수금액", df[has_basis("conds_inst", 1)]),
        ("조건2 · 기관 순매수금액", df[has_basis("conds_inst", 2)]),
        ("조건3 · 기관 순매수금액", df[has_basis("conds_inst", 3)]),
        ("【기준 비교】 거래량 기준 통과", df[v_any]),
        ("【기준 비교】 거래대금 기준 통과", df[a_any]),
        ("【기준 비교】 두 기준 모두 통과", df[v_any & a_any]),
        ("【기준 비교】 거래량만 통과", df[v_any & ~a_any]),
        ("【기준 비교】 거래대금만 통과", df[a_any & ~v_any]),
        ("조건1 · 거래량 기준", df[has_basis("conds_vol", 1)]),
        ("조건1 · 거래대금 기준", df[has_basis("conds_val", 1)]),
        ("조건2 · 거래량 기준", df[has_basis("conds_vol", 2)]),
        ("조건2 · 거래대금 기준", df[has_basis("conds_val", 2)]),
        ("조건3 · 거래량 기준", df[has_basis("conds_vol", 3)]),
        ("조건3 · 거래대금 기준", df[has_basis("conds_val", 3)]),
        ("전체 알림 종목", df),
        ("조건1", df[has_cond(1)]), ("조건2", df[has_cond(2)]), ("조건3", df[has_cond(3)]),
        ("🔴 3개 조건 충족", df[df["n_conds"] >= 3]),
        ("🟠 2개 조건 충족", df[df["n_conds"] == 2]),
        ("60일선 상승", df[df["ma_label"] == "상승"]),
        ("60일선 횡보", df[df["ma_label"] == "횡보"]),
        ("60일선 하락", df[df["ma_label"] == "하락"]),
        ("60일선 엄격 상승", df[df["ma_strict"] == "up"]),
        ("급증일 매수세 우위", df[df["spike_dir"] == "매수세 우위"]),
        ("급증일 매도세 우위", df[df["spike_dir"] == "매도세 우위"]),
        ("박스 상단(67%↑)", df[df["box_pos"] >= 67]),
        ("박스 하단(33%↓)", df[df["box_pos"] <= 33]),
        ("⭐ 눌림목 후보 (신기준)", df[(df["pullback2"] == "Y") &
                                    (df["pullback_method"] == PULLBACK_METHOD)]),
        ("↗ 반등 시도 (신기준)", df[(df["pullback_stage"] == "반등 시도") &
                                  (df["pullback_method"] == PULLBACK_METHOD)]),
        ("눌림목 아닌 종목 (신기준 비교용)", df[(df["pullback2"] == "N") &
                                          (df["pullback_method"] == PULLBACK_METHOD)]),
        ("종가 60일선 대비 -10% 이하", df[g <= -10]),
        ("종가 60일선 대비 -10~-3%", df[(g > -10) & (g <= -3)]),
        ("종가 60일선 대비 -3~0%", df[(g > -3) & (g <= 0)]),
        ("종가 60일선 대비 0~+3%", df[(g > 0) & (g <= 3)]),
        ("종가 60일선 대비 +3~+10%", df[(g > 3) & (g <= 10)]),
        ("종가 60일선 대비 +10% 초과", df[g > 10]),
    ]
    lines = ["📈 <b>성과 기록</b> | 과거 알림 종목의 이후 수익률",
             f"누적 기록 {len(df)}건 / 5일 경과 {len(ev)}건",
             "알림 기준일 종가 대비 · 수수료/세금 미반영",
             "━━━━━━━━━━━━━━"]
    for label, sub in groups:
        lines.append(stats_line(label, sub))
    lines.append("")
    lines.append("※ 표본이 적으면 우연일 수 있습니다. 참고용이며 매수 추천이 아닙니다.")
    return "\n".join(lines)



# ---------------------------------------------------------------- 주간 3그룹 성과 검증
WEEKLY_COLS = ["report_date", "basis", "pullback_method", "group", "horizon",
               "unique_signals", "repeats_excluded", "sample_n", "avg_return_pct",
               "win_rate_pct", "lookback_days", "cooldown_sessions"]
WEEKLY_LABELS = {"A": "A 일반 검색", "B": "B ⭐ 눌림목 후보", "C": "C ↗ 반등 시도"}


def weekly_report_already_sent(report_date):
    if not os.path.exists(WEEKLY_PATH):
        return False
    try:
        df = pd.read_csv(WEEKLY_PATH, encoding="utf-8-sig", dtype=str)
        needed = {"report_date", "basis", "pullback_method", "group", "horizon"}
        if not needed.issubset(df.columns):
            return False
        same = (df["report_date"] == report_date) & (df["basis"] == BASIS_MODE) & \
               (df["pullback_method"] == PULLBACK_METHOD)
        return len(df.loc[same]) >= 9  # 3개 그룹 × 3개 기간이 기록된 경우만 중복 발송 방지
    except Exception as e:
        raise RuntimeError(f"주간 보고 이력 검증 실패, 중복 발송 방지: {type(e).__name__}: {str(e)[:120]}") from e


def save_weekly_snapshot(records):
    """텔레그램 발송 성공 후에만 보고 이력을 기록한다. 재실행 중복 전송 방지."""
    os.makedirs(os.path.dirname(WEEKLY_PATH) or ".", exist_ok=True)
    df = pd.DataFrame(records, columns=WEEKLY_COLS)
    if os.path.exists(WEEKLY_PATH):
        try:
            prev = pd.read_csv(WEEKLY_PATH, encoding="utf-8-sig", dtype=str)
            prev = prev.reindex(columns=WEEKLY_COLS)
            df = pd.concat([prev, df], ignore_index=True)
        except Exception as e:
            print("기존 주간 보고 이력 읽기 실패 (원본 보존):", e)
            return False
    temp = WEEKLY_PATH + ".tmp"
    df.to_csv(temp, index=False, encoding="utf-8-sig")
    os.replace(temp, WEEKLY_PATH)
    return True


def load_weekly_trading_sessions(reference_date):
    """KRX 실제 거래일을 충분한 기간(180일+중복판정 40일) 확보한다."""
    begin = reference_date - dt.timedelta(days=WEEKLY_LOOKBACK_DAYS + 45)
    stock = krx_import()
    if stock is None:
        return []
    for code in ("005930", "000660"):
        try:
            raw = stock.get_market_ohlcv_by_date(begin.strftime("%Y%m%d"),
                                                  reference_date.strftime("%Y%m%d"), code)
            if raw is None or raw.empty or "종가" not in raw.columns:
                continue
            dates = sorted(set(d.strftime("%Y%m%d") for d in raw.index))
            if len(dates) >= 110 and dates[-1] >= (reference_date - dt.timedelta(days=7)).strftime("%Y%m%d"):
                return dates
        except Exception as exc:
            print("주간 거래일 데이터 조회 오류:", type(exc).__name__, _tg_error(exc))
    print("주간 보고 보류: 180일 비교에 필요한 거래일 달력이 불완전합니다")
    return []

def build_weekly_performance_message(history, report_date, sessions):
    """최초 그룹 신호의 수익률. 동일 코드×그룹의 20거래일 내 반복은 제외."""
    if not sessions:
        raise ValueError("KRX 거래일 목록을 확보하지 못했습니다. 20거래일 중복 보정을 생략할 수 없습니다.")
    pos = {d: n for n, d in enumerate(sessions)}
    floor = (report_date - dt.timedelta(days=WEEKLY_LOOKBACK_DAYS)).strftime("%Y%m%d")
    # 집계 시작일 직전 20거래일의 신호도 중복 여부 확인에 사용한다.
    # 그렇지 않으면 180일 경계 직후 반복된 신호를 새 신호로 잘못 셀 수 있다.
    seed_floor = (report_date - dt.timedelta(days=WEEKLY_LOOKBACK_DAYS + 40)).strftime("%Y%m%d")
    df = history.copy()
    dates = df["base_date"].astype(str).str.replace("-", "", regex=False)
    choose = (df["basis"] == BASIS_MODE) & (df["pullback_method"] == PULLBACK_METHOD) & \
             df["signal_group"].isin(("A", "B", "C")) & (dates >= seed_floor) & \
             (dates <= report_date.strftime("%Y%m%d"))
    df = df.loc[choose].copy()
    df["session_date"] = dates.loc[choose]
    df = df.sort_values(["session_date", "code", "signal_group"])
    selected = {g: [] for g in WEEKLY_LABELS}
    repeats = {g: 0 for g in WEEKLY_LABELS}
    last_seen = {}  # (종목, A/B/C) -> 실제 거래일 인덱스
    skipped_calendar = 0
    for _, row in df.iterrows():
        d = row["session_date"]
        if d not in pos:
            if d >= floor:
                skipped_calendar += 1
            continue
        group = row["signal_group"]
        key = (row["code"], group)
        last_idx = last_seen.get(key)
        if last_idx is not None and pos[d] - last_idx <= WEEKLY_COOLDOWN_SESSIONS:
            if d >= floor:
                repeats[group] += 1
            continue
        last_seen[key] = pos[d]
        if d >= floor:
            selected[group].append(row)

    lines = ["📊 <b>Stock Alarm | 금요일 신호 성과 비교</b>",
             f"기준 {report_date.isoformat()} · 최근 {WEEKLY_LOOKBACK_DAYS}일 / 현재 검색·눌림목 버전",
             "수익률: 신호일 종가 → 5·10·20거래일 후 종가",
             "━━━━━━━━━━━━━━━━━━"]
    snapshots = []
    for group, label in WEEKLY_LABELS.items():
        subset = selected[group]
        lines.append(f"<b>{label}</b> | 독립 신호 {len(subset)}건 (반복 제외 {repeats[group]}건)")
        for n, col in ((5, "r5"), (10, "r10"), (20, "r20")):
            values = pd.to_numeric(pd.Series([
                r.get(col) if (r.get("session_date") in pos and
                              pos[r.get("session_date")] + n < len(sessions) and
                              sessions[pos[r.get("session_date")] + n] <= report_date.strftime("%Y%m%d"))
                else None for r in subset], dtype="object"), errors="coerce").dropna()
            size = len(values)
            avg = round(float(values.mean()), 2) if size else None
            win = round(float((values > 0).mean()) * 100, 1) if size else None
            note = " · 표본부족" if size < WEEKLY_MIN_RELIABLE else ""
            lines.append(f"  {n}일: {avg:+.2f}% / 상승 {win:.0f}% (n={size}){note}" if size else f"  {n}일: 집계 대기 (n=0)")
            snapshots.append({"report_date": report_date.isoformat(), "basis": BASIS_MODE,
                              "pullback_method": PULLBACK_METHOD, "group": group, "horizon": n,
                              "unique_signals": len(subset), "repeats_excluded": repeats[group],
                              "sample_n": size, "avg_return_pct": avg, "win_rate_pct": win,
                              "lookback_days": WEEKLY_LOOKBACK_DAYS,
                              "cooldown_sessions": WEEKLY_COOLDOWN_SESSIONS})
        lines.append("")
    if skipped_calendar:
        lines.append(f"※ 거래일 검증 불가로 제외된 과거 기록: {skipped_calendar}건")
    lines.extend(["동일 종목·동일 그룹은 20거래일 이내 최초 신호만 집계합니다.",
                  "서로 다른 그룹의 동일 종목은 각각 집계될 수 있어 독립 표본은 아닙니다.",
                  "기존 검색/눌림목 판정 버전은 제외합니다. 30건 미만은 참고용입니다.",
                  "종가 기준 관찰 수익률이며 실제 알림 수신 후 매수 수익률이 아닙니다."])
    return "\n".join(lines), snapshots


def due_weekly_report_date(now, base_date, sessions):
    """가장 최근 완료된 주의 마지막 거래일: 금요일 휴장도 지원."""
    if not sessions:
        return None
    base = dt.date.fromisoformat(base_date)
    today = now.date()
    this_monday = today - dt.timedelta(days=today.weekday())
    if today.weekday() >= 4:
        week_start = this_monday
    else:
        week_start = this_monday - dt.timedelta(days=7)
    week_end = week_start + dt.timedelta(days=6)
    # 당일 KRX가 수신되지 않은 금요일에는 지난주 보고만 복구하고 이번주는 보류.
    if today.weekday() == 4 and base < today:
        week_start -= dt.timedelta(days=7)
        week_end -= dt.timedelta(days=7)
    candidates = [dt.datetime.strptime(d, "%Y%m%d").date() for d in sessions
                  if week_start <= dt.datetime.strptime(d, "%Y%m%d").date() <= week_end
                  and dt.datetime.strptime(d, "%Y%m%d").date() <= base]
    return max(candidates) if candidates else None


def send_friday_performance(history, now, base_date):
    """누락된 가장 최근 주간 성과 보고를 이후 정상 검색에서 1회 복구한다."""
    if not SEND_WEEKLY_PERFORMANCE:
        return False
    # 전체 검색이 정상 기준일일 때만 주간 보고 발송 (과거 자료 재조회는 제외).
    expected = expected_base_date(now).isoformat()
    if base_date != expected:
        print("주간 보고 보류: KRX 기준일이 예상 거래일과 다름", base_date, expected)
        return False
    base = dt.date.fromisoformat(base_date)
    sessions = load_weekly_trading_sessions(base)
    if not sessions:
        print("주간 보고 생략: KRX 실제 거래일 조회 실패")
        return False
    report_date = due_weekly_report_date(now, base_date, sessions)
    if report_date is None or (now.date() - report_date).days > 14:
        return False
    if weekly_report_already_sent(report_date.isoformat()):
        print("주간 성과 보고는 이미 발송되었습니다:", report_date)
        return True
    message, snapshots = build_weekly_performance_message(history, report_date, sessions)
    if len(message) > 3800:
        print("주간 성과 보고 보류: 메시지 길이 초과", len(message))
        return False
    if now.date() != report_date:
        message = "📌 <b>미발송 주간 성과 보고 복구</b>\n" + message
    if tg_send(message, use_html=True):
        if not save_weekly_snapshot(snapshots):
            raise RuntimeError("주간 보고 전송 성공했으나 CSV 기록 실패 — 재실행 시 중복 가능")
        print("주간 성과 보고 전송 및 기록 완료:", report_date)
        return True
    return False


# ---------------------------------------------------------------- 텔레그램
def _tg_error(value):
    """비밀 토큰과 채팅 ID를 GitHub 로그에 출력하지 않도록 마스킹."""
    message = str(value)
    for secret in (TG_TOKEN, TG_CHAT_ID):
        if secret:
            message = message.replace(secret, "***")
    return message[:200]


def tg_send(text, use_html=False):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("[오류] 텔레그램 토큰/채팅ID(Secrets)가 설정되지 않았습니다.")
        return False
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    data = {"chat_id": TG_CHAT_ID, "text": text, "disable_web_page_preview": True}
    if use_html:
        data["parse_mode"] = "HTML"
    for attempt in range(1, 4):
        try:
            r = requests.post(url, data=data, timeout=15)
            body = r.json() if r.status_code == 200 else {}
            if r.status_code == 200 and isinstance(body, dict) and body.get("ok") is True:
                print(f"텔레그램 문자 전송 성공 ({attempt}/3회 시도)")
                time.sleep(1)
                return True
            print("텔레그램 문자 전송 실패:", r.status_code, _tg_error(r.text))
            retry_after = 0
            if r.status_code == 429:
                try:
                    retry_after = int(r.json().get("parameters", {}).get("retry_after", 0))
                except (ValueError, TypeError, AttributeError):
                    pass
        except Exception as e:
            print("텔레그램 문자 전송 오류:", _tg_error(e))
            retry_after = 0
        if attempt < 3:
            time.sleep(min(max(2 * attempt, retry_after), 60))
    return False

def tg_send_long(text, use_html=False):
    """줄 단위로 4000자 이하로 나눠 전송"""
    chunk = ""
    sent = True
    for line in text.split("\n"):
        if len(chunk) + len(line) + 1 > 3800 and chunk:
            sent = tg_send(chunk, use_html=use_html) and sent
            chunk = ""
        chunk += line + "\n"
    if chunk.strip():
        sent = tg_send(chunk, use_html=use_html) and sent
    return sent


def send_plain(text):
    """오류/안내용 일반 텍스트 메시지"""
    tg_send(text[:3800], use_html=False)


def send_blocks(header, blocks, footer=""):
    """제목 + 종목 블록들을 4000자 이하로 나눠 전송"""
    chunks, cur = [], header
    for b in blocks:
        if len(cur) + len(b) + 2 > 3500:
            chunks.append(cur)
            cur = "(이어서)\n"
        cur += "\n" + b
    if footer:
        cur += "\n\n" + footer
    chunks.append(cur)
    ok = True
    for c in chunks:
        ok = tg_send(c, use_html=True) and ok
    return ok


def esc(s):
    return htmllib.escape(str(s))


COND_INFO = {
    1: ("🟢", "조건1", f"전반 5일 기관 순매수 평균 ≥{COND1_FIRST_MIN_EOK:g}억, 후반 5일 평균 +{COND1_RATIO*100:.0f}% 이상"),
    2: ("🟡", "조건2", f"최근 10일 중 전일 대비 기관 순매수금액 증가 {COND2_RISE_DAYS}회 이상(비연속)"),
    3: ("🔴", "조건3", f"최근 10일 평균의 {COND3_MULT:g}배·일별 최소 {MIN_INST_SPIKE_EOK:g}억 이상 순매수 {COND3_COUNT}회 이상"),
}


def value_src_text():
    if VALUE_SRC["actual"] and VALUE_SRC["actual"] >= VALUE_SRC["est"]:
        return "거래소 제공 거래대금 사용"
    return "종가×거래량으로 추정 (거래소 제공값 없음)"


def tier(r):
    """동시 충족 조건 수에 따른 강조 단계: 3개=🔴, 2개=🟠, 1개=없음"""
    n = r.get("n_best", len(r["hits"]))
    if n >= 3:
        return "🔴", "3개 조건 모두 충족"
    if n == 2:
        return "🟠", "2개 조건 충족"
    return "", ""


def box_label(pos):
    return "하단" if pos < 33 else ("중단" if pos < 67 else "상단")


def fmt_cond1_ratio(v):
    """조건1 표시값 포맷. 전반 5일 평균이 매우 작을 때 증가율이 과도하게 커질 수 있어
    1,000% 이상은 배수로 축약해 표기한다. 예) +103030% -> 1,031배
    """
    if v != v:
        return "–"
    if abs(v) >= 1000:
        mult = 1 + v / 100.0
        return f"{mult:,.0f}배"
    return f"{v:+.0f}%"


def metric_of(r, basis, k):
    """(표시 문자열, 통과 여부) - basis: 'vol' 또는 'val'"""
    m = r["m"][basis]
    on = BASIS_ON[basis]
    if k == 1:
        v = m["ratio"]
        if m.get("first5_avg_eok", COND1_FIRST_MIN_EOK) < COND1_FIRST_MIN_EOK:
            return f"전반<{COND1_FIRST_MIN_EOK:g}억", False
        return fmt_cond1_ratio(v), (on and v == v and v >= COND1_RATIO * 100)
    if k == 2:
        return f"{m['rise_days']}회", (on and m["rise_days"] >= COND2_RISE_DAYS)
    return f"{m['spikes']}회", (on and m["spikes"] >= COND3_COUNT)


def detail_line(k, r):
    label = {1: "증가율(후반5일/전반5일)", 2: "10일 중 증가 횟수", 3: "급증"}[k]
    parts = []
    for basis, nm in (("val", "기관 순매수금액"),):
        if not BASIS_ON[basis]:
            continue
        txt, ok = metric_of(r, basis, k)
        parts.append(f"{nm} <b>{txt}</b>{' ✅' if ok else ''}")
    extra = ""
    if k == 3:
        extra = f" (▲{r['spike_up']} ▼{r['spike_dn']} → <b>{r['spike_dir']}</b>)"
    return f"📈 {label}: " + " · ".join(parts) + extra


def spike_line(r):
    if r["spikes"] < 1:
        return ""
    return (f"📊 급증일 {r['spikes']}회: ▲{r['spike_up']} ▼{r['spike_dn']} "
            f"→ <b>{r['spike_dir']}</b>\n")


def ma_line(r):
    lab = r.get("ma_label")
    pos = ""
    if r.get("ma_gap") is not None:
        pos = f" · 종가 60일선 대비 <b>{r['ma_gap']:+.1f}%</b>"
    elif r.get("above_ma") is not None:
        pos = " · 종가 60일선 " + ("위" if r["above_ma"] else "아래")
    if lab in (None, "부족"):
        return f"📈 60일선 방향 판정 불가(데이터 부족){pos}\n"
    icon = {"상승": "📈", "횡보": "➖", "하락": "📉"}[lab]
    s = f"{icon} 60일선 <b>{lab}</b> ({r['ma_chg']:+.1f}%) · 20일 중 {r['ma_up_days']}일 상승"
    if r["ma_strict"] == "up":
        s += " ✅엄격 상승"
    elif r["ma_strict"] == "down":
        s += " ⚠엄격 하락"
    return s + pos + "\n"


# 기술적 판단 라벨: 이미지 표기 색상 (주가 등락률의 빨강/파랑 규칙과 별개)
TECH_RED = (196, 37, 49)       # 상승 추세·상단
TECH_ORANGE = (224, 86, 29)    # 반등 시도: 빨강과 황토색 중간
TECH_OCHRE = (158, 101, 16)    # 눌림목 후보
TECH_BLACK = (35, 38, 43)     # 횡보·관망
TECH_BLUE = (40, 98, 188)     # 하락 추세·주의
TECH_GRAY = (112, 120, 131)   # 이력 부족


def tech_label(r):
    """조건표용 기술적 판단 라벨. 기존 판정 규칙은 유지하고 색상만 통일."""
    if r.get("pullback_rebound"):
        return "↗ 반등 시도", TECH_ORANGE
    if r.get("pullback"):
        return "⭐ 눌림목 후보", TECH_OCHRE
    ma = r.get("ma_label")
    pos = float(r.get("box_pos", 50) if r.get("box_pos") is not None else 50)
    gap = r.get("ma_gap")
    if ma == "상승" and pos >= 70:
        return "📈 상승 추세·상단", TECH_RED
    if ma == "상승":
        return "📈 상승 추세", TECH_RED
    if ma == "횡보":
        return "➖ 횡보·관망", TECH_BLACK
    if ma == "하락":
        if gap is not None and gap == gap and gap >= -5 and pos >= 50:
            return "↗ 반등 시도", TECH_ORANGE
        return "↘ 하락 추세·주의", TECH_BLUE
    return "판정 보류", TECH_GRAY


def hit_marks(r):
    """종목이 충족한 기관 검색 조건 번호를 명확히 표시한다."""
    hits = sorted({int(k) for k in r.get("hits", []) if str(k) in ("1", "2", "3")})
    return "·".join("①②③"[k - 1] for k in hits) if hits else "없음"


def hit_summary(r):
    hits = sorted({int(k) for k in r.get("hits", []) if str(k) in ("1", "2", "3")})
    return f"충족 {hit_marks(r)} ({len(hits)}개)"


def label_plain(label):
    """Pillow 한글 폰트로 그리는 이미지에 미지원 이모지 제거."""
    for prefix in ("📈 ", "⭐ ", "➖ ", "↗ ", "↘ "):
        label = label.replace(prefix, "")
    return label


def tech_guide_already_sent(week_id):
    if not os.path.exists(TECH_GUIDE_PATH):
        return False
    try:
        df = pd.read_csv(TECH_GUIDE_PATH, encoding="utf-8-sig", dtype=str)
    except Exception:
        return False
    if "week_id" not in df.columns or df.empty:
        return False
    return week_id in set(df["week_id"].dropna().astype(str))


def save_tech_guide_sent(week_id, base_date, sent_at):
    os.makedirs(os.path.dirname(TECH_GUIDE_PATH) or ".", exist_ok=True)
    row = pd.DataFrame([[week_id, base_date, sent_at]], columns=["week_id", "base_date", "sent_at"])
    if os.path.exists(TECH_GUIDE_PATH):
        try:
            prev = pd.read_csv(TECH_GUIDE_PATH, encoding="utf-8-sig", dtype=str)
            row = pd.concat([prev, row], ignore_index=True)
            row = row.drop_duplicates(subset=["week_id"], keep="last")
        except Exception:
            pass
    row.to_csv(TECH_GUIDE_PATH, index=False, encoding="utf-8-sig")
    return True


def send_weekly_tech_guide(now, base_date):
    """기술적 판단 라벨 기준 안내는 주 1회만 전송. 특정 요일 고정이 아니라 그 주 첫 정상 저녁 검색 때 발송."""
    if not SEND_WEEKLY_TECH_GUIDE:
        return
    today = now.date().isoformat()
    if base_date != today:
        print("기술 라벨 주간 안내 생략: 당일 KRX 기준일이 아닙니다:", base_date)
        return
    iso = now.isocalendar()
    week_id = f"{iso.year}-{iso.week:02d}"
    if tech_guide_already_sent(week_id):
        print("기술 라벨 주간 안내는 이미 발송되었습니다:", week_id)
        return
    msg = (
        "🏷 <b>기술적 판단, 이렇게 보세요 (주 1회)</b>\n"
        f"{week_id}주차 · {today}\n"
        "━━━━━━━━━━━━━━\n"
        "🔴 <b>상승 추세·상단</b> : 오름세이며 최근 가격대 위쪽\n"
        "🔴 <b>상승 추세</b> : 중기 주가 흐름이 올라가는 중\n"
        "🟠 <b>반등 시도</b> : 떨어졌다가 다시 올라가려는 모습\n"
        "🟡 <b>눌림목 후보</b> : 오른 뒤 잠시 쉬며 지지선 근처\n"
        "⚫ <b>횡보·관망</b> : 방향 없이 오르내리는 중\n"
        "🔵 <b>하락 추세·주의</b> : 중기 주가 흐름 하락, 주의 필요\n"
        "❔ <b>판정 보류</b> : 주가 이력 부족\n"
        "━━━━━━━━━━━━━━\n"
        "※ 참고 신호일 뿐, 실제 상승을 보장하지 않습니다."
    )
    if tg_send(msg, use_html=True):
        save_tech_guide_sent(week_id, base_date, now.strftime("%Y-%m-%d %H:%M:%S"))
        print("주간 기술 라벨 안내 전송 완료:", week_id)


def send_condition_messages(results, total, nodata, base_date, source_label=""):
    if COND_FORMAT in ("image", "both") and COND_IMAGE_STYLE == "grouped":
        ok = send_grouped_condition_messages(results, total, nodata, base_date, source_label)
        if COND_FORMAT == "image":
            return ok
    now = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    for k in (1, 2, 3):
        icon, title, desc = COND_INFO[k]
        items = [r for r in results if k in r["hits"]]
        items.sort(key=lambda r: r["inst_amt10"], reverse=True)  # 조건별 표: 최근 10일 기관 순매수 큰 순
        shown = items  # 전체 조건 충족 종목 표시(모바일 이미지는 페이지별 분할)
        n3 = sum(1 for r in items if len(r["hits"]) >= 3)
        n2 = sum(1 for r in items if len(r["hits"]) == 2)
        npb = sum(1 for r in items if r.get("pullback"))
        nrb = sum(1 for r in items if r.get("pullback_rebound"))
        tier_txt = ""
        if n3 or n2 or npb:
            parts = ([f"🔴 3개충족 {n3}"] if n3 else []) + ([f"🟠 2개충족 {n2}"] if n2 else []) \
                + ([f"⭐ 눌림목 {npb}"] if npb else []) + ([f"↗ 반등시도 {nrb}"] if nrb else [])
            tier_txt = " (" + " · ".join(parts) + ")"

        header = (f"{icon} <b>{title}</b> | {esc(desc)}\n"
                  f"🕘 {now}  |  📅 기준일 {esc(base_date)}\n"
                  f"🗂 출처: {esc(source_label)}\n"
                  f"{fresh_line()}"
                  f"🔎 검사 {total}종목 → <b>해당 {len(items)}종목</b>"
                  f"{tier_txt}\n"
                  f"↕ 최근 10거래일 기관 누적 순매수대금 큰 순 정렬\n"
                  f"━━━━━━━━━━━━━━")
        blocks = []
        for n, r in enumerate(shown, 1):
            icon_t, label_t = tier(r)
            mark = (f"{icon_t} " if icon_t else "") + ("⭐ " if r.get("pullback") else "")
            mark += "↗ " if r.get("pullback_rebound") else ""
            pb_line = (f"⭐ <b>{esc(r.get('pullback_stage') or '눌림목 후보')}</b> "
                       f"(선행 +{r['pullback_rise']:.1f}% → 고점 {r['pullback_peak_days']}일 전 → "
                       f"현재 -{r['pullback_drop']:.1f}% · {r['pullback_support']} 근접)\n"
                       if r.get("pullback") else "")
            strong_line = f"🎯 <b>{hit_summary(r)}</b>" + (f" · {label_t}" if icon_t else "") + "\n"
            blocks.append(
                f"{mark}<b>{n}. {esc(r['name'])}</b> ({esc(r['code'])})\n"
                f"{strong_line}"
                f"{pb_line}"
                f"💰 {r['close']:,}원  ·  📦 박스폭 {r['box']:.1f}%  ·  💵 전체 10일 평균 거래대금 {r['avg_val']:,.0f}억\n"
                f"🏦 기관 10일 일평균 순매수 {r['avg_inst_val']:+,.1f}억\n"
                f"🧭 박스 위치 {r['box_pos']:.0f}% ({box_label(r['box_pos'])})\n"
                f"🏷 기술적 판단 <b>{esc(tech_label(r)[0])}</b>\n"
                f"{detail_line(k, r)}\n"
                f"{spike_line(r) if k != 3 else ''}"
                f"{ma_line(r)}"
                f"🏦 기관 10일 순매수 <b>{r['inst_amt10']:+,.0f}억</b> ({r['inst_qty10']:+,.0f}주) · 연속 {inst_streak_text(r)}\n"
                f"──────────────")
        if not blocks:
            blocks.append("해당 종목이 없습니다.")
        footer = []
        if len(items) > len(shown):
            footer.append(f"… 외 {len(items) - len(shown)}종목 (상위 {len(shown)}개만 표시)")
        if k == 3:
            footer.append("🔴 = 조건 3개 모두 충족 / 🟠 = 조건 2개 충족 (규칙 기반 신호)\n"
                          f"⭐ = 눌림목 후보: 40일 내 선행 +{PULLBACK_RISE_MIN:g}%↑ / 고점 후 "
                          f"{PULLBACK_PEAK_DAYS_MIN}~{PULLBACK_PEAK_DAYS_MAX}일 / 고점 대비 "
                          f"-{PULLBACK_DROP_MIN:g}~-{PULLBACK_DROP_MAX:g}% / "
                          f"상승 60일선 + 20·60일선 ±{PULLBACK_MA_GAP:g}%\n"
                          f"↗ = 반등 시도: 눌림목 후보 중 전일 대비 상승 + 직전 {PULLBACK_REBOUND_DAYS}일 최고 종가 돌파\n"
                          "🧭 박스 위치: 0%=박스 하단, 100%=박스 상단 (종가 기준)\n"
                          "📊 급증일 방향: 급증일 종가가 전일보다 올랐으면 ▲, 내렸으면 ▼\n"
                          f"📈 60일선: 20일 변화율 ±{MA_FLAT_PCT:g}% 기준 / "
                          f"엄격=20일 중 {MA_STRICT_DAYS}일 이상 같은 방향")
            if nodata:
                footer.append(f"⚠ 자료 미흡/수집 실패 제외: {nodata}개")
            if NOTES_EXTRA["provisional"]:
                footer.append("※ " + NOTES_EXTRA["provisional"])
            footer.append(f"※ 조건 ①②③은 KRX 기관 순매수금액 기준, "
                          f"유동성은 전체 최근 10일 평균 거래대금 {MIN_AVG_VALUE_EOK:g}억 이상 / "
                          f"기관 10일 누적 순매수 양수 / ETF·레버리지·스팩·리츠 제외\n"
                          f"※ 거래대금: {value_src_text()}\n"
                          "※ 투자 판단과 책임은 본인에게 있습니다.")
        if COND_FORMAT in ("image", "both") and shown:
            caption_head = header.replace("\n━━━━━━━━━━━━━━", "")
            if send_condition_images(k, shown, len(items), total, nodata, base_date,
                                     source_label, caption_head, (n3, n2, npb), blocks):
                if COND_FORMAT == "image":
                    continue
            else:
                print(f"조건{k} 표 이미지를 만들거나 보내지 못해 글자 메시지로 대체합니다.")
        send_blocks(header, blocks, "\n".join(footer))


# ---------------------------------------------------------------- 조건 1·2·3 표 이미지
def wrap_px(draw, text, font, max_w):
    """픽셀 너비 기준 줄바꿈"""
    lines, cur = [], ""
    for ch in text:
        if draw.textlength(cur + ch, font=font) > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        lines.append(cur)
    return lines


DRED, PALE_RED = (176, 24, 24), (255, 223, 223)
PALE_BLUE, PALE_GOLD, WHITE = (221, 233, 255), (255, 241, 190), (255, 255, 255)


def draw_pill(d, text, font, x, cy, fg, bg, align="center", padx=10, pady=5):
    """글자 뒤에 둥근 배경(알약)을 그려 강조"""
    w = d.textlength(text, font=font)
    x0 = x if align == "left" else (x - w if align == "right" else x - w / 2)
    half = font.size * 0.62 + pady
    d.rounded_rectangle((x0 - padx, cy - half, x0 + w + padx, cy + half), radius=half, fill=bg)
    d.text((x0, cy), text, font=font, fill=fg, anchor="lm")


def draw_star(d, cx, cy, r, fill):
    import math
    pts = []
    for i in range(10):
        ang = -math.pi / 2 + i * math.pi / 5
        rad = r if i % 2 == 0 else r * 0.45
        pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    d.polygon(pts, fill=fill)


def render_condition_image(k, chunk, start_rank, n_items, n_hidden, total, nodata, base_date, source_label, badges=None):
    """조건 k 의 종목 표(PNG 바이트). 통과·신호 부분을 알약/막대로 강하게 강조. 글꼴/Pillow 가 없으면 None"""
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        print("Pillow 불러오기 실패:", e)
        return None
    f_title, f_sub = load_font(30, True), load_font(19)
    f_head, f_body, f_bold = load_font(17), load_font(21), load_font(22, True)
    f_small, f_badge = load_font(15), load_font(18, True)
    if not all([f_title, f_sub, f_head, f_body, f_bold, f_small, f_badge]):
        print("한글 글꼴을 찾지 못했습니다.")
        return None

    RED, BLUE, INK, GRAY = (214, 40, 40), (40, 98, 214), (29, 29, 31), (165, 170, 178)
    ORANGE, GOLD = (245, 140, 30), (232, 176, 20)
    LINE, HEAD_BG, PINK = (232, 234, 238), (246, 247, 249), (253, 230, 230)
    ROWBG, ROWBG2, ROWGOLD = (255, 255, 255), (249, 250, 252), (255, 246, 214)
    W, ROW, TOP_H, HEAD_H = 1280, 52, 132, 70
    actual10 = bool(chunk) and all(r.get("inst_amt_act") for r in chunk)
    amt10_txt = ("기관 10일 = KRX 기관합계 순매수 거래대금(실제 체결금액)의 최근 10일 합계" if actual10
                 else "기관 10일 = 기관 일별 순매수 수량×종가의 최근 10일 합계(추정)")
    notes = [f"빨강 알약 = KRX 기관 순매수금액 조건 충족 / 유동성 기준: 전체 10일 일평균 거래대금 {MIN_AVG_VALUE_EOK:g}억 이상 / "
             "박스 위치 0%=하단, 100%=상단",
             amt10_txt + ", 기관 기본 필터=10일 순매수 양수 / 기관 연속 = 최근일부터 연속 순매수(빨강)·순매도(파랑) 일수 / ETF·레버리지·스팩·리츠 제외 / "
             "매수 추천이 아니며 투자 판단과 책임은 본인에게 있습니다"]
    if NOTES_EXTRA["provisional"]:
        notes.insert(1, NOTES_EXTRA["provisional"])
    if k == 1:
        notes.append(f"조건1 증가율은 전반 5일 순매수 평균 ≥{COND1_FIRST_MIN_EOK:g}억일 때만 계산합니다.")
    if n_hidden > 0:
        notes.append(f"외 {n_hidden}종목은 표시하지 않았습니다 (상위 {MAX_PER_CONDITION}개까지 표시)")
    if nodata:
        notes.append(f"자료 미흡/수집 실패로 제외된 종목 {nodata}개")
    tmp = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    foot_lines = []
    for t in notes:
        foot_lines += wrap_px(tmp, t, f_small, W - 48)
    H = TOP_H + HEAD_H + ROW * len(chunk) + 54 + 24 * len(foot_lines) + 14
    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    def tw(txt, font):
        return d.textlength(txt, font=font)

    def put(x, y, txt, font, color, align="left"):
        w = tw(txt, font)
        x0 = x if align == "left" else (x - w if align == "right" else x - w / 2)
        d.text((x0, y), txt, font=font, fill=color, anchor="lm")

    icon, title, desc = COND_INFO[k]
    # 제목 + 오른쪽 요약 배지 (3개 충족 / 2개 충족 / 눌림목 개수)
    d.rounded_rectangle((24, 22, 62, 60), radius=8, fill=(228, 236, 255))
    put(43, 41, str(k), f_bold, BLUE, "center")
    put(76, 41, f"조건{k}", f_title, INK)
    put(76 + tw(f"조건{k}", f_title) + 14, 45, desc, f_sub, GRAY)
    if badges:
        n3, n2, npb = badges
        x = W - 24
        for txt, cnt, bg, fg in ((f"눌림목 {npb}", npb, GOLD, INK), (f"2개 충족 {n2}", n2, ORANGE, WHITE),
                                 (f"3개 충족 {n3}", n3, RED, WHITE)):
            if cnt:
                w = tw(txt, f_badge)
                draw_pill(d, txt, f_badge, x - w - 12, 41, fg, bg, "left", padx=12, pady=5)
                x -= w + 24 + 10
    put(24, 84, f"기준일 {base_date}  ·  출처 {source_label}  ·  해당 {n_items}종목  ·  기관 10일 순매수 큰 순", f_small, GRAY)
    if FRESH and FRESH.get("lag", 0) > 0:
        put(24, 110, f"※ 최신 수급 미반영: 예상 기준일 {FRESH['expected']}, 실제 {FRESH['base']} ({FRESH['lag']}거래일 전 자료)", f_small, RED)
    elif FRESH:
        put(24, 110, "최신 자료 (예상 기준일과 일치)", f_small, GRAY)

    # 열 위치 (9개 열)
    C_RANK, C_SIG, X_NAME = 40, 78, 104
    R_PRICE, R_INST, C_STK = 392, 504, 612
    R_VOL, R_VAL = 730, 846
    R_BOXP, C_MA, R_GAP = 960, 1090, 1254
    sub = {1: "증가율", 2: "10일 중 증가", 3: "급증 횟수"}[k]
    y0 = TOP_H
    d.rectangle((0, y0, W, y0 + HEAD_H), fill=HEAD_BG)
    d.rectangle((402, y0, R_INST + 20, y0 + HEAD_H), fill=PINK)
    hy = y0 + HEAD_H // 2

    def head2(x, a, b, align, color=GRAY):
        put(x, hy - 12, a, f_head, color, align)
        put(x, hy + 12, b, f_head, color, align)

    put(C_RANK, hy, "#", f_head, GRAY, "center")
    put(X_NAME, hy, "종목명", f_head, GRAY)
    for vx in (92, 370, 470, 584, 690, 806, 922, 1048, 1192):
        d.line((vx, y0, vx, y0 + HEAD_H + ROW * len(chunk)), fill=(236, 238, 242), width=1)
    head2(R_PRICE, "현재가", "(원)", "right")
    head2(R_INST, "기관 10일", "(억)", "right", RED)
    head2(C_STK, "기관 연속", "순매수", "center")
    head2(R_VOL, "박스폭", "(%)", "right")
    head2(R_VAL, "기관 순매수", sub, "right")
    head2(R_BOXP, "박스 위치", "(0%=하단)", "right")
    head2(C_MA, "60일선", "(20일 변화)", "center")
    head2(R_GAP, "종가 vs", "지지선", "right")

    for i, r in enumerate(chunk):
        top = y0 + HEAD_H + i * ROW
        cy = top + ROW // 2
        n_best = r.get("n_best", len(r["hits"]))
        d.rectangle((0, top, W, top + ROW), fill=ROWGOLD if r.get("pullback") else (ROWBG if i % 2 == 0 else ROWBG2))
        d.rectangle((402, top, R_INST + 20, top + ROW), fill=PINK)
        d.line((0, top + ROW, W, top + ROW), fill=LINE, width=1)
        # 왼쪽 강조 막대: 빨강(3개 충족) / 주황(2개 충족), 눌림목은 금색 막대 추가
        bx = 0
        if n_best >= 3:
            d.rectangle((bx, top, bx + 9, top + ROW), fill=RED)
            bx += 11
        elif n_best == 2:
            d.rectangle((bx, top, bx + 9, top + ROW), fill=ORANGE)
            bx += 11
        if r.get("pullback"):
            d.rectangle((bx, top, bx + 9, top + ROW), fill=GOLD)

        put(C_RANK, cy, str(start_rank + i), f_body, GRAY, "center")
        # 신호 아이콘 (크게)
        marks = []
        if n_best >= 3:
            marks.append(("dot", RED))
        elif n_best == 2:
            marks.append(("dot", ORANGE))
        if r.get("pullback"):
            marks.append(("star", GOLD))
        for j, (kind, col) in enumerate(marks):
            cx = C_SIG + (j - (len(marks) - 1) / 2) * 28
            if kind == "dot":
                d.ellipse((cx - 10, cy - 10, cx + 10, cy + 10), fill=col)
            else:
                draw_star(d, cx, cy, 14, col)
        nm = ("↗ " if r.get("pullback_rebound") else "") + r["name"]
        while tw(nm, f_bold) > 210 and len(nm) > 2:
            nm = nm[:-1]
        if nm != r["name"]:
            nm = nm[:-1] + "…"
        put(X_NAME, cy, nm, f_bold, INK)

        put(R_PRICE, cy, f"{r['close']:,}", f_body, INK, "right")
        put(R_INST, cy, f"{r['inst_amt10']:+,.0f}", f_bold, DRED, "right")

        # 기관 연속: 알약 (10일 이상은 진한 면)
        sg, n_st = r.get("inst_sign", 0), r.get("inst_streak", 0)
        stxt = inst_streak_text(r)
        if sg > 0 and n_st:
            if n_st >= 10:
                draw_pill(d, stxt, f_bold, C_STK, cy, WHITE, RED, "center")
            else:
                draw_pill(d, stxt, f_bold, C_STK, cy, DRED, PALE_RED, "center")
        elif sg < 0 and n_st:
            if n_st >= 10:
                draw_pill(d, stxt, f_bold, C_STK, cy, WHITE, BLUE, "center")
            else:
                draw_pill(d, stxt, f_bold, C_STK, cy, BLUE, PALE_BLUE, "center")
        else:
            put(C_STK, cy, stxt, f_body, GRAY, "center")

        # 박스폭과 기관 순매수금액 조건의 지표를 분리하여 표시
        put(R_VOL, cy, f"{r['box']:.1f}%", f_body, INK, "right")
        txt, ok = metric_of(r, "val", k)
        if ok:
            draw_pill(d, txt, f_bold, R_VAL, cy, WHITE, RED, "right", padx=11)
        else:
            put(R_VAL, cy, txt, f_body, GRAY, "right")

        # 박스 위치: 상단은 빨강, 하단은 파랑으로 굵게
        lab = box_label(r["box_pos"])
        col = RED if lab == "상단" else (BLUE if lab == "하단" else INK)
        put(R_BOXP, cy, f"{r['box_pos']:.0f}% {lab}", f_bold if lab != "중단" else f_body, col, "right")

        # 60일선: 엄격 상승·하락은 알약
        ml = r.get("ma_label")
        if ml in ("상승", "횡보", "하락"):
            mtxt = f"{ml} {r['ma_chg']:+.1f}%"
            if r.get("ma_strict") == "up":
                draw_pill(d, mtxt, f_bold, C_MA, cy, DRED, PALE_RED, "center")
            elif r.get("ma_strict") == "down":
                draw_pill(d, mtxt, f_bold, C_MA, cy, BLUE, PALE_BLUE, "center")
            else:
                put(C_MA, cy, mtxt, f_body, RED if ml == "상승" else (BLUE if ml == "하락" else GRAY), "center")
        else:
            put(C_MA, cy, "–", f_body, GRAY, "center")

        # 후보는 실제로 가까운 지지선(20일/60일) 표시, 일반 종목은 60일선 거리 표시.
        gap60 = r.get("ma_gap")
        if r.get("pullback") and r.get("pullback_support"):
            support20 = r["pullback_support"] == "20일선"
            near_gap = r.get("ma20_gap") if support20 else gap60
            text = f"{'20일' if support20 else '60일'} {near_gap:+.1f}%"
            draw_pill(d, text, f_head, R_GAP, cy, INK, GOLD, "right", padx=6)
        elif gap60 is None:
            put(R_GAP, cy, "–", f_body, GRAY, "right")
        else:
            put(R_GAP, cy, f"60일 {gap60:+.1f}%", f_head,
                RED if gap60 > PULLBACK_MA_GAP else BLUE if gap60 < -PULLBACK_MA_GAP else GRAY,
                "right")

    # 범례 + 안내
    ly = y0 + HEAD_H + ROW * len(chunk) + 28
    x = 24
    d.ellipse((x, ly - 9, x + 18, ly + 9), fill=RED)
    put(x + 25, ly, "조건 3개 충족", f_small, INK)
    x += 25 + tw("조건 3개 충족", f_small) + 22
    d.ellipse((x, ly - 9, x + 18, ly + 9), fill=ORANGE)
    put(x + 25, ly, "조건 2개 충족", f_small, INK)
    x += 25 + tw("조건 2개 충족", f_small) + 22
    draw_star(d, x + 9, ly, 12, GOLD)
    put(x + 28, ly, "⭐ 눌림목 후보: 선행 상승→단기 조정→20·60일선 근접 / ↗ 반등 시도: 직전 3일 최고 종가 돌파", f_small, INK)
    fy = ly + 30
    for j, line in enumerate(foot_lines):
        put(24, fy + 24 * j, line, f_small, GRAY)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_condition_mobile_image(k, chunk, start_rank, n_items, n_hidden,
                                  total, nodata, base_date, source_label, badges=None):
    """스마트폰용 조건 결과. 종목별 4행 카드: 한 사진 8종목, 가로 중첩 없는 배치."""
    try:
        from PIL import Image, ImageDraw
    except Exception as exc:
        print("Pillow 불러오기 실패:", exc)
        return None
    # 동시 순매수표의 강조 글자(22 굵게)보다 작지 않게 모바일 수치를 표시한다.
    # 카드의 종목명·수급 수치는 기존 26 굵게를 유지해 가독성을 확보한다.
    ft = load_font(34, True)
    fb = load_font(26, True)
    f = load_font(22, True)
    fs = load_font(22, True)
    fm = load_font(18, True)
    if not all((ft, fb, f, fs, fm)):
        print("모바일 이미지용 한글 폰트를 찾지 못했습니다.")
        return None

    W, PAD, CARD_H, GAP, HEADER_H = 900, 24, 194, 12, 224
    RED, ORANGE, BLUE, INK = (190, 37, 43), (221, 117, 28), (43, 103, 184), (34, 42, 53)
    SUB, LINE, BG = (105, 119, 136), (226, 230, 236), (246, 248, 251)
    PALE_RED, PALE_GOLD = (255, 233, 233), (255, 249, 223)
    actual = bool(chunk) and all(r.get("inst_amt_act") for r in chunk)
    foot = ["왼쪽 띠: 빨강=3조건 · 주황=2조건 · 파랑=1조건 / 노랑 배경=눌림목",
            f"10일 기관 금액: {'KRX 실제 순매수금액 합계' if actual else '순매수수량×종가 추정'}",
            f"기본 필터: 박스 20일 ≤20% · 전체 거래대금 10일 평균 ≥{MIN_AVG_VALUE_EOK:g}억",
            "기관 10일 순매수 합계 양수 · 기관 조건 ①②③ 중 1개 이상 통과"]
    if k == 1:
        foot.append(f"조건1은 전반 5일 평균 기관 순매수 ≥{COND1_FIRST_MIN_EOK:g}억일 때만 판정")
    if NOTES_EXTRA.get("provisional"):
        foot.append(str(NOTES_EXTRA["provisional"]))
    if n_hidden:
        foot.append(f"그 외 {n_hidden}개 종목은 이미지 표시에서 제외")
    if nodata:
        foot.append(f"자료 미흡/수집 실패 제외: {nodata}종목")
    foot.append("※ 20시 확정 전 수급은 잠정치 · 투자 권유가 아닙니다")

    preview = ImageDraw.Draw(Image.new('RGB', (W, 20)))
    foot_lines = []
    for t in foot:
        foot_lines.extend(wrap_px(preview, t, fm, W-2*PAD))
    height = HEADER_H + (CARD_H + GAP)*len(chunk) + 35 + 27*len(foot_lines) + 16
    img = Image.new('RGB', (W, height), 'white')
    d = ImageDraw.Draw(img)

    def put(x, cy, msg, font, color=INK, align='left'):
        msg = str(msg)
        wt = d.textlength(msg, font=font)
        xx = x if align == 'left' else (x-wt if align == 'right' else x-wt/2)
        d.text((xx, cy), msg, font=font, fill=color, anchor='lm')

    def ellipsis(msg, font, max_width):
        msg = str(msg)
        if d.textlength(msg,font=font) <= max_width:
            return msg
        while msg and d.textlength(msg+'…',font=font) > max_width:
            msg = msg[:-1]
        return msg+'…'

    def pill_right(msg, x_right, cy, fg, fill):
        width = d.textlength(msg,font=fb)
        left = x_right-width-20
        d.rounded_rectangle((left-7,cy-19,x_right+7,cy+19),radius=17,fill=fill)
        put(x_right-3,cy,msg,fb,fg,'right')

    page_end = start_rank+len(chunk)-1
    d.rounded_rectangle((PAD,23,PAD+70,82),radius=14,fill=(225,235,250))
    put(PAD+35,52,str(k),ft,BLUE,'center')
    put(PAD+90,53,f"조건{k}",ft)
    put(W-PAD,53,f"{start_rank}~{page_end}위 / 전체 {n_items}종목",fs,SUB,'right')

    desc = {
        1: f"기관 후반5일 평균 +{COND1_RATIO*100:g}% · 전반5일 평균 ≥{COND1_FIRST_MIN_EOK:g}억원",
        2: f"최근 10일 중 기관 순매수금액 증가 {COND2_RISE_DAYS}회 이상",
        3: f"최근 10일 평균 2배·일별 {MIN_INST_SPIKE_EOK:g}억 이상, {COND3_COUNT}회 이상",
    }[k]
    put(PAD,112,desc,fs,SUB)
    put(PAD,148,ellipsis(f"기준일 {base_date} · {source_label} · 기관 10일 순매수 순",fm,W-2*PAD),fm,SUB)
    if badges:
        n3, n2, _ = badges
        put(PAD,184,f"동시 충족 종목 : 3개 {n3}종목  ·  2개 {n2}종목",fs,INK)
    else:
        put(PAD,184,"종목별 충족조건 ①②③ 표기",fs,INK)
    d.line((PAD,HEADER_H-9,W-PAD,HEADER_H-9),fill=LINE,width=2)

    for j,r in enumerate(chunk):
        y = HEADER_H+j*(CARD_H+GAP)
        n_best = r.get('n_best',len(r.get('hits',[])))
        bg = PALE_GOLD if r.get('pullback') else ('white' if j%2==0 else BG)
        d.rounded_rectangle((PAD,y,W-PAD,y+CARD_H),radius=16,fill=bg,outline=LINE,width=2)
        accent = RED if n_best>=3 else (ORANGE if n_best==2 else BLUE)
        d.rounded_rectangle((PAD,y,PAD+6,y+CARD_H),radius=3,fill=accent)
        rank = start_rank+j
        put(PAD+21,y+30,str(rank),fs,SUB)
        price_txt=f"{int(r.get('close',0)):,}원"
        put(W-PAD-18,y+30,price_txt,f,INK,'right')
        name_left=PAD+72
        name_max=W-PAD-18-d.textlength(price_txt,font=f)-24-name_left
        nm = ('↗ ' if r.get('pullback_rebound') else ('★ ' if r.get('pullback') else '')) + str(r.get('name',''))
        put(name_left,y+30,ellipsis(nm,fb,max(90,name_max)),fb,INK)
        d.line((PAD+20,y+52,W-PAD-20,y+52),fill=LINE,width=1)

        inst10=float(r.get('inst_amt10',0))
        inst_today=r.get('inst_amt1')
        inst_today_txt=(f"당일 {float(inst_today):+,.0f}억" if inst_today is not None and np.isfinite(float(inst_today)) else "당일 –")
        metric,ok=metric_of(r,'val',k)
        pill_msg=f"조건{k}  {metric}"
        pill_left=W-PAD-28-d.textlength(pill_msg,font=fb)-27
        money_txt=f"{inst_today_txt}  ·  10일 {inst10:+,.0f}억"
        put(PAD+21,y+77,ellipsis(money_txt,fb,max(120,pill_left-PAD-53)),fb,
            RED if inst10>0 else BLUE)
        pill_right(pill_msg,W-PAD-28,y+77,RED if ok else SUB,PALE_RED if ok else BG)

        streak=inst_streak_text(r)
        put(PAD+21,y+111,ellipsis(f"기관 {streak}    |    {hit_summary(r)}",fs,W-2*PAD-40),fs,INK)
        pos=float(r.get('box_pos',50))
        box=float(r.get('box',0))
        lab=r.get('ma_label')
        chg=r.get('ma_chg')
        gap60=r.get('ma_gap')
        if lab is None or chg is None or not (chg==chg):
            ma_text='60일선 이력 부족'
        else:
            ma_text=f"60일선 {lab} {float(chg):+.1f}%"
        if gap60 is not None and gap60==gap60:
            if r.get('pullback') and r.get('pullback_support')=='20일선':
                near_gap=r.get('ma20_gap')
                if near_gap is not None and near_gap==near_gap:
                    ma_text+=f" · 20일 이격 {float(near_gap):+.1f}%"
            else:
                ma_text+=f" · 이격 {float(gap60):+.1f}%"
        put(PAD+21,y+143,ellipsis(f"박스 {box:.1f}% / {box_label(pos)} {pos:.0f}%    |    {ma_text}",fs,W-2*PAD-42),fs,SUB)
        tlab,tcolor=tech_label(r)
        put(PAD+21,y+174,f"기술적 판단  {label_plain(tlab)}",fb,tcolor)

    footy=HEADER_H+(CARD_H+GAP)*len(chunk)+18
    d.line((PAD,footy-12,W-PAD,footy-12),fill=LINE,width=1)
    for idx,line in enumerate(foot_lines):
        put(PAD,footy+idx*27,line,fm,SUB)
    import io
    b=io.BytesIO()
    img.save(b,format='PNG',optimize=True)
    return b.getvalue()


def render_condition_compact_image(k, chunk, start_rank, n_items, n_hidden,
                                   total, nodata, base_date, source_label, badges=None):
    """B안: 종목이 9개 이상이면 휴대폰용 압축 가로표(당일/10일/연속/조건값/기술판단)."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    # 기관·연기금 동시 순매수표와 동일한 서체 기준: 제목30 굵게, 헤더17,
    # 일반21, 종목명/주요 숫자22 굵게, 주석15. 표의 핵심 값은 모두 강조 서체.
    title_font, sub_font = load_font(30, True), load_font(19)
    head_font, body_font, bold_font = load_font(17), load_font(21), load_font(22, True)
    small_font = load_font(15)
    if not all((title_font, sub_font, head_font, body_font, bold_font, small_font)):
        return None
    W, TOP_H, HEAD_H, ROW = 1530, 150, 70, 58
    NAVY, GRAY, RED, BLUE, LINE = (31, 47, 75), (107, 121, 140), (185, 39, 45), (40, 99, 185), (230, 234, 240)
    BG = (247, 249, 252)
    notes=["기준일 기관 순매수(당일)·10일 누적은 KRX 순매수 거래대금(억) / 연속 매수·매도는 최신 거래일부터 계산",
           "기술적 판단은 규칙 기반 참고 신호 · 상승 가능성이 보장되는 것은 아닙니다"]
    if NOTES_EXTRA.get("provisional"):
        notes.append("20시 최종 확정 전 기관 금액은 잠정 자료입니다")
    temp = ImageDraw.Draw(Image.new("RGB", (5,5)))
    wraps=[]
    for note in notes:
        wraps.extend(wrap_px(temp, note, small_font, W-48))
    H = TOP_H + HEAD_H + ROW*len(chunk) + 26 + len(wraps)*24 + 14
    img = Image.new("RGB", (W,H), "white")
    d = ImageDraw.Draw(img)

    def w(t,f): return d.textlength(str(t),font=f)
    def put(x,y,t,f,c=NAVY,align="left"):
        t=str(t)
        xx = x if align=="left" else x-w(t,f) if align=="right" else x-w(t,f)/2
        d.text((xx,y),t,font=f,fill=c,anchor="lm")
    def trunc(t,f,maxw):
        t=str(t)
        while t and w(t,f)>maxw:
            t=t[:-1]
        return t if w(str(t),f)<=maxw else "…"
    def color(v): return RED if v>0 else BLUE if v<0 else GRAY
    def metric(r): return metric_of(r,"val",k)[0]

    d.rounded_rectangle((22,20,76,67),radius=12,fill=(220,232,251))
    put(49,44,str(k),title_font,BLUE,"center")
    put(96,44,f"조건{k} 검색 결과",title_font,NAVY)
    put(W-25,44,f"{start_rank}~{start_rank+len(chunk)-1}위 / 전체 {n_items}종목",head_font,GRAY,"right")
    desc={1:f"후반 5일 기관 순매수 평균 +{COND1_RATIO*100:.0f}% (전반 5일 평균 ≥{COND1_FIRST_MIN_EOK:g}억)",
          2:f"최근 10일 기관 순매수금액 증가 {COND2_RISE_DAYS}회 이상 (연속 불필요)",
          3:f"최근 10일 평균 2배, 하루 최소 {MIN_INST_SPIKE_EOK:g}억 급증 {COND3_COUNT}회 이상"}[k]
    put(25,92,desc,sub_font,GRAY)
    if badges:
        n3,n2,_ = badges
        put(W-25,92,f"동시충족 3개 {n3}종목 / 2개 {n2}종목",head_font,NAVY,"right")
    put(25,122,f"기준일 {base_date} · {source_label} · 기관 10일 순매수 큰 순",small_font,GRAY)

    y0=TOP_H
    d.rectangle((0,y0,W,y0+HEAD_H),fill=(240,244,250))
    col = {"rank":34,"name":73,"price":398,"daily":522,"tenday":660,"streak":790,"metric":945,"hits":1000,"label":1180}
    hy=y0+HEAD_H//2
    put(col["rank"],hy,"#",head_font,GRAY,"center")
    put(col["name"],hy,"종목명",head_font,GRAY)
    for key, l1, l2 in (("price","현재가","(원)"),("daily","당일 기관","(억)"),
                        ("tenday","기관 10일","(억)"),("streak","기관 연속","수급"),("metric","조건값","")):
        x=col[key]; align="center" if key=="streak" else "right"
        put(x,hy-12,l1,head_font,GRAY,align)
        if l2: put(x,hy+12,l2,head_font,GRAY,align)
    put(col["hits"],hy,"충족조건",head_font,GRAY)
    put(col["label"],hy,"기술적 판단",head_font,GRAY)
    for i, r in enumerate(chunk):
        cy=y0+HEAD_H+ROW*i+ROW//2
        top=cy-ROW//2
        if i%2:
            d.rectangle((0,top,W,top+ROW),fill=BG)
        d.rectangle((430,top,664,top+ROW),fill=(255,245,245))
        d.line((0,top+ROW,W,top+ROW),fill=LINE,width=1)
        n_hits=len(r.get("hits",[]))
        if n_hits>=2:
            accent=TECH_RED if n_hits==3 else (224, 124, 31)
            d.rectangle((0,top,7,top+ROW),fill=accent)
        put(col["rank"],cy,start_rank+i,body_font,GRAY,"center")
        name=str(r["name"])
        # 종목명과 현재가가 겹치지 않도록 전용 셀 너비를 제한한다.
        while name and w(name+"…",bold_font)>205:name=name[:-1]
        if name!=str(r["name"]):name=name.rstrip()+"…"
        put(col["name"],cy,name,bold_font,NAVY)
        put(col["price"],cy,f"{int(r['close']):,}",bold_font,NAVY,"right")
        val=r.get("inst_amt1")
        today="–" if val is None or not np.isfinite(float(val)) else f"{float(val):+,.0f}"
        put(col["daily"],cy,today,bold_font,color(float(val)) if val is not None and np.isfinite(float(val)) else GRAY,"right")
        amt=float(r.get("inst_amt10",0))
        put(col["tenday"],cy,f"{amt:+,.0f}",bold_font,color(amt),"right")
        st=inst_streak_text(r)
        put(col["streak"],cy,st,bold_font,RED if r.get("inst_sign",0)>0 else BLUE if r.get("inst_sign",0)<0 else GRAY,"center")
        put(col["metric"],cy,metric(r),bold_font,RED,"right")
        marks=hit_marks(r)
        put(col["hits"],cy,marks,bold_font,TECH_RED if n_hits>=3 else (196, 111, 27) if n_hits==2 else NAVY)
        lab,lab_col=tech_label(r)
        put(col["label"],cy,label_plain(lab),bold_font,lab_col)
    bottom=y0+HEAD_H+ROW*len(chunk)+25
    for j,line in enumerate(wraps):put(25,bottom+j*24,line,small_font,GRAY)
    import io
    buf=io.BytesIO()
    img.save(buf,format="PNG",optimize=True)
    return buf.getvalue()


def send_condition_images(k, shown, n_items, total, nodata, base_date, source_label,
                          caption_head, badges=None, fallback_blocks=None):
    """조건별 전종목 이미지를 나눠 전송. 한 장이 실패해도 해당 장만 문자 대체 후 계속한다."""
    mobile = COND_IMAGE_STYLE == "mobile" or (COND_IMAGE_STYLE == "auto" and len(shown) <= MOBILE_ROWS_PER_IMAGE)
    compact = COND_IMAGE_STYLE == "auto" and not mobile
    batch = MOBILE_ROWS_PER_IMAGE if mobile else 20
    parts = [shown[i:i + batch] for i in range(0, len(shown), batch)]
    sent_or_fallback = True
    for pi, chunk in enumerate(parts):
        renderer = (render_condition_mobile_image if mobile else
                    render_condition_compact_image if compact else render_condition_image)
        png = renderer(k, chunk, pi * batch + 1, n_items, 0,
                       total, nodata, base_date, source_label, badges)
        caption = caption_head + (f"\n({pi + 1}/{len(parts)})" if len(parts) > 1 else "")
        if png is not None and tg_send_photo(png, caption[:1000]):
            continue
        print(f"조건{k} 이미지 {pi + 1}/{len(parts)} 실패 → 해당 페이지만 문자로 대체, 다음 이미지 계속")
        if fallback_blocks is not None:
            title = caption_head + f"\n⚠ 사진 {pi + 1}/{len(parts)} 문자 대체"
            send_blocks(title, fallback_blocks[pi * batch:(pi + 1) * batch], "")
        else:
            sent_or_fallback = False
    return sent_or_fallback



# ---------------------------------------------------------------- 조건 ①·②·③ 통합 가로표
# 조건별 표를 완결된 블록으로 유지하며 한 이미지에 들어가는 조건만 순서대로 묶는다.
# 통합표에 참고 지표 '기관 순매수 집중도(10일, %)'를 추가.
# 주의: 집중도는 결과 표시만 하며 조건①②③ 및 기본 필터에 사용하지 않는다.
GROUP_ROWS_PER_IMAGE = 15


def grouped_condition_pages(results, limit=GROUP_ROWS_PER_IMAGE):
    """조건 ①→②→③의 *완결된 표 블록*을 가능한 한 같은 이미지에 묶는다.

    - 조건 하나가 남은 행수에 들어가면 그 조건의 전 종목을 한 번에 배치한다.
    - 남은 행수에 들어가지 않으면 새 이미지에서 그 조건을 시작한다.
    - 단일 조건 자체가 limit행을 초과하는 경우에만 같은 조건을 분할하고,
      그 조건이 끝나기 전후로 다른 조건은 섞지 않는다.
    - 동일 종목의 조건별 중복 등재, 조건별 순위 및 10일 기관 순매수 내림차순 유지.
    - 조건에 해당 종목이 없을 때도 '해당 0종목' 섹션을 표시한다.

    예: 조건① 4종목, ② 8종목, ③ 9종목이고 limit=15라면
        1장=[① 전체 4 + ② 전체 8], 2장=[③ 전체 9].
    """
    if limit < 1:
        raise ValueError("페이지당 종목 수는 1 이상이어야 합니다")
    data = {k: sorted((r for r in results if k in r.get("hits", [])),
                      key=lambda r: r.get("inst_amt10", 0), reverse=True)
            for k in (1, 2, 3)}
    pages = []
    current = []
    used = 0

    def flush_page():
        nonlocal current, used
        if current:
            pages.append(current)
            current = []
            used = 0

    for k in (1, 2, 3):
        items = data[k]
        size = len(items)
        cost = max(1, size)  # 해당 0종목일 때도 렌더러가 안내 한 행을 사용
        if cost <= limit:
            if current and used + cost > limit:
                flush_page()
            current.append((k, 1 if items else 0, size, items))
            used += cost
        else:
            # 한 조건이 페이지 한계를 넘는 경우에만 해당 조건의 내부를 분할한다.
            # 앞의 다른 조건 섹션과 혼합하지 않아 구분과 연속 순위가 명확하다.
            flush_page()
            for offset in range(0, size, limit):
                chunk = items[offset:offset + limit]
                pages.append([(k, offset + 1, size, chunk)])

    flush_page()
    return pages


def render_grouped_conditions_page(sections, base_date, source_label, page_no, page_total, total, nodata):
    """첨부된 텔레그램 통합표 형태. 섹션 색상과 행별 중복조건 명시. 모든 글꼴 나눔고딕."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    ft, fs, fh, fb, fnote = (load_font(35, True), load_font(22, True),
                              load_font(21, True), load_font(25, True), load_font(18))
    if not all((ft, fs, fh, fb, fnote)):
        print("나눔고딕 폰트 없음: 폰트 설치 후 다시 시도하세요 (fonts-nanum)")
        return None
    W, LEFT, TOP, BAND, HEADER, ROW = 1950, 24, 142, 64, 62, 66
    NAVY, INK, GRAY, RED, BLUE = (22, 43, 69), (37, 46, 60), (107, 117, 129), (194, 39, 48), (35, 101, 186)
    PALETTE={1:((222,236,255),(30,106,199)),
             2:((232,223,253),(112,70,178)),
             3:((255,221,235),(209,44,107))}
    LINE=(225,231,239)
    # Calculate exact height based on section count for variable group/page sizes.
    sect_h = sum(BAND+HEADER+(max(len(chunk),1))*ROW for _,_,_,chunk in sections)
    foot = ["종목명 앞 빨강 점=3조건 동시충족 / 주황 점=2조건 동시충족 (충족조건 열에서 번호 확인)",
            "기관 순매수 집중도(%) = 최근 10일 기관 순매수금액 합계 ÷ 같은 기간 전체 거래대금 합계 × 100 (참고용·선정 조건 아님)",
            "※ 기관 순매수 집중도는 기관의 총매수 비중이 아닌 '순매수' 비율입니다 · 전체 거래대금 대체 산정 시 집중도도 추정치일 수 있습니다",
            "각 조건의 종목은 기관 10일 누적 순매수 큰 순 · 당일 수급은 해당 기준일 자료",
            "기술적 판단은 보조지표이며 실제 상승 가능성을 보장하지 않습니다"]
    if NOTES_EXTRA.get("provisional"):
        foot.insert(1,"20시 최종 확정 전 기관 수급은 잠정 자료입니다")
    if nodata:
        foot.append(f"자료 미흡/수집 실패 제외: {nodata}종목")
    temp=ImageDraw.Draw(Image.new("RGB",(5,5)))
    footlines=[]
    for note in foot:
        footlines.extend(wrap_px(temp,note,fnote,W-2*LEFT))
    FOOT_H=55+len(footlines)*27
    H=TOP+sect_h+FOOT_H
    img=Image.new("RGB",(W,H),"white")
    d=ImageDraw.Draw(img)

    def tw(s,font): return d.textlength(str(s),font=font)
    def put(x,y,s,font,color=INK,align="left"):
        s=str(s)
        x0 = x if align=="left" else x-tw(s,font) if align=="right" else x-tw(s,font)/2
        d.text((x0,y),s,font=font,fill=color,anchor="lm")
    def shrink(s,font,maxw):
        s=str(s)
        if tw(s,font)<=maxw:return s
        while s and tw(s+"…",font)>maxw:s=s[:-1]
        return s+"…"
    def amount(x,y,value):
        try:
            v=float(value)
            if not np.isfinite(v): raise ValueError("not finite")
            put(x,y,f"{v:+,.0f}",fb,RED if v>0 else BLUE if v<0 else GRAY,"right")
        except (ValueError,TypeError):
            put(x,y,"–",fb,GRAY,"right")

    # TOP navy header
    d.rounded_rectangle((12,10,W-12,91),radius=18,fill=NAVY)
    put(40,51,"Stock Alarm | 조건 ①·②·③ 검색 결과",ft,"white")
    put(W-40,51,f"{base_date}  |  {page_no}/{page_total}장",fs,(225,237,255),"right")
    put(26,117,f"전체 검사 {total}종목 · 조건별 동시충족 표시 · 기관 10일 누적 기준 정렬",fs,GRAY)
    # rank/name/price/daily/inst10/concentration/streak/metric/hits/judgment
    edges=(20,83,412,550,702,866,1040,1190,1345,1535,W-20)
    centers=[(edges[i]+edges[i+1])/2 for i in range(10)]
    head=("#","종목명","현재가(원)","당일 기관(억)","기관 10일(억)",
          "기관 집중도(%)","기관 연속","조건값","충족조건","기술적 판단")
    y=TOP
    for k, start_rank, n_items, chunk in sections:
        pale,strong=PALETTE[k]
        d.rounded_rectangle((LEFT,y+3,W-LEFT,y+BAND-4),radius=10,fill=pale)
        desc={1:f"후반 5일 기관 순매수 평균 +{COND1_RATIO*100:.0f}% (전반 평균 ≥{COND1_FIRST_MIN_EOK:g}억)",
              2:f"최근 10일 중 전일 대비 기관 순매수 증가 {COND2_RISE_DAYS}회 (연속 불필요)",
              3:f"최근 10일 평균 2배·일별 최소 {MIN_INST_SPIKE_EOK:g}억 급증 {COND3_COUNT}회"}[k]
        d.rounded_rectangle((LEFT+14,y+10,LEFT+152,y+BAND-11),radius=10,fill=strong)
        put(LEFT+83,y+BAND/2,f"조건 {k}",fs,"white","center")
        # descriptions are left aligned, count right-aligned
        put(LEFT+172,y+BAND/2,desc,fs,INK)
        count_txt=(f"전체 {n_items}종목 · {start_rank}~{start_rank+len(chunk)-1}위" if chunk else "해당 0종목")
        put(W-LEFT-14,y+BAND/2,count_txt,fh,strong,"right")
        y+=BAND
        d.rectangle((LEFT,y,W-LEFT,y+HEADER),fill=(241,245,250))
        for ix,s0 in enumerate(head):
            if ix == 5:
                put(centers[ix],y+20,"기관 순매수",fh,GRAY,"center")
                put(centers[ix],y+44,"집중도(%)",fh,GRAY,"center")
                continue
            x = edges[ix]+12 if ix in (1,9) else centers[ix]
            put(x,y+HEADER/2,s0,fh,GRAY,"left" if ix in (1,9) else "center")
        y+=HEADER
        if not chunk:
            put(W/2,y+ROW/2,"해당 종목이 없습니다",fs,GRAY,"center")
            y+=ROW
            continue
        for ix,r in enumerate(chunk):
            rank=start_rank+ix
            if ix%2:
                d.rectangle((LEFT,y,W-LEFT,y+ROW),fill=(250,251,253))
            d.line((LEFT,y+ROW,W-LEFT,y+ROW),fill=LINE,width=1)
            cy=y+ROW/2
            put(centers[0],cy,str(rank),fb,GRAY,"center")
            # duplicate conditions marked BEFORE stock name with color dot only; numbers remain in hit-condition column.
            hits=sorted(set(int(q) for q in r.get("hits",[]) if q in (1,2,3)))
            name_left=edges[1]+12
            if len(hits)>=2:
                dot=TECH_RED if len(hits)==3 else (225,130,33)
                d.ellipse((name_left,cy-10,name_left+20,cy+10),fill=dot)
                name_left+=30  # 빨강/주황 ●만 표시, ①②③ 숫자 접두어 삭제
            name_max=edges[2]-12-name_left
            put(name_left,cy,shrink(r.get("name",""),fb,name_max),fb,INK)
            put(edges[3]-12,cy,f"{int(r.get('close',0)):,}",fb,INK,"right")
            amount(edges[4]-12,cy,r.get("inst_amt1"))
            amount(edges[5]-12,cy,r.get("inst_amt10"))
            # 10일 기관 순매수 집중도는 참고 지표이며 판정에 반영하지 않음.
            concentration = r.get("inst_concentration_pct")
            if concentration is not None and np.isfinite(concentration):
                c_txt = f"{concentration:,.1f}%"
                c_fg = (15, 122, 114) if concentration > 0 else BLUE if concentration < 0 else GRAY
                c_bg = (229, 247, 242) if concentration > 0 else (238, 244, 255)
                d.rounded_rectangle((edges[5]+10,cy-19,edges[6]-10,cy+19),radius=9,fill=c_bg)
                put(centers[5],cy,shrink(c_txt,fb,edges[6]-edges[5]-26),fb,c_fg,"center")
            else:
                put(centers[5],cy,"–",fb,GRAY,"center")
            st=inst_streak_text(r)
            st_color=RED if r.get("inst_sign",0)>0 else BLUE if r.get("inst_sign",0)<0 else GRAY
            put(centers[6],cy,shrink(st,fb,edges[7]-edges[6]-14),fb,st_color,"center")
            valstr=metric_of(r,"val",k)[0]
            # 조건값은 한눈에 보이도록 테두리 박스로 강조
            metric_l = edges[7] + 12
            metric_r = edges[8] - 12
            d.rounded_rectangle((metric_l, cy-19, metric_r, cy+19), radius=11, outline=strong, width=2, fill=(255,255,255))
            put((metric_l+metric_r)/2,cy,shrink(valstr,fb,metric_r-metric_l-18),fb,RED,"center")
            marks=hit_marks(r)
            col=(TECH_RED if len(hits)==3 else (210,116,30) if len(hits)==2 else GRAY)
            put(centers[8],cy,marks,fb,col,"center")
            label, labelcolor=tech_label(r)
            label=label_plain(label)
            put(edges[9]+12,cy,shrink(label,fb,edges[10]-edges[9]-20),fb,labelcolor)
            y+=ROW
    # footer
    y+=23
    d.line((LEFT,y-9,W-LEFT,y-9),fill=LINE,width=2)
    for i,line in enumerate(footlines):
        put(LEFT,y+i*27,line,fnote,GRAY)
    import io
    b=io.BytesIO()
    img.save(b,format="PNG",optimize=True)
    return b.getvalue()


def send_grouped_condition_messages(results,total,nodata,base_date,source_label=""):
    """조건별 3개 표를 묶어서 전송. 실패한 페이지만 문자 대체하고 전체 성공을 반환."""
    pages=grouped_condition_pages(results)
    now=dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    all_sent = True
    for i,sections in enumerate(pages,1):
        counts=[sum(1 for r in results if k in r.get("hits",[])) for k in (1,2,3)]
        caption=(f"📊 <b>Stock Alarm | 조건①②③ 검색 결과</b> ({i}/{len(pages)})\n"
                 f"기준일 {esc(base_date)} · {now} · {esc(source_label)}\n"
                 f"조건① {counts[0]}종목 / ② {counts[1]}종목 / ③ {counts[2]}종목\n"
                 "종목명 앞 빨강 ●=3개, 주황 ●=2개 동시 충족 (조건번호는 충족조건 열 참조)")
        try:
            png=render_grouped_conditions_page(sections,base_date,source_label,i,len(pages),total,nodata)
        except Exception as exc:
            print(f"조건표 렌더링 {i}/{len(pages)} 실패:", type(exc).__name__, _tg_error(exc))
            png = None
        if png is not None and tg_send_photo(png,caption[:1000]):
            continue
        print(f"조건 통합표 {i}/{len(pages)} 사진 실패 → 해당 페이지만 글자로 전송")
        blocks=[]
        for k,start,total_n,rows in sections:
            blocks.append(f"<b>조건{k} ({start}위부터 / 전체 {total_n}종목)</b>")
            for rank,r in enumerate(rows,start):
                txt, _=metric_of(r,"val",k)
                hits=hit_summary(r)
                label=label_plain(tech_label(r)[0])
                inst=r.get('inst_amt1')
                today="미확인" if inst is None else f"{float(inst):+,.0f}억"
                concentration = r.get("inst_concentration_pct")
                concentrated = (f"{concentration:.1f}%" if concentration is not None
                                and np.isfinite(concentration) else "미확인")
                blocks.append(f"{rank}. <b>{esc(r.get('name',''))}</b> · {hits}\n"
                              f"당일 {today} / 기관 10일 {r.get('inst_amt10',0):+,.0f}억 / "
                              f"10일 기관 순매수 집중도 {concentrated} / "
                              f"기관 {inst_streak_text(r)} / 조건{k} {txt} / {esc(label)}")
        if not send_blocks("⚠ 통합표 이미지 실패 · 문자 대체",blocks,"※ 조건표는 원래 3개 구분이며 이미지 전송 실패로 문자 전환"):
            print(f"조건 통합표 {i}/{len(pages)} 사진·문자 모두 실패")
            all_sent = False
    return all_sent

# ---------------------------------------------------------------- TOP 40 표 이미지
# 모든 텔레그램 표 이미지는 나눔고딕만 사용합니다 (GitHub Actions: fonts-nanum 설치).
FONT_REG = ["/usr/share/fonts/truetype/nanum/NanumGothic.ttf"]
FONT_BOLD = ["/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"]


def load_font(size, bold=False):
    from PIL import ImageFont
    for path in (FONT_BOLD if bold else FONT_REG):
        if not os.path.exists(path):
            continue
        for idx in ((1, 0, 2) if path.endswith(".ttc") else (0,)):  # .ttc 는 한국어(KR) 서체 우선
            try:
                return ImageFont.truetype(path, size, index=idx)
            except Exception:
                continue
    return None


# KRX 업종을 얻지 못한 경우에만 사용하는 대표 테마 (공식 업종과 구분).
TOP_FALLBACK = {
    "012330":"자동차부품","066570":"전자·가전","402340":"투자지주","034730":"지주",
    "039490":"증권","018260":"IT서비스","161390":"타이어","028260":"건설·상사",
    "000700":"지주","071050":"금융지주","051910":"화학","010950":"정유",
    "042700":"반도체장비","001450":"손해보험","032830":"생명보험","055550":"금융지주",
    "016360":"증권","086280":"물류","226950":"바이오","036930":"반도체장비",
    "017800":"승강기","010120":"전력기기","218410":"RF반도체","031980":"반도체장비",
    "307950":"IT서비스","006800":"증권","082740":"선박엔진","095610":"반도체장비",
    "064350":"방산·철도","011200":"해운","089860":"렌탈","005935":"반도체",
    "005385":"자동차","005387":"자동차","005389":"자동차"
}
TOP_SECTOR_PATH = "history/top40_sector_cache.csv"
TOP_AUDIT_PATH = "history/top40_sector_check.csv"


def sector_key(value):
    key = str(value).strip().upper()
    if re.fullmatch(r"A[0-9A-Z]{6}", key):
        key = key[1:]
    if re.fullmatch(r"[0-9]{1,6}([.]0+)?", key):
        key = key.split(".")[0].zfill(6)
    return key if CODE_RE.fullmatch(key) and key != "000000" else ""


def sector_rows(df):
    if df is None or df.empty:
        return {}
    columns = {str(c).strip():c for c in df.columns}
    label = next((columns[k] for k in ("업종명","업종","한글업종명","IDX_IND_NM","IND_NM") if k in columns), None)
    code = next((columns[k] for k in ("종목코드","티커","단축코드","ISU_SRT_CD","ticker","code") if k in columns), None)
    if label is None or (code is None and isinstance(df.index,pd.RangeIndex)):
        print("[TOP40 업종] 열 확인 필요", list(columns))
        return {}
    keys = df[code] if code is not None else df.index
    ans = {}
    for k, v in zip(keys, df[label]):
        k = sector_key(k)
        name = str(v).strip()
        if k and pd.notna(v) and name.lower() not in ("","0","-","미분류","nan","none","null") and not name.isdigit():
            ans[k] = name
    return ans


def load_top40_sector_data(stock, base_date):
    if SECTOR_CACHE.get("base") == base_date:
        return
    SECTOR_CACHE.clear()
    SECTOR_CACHE.update(base=base_date, dates={})
    SECTOR_BY_CODE.clear()
    day = dt.date.fromisoformat(base_date)
    lookup = getattr(stock, "get_market_sector_classifications", None)
    if lookup:
        for market in ("KOSPI","KOSDAQ"):
            for date in (day, prev_trading_day(day)):
                try:
                    values = sector_rows(lookup(date.strftime("%Y%m%d"), market))
                    print("[TOP40 업종]", market, date, len(values), "건")
                    if values:
                        SECTOR_BY_CODE.update(values)
                        SECTOR_CACHE["dates"].update(dict.fromkeys(values, date.isoformat()))
                        break
                except Exception as exc:
                    print("[TOP40 업종]", market, date, type(exc).__name__)
    else:
        print("[TOP40 업종] pykrx 분류 함수 없음")
    if os.path.isfile(TOP_SECTOR_PATH):
        for r in pd.read_csv(TOP_SECTOR_PATH, dtype=str, keep_default_na=False).to_dict("records"):
            key = sector_key(r["code"])
            if key and r["sector"] and (day-dt.timedelta(days=30)).isoformat() <= r["date"] <= base_date:
                if r["date"] > SECTOR_CACHE["dates"].get(key,""):
                    SECTOR_BY_CODE[key] = r["sector"]
                    SECTOR_CACHE["dates"][key] = r["date"]


def sector_info(code):
    k = sector_key(code)
    if k in THEME_BY_CODE:
        return THEME_BY_CODE[k], "대표테마", ""
    if k in SECTOR_BY_CODE:
        date = SECTOR_CACHE["dates"][k]
        return SECTOR_BY_CODE[k], ("KRX" if date == SECTOR_CACHE["base"] else "KRX 이전자료"), date
    if k in TOP_FALLBACK:
        return TOP_FALLBACK[k], "보완테마", ""
    return "미분류", "업종 자료 없음", ""


def top40_sector_theme(code):
    label, source, _ = sector_info(code)
    return ("*" if source == "KRX 이전자료" else "") + label


def check_top_sectors(stock, base_date, who, picked):
    try:
        load_top40_sector_data(stock, base_date)
        rows = []
        for code, name, _ in picked:
            label, src, date = sector_info(code)
            rows.append([base_date,who,sector_key(code),name,label,src,date])
            if label == "미분류":
                print("[TOP40 미분류]", who, code, name)
        cols = ["date","table","code","name","sector","source","sector_date"]
        current = pd.DataFrame(rows, columns=cols)
        if os.path.isfile(TOP_AUDIT_PATH):
            old = pd.read_csv(TOP_AUDIT_PATH,dtype=str,keep_default_na=False)
            current = pd.concat([old,current],ignore_index=True).drop_duplicates(["date","table","code"],keep="last")
        sim_write_csv(TOP_AUDIT_PATH,current,cols)
        # 최근 상위 종목의 유효한 업종만 보관
        cache = [[k,SECTOR_BY_CODE[k],SECTOR_CACHE["dates"][k]] for k in sorted(set(current["code"])) if k in SECTOR_BY_CODE]
        if cache:
            cols = ["code","sector","date"]
            sim_write_csv(TOP_SECTOR_PATH,pd.DataFrame(cache,columns=cols),cols)
    except Exception as exc:
        print("[TOP40 업종] 분류/기록 오류, 표 전송 계속",_tg_error(exc))


def top40_today_text(m):
    """자료 없는 종목을 당일 0원으로 잘못 표시하지 않는다."""
    v = m.get("today_amt")
    return f"{float(v):+,.0f}억" if v is not None and np.isfinite(float(v)) else "미확인"


def render_top40_image(chunk, start_rank, caps, base_date, source_label, actual=False, cmp_txt=""):
    """사용자가 최종 선택한 9열 TOP40 가로표 (기관·연기금 공통 레이아웃).

    순서: # / 종목명 / 당일 순매수 / 5일 누적 / 시총 대비 / 연속 수급 /
          당일 등락률 / 5일 등락률 / 업종·테마
    1~20위 / 21~40위로 나누는 기존 전송 및 순위 로직은 건드리지 않는다.
    """
    try:
        from PIL import Image, ImageDraw
    except Exception as exc:
        print("Pillow 불러오기 실패:", exc)
        return None

    # GitHub Actions에서 설치하는 나눔고딕을 전 이미지에 공통 사용.
    f_title, f_sub = load_font(34, True), load_font(20, True)
    f_head, f_body, f_bold = load_font(21, True), load_font(23, True), load_font(25, True)
    f_small = load_font(16)
    if not all([f_title, f_sub, f_head, f_body, f_bold, f_small]):
        print("나눔고딕 글꼴을 찾지 못했습니다 (fonts-nanum 설치 확인)")
        return None

    RED, BLUE, INK, GRAY = (216, 43, 48), (44, 108, 206), (29, 29, 31), (119, 131, 147)
    BG, LINE = (248, 250, 253), (230, 234, 240)
    PINK, SOFTPINK = (251, 234, 234), (255, 245, 246)
    W, ROW, TOP_H, HEAD_H = 1800, 52, 120, 70
    who = CUR_TOP["who"]
    title = f"{who} 순매수 금액 TOP {TOP_N}"
    amt_source = (f"KRX {CUR_TOP['inv']} 실제 순매수 거래대금" if actual
                  else "순매수 수량×종가(추정)")
    notes = [
        f"당일 = 기준일({base_date}) 순매수금액 / {TOP_DAYS}일 누적 = {amt_source} / 시총 대비 = {TOP_DAYS}일 순매수금액 ÷ 시가총액",
        "업종·테마 = 대표 테마 또는 KRX 업종명 (* 이전 자료, 최대 30일) / 미확인 시 미분류",
        (("20시 확정 전 잠정 자료, 금액 정정 가능" if NOTES_EXTRA.get("provisional")
          else "KRX 제공 자료 기준")
         + " / ETF·레버리지·스팩·리츠 제외 / 투자 판단과 책임은 본인에게 있습니다"),
    ]
    if cmp_txt:
        notes.insert(1, cmp_txt)
    tmp = ImageDraw.Draw(Image.new("RGB", (5, 5)))
    foot_lines = []
    for note in notes:
        foot_lines.extend(wrap_px(tmp, note, f_small, W - 48))
    H = TOP_H + HEAD_H + ROW * len(chunk) + 25 + 24 * len(foot_lines) + 17
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    def tw(s, font):
        return d.textlength(str(s), font=font)

    def put(x, cy, s, font, color=INK, align="left"):
        s = str(s)
        x0 = x if align == "left" else x - tw(s, font) if align == "right" else x - tw(s, font) / 2
        d.text((x0, cy), s, font=font, fill=color, anchor="lm")

    def shorten(s, font, max_width):
        s = str(s)
        if tw(s, font) <= max_width:
            return s
        while s and tw(s + "…", font) > max_width:
            s = s[:-1]
        return s + "…"

    def val_color(v):
        return RED if v > 0 else BLUE if v < 0 else GRAY

    # 원본에 동의한 배치를 기준으로 고정 폭 9열 정렬. 오른쪽 업종·테마가 잘리지 않는다.
    # 경계: # / 종목명 / 당일 / 5일 / 시총 / 연속 / 당일 등락 / 5일 등락 / 업종
    edges = (0, 76, 397, 579, 750, 942, 1133, 1290, 1465, W)
    name_x = edges[1] + 17
    sector_x = edges[8] + 14

    # 제목·출처. 이미지 위쪽은 기존 Telegram 표와 동일한 3줄 구조.
    d.rounded_rectangle((22, 8, 72, 58), radius=9, fill=(224, 234, 252))
    put(47, 33, "M", f_bold, BLUE, "center")
    put(92, 34, title, f_title)
    rng = f"{start_rank}~{start_rank + len(chunk)-1}위"
    put(92 + tw(title, f_title) + 26, 34,
        f"{rng} · 최근 {TOP_DAYS}거래일 {who} 순매수 상위 종목", f_sub, GRAY)
    put(22, 76, f"기준일 {base_date} · 출처 {source_label} · 당일 금액은 기준일 기준", f_small, GRAY)
    if FRESH and FRESH.get("lag", 0) > 0:
        put(22, 104, f"※ 수급 자료 지연: 예상 {FRESH['expected']} / 실제 {FRESH['base']}", f_small, RED)
    elif FRESH:
        put(22, 104, "최신 자료 (예상 기준일과 일치)", f_small, GRAY)

    y0 = TOP_H
    d.rectangle((0, y0, W, y0 + HEAD_H), fill=(242, 245, 250))
    d.rectangle((edges[2], y0, edges[3], y0 + HEAD_H), fill=SOFTPINK)
    d.rectangle((edges[3], y0, edges[4], y0 + HEAD_H), fill=PINK)
    hy = y0 + HEAD_H / 2

    def h2(mid, a, b, color=GRAY):
        put(mid, hy - 13, a, f_head, color, "center")
        put(mid, hy + 14, b, f_head, color, "center")

    put((edges[0] + edges[1]) / 2, hy, "#", f_head, GRAY, "center")
    put(name_x, hy, "종목명", f_head, GRAY)
    h2((edges[2]+edges[3])/2, "당일 순매수", "(억)", RED)
    h2((edges[3]+edges[4])/2, f"{who} {TOP_DAYS}일", "(억)", RED)
    h2((edges[4]+edges[5])/2, "시총 대비", "순매수 %")
    h2((edges[5]+edges[6])/2, f"{who} 연속", "순매수")
    h2((edges[6]+edges[7])/2, "당일", "등락률")
    h2((edges[7]+edges[8])/2, f"{TOP_DAYS}일", "등락률")
    put(sector_x, hy, "업종·테마", f_head, GRAY)

    for i, (code, name, m) in enumerate(chunk):
        top = y0 + HEAD_H + i * ROW
        cy = top + ROW / 2
        if i % 2:
            d.rectangle((0, top, W, top + ROW), fill=BG)
        d.rectangle((edges[2], top, edges[3], top + ROW), fill=SOFTPINK)
        d.rectangle((edges[3], top, edges[4], top + ROW), fill=PINK)
        d.line((0, top + ROW, W, top + ROW), fill=LINE, width=1)
        put((edges[0]+edges[1])/2, cy, start_rank+i, f_body, GRAY, "center")
        put(name_x, cy, shorten(name, f_bold, edges[2]-name_x-12), f_bold, INK)

        # 당일 값이 없는 경우엔 0으로 오인하지 않게 '–'로 표시한다.
        today = m.get("today_amt")
        if today is None or not np.isfinite(today):
            put(edges[3]-17, cy, "–", f_body, GRAY, "right")
        else:
            put(edges[3]-17, cy, f"{today:+,.0f}", f_bold, val_color(today), "right")
        put(edges[4]-17, cy, f"{m['amt']:+,.0f}", f_bold, val_color(m["amt"]), "right")

        cap = caps.get(code)
        if cap:
            pct = m["amt"]/cap*100
            if pct >= 1.0:
                # pill remains inside the designated market-cap column.
                draw_pill(d, f"{pct:.2f}%", f_bold, (edges[4]+edges[5])/2, cy,
                          (255, 255, 255), RED, "center", padx=9, pady=4)
            else:
                put((edges[4]+edges[5])/2, cy, f"{pct:.2f}%", f_bold, INK, "center")
        else:
            put((edges[4]+edges[5])/2, cy, "–", f_body, GRAY, "center")

        n, sg = m["streak"], m["sign"]
        if sg and n:
            plus = "+" if n >= m["all_days"] else ""
            stxt = f"{n}{plus}일 {'매수' if sg > 0 else '매도'}"
            fg, pale = ((177, 24, 24), (255, 223, 223)) if sg > 0 else (BLUE, (221, 233, 255))
            draw_pill(d, stxt, f_bold, (edges[5]+edges[6])/2, cy,
                      fg, pale, "center", padx=9, pady=5)
        else:
            put((edges[5]+edges[6])/2, cy, "보합", f_body, GRAY, "center")

        put((edges[6]+edges[7])/2, cy, f"{m['day']:+.1f}%", f_bold, val_color(m["day"]), "center")
        put((edges[7]+edges[8])/2, cy, f"{m['chg5']:+.1f}%", f_bold, val_color(m["chg5"]), "center")
        put(sector_x, cy, shorten(top40_sector_theme(code), f_bold, W-sector_x-25), f_bold, GRAY)

    foot_y = y0 + HEAD_H + ROW*len(chunk) + 22
    for i, line in enumerate(foot_lines):
        put(22, foot_y + 24*i, line, f_small, GRAY)

    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def tg_send_photo(png, caption):
    """사진 최초 1회 + 실패 시 최대 2회 재시도. 모두 실패하면 호출 측에서 문자로 대체."""
    if not TG_TOKEN or not TG_CHAT_ID:
        print("[오류] 텔레그램 토큰/채팅ID(Secrets)가 설정되지 않았습니다. (이미지 %d바이트)" % len(png))
        return False
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto"
    for attempt in range(1, 4):
        try:
            r = requests.post(
                url,
                data={"chat_id": TG_CHAT_ID, "caption": caption, "parse_mode": "HTML"},
                files={"photo": ("top40.png", png, "image/png")},
                timeout=30,
            )
            if r.status_code == 200 and isinstance(r.json(), dict) and r.json().get("ok") is True:
                print(f"텔레그램 사진 전송 성공 ({attempt}/3회 시도)")
                time.sleep(1)
                return True
            print(f"텔레그램 사진 전송 실패 ({attempt}/3회 시도): "
                  f"HTTP {r.status_code} {_tg_error(r.text)}")
        except Exception as e:
            # 네트워크 오류 문자열에 bot 토큰이 포함될 수 있으므로 로그에서 숨긴다.
            print(f"텔레그램 사진 전송 실패 ({attempt}/3회 시도): "
                  f"{_tg_error(e)}")
        if attempt < 3:
            wait_s = 2 * attempt  # 실패 후 2초, 4초 간격으로 2회 추가 시도
            print(f"텔레그램 사진 재시도: {wait_s}초 후 ({attempt + 1}/3회)")
            time.sleep(wait_s)
    print("텔레그램 사진 3회 전송 실패 — 기존 문자 메시지 대체 처리")
    time.sleep(1)
    return False


def send_top40_images(picked, caps, base_date, source_label, actual=False, cmp_txt=""):
    """사진 성공 페이지를 기록해, 뒤 페이지 실패 시 이미 보낸 페이지를 다시 발송하지 않는다."""
    TOP40_SENT_PAGES.clear()
    now = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    sent = 0
    for a, b in ((0, 20), (20, 40)):
        chunk = picked[a:b]
        if not chunk:
            continue
        png = render_top40_image(chunk, a + 1, caps, base_date, source_label, actual, cmp_txt)
        if png is None:
            return False
        caption = (f"{CUR_TOP['icon']} <b>{CUR_TOP['who']} 순매수 금액 TOP {TOP_N}</b> ({a + 1}~{a + len(chunk)}위)\n"
                   f"🕘 {now}  |  📅 기준일 {esc(base_date)}\n"
                   f"🗂 출처: {esc(source_label)}\n"
                   f"{fresh_line()}")
        if not tg_send_photo(png, caption):
            return False
        TOP40_SENT_PAGES.add(a)
        sent += 1
    return sent > 0


# ---------------------------------------------------------------- 기관 5일 순매수 TOP 40 (별도 현황판)
def caps_in_eok():
    """종목별 시가총액(억원). 단위를 확신할 수 없으면 빈 값 -> 시총 대비 %는 '–'로 표시"""
    caps = dict(CAPS_EOK)
    if not caps:
        vals = [v for v in RAW_CAPS.values() if v == v and v > 0]
        if not vals:
            return {}
        mx = max(vals)
        div = 1e8 if mx >= 1e12 else (100 if mx >= 5e7 else 1)  # 원 / 백만원 / 억원 추정
        caps = {c: v / div for c, v in RAW_CAPS.items() if v == v and v > 0}
    if not caps:
        return {}
    mx = max(caps.values())
    if not (1e6 <= mx <= 1e8):  # 1위 시총이 100조~1경 원이 아니면 단위 오판으로 보고 사용 안 함
        return {}
    return caps


def top_metrics(d21):
    """한 종목의 5일 기관 순매수 금액·연속 일수·등락률. 자료가 부족하면 None"""
    d = d21.reset_index(drop=True)
    if len(d) < TOP_DAYS + 1 or d["close"].isna().tail(TOP_DAYS + 1).any():
        return None
    inst5 = d["inst"].tail(TOP_DAYS)
    if inst5.isna().any():
        return None
    close = d["close"]
    amt = float((inst5 * close.tail(TOP_DAYS)).sum() / 1e8)  # 억원 (순매수 수량 x 종가, 추정)

    # 기관 연속 순매수/순매도 일수 (가장 최근 날부터 같은 방향이 이어진 일수)
    # 기관 TOP40은 실제 KRX 순매수금액, 연기금 TOP40은 연기금 금액으로 연속 수급 판정.
    streak_series = d["inst_val"] if "inst_val" in d.columns else d["inst"]
    vals = [x for x in streak_series.tolist()][::-1]
    sign = 1 if vals[0] > 0 else (-1 if vals[0] < 0 else 0)
    streak = 0
    if sign != 0:
        for x in vals:
            if x == x and (x > 0) == (sign > 0) and x != 0:
                streak += 1
            else:
                break
    return {
        "amt": amt, "sign": sign, "streak": streak, "all_days": len(vals),
        "day": (close.iloc[-1] / close.iloc[-2] - 1) * 100,
        "chg5": (close.iloc[-1] / close.iloc[-(TOP_DAYS + 1)] - 1) * 100,
    }


def streak_text(m):
    if m["sign"] == 0 or m["streak"] == 0:
        return "⚪ 보합"
    plus = "+" if m["streak"] >= m["all_days"] else ""
    return (f"🔴 {m['streak']}{plus}일 매수" if m["sign"] > 0
            else f"🔵 {m['streak']}{plus}일 매도")


def send_top40_messages(top_rows, base_date, source_label, krx_stock=None):
    rows = []
    for code, (name, d21) in top_rows.items():
        m = top_metrics(d21)
        if m is None:
            continue
        m["amt_est"] = m["amt"]                      # 수량 × 종가 추정값 (비교용으로 보관)
        act = TOP_AMT_EOK.get(code)
        if act is not None:                          # KRX 실제 순매수 거래대금이 있으면 그 값 사용
            m["amt"], m["amt_act"] = act, True
        elif krx_stock is not None:
            continue  # KRX 운영 모드에서는 추정 순매수금액으로 TOP 순위를 만들지 않음
        if m["amt"] <= 0:
            continue
        rows.append((code, name, m))
    if not rows:
        print("TOP 40: 계산 가능한 종목이 없습니다.")
        return []
    rows.sort(key=lambda x: x[2]["amt"], reverse=True)

    caps = caps_in_eok()
    picked = []
    for code, name, m in rows:
        if krx_stock is not None and name == code:      # KRX 경로는 상위 종목만 이름 조회
            name = krx_name(krx_stock, code)
        if is_excluded(name):
            continue
        picked.append((code, name, m))
        if len(picked) >= TOP_N:
            break

    for code, _, m in picked:
        m["today_amt"] = TOP_TODAY_EOK.get(str(code))
    check_top_sectors(krx_stock, base_date, "기관", picked)
    actual = bool(picked) and all(m.get("amt_act") for _, _, m in picked)
    cmp_txt = ""
    if actual:
        diffs = [(m["amt_est"] - m["amt"]) / abs(m["amt"]) * 100 for _, _, m in picked if m["amt"]]
        if diffs:
            cmp_txt = (f"수량×종가 추정치와의 차이: 평균 {sum(abs(x) for x in diffs) / len(diffs):.1f}% · "
                       f"최대 {max(abs(x) for x in diffs):.1f}%")
        try:  # 실제 금액 vs 추정 금액 비교 기록 (나중에 어느 쪽이 얼마나 다른지 분석용)
            cp = "history/amount_compare.csv"
            os.makedirs("history", exist_ok=True)
            pd.DataFrame([{"base_date": base_date, "code": c, "name": n, "amt_actual_eok": round(m["amt"], 1),
                           "amt_est_eok": round(m["amt_est"], 1),
                           "diff_pct": round((m["amt_est"] - m["amt"]) / abs(m["amt"]) * 100, 2)}
                          for c, n, m in picked]).to_csv(cp, mode="a", header=not os.path.exists(cp),
                                                           index=False, encoding="utf-8-sig")
        except Exception as e:
            print("금액 비교 기록 오류:", e)

    if TOP_FORMAT in ("image", "both"):
        if send_top40_images(picked, caps, base_date, source_label, actual, cmp_txt):
            if TOP_FORMAT == "image":
                return picked
        else:
            print("TOP 40 표 이미지를 만들거나 보내지 못해 글자 메시지로 대체합니다.")

    now = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    for part, (a, b) in enumerate(((0, 20), (20, 40))):
        chunk = picked[a:b]
        if not chunk or (TOP_FORMAT == "image" and a in TOP40_SENT_PAGES):
            continue
        header = (f"🏦 <b>기관 순매수 금액 TOP {TOP_N}</b> ({a + 1}~{a + len(chunk)}위)\n"
                  f"최근 {TOP_DAYS}거래일 기관이 가장 많이 사들인 종목\n"
                  f"🕘 {now}  |  📅 기준일 {esc(base_date)}\n"
                  f"🗂 출처: {esc(source_label)}\n"
                  f"{fresh_line()}"
                  f"━━━━━━━━━━━━━━")
        blocks = []
        for i, (code, name, m) in enumerate(chunk, a + 1):
            cap = caps.get(code)
            pct = f"{m['amt'] / cap * 100:.2f}%" if cap else "–"
            blocks.append(
                f"<b>{i}. {esc(name)}</b> ({esc(code)})\n"
                f"🏦 기준일 순매수 <b>{top40_today_text(m)}</b> · {TOP_DAYS}일 누적 <b>{m['amt']:+,.0f}억</b> · 시총 대비 {pct}\n"
                f"{streak_text(m)} · 등락 당일 {m['day']:+.1f}% · {TOP_DAYS}일 {m['chg5']:+.1f}% · 업종·테마 {esc(top40_sector_theme(code))}\n"
                f"──────────────")
        footer = ""
        if part == 1 or len(picked) <= 20:
            lines = [(f"※ 금액 = KRX 기관합계 순매수 거래대금(실제 체결금액)의 {TOP_DAYS}일 합계"
                      + (f" ({cmp_txt})" if cmp_txt else "")) if actual
                     else f"※ 금액 = 기관 일별 순매수 수량 × 종가의 {TOP_DAYS}일 합계(추정)",
                     f"※ 시총 대비 = {TOP_DAYS}일 순매수 금액 ÷ 시가총액"
                     + ("" if caps else " (시가총액 자료를 못 받아 '–' 표시)"),
                     ("※ 정규장 마감 후 자료이며 20시 최종 확정 전 값입니다 (수 % 이내 차이 가능) / "
                      if NOTES_EXTRA["provisional"] else "※ 확정 데이터 기준이며 장중 추정치는 아닙니다 / ")
                     + ("코스피·코스닥 전체 대상" if actual else "검사 대상은 시가총액 상위 종목"),
                     "※ ETF·레버리지·스팩·리츠 제외 / 위 조건 스크리너와는 별개의 현황판입니다",
                     "※ 투자 판단과 책임은 본인에게 있습니다."]
            footer = "\n".join(lines)
        send_blocks(header, blocks, footer)
    return picked


# ---------------------------------------------------------------- 연기금 TOP 40 + 기관·연기금 겹침 종목
def pick_top_pf(krx_stock):
    """연기금 5일 순매수(실제 체결금액) 큰 순 TOP N (조건·필터 없음, ETF·스팩·리츠만 이름으로 제외)"""
    rows = krx_pf_rows()
    if not rows:
        return []
    cand = []
    for code, (name, d21) in rows.items():
        m = top_metrics(d21)
        if m is None:
            continue
        m["amt"], m["amt_act"] = PF_AMT_EOK[code], True
        if m["amt"] <= 0:
            continue
        cand.append((code, name, m))
    cand.sort(key=lambda x: x[2]["amt"], reverse=True)
    picked = []
    for code, name, m in cand:
        if krx_stock is not None and name == code:
            name = krx_name(krx_stock, code)
        if is_excluded(name):
            continue
        picked.append((code, name, m))
        if len(picked) >= TOP_N:
            break
    for code, _, m in picked:
        m["today_amt"] = PF_TODAY_EOK.get(str(code))
    return picked


def render_overlap_image(rows, base_date, source_label):
    """기관 TOP N ∩ 연기금 TOP N 겹침 종목 표 (PNG 바이트). rows: (코드, 이름, 기관순위, 기관m, 연기금순위, 연기금m)"""
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        print("Pillow 불러오기 실패:", e)
        return None
    f_title, f_sub = load_font(30, True), load_font(19)
    f_head, f_body, f_bold = load_font(17), load_font(21), load_font(22, True)
    f_small = load_font(15)
    if not all([f_title, f_sub, f_head, f_body, f_bold, f_small]):
        return None
    RED, BLUE, INK, GRAY = (214, 40, 40), (40, 98, 214), (29, 29, 31), (165, 170, 178)
    PURPLE, PALE_PU = (112, 72, 190), (240, 232, 252)
    LINE, HEAD_BG, PINK = (232, 234, 238), (246, 247, 249), (253, 230, 230)
    ROWBG, ROWBG2 = (255, 255, 255), (249, 250, 252)
    W, ROW, TOP_H, HEAD_H = 1240, 54, 132, 70
    notes = [f"금액 = KRX 순매수 거래대금(실제 체결금액)의 {TOP_DAYS}일 합계 / 순위 = 각 TOP 40 안에서의 순위 "
             f"(기관 TOP {OVERLAP_RANK} ∩ 연기금 TOP {OVERLAP_RANK})",
             "기관합계에는 연기금이 포함되어 있어 두 순위는 완전히 독립적이지 않습니다 / ETF·레버리지·스팩·리츠 제외 / "
             "매수 추천이 아니며 투자 판단과 책임은 본인에게 있습니다"]
    if NOTES_EXTRA["provisional"]:
        notes.insert(1, NOTES_EXTRA["provisional"])
    tmp = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    foot = []
    for t in notes:
        foot += wrap_px(tmp, t, f_small, W - 48)
    H = TOP_H + HEAD_H + ROW * len(rows) + 30 + 24 * len(foot) + 14
    img = Image.new("RGB", (W, H), WHITE)
    d = ImageDraw.Draw(img)

    def tw(txt, font):
        return d.textlength(txt, font=font)

    def put(x, y, txt, font, color, align="left"):
        w = tw(txt, font)
        x0 = x if align == "left" else (x - w if align == "right" else x - w / 2)
        d.text((x0, y), txt, font=font, fill=color, anchor="lm")

    def streak(x, cy, m):
        n, sg = m["streak"], m["sign"]
        plus = "+" if m["streak"] >= m["all_days"] else ""
        if sg > 0 and n:
            t = f"{n}{plus}일 매수"
            draw_pill(d, t, f_bold, x, cy, WHITE if n >= 10 else DRED, RED if n >= 10 else PALE_RED, "center")
        elif sg < 0 and n:
            t = f"{n}{plus}일 매도"
            draw_pill(d, t, f_bold, x, cy, WHITE if n >= 10 else BLUE, BLUE if n >= 10 else PALE_BLUE, "center")
        else:
            put(x, cy, "보합", f_body, GRAY, "center")

    d.rounded_rectangle((24, 22, 62, 60), radius=8, fill=(228, 236, 255))
    put(43, 41, "M", f_bold, BLUE, "center")
    put(76, 41, "기관·연기금 동시 순매수", f_title, INK)
    put(76 + tw("기관·연기금 동시 순매수", f_title) + 14, 45,
        f"기관 TOP {OVERLAP_RANK} ∩ 연기금 TOP {OVERLAP_RANK} · {len(rows)}종목", f_sub, GRAY)
    put(24, 84, f"기준일 {base_date}  ·  출처 {source_label}", f_small, GRAY)
    if FRESH and FRESH.get("lag", 0) > 0:
        put(24, 110, f"※ 최신 수급 미반영: 예상 기준일 {FRESH['expected']}, 실제 {FRESH['base']} ({FRESH['lag']}거래일 전 자료)", f_small, RED)
    elif FRESH:
        put(24, 110, "최신 자료 (예상 기준일과 일치)", f_small, GRAY)

    C_RANK, X_NAME = 36, 76
    R_IA, C_IR, R_PA, C_PR = 410, 480, 620, 690
    C_IS, C_PS, R_DAY, R_CHG = 818, 956, 1108, 1206
    y0 = TOP_H
    d.rectangle((0, y0, W, y0 + HEAD_H), fill=HEAD_BG)
    d.rectangle((300, y0, R_IA + 18, y0 + HEAD_H), fill=PINK)
    d.rectangle((510, y0, R_PA + 18, y0 + HEAD_H), fill=PALE_PU)
    hy = y0 + HEAD_H // 2

    def head2(x, a, b, align, color=GRAY):
        put(x, hy - 12, a, f_head, color, align)
        put(x, hy + 12, b, f_head, color, align)

    put(C_RANK, hy, "#", f_head, GRAY, "center")
    put(X_NAME, hy, "종목명", f_head, GRAY)
    head2(R_IA, f"기관 {TOP_DAYS}일", "(억)", "right", RED)
    head2(C_IR, "기관", "순위", "center")
    head2(R_PA, f"연기금 {TOP_DAYS}일", "(억)", "right", PURPLE)
    head2(C_PR, "연기금", "순위", "center")
    head2(C_IS, "기관 연속", "순매수", "center")
    head2(C_PS, "연기금 연속", "순매수", "center")
    head2(R_DAY, "등락률", "", "right")
    head2(R_CHG, f"{TOP_DAYS}거래일", "", "right")

    def chg_color(v):
        return RED if v > 0 else (BLUE if v < 0 else INK)

    for i, (code, name, ra, ma, rp, mp) in enumerate(rows):
        top = y0 + HEAD_H + i * ROW
        cy = top + ROW // 2
        d.rectangle((0, top, W, top + ROW), fill=ROWBG if i % 2 == 0 else ROWBG2)
        d.rectangle((300, top, R_IA + 18, top + ROW), fill=PINK)
        d.rectangle((510, top, R_PA + 18, top + ROW), fill=PALE_PU)
        d.line((0, top + ROW, W, top + ROW), fill=LINE, width=1)
        put(C_RANK, cy, str(i + 1), f_body, GRAY, "center")
        nm = name
        while tw(nm, f_bold) > 210 and len(nm) > 2:
            nm = nm[:-1]
        if nm != name:
            nm = nm[:-1] + "…"
        put(X_NAME, cy, nm, f_bold, INK)
        put(R_IA, cy, f"{ma['amt']:+,.0f}", f_bold, DRED, "right")
        put(R_PA, cy, f"{mp['amt']:+,.0f}", f_bold, PURPLE, "right")
        for x, rk in ((C_IR, ra), (C_PR, rp)):   # 순위: 5위 안이면 진한 면, 아니면 옅은 면
            if rk <= 5:
                draw_pill(d, f"{rk}위", f_bold, x, cy, WHITE, RED if x == C_IR else PURPLE, "center")
            else:
                draw_pill(d, f"{rk}위", f_body, x, cy, DRED if x == C_IR else PURPLE, PALE_RED if x == C_IR else PALE_PU, "center")
        streak(C_IS, cy, ma)
        streak(C_PS, cy, mp)
        put(R_DAY, cy, f"{ma['day']:+.1f}%", f_bold if abs(ma["day"]) >= 5 else f_body, chg_color(ma["day"]), "right")
        put(R_CHG, cy, f"{ma['chg5']:+.1f}%", f_bold if abs(ma["chg5"]) >= 10 else f_body, chg_color(ma["chg5"]), "right")

    fy = y0 + HEAD_H + ROW * len(rows) + 24
    for j, line in enumerate(foot):
        put(24, fy + 24 * j, line, f_small, GRAY)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def send_overlap(picked_inst, picked_pf, base_date, source_label):
    n = OVERLAP_RANK
    a = {c: (i, nm, m) for i, (c, nm, m) in enumerate(picked_inst[:n], 1)}
    b = {c: (i, nm, m) for i, (c, nm, m) in enumerate(picked_pf[:n], 1)}
    common = sorted([c for c in a if c in b], key=lambda c: (a[c][0] + b[c][0], a[c][0]))
    if not common:
        send_plain(f"🤝 기관·연기금 겹치는 종목 없음 (기관 TOP {n} ∩ 연기금 TOP {n}, 기준일 {base_date})")
        return
    rows = [(c, a[c][1], a[c][0], a[c][2], b[c][0], b[c][2]) for c in common]
    caption = (f"🤝 <b>기관·연기금 동시 순매수</b> (기관 TOP {n} ∩ 연기금 TOP {n})\n"
               f"겹치는 종목 <b>{len(rows)}개</b> · 📅 기준일 {esc(base_date)}\n"
               f"🗂 출처: {esc(source_label)}\n{fresh_line()}")
    if TOP_FORMAT in ("image", "both"):
        png = render_overlap_image(rows, base_date, source_label)
        if png is not None and tg_send_photo(png, caption):
            if TOP_FORMAT == "image":
                return
    blocks = []
    for i, (c, nm, ra, ma, rp, mp) in enumerate(rows, 1):
        blocks.append(f"<b>{i}. {esc(nm)}</b> ({esc(c)})\n"
                      f"🏦 기관 {ra}위 <b>{ma['amt']:+,.0f}억</b> · {streak_text(ma)}\n"
                      f"🏛 연기금 {rp}위 <b>{mp['amt']:+,.0f}억</b> · {streak_text(mp)}\n──────────────")
    send_blocks(caption, blocks, "※ 기관합계에는 연기금이 포함됩니다. 투자 판단과 책임은 본인에게 있습니다.")


def send_pf_messages(krx_stock, base_date, source_label, picked_inst):
    if not SEND_PF:
        return
    if krx_stock is None:
        send_plain("🏛 연기금 순매수 TOP 40: KRX 출처에서만 제공됩니다 (이번 실행은 KRX 자료가 없어 생략)")
        return
    if not PF_AMT_EOK:
        send_plain("⚠ 연기금 순매수 TOP 40: 연기금 자료를 받지 못했습니다.\n진단: " + (PF_ERR["msg"] or "원인 기록 없음"))
        return
    picked = pick_top_pf(krx_stock)
    if picked:
        check_top_sectors(krx_stock, base_date, "연기금", picked)
    if not picked:
        send_plain("🏛 연기금 순매수 TOP 40: 5일 순매수가 플러스인 종목이 없습니다")
        return
    caps = caps_in_eok()
    CUR_TOP.update(who="연기금", inv="연기금", icon="🏛")
    try:
        sent = False
        if TOP_FORMAT in ("image", "both"):
            sent = send_top40_images(picked, caps, base_date, source_label, True, "")
        if not (sent and TOP_FORMAT == "image"):
            now = dt.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
            for a, b in ((0, 20), (20, 40)):
                chunk = picked[a:b]
                if not chunk or (TOP_FORMAT == "image" and a in TOP40_SENT_PAGES):
                    continue
                header = (f"🏛 <b>연기금 순매수 금액 TOP {TOP_N}</b> ({a + 1}~{a + len(chunk)}위)\n"
                          f"🕘 {now}  |  📅 기준일 {esc(base_date)}\n🗂 출처: {esc(source_label)}\n{fresh_line()}")
                blocks = []
                for i, (code, name, m) in enumerate(chunk, a + 1):
                    cap = caps.get(code)
                    pct = f"{m['amt'] / cap * 100:.2f}%" if cap else "–"
                    blocks.append(f"<b>{i}. {esc(name)}</b> ({esc(code)})\n"
                                  f"🏛 기준일 순매수 <b>{top40_today_text(m)}</b> · {TOP_DAYS}일 누적 <b>{m['amt']:+,.0f}억</b> · 시총 대비 {pct}\n"
                                  f"{streak_text(m)} · 등락 당일 {m['day']:+.1f}% · {TOP_DAYS}일 {m['chg5']:+.1f}% · 업종·테마 {esc(top40_sector_theme(code))}\n──────────────")
                send_blocks(header, blocks, "※ 금액 = KRX 연기금 순매수 거래대금(실제 체결금액) 5일 합계 / 조건·필터 없는 현황판 / 투자 판단과 책임은 본인에게 있습니다.")
    finally:
        CUR_TOP.update(who="기관", inv="기관합계", icon="🏦")
    send_overlap(picked_inst, picked, base_date, source_label)


# ---------------------------------------------------------------- 자료 신선도 (기준일 지연 점검)
def prev_trading_day(d):
    """d 보다 이전의 가장 가까운 거래일"""
    d = d - dt.timedelta(days=1)
    while is_market_closed(d):
        d -= dt.timedelta(days=1)
    return d


def expected_base_date(now):
    """지금 시각에 '있어야 정상'인 기준일: 거래일 16시 이후면 오늘, 그 외에는 직전 거래일"""
    today = now.date()
    if not is_market_closed(today) and now.hour >= 16:
        return today
    return prev_trading_day(today)


def trading_lag(base, expected):
    """base 가 expected 보다 몇 거래일 늦은지 (같거나 최신이면 0)"""
    n, d = 0, base
    while d < expected:
        d += dt.timedelta(days=1)
        if not is_market_closed(d):
            n += 1
    return n


def compute_fresh(now, base_date):
    try:
        base = dt.date.fromisoformat(str(base_date))
    except Exception:
        return {}
    exp = expected_base_date(now)
    return {"expected": exp.isoformat(), "base": base.isoformat(), "lag": trading_lag(base, exp)}


def fresh_line():
    if not FRESH:
        return ""
    if FRESH["lag"] > 0:
        return (f"⚠ <b>최신 수급 미반영</b>: 예상 기준일 {FRESH['expected']}, "
                f"실제 {FRESH['base']} ({FRESH['lag']}거래일 전 자료)\n")
    return "✅ 최신 자료 (예상 기준일과 일치)\n"


FRESH_COLS = ["run_at", "source", "expected_base", "actual_base", "lag_days",
              "stocks_at_base_pct", "total", "nodata", "candidates", "calc_min", "status"]


def record_freshness(now, source, base_dates, total, nodata, candidates, status, t0):
    """실행마다 한 줄 기록 -> 몇 주 쌓이면 어느 시각에 최신 자료가 나오는지 확인 가능"""
    try:
        os.makedirs(os.path.dirname(FRESH_PATH) or ".", exist_ok=True)
        top = max(base_dates) if base_dates else ""
        pct = round(base_dates.count(top) / len(base_dates) * 100, 1) if base_dates else ""
        row = {
            "run_at": now.strftime("%Y-%m-%d %H:%M"), "source": source,
            "expected_base": FRESH.get("expected", expected_base_date(now).isoformat()),
            "actual_base": top, "lag_days": FRESH.get("lag", ""),
            "stocks_at_base_pct": pct, "total": total, "nodata": nodata,
            "candidates": candidates, "calc_min": round((time.time() - t0) / 60, 1),
            "status": status,
        }
        new_file = not os.path.exists(FRESH_PATH)
        pd.DataFrame([row], columns=FRESH_COLS).to_csv(
            FRESH_PATH, mode="a", header=new_file, index=False, encoding="utf-8-sig")
    except Exception as e:
        print("신선도 기록 오류:", type(e).__name__, e)


# ---------------------------------------------------------------- 11:30 장중 점검 (전날 저녁 후보 대상)
RT_CODE = ["itemCode", "stockCode", "code", "symbolCode", "cd"]
RT_PRICE = ["closePrice", "currentPrice", "nowPrice", "tradePrice", "price", "nv"]
RT_VOL = ["accumulatedTradingVolume", "tradingVolume", "volume", "accVolume", "aq"]


def fetch_realtime(codes):
    """네이버 공개 실시간 API로 후보 종목의 현재가/누적거래량/거래대금 조회.

    비공식 API라 변경될 수 있다. 실패한 종목은 임의의 전일 종가로 대체하지 않는다.
    """
    out = {}
    today = dt.datetime.now(KST).strftime("%Y-%m-%d")

    for code in dict.fromkeys(str(c).zfill(6) for c in codes):
        url = f"https://polling.finance.naver.com/api/realtime/domestic/stock/{code}"
        data = get_json(url, retry=2)
        items = data.get("datas", []) if isinstance(data, dict) else []
        if not isinstance(items, list):
            continue

        for d in items:
            if not isinstance(d, dict) or str(d.get("itemCode", "")) != code:
                continue

            # 과거 날짜의 값을 장중 현재가로 오인하지 않도록 확인한다.
            traded_at = str(d.get("localTradedAt") or "")
            if not traded_at.startswith(today):
                print(f"장중 시세 기준일 불일치: {code} / {traded_at or '날짜 없음'}")
                continue

            price = to_num(pick(d, ["closePriceRaw", "closePrice", "currentPrice"]))
            vol = to_num(pick(d, ["accumulatedTradingVolumeRaw", "accumulatedTradingVolume"]))
            value = to_num(pick(d, ["accumulatedTradingValueRaw"]))

            if not (np.isfinite(price) and price > 0 and np.isfinite(vol) and vol >= 0):
                print(f"장중 시세 필수 항목 누락: {code}")
                continue

            # KRX 정규장 거래대금/거래량: 응답의 원 단위 raw 필드를 사용.
            # 금액 raw가 없으면 오차가 큰 '현재가 x 누적거래량'으로 대체하지 않는다.
            out[code] = {
                "price": price,
                "vol": vol,
                "val_raw": value,
                "val": value if np.isfinite(value) and value >= 0 else float("nan"),
            }
            if not LAST_INFO["keys"]:
                LAST_INFO["keys"] = ", ".join(list(d.keys())[:20])
            break

    print(f"장중 시세 조회: 요청 {len(codes)}종목 / 성공 {len(out)}종목")
    return out


def intraday_rows(cand, rt):
    rows = []
    for _, c in cand.iterrows():
        v = rt.get(c["code"])
        row = {"code": c["code"], "name": c["name"], "ycl": c["close"], "n_conds": c["n_conds"],
               "pullback": c["pullback2"] == "Y", "price": None, "chg": None, "state": "–", "rank": 3,
               "pos": None, "val_eok": None, "pace_val": None, "pace_vol": None}
        if v and v["price"] == v["price"] and v["price"] > 0:
            row["price"] = v["price"]
            if c["close"] and c["close"] > 0:
                row["chg"] = (v["price"] / c["close"] - 1) * 100
            hi, lo = c["box_hi"], c["box_lo"]
            if hi == hi and lo == lo and hi > lo:
                if v["price"] > hi:
                    row["state"], row["rank"] = "상단 돌파", 0
                elif v["price"] < lo:
                    row["state"], row["rank"] = "하단 이탈", 1
                else:
                    row["pos"] = (v["price"] - lo) / (hi - lo) * 100
                    row["state"], row["rank"] = f"박스 안 {row['pos']:.0f}%", 2
            if v.get("val") == v.get("val") and v.get("val"):
                row["val_eok"] = v["val"] / 1e8
                if c["avg_val"] == c["avg_val"] and c["avg_val"] > 0:
                    row["pace_val"] = row["val_eok"] / c["avg_val"] * 100
            if v["vol"] == v["vol"] and c["avg_vol"] == c["avg_vol"] and c["avg_vol"] > 0:
                row["pace_vol"] = v["vol"] / c["avg_vol"] * 100
        rows.append(row)
    rows.sort(key=lambda r: (r["rank"], -(r["pace_val"] or 0)))
    return rows


def render_intraday_image(rows, shown, base_date, now_txt, n_cand, start_rank=1, page_no=1, page_total=1):
    try:
        from PIL import Image, ImageDraw
    except Exception as e:
        print("Pillow 불러오기 실패:", e)
        return None
    f_title, f_sub = load_font(30, True), load_font(19)
    f_head, f_body, f_bold = load_font(17), load_font(21), load_font(21, True)
    f_small = load_font(15)
    if not all([f_title, f_sub, f_head, f_body, f_bold, f_small]):
        return None
    RED, BLUE, INK, GRAY = (217, 58, 58), (47, 111, 214), (29, 29, 31), (150, 155, 163)
    ORANGE, GOLD = (245, 140, 30), (232, 176, 20)
    LINE, HEAD_BG, YEL, LBLUE = (232, 234, 238), (246, 247, 249), (255, 249, 226), (234, 241, 255)
    W, ROW, TOP_H, HEAD_H = 1100, 50, 112, 70
    notes = ["속도 = 오늘 누적 거래대금 ÷ 저녁 검색 당시 기록한 일평균 거래대금 (신규 기준 10일, 100% 이상이면 하루 평균 초과) / "
             "박스 = 20일 종가 범위 (상단 돌파·하단 이탈)",
             "장중 값은 계속 변하며 확정 자료가 아닙니다. 매수 추천이 아니며 투자 판단과 책임은 본인에게 있습니다."]
    if page_total > 1:
        notes.append(f"전체 {n_cand}종목 중 {start_rank}~{start_rank + len(shown) - 1}위 · {page_no}/{page_total} 페이지")
    tmp = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    foot = []
    for t in notes:
        foot += wrap_px(tmp, t, f_small, W - 48)
    H = TOP_H + HEAD_H + ROW * len(shown) + 50 + 24 * len(foot) + 14
    img = Image.new("RGB", (W, H), (255, 255, 255))
    d = ImageDraw.Draw(img)

    def tw(txt, font):
        return d.textlength(txt, font=font)

    def put(x, y, txt, font, color, align="left"):
        w = tw(txt, font)
        x0 = x if align == "left" else (x - w if align == "right" else x - w / 2)
        d.text((x0, y), txt, font=font, fill=color, anchor="lm")

    d.rounded_rectangle((24, 22, 62, 60), radius=8, fill=(228, 236, 255))
    put(43, 41, "M", f_bold, BLUE, "center")
    put(76, 41, "장중 점검", f_title, INK)
    page_info = f" · {page_no}/{page_total}페이지" if page_total > 1 else ""
    put(76 + tw("장중 점검", f_title) + 14, 45, f"어제 저녁 후보 {n_cand}종목의 현재 상태{page_info}", f_sub, GRAY)
    put(24, 86, f"후보 기준일 {base_date}  ·  조회 {now_txt}  ·  출처 네이버 증권 실시간 시세", f_small, GRAY)

    C_RANK, C_SIG, X_NAME = 34, 74, 100
    R_PRICE, R_CHG, C_BOX, R_VAL, R_PV, R_VV = 450, 556, 664, 846, 958, 1070
    y0 = TOP_H
    d.rectangle((0, y0, W, y0 + HEAD_H), fill=HEAD_BG)
    hy = y0 + HEAD_H // 2

    def head2(x, a, b, align):
        put(x, hy - 12, a, f_head, GRAY, align)
        put(x, hy + 12, b, f_head, GRAY, align)

    put(C_RANK, hy, "#", f_head, GRAY, "center")
    put(X_NAME, hy, "종목명", f_head, GRAY)
    head2(R_PRICE, "현재가", "(원)", "right")
    head2(R_CHG, "어제 대비", "", "right")
    head2(C_BOX, "박스 상태", "(20일 종가)", "center")
    head2(R_VAL, "오늘 거래대금", "(억)", "right")
    head2(R_PV, "거래대금", "속도", "right")
    head2(R_VV, "거래량", "속도", "right")

    for i, r in enumerate(shown):
        top = y0 + HEAD_H + i * ROW
        cy = top + ROW // 2
        if r["rank"] == 0:
            d.rectangle((0, top, W, top + ROW), fill=YEL)
        elif r["rank"] == 1:
            d.rectangle((0, top, W, top + ROW), fill=LBLUE)
        d.line((0, top + ROW, W, top + ROW), fill=LINE, width=1)
        put(C_RANK, cy, str(start_rank + i), f_body, GRAY, "center")
        marks = []
        if r["n_conds"] >= 3:
            marks.append(("dot", RED))
        elif r["n_conds"] == 2:
            marks.append(("dot", ORANGE))
        if r["pullback"]:
            marks.append(("star", GOLD))
        for j, (kind, col) in enumerate(marks):
            cx = C_SIG + (j - (len(marks) - 1) / 2) * 26
            if kind == "dot":
                d.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=col)
            else:
                draw_star(d, cx, cy, 11, col)
        nm = r["name"]
        while tw(nm, f_bold) > 250 and len(nm) > 2:
            nm = nm[:-1]
        if nm != r["name"]:
            nm = nm[:-1] + "…"
        put(X_NAME, cy, nm, f_bold, INK)
        if r["price"] is None:
            put(R_PRICE, cy, "조회 실패", f_body, GRAY, "right")
            continue
        put(R_PRICE, cy, f"{r['price']:,.0f}", f_body, INK, "right")
        if r["chg"] is not None:
            put(R_CHG, cy, f"{r['chg']:+.1f}%", f_bold, RED if r["chg"] > 0 else (BLUE if r["chg"] < 0 else INK), "right")
        if r["rank"] == 0:
            draw_pill(d, r["state"], f_bold, C_BOX, cy, WHITE, RED, "center", padx=12)
        elif r["rank"] == 1:
            draw_pill(d, r["state"], f_bold, C_BOX, cy, WHITE, BLUE, "center", padx=12)
        else:
            put(C_BOX, cy, r["state"], f_body, INK, "center")
        put(R_VAL, cy, f"{r['val_eok']:,.0f}" if r["val_eok"] is not None else "–", f_body, INK, "right")
        for x, key in ((R_PV, "pace_val"), (R_VV, "pace_vol")):
            v = r[key]
            if v is None:
                put(x, cy, "–", f_body, GRAY, "right")
            elif v >= 100:
                draw_pill(d, f"{v:.0f}%", f_bold, x, cy, WHITE, RED, "right", padx=10)
            else:
                put(x, cy, f"{v:.0f}%", f_body, INK if v >= 50 else GRAY, "right")

    ly = y0 + HEAD_H + ROW * len(shown) + 26
    x = 24
    d.ellipse((x, ly - 8, x + 16, ly + 8), fill=RED)
    put(x + 22, ly, "어제 조건 3개 충족", f_small, INK)
    x += 22 + tw("어제 조건 3개 충족", f_small) + 20
    d.ellipse((x, ly - 8, x + 16, ly + 8), fill=ORANGE)
    put(x + 22, ly, "2개 충족", f_small, INK)
    x += 22 + tw("2개 충족", f_small) + 20
    draw_star(d, x + 8, ly, 10, GOLD)
    put(x + 24, ly, "눌림목 후보", f_small, INK)
    x += 24 + tw("눌림목 후보", f_small) + 24
    d.rectangle((x, ly - 8, x + 16, ly + 8), fill=YEL, outline=LINE)
    put(x + 22, ly, "박스 상단 돌파", f_small, INK)
    x += 22 + tw("박스 상단 돌파", f_small) + 20
    d.rectangle((x, ly - 8, x + 16, ly + 8), fill=LBLUE, outline=LINE)
    put(x + 22, ly, "박스 하단 이탈", f_small, INK)
    for j, line in enumerate(foot):
        put(24, ly + 28 + 24 * j, line, f_small, GRAY)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def run_intraday():
    now = dt.datetime.now(KST)
    if not FORCE and is_market_closed(now.date()):
        print("휴장일이라 장중 점검을 건너뜁니다:", now.date())
        return
    snapshot = load_evening_snapshot()
    if snapshot is None:
        send_plain("⏱ 장중 점검: 마지막 정상 저녁 검색 목록(history/latest_evening.csv)이 없습니다."
                   "\n최신 버전의 저녁 main 검색을 한 번 정상 실행하면 자동으로 생성됩니다."
                   "\n기존 누적 히스토리는 후보로 재사용하지 않습니다.")
        return
    last, run_at, cand = snapshot
    expected = prev_trading_day(now.date()).isoformat()
    if last != expected:
        msg = (f"⚠ 장중 점검 생략: 마지막 정상 저녁 검색 기준일 {last} / "
               f"이번 점검에서 필요한 전 거래일 {expected}\n"
               f"저녁 검색 기준이 맞지 않아 오래된 후보를 전송하지 않습니다.")
        print(msg)
        send_plain(msg)
        return
    if cand.empty:
        print(f"장중 점검: 전날 마지막 정상 검색 후보 0종목 (기준일 {last}, 실행 {run_at})")
        return bool(tg_send(f"⏱ 장중 점검: {last} 마지막 정상 검색(실행 {run_at})의 후보는 0종목입니다.",
                            use_html=False))
    cand = cand.sort_values(["n_conds", "inst_amt"], ascending=False)
    codes = list(cand["code"])
    print(f"장중 점검: 전날 마지막 정상 검색 후보 {len(codes)}종목 "
          f"(기준일 {last}, 검색 실행 {run_at})")
    rt = fetch_realtime(codes)
    if not rt:
        send_plain("⚠ 장중 점검: 실시간 시세를 받지 못했습니다.\n진단: "
                   + (LAST_INFO["msg"] or "원인 기록 없음") + f"\n응답 항목: {LAST_INFO['keys'] or '없음'}")
        return
    rows = intraday_rows(cand, rt)
    n_break = sum(1 for r in rows if r["rank"] == 0)
    n_out = sum(1 for r in rows if r["rank"] == 1)
    n_fast = sum(1 for r in rows if (r["pace_val"] or 0) >= 100)
    n_fail = sum(1 for r in rows if r["price"] is None)
    now_txt = now.strftime("%m/%d %H:%M")
    caption = (f"⏱ <b>장중 점검</b> ({esc(now_txt)})\n"
               f"어제 최종 정상 검색 {len(rows)}종목 (기준일 {esc(last)}, 검색 {esc(run_at)})\n"
               f"📈 박스 상단 돌파 <b>{n_break}</b> · 📉 하단 이탈 <b>{n_out}</b> · "
               f"🔥 거래대금 평균 초과 <b>{n_fast}</b>" + (f" · 조회 실패 {n_fail}" if n_fail else ""))
    batch = 20  # 표 1장당 20종목; 전체 후보를 제한 없이 페이지로 나눠 발송
    total_pages = (len(rows) + batch - 1) // batch
    failures = []
    all_pages_sent = True
    for page in range(total_pages):
        start = page * batch
        part = rows[start:start + batch]
        page_caption = caption + f"\n📄 {page + 1}/{total_pages} · {start + 1}~{start + len(part)}위"
        png = render_intraday_image(rows, part, last, now_txt, len(rows),
                                    start_rank=start + 1, page_no=page + 1, page_total=total_pages)
        if png is not None and tg_send_photo(png, page_caption[:1000]):
            continue
        print(f"장중 점검 사진 {page + 1}/{total_pages} 실패 → 해당 페이지만 글자 메시지 대체")
        blocks = []
        for i, r in enumerate(part, start + 1):
            if r["price"] is None:
                blocks.append(f"{i}. {esc(r['name'])} - 조회 실패")
                continue
            pv = f"{r['pace_val']:.0f}%" if r["pace_val"] is not None else "–"
            ch = f"{r['chg']:+.1f}%" if r["chg"] is not None else "–"
            blocks.append(f"<b>{i}. {esc(r['name'])}</b> {r['price']:,.0f}원 ({ch}) · "
                          f"{esc(r['state'])} · 거래대금 속도 {pv}")
        if not send_blocks(page_caption, blocks, "※ 장중 값은 확정 자료가 아니며 매수 추천이 아닙니다."):
            all_pages_sent = False
            print(f"장중 점검 {page + 1}/{total_pages}: 사진과 문자 전송 모두 실패")
        failures.append(page + 1)
    print(f"장중 점검 전종목 전송 처리: {len(rows)}종목 / {total_pages}페이지 / 문자 대체 {len(failures)}페이지")
    return all_pages_sent  # all pages delivered by photo or text replacement


# ---------------------------------------------------------------- 도착 점검 (네이버/KRX 에 당일 수급이 도착했는지)
def run_probe():
    now = dt.datetime.now(KST)
    # 도착 여부는 '오늘 자료'가 왔는지로 판단 (휴장일이면 직전 거래일)
    exp = now.date() if not is_market_closed(now.date()) else prev_trading_day(now.date())
    lines = [f"🔎 자료 도착 점검 ({now.strftime('%m/%d %H:%M')})", f"오늘 자료 기준일: {exp.isoformat()}"]
    naver_date, krx_date = "", ""

    # 네이버 (삼성전자로 확인)
    try:
        df = get_rows("005930")
        if df is None:
            lines.append("• 네이버 증권: 조회 실패 - " + (LAST_INFO["msg"] or "원인 기록 없음"))
        else:
            ok = df[df["inst"].notna()]
            naver_date = f"{ok['date'].iloc[-1][:4]}-{ok['date'].iloc[-1][4:6]}-{ok['date'].iloc[-1][6:]}" if len(ok) else ""
            latest_any = df["date"].iloc[-1]
            latest_any = f"{latest_any[:4]}-{latest_any[4:6]}-{latest_any[6:]}"
            mark = "✅ 도착" if naver_date and dt.date.fromisoformat(naver_date) >= exp else "⚠ 미도착"
            extra = "" if latest_any == naver_date else f" (시세는 {latest_any}까지 있으나 기관 수급은 미반영)"
            lines.append(f"• 네이버 증권: 기관 수급 최신 기준일 {naver_date or '없음'} {mark}{extra}")
    except Exception as e:
        lines.append(f"• 네이버 증권: 오류 {type(e).__name__}: {str(e)[:100]}")

    # KRX
    lines.append("• KRX 계정 정보(Secrets): " + ("설정됨" if (KRX_ID and KRX_PW) else "비어 있음 ⚠"))
    LAST_INFO["msg"] = ""
    stock = krx_import()
    if stock is None:
        lines.append("• KRX: 조회 실패 - " + LAST_INFO["msg"])
    else:
        try:
            ref = stock.get_market_ohlcv_by_date((now.date() - dt.timedelta(days=15)).strftime("%Y%m%d"),
                                                 now.date().strftime("%Y%m%d"), "005930")
            dates = [d.strftime("%Y%m%d") for d in ref.index]
            for d in reversed(dates[-6:]):
                net = krx_net(stock, d, "KOSPI")
                if net is not None and len(net) > 0:
                    krx_date = f"{d[:4]}-{d[4:6]}-{d[6:]}"
                    break
            if krx_date:
                mark = "✅ 도착" if dt.date.fromisoformat(krx_date) >= exp else "⚠ 미도착"
                lines.append(f"• KRX: 기관 수급 최신 기준일 {krx_date} {mark}")
                # 시각별 비교용: 기관 순매수 금액 합계와 상위 종목 (15:50 값 vs 20시 이후 최종값 비교)
                snap_rows, totals, top_lines = [], [], []
                dkey = krx_date.replace("-", "")
                for m in ("KOSPI", "KOSDAQ"):
                    sdf, col = krx_net_df(stock, dkey, m)
                    if sdf is None:
                        continue
                    amt = pd.to_numeric(sdf[col], errors="coerce") / 1e8
                    totals.append(f"{m} {amt.sum():+,.0f}억")
                    top = amt.sort_values(ascending=False).head(20)
                    for rk, (code, v) in enumerate(top.items(), 1):
                        nm = str(sdf.loc[code, "종목명"]) if "종목명" in sdf.columns else code
                        snap_rows.append({"checked_at": now.strftime("%Y-%m-%d %H:%M"), "date": krx_date,
                                          "market": m, "rank": rk, "code": code, "name": nm, "net_eok": round(float(v), 1)})
                    if len(top):
                        top_lines.append(f"   {m} 상위: " + ", ".join(
                            f"{str(sdf.loc[c, '종목명']) if '종목명' in sdf.columns else c} {v:+,.0f}억"
                            for c, v in list(top.items())[:3]))
                if totals:
                    lines.append("   기관 순매수 합계: " + " · ".join(totals))
                lines.extend(top_lines)
                if snap_rows:
                    try:
                        sp = "history/inst_snapshot.csv"
                        os.makedirs("history", exist_ok=True)
                        pd.DataFrame(snap_rows).to_csv(sp, mode="a", header=not os.path.exists(sp),
                                                       index=False, encoding="utf-8-sig")
                    except Exception as e:
                        print("스냅샷 기록 오류:", e)
            else:
                lines.append("• KRX: 기관 수급을 받지 못함 - " + (LAST_INFO["msg"] or "자료 없음 (로그인/접속 확인 필요)"))
        except Exception as e:
            lines.append(f"• KRX: 오류 {type(e).__name__}: {str(e)[:120]}")
    lines.append("※ 같은 점검을 시각을 바꿔 여러 번 실행하면 당일 자료가 처음 도착하는 시각을 알 수 있습니다.")

    # 기록 (history/arrival.csv)
    try:
        path = "history/arrival.csv"
        os.makedirs("history", exist_ok=True)
        row = {"checked_at": now.strftime("%Y-%m-%d %H:%M"), "expected": exp.isoformat(),
               "naver_date": naver_date, "krx_date": krx_date}
        pd.DataFrame([row]).to_csv(path, mode="a", header=not os.path.exists(path),
                                   index=False, encoding="utf-8-sig")
    except Exception as e:
        print("도착 기록 오류:", e)
    send_plain("\n".join(lines))


# ---------------------------------------------------------------- 모의매매 실험: 실제 주문을 생성하지 않습니다.
SIM_EVENT_COLS = ["event_id", "base_date", "code", "name", "basis", "sim_version", "signal_type",
                  "conds", "n_conds", "signal_close", "inst_amt10_eok", "concentration_pct",
                  "ma_label", "box_pos", "pullback_stage", "reason", "alert_sent"]
SIM_OUTCOME_COLS = (["event_id", "base_date", "code", "signal_type", "sim_version",
                     "entry_date", "entry_open", "status"] +
                    [f"ret{n}_pct" for n in SIM_HORIZONS] +
                    [f"mfe{n}_pct" for n in SIM_HORIZONS] +
                    [f"mae{n}_pct" for n in SIM_HORIZONS])
SIM_PAPER_COLS = ["event_id", "base_date", "code", "name", "sim_version", "status",
                  "entry_date", "entry_price", "shares", "notional_krw", "exit_date", "exit_price",
                  "exit_reason", "gross_pct", "net_pct", "max_favorable_pct", "max_adverse_pct",
                  "latest_close", "last_price_date", "unrealized_pct", "risk_notice_date", "exit_notice_sent", "skip_reason"]
SIM_PAPER_V2_COLS = SIM_PAPER_COLS + ["price_basis", "first_gap_pct", "first_day_close_pct"]
SIM_SUMMARY_COLS = ["asof", "sim_version", "signal_type", "segment_type", "segment", "n_signals",
                    "n_ret1", "avg_ret1_pct", "n_ret3", "avg_ret3_pct",
                    "n_ret5", "avg_ret5_pct", "win5_pct", "avg_mfe5_pct", "avg_mae5_pct",
                    "n_ret10", "avg_ret10_pct", "win10_pct", "n_ret20", "avg_ret20_pct", "win20_pct",
                    "paper_closed", "paper_win_pct", "paper_avg_net_pct"]


def sim_read_csv(path, cols):
    """손상된 파일을 절대 빈 CSV로 대체하지 않는다."""
    if not os.path.isfile(path):
        return pd.DataFrame(columns=cols)
    try:
        x = pd.read_csv(path, encoding="utf-8-sig", dtype=str, keep_default_na=False)
        if not set(cols).issubset(x.columns):
            raise ValueError(f"컬럼 누락 {sorted(set(cols) - set(x.columns))}")
        if "event_id" in cols and x.duplicated(subset=["event_id"]).any():
            raise ValueError("event_id 중복")
        return x.reindex(columns=cols).fillna("")
    except Exception as exc:
        raise RuntimeError(f"시뮬레이션 이력 손상 — 기존 파일 보호: {path}: {type(exc).__name__}: {exc}") from exc


def sim_write_csv(path, df, cols):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    df.reindex(columns=cols).to_csv(tmp, index=False, encoding="utf-8-sig")
    os.replace(tmp, path)


def sim_num(value, default=float("nan")):
    try:
        val = float(value)
        return val if np.isfinite(val) else default
    except (ValueError, TypeError):
        return default


def sim_event_id(base, code):
    return f"{SIM_VERSION}|{base}|{str(code).zfill(6)}"


SIM_GROUPS = {"상승": "A 상승", "횡보": "B 횡보"}
SIM_GROUP_PATH = "history/paper_group_summary.csv"


def sim_choose_signal(result):
    """C안. 기존 반등 예외를 별도로 유지하고 한 신호는 한 그룹에만 귀속."""
    if result.get("pullback_rebound"):
        return "진입 후보", "눌림목 후 반등 조건 충족(실험)"
    label = result.get("ma_label")
    if (len(set(result.get("hits") or [])) >= SIGNAL_ENTRY_MIN_HITS
            and label in SIM_GROUPS
            and 0 <= sim_num(result.get("box_pos")) <= SIGNAL_ENTRY_MAX_BOX_POS):
        return "진입 후보", (f"{SIM_GROUPS[label]} · 기관 {SIGNAL_ENTRY_MIN_HITS}조건 이상"
                         f" + 60일선 {label} + 박스 위치 {SIGNAL_ENTRY_MAX_BOX_POS:g}% 이하")
    return "관심", "기관 수급 조건 충족, 추가 진입 확인 대기"


def sim_group_report(events, paper, paper2, asof):
    """최초 신호일/종목으로 그룹을 복원. 과거 관심 신호는 재분류하지 않는다."""
    lookup = {}
    for e in events.loc[events["signal_type"] == "진입 후보"].to_dict("records"):
        group = ("눌림목 반등" if "눌림목" in str(e["reason"])
                 else SIM_GROUPS.get(e["ma_label"], "미분류"))
        lookup[(e["base_date"], e["code"])] = group
    records = []
    for version, trades in (("V1", paper), ("V2", paper2)):
        trades["entry_group"] = [lookup.get(k, "미분류") for k in
                                 zip(trades["base_date"], trades["code"])]
        groups = list(SIM_GROUPS.values()) + ["눌림목 반등"]
        if "미분류" in trades["entry_group"].values:
            groups.append("미분류")
        for group in groups:
            g = trades.loc[trades["entry_group"] == group]
            held = g.loc[g["status"] == "보유중"]
            valid = held.loc[held["last_price_date"] == asof]
            closed = g.loc[g["status"] == "모의청산"]
            net = pd.to_numeric(closed["net_pct"], errors="coerce").dropna()
            cost = pd.to_numeric(valid["notional_krw"], errors="coerce")
            value = (pd.to_numeric(valid["latest_close"], errors="coerce") *
                     pd.to_numeric(valid["shares"], errors="coerce"))
            ret = ""
            if len(valid) and cost.gt(0).all() and value.gt(0).all():
                ret = round((value.sum()/cost.sum()-1)*100, 3)
            records.append({"기준일": asof, "방식": version, "진입그룹": group,
                            "진입대기": int((g["status"]=="진입 대기").sum()),
                            "보유": len(held), "당일미갱신": len(held)-len(valid),
                            "당일갱신보유_평가수익률_pct_비용전": ret,
                            "누적청산": len(closed),
                            "청산평균순수익률_pct": round(net.mean(),3) if len(net) else "",
                            "청산승률_pct": round(100*(net>0).mean(),2) if len(net) else "",
                            "중복제외": int((g["status"]=="중복진입 제외").sum())})
    return pd.DataFrame(records)


def sim_new_events(results, existing):
    """검색일/코드/버전으로 고정: 주말 수동 재실행도 같은 신호를 두 번 만들지 않음."""
    known = set(existing["event_id"].astype(str)) if not existing.empty else set()
    rows = []
    for r in results:
        eid = sim_event_id(r["date"], r["code"])
        if eid in known:
            continue
        known.add(eid)
        typ, why = sim_choose_signal(r)
        rows.append({
            "event_id": eid, "base_date": r["date"], "code": str(r["code"]).zfill(6),
            "name": r["name"], "basis": BASIS_MODE, "sim_version": SIM_VERSION,
            "signal_type": typ, "conds": ",".join(map(str, sorted(r["hits"]))),
            "n_conds": len(r["hits"]), "signal_close": r["close"],
            "inst_amt10_eok": r.get("inst_amt10", ""),
            "concentration_pct": r.get("inst_concentration_pct", ""),
            "ma_label": r.get("ma_label", ""), "box_pos": r.get("box_pos", ""),
            "pullback_stage": r.get("pullback_stage", ""), "reason": why,
            "alert_sent": "N",
        })
    if rows:
        additions = pd.DataFrame(rows, columns=SIM_EVENT_COLS).fillna("")
        existing = additions if existing.empty else pd.concat([existing, additions], ignore_index=True)
    return existing, rows


def sim_calendar(stock, begin, asof):
    """달력일로 거래일을 추정하지 않고 KRX의 실제 정상 거래일 목록을 사용."""
    for ticker in ("005930", "000660"):
        try:
            raw = stock.get_market_ohlcv_by_date(begin.strftime("%Y%m%d"),
                                                  asof.strftime("%Y%m%d"), ticker)
            if raw is not None and not raw.empty:
                dates = sorted({pd.Timestamp(d).strftime("%Y-%m-%d") for d in raw.index})
                # 조회 기준일 이하 실제 거래일만 사용. 당일 일봉이 없으면 로그에서 확인.
                dates = [d for d in dates if d <= asof.isoformat()]
                if dates and 0 <= (asof - dt.date.fromisoformat(dates[-1])).days <= 5:
                    return dates
        except Exception as exc:
            print("[모의매매] 거래일 조회 실패:", type(exc).__name__, _tg_error(exc))
    return []


def sim_candles(stock, code, begin, asof):
    """KRX 조회 시점의 OHLC. 당일 확정 여부/20시 최종 체결가는 보장하지 않음."""
    try:
        raw = stock.get_market_ohlcv_by_date(begin.strftime("%Y%m%d"),
                                              asof.strftime("%Y%m%d"), code)
        if raw is None or raw.empty or not {"시가", "고가", "저가", "종가"}.issubset(raw.columns):
            return {}
        ans = {}
        for d, row in raw.iterrows():
            vals = tuple(sim_num(row[x]) for x in ("시가", "고가", "저가", "종가"))
            o, h, l, c = vals
            if all(np.isfinite(v) and v > 0 for v in vals) and l <= min(o, c) and h >= max(o, c) and l <= h:
                day = pd.Timestamp(d).strftime("%Y-%m-%d")
                if day <= asof.isoformat():
                    ans[day] = vals
        return ans
    except Exception as exc:
        print("[모의매매] OHLC 조회 보류:", code, type(exc).__name__, _tg_error(exc))
        return {}


def sim_add_missing_outcomes(events, outcomes):
    seen = set(outcomes["event_id"]) if not outcomes.empty else set()
    rows = []
    for r in events.to_dict("records"):
        if r["event_id"] not in seen:
            rows.append({"event_id": r["event_id"], "base_date": r["base_date"],
                         "code": r["code"], "signal_type": r["signal_type"],
                         "sim_version": r["sim_version"], "status": "진입 대기"})
            seen.add(r["event_id"])
    if rows:
        additions = pd.DataFrame(rows, columns=SIM_OUTCOME_COLS).fillna("")
        outcomes = additions if outcomes.empty else pd.concat([outcomes, additions], ignore_index=True).fillna("")
    return outcomes


def sim_add_pending_paper(events, paper):
    existing = set(paper["event_id"]) if not paper.empty else set()
    active_codes = set(paper.loc[paper["status"].isin(["진입 대기", "보유중"]), "code"])
    rows = []
    for row in events.sort_values(["base_date", "code"]).to_dict("records"):
        if row["signal_type"] != "진입 후보" or row["event_id"] in existing:
            continue
        active = row["code"] in active_codes
        rows.append({"event_id": row["event_id"], "base_date": row["base_date"],
                     "code": row["code"], "name": row["name"], "sim_version": SIM_VERSION,
                     "status": "중복진입 제외" if active else "진입 대기",
                     "skip_reason": "동일종목 기존 가상 포지션 보유" if active else "",
                     "exit_notice_sent": "N"})
        existing.add(row["event_id"])
        if not active:
            active_codes.add(row["code"])
    if rows:
        additions = pd.DataFrame(rows, columns=SIM_PAPER_COLS).fillna("")
        paper = additions if paper.empty else pd.concat([paper, additions], ignore_index=True).fillna("")
    return paper


def sim_update_outcomes(outcomes, calendar, prices):
    """다음 거래일 시가 진입. N거래일째 종가, N일간 최대 고가·최저 저가를 기록."""
    indices = {day: i for i, day in enumerate(calendar)}
    for idx, row in outcomes.iterrows():
        if str(row.get("ret20_pct", "")) != "":
            continue
        d0 = indices.get(row["base_date"])
        if d0 is None or d0 + 1 >= len(calendar):
            continue
        entry_date = calendar[d0 + 1]
        p = prices.get(row["code"], {})
        if entry_date not in p:
            continue
        # 최초 가상 진입가를 이후 API 가격 정정이 발생해도 임의로 변경하지 않는다.
        if row.get("entry_date", ""):
            if row["entry_date"] != entry_date:
                raise RuntimeError("신호 진입 거래일 기록 불일치: " + str(row["event_id"]))
            entry_open = sim_num(row.get("entry_open"))
            if not np.isfinite(entry_open) or entry_open <= 0:
                raise RuntimeError("신호 진입 가격 손상: " + str(row["event_id"]))
        else:
            entry_open = p[entry_date][0]
            outcomes.at[idx, "entry_date"] = entry_date
            outcomes.at[idx, "entry_open"] = round(entry_open, 4)
        outcomes.at[idx, "status"] = "추적중"
        for n in SIM_HORIZONS:
            col = f"ret{n}_pct"
            if row.get(col, "") != "" or d0 + n >= len(calendar):
                continue
            days = calendar[d0 + 1: d0 + n + 1]
            if len(days) < n or any(day not in p for day in days):
                continue
            end_close = p[days[-1]][3]
            highs = [p[day][1] for day in days]
            lows = [p[day][2] for day in days]
            outcomes.at[idx, col] = round((end_close / entry_open - 1) * 100, 3)
            outcomes.at[idx, f"mfe{n}_pct"] = round((max(highs) / entry_open - 1) * 100, 3)
            outcomes.at[idx, f"mae{n}_pct"] = round((min(lows) / entry_open - 1) * 100, 3)
        if str(outcomes.at[idx, "ret20_pct"]) != "":
            outcomes.at[idx, "status"] = "20일 평가완료"
    return outcomes


def sim_update_paper(paper, calendar, prices, close_entry=False):
    """기록된 진입가와 평가일을 보존하며 미평가 일봉만 순서대로 처리한다."""
    pos = {day: i for i, day in enumerate(calendar)}
    for ix, row in paper.iterrows():
        if row["status"] not in ("진입 대기", "보유중"):
            continue
        code = row["code"]
        candles = prices.get(code, {})
        i0 = pos.get(row["base_date"])
        if i0 is None:
            print("[모의매매] 신호일 거래일 미확보:", code, row["base_date"])
            continue
        if row["status"] == "진입 대기":
            if close_entry:  # V2는 신호 당일에만 진입. 소급 진입 없음.
                continue
            if i0 + 1 >= len(calendar):
                continue
            entry_day = calendar[i0 + 1]
            if entry_day not in candles:
                print("[모의매매] 진입 일봉 미확보:", code, entry_day)
                continue
            enter = candles[entry_day][0]
            shares = int(PAPER_NOTIONAL_KRW // enter)
            if shares < 1:
                paper.at[ix, "status"] = "가상원금 초과 제외"
                paper.at[ix, "skip_reason"] = "가상 원금으로 1주도 매수 불가"
                continue
            for k, v in {"entry_date": entry_day, "entry_price": round(enter, 4),
                         "shares": shares, "notional_krw": round(shares * enter, 2),
                         "status": "보유중"}.items():
                paper.at[ix, k] = v
        else:
            entry_day = row["entry_date"]
            enter = sim_num(row["entry_price"])
            if not np.isfinite(enter) or enter <= 0:
                raise RuntimeError("모의 포지션 진입가격 손상: " + str(row["event_id"]))
        entry_idx = pos.get(entry_day)
        if entry_idx is None or entry_idx != i0 + (0 if close_entry else 1):
            print("[모의매매] 진입 거래일 불일치/미확보:", code, entry_day)
            continue
        first_idx = entry_idx + int(close_entry)  # V2는 매수 이전 당일 고가/저가 사용 금지
        last_day = str(row.get("last_price_date", ""))
        mfe = sim_num(row.get("max_favorable_pct"), 0.0)
        mae = sim_num(row.get("max_adverse_pct"), 0.0)
        stop = enter * (1 - PAPER_STOP_PCT / 100)
        take = enter * (1 + PAPER_TAKE_PCT / 100)
        for day_no, day in enumerate(calendar[first_idx:first_idx + PAPER_MAX_HOLD_SESSIONS], 1):
            if last_day and day <= last_day:
                continue
            if day not in candles:
                print("[모의매매] 일봉 누락, 이후 평가 보류:", code, day)
                break  # 누락일 청산 여부 확인 전에는 이후 날짜로 건너뛰지 않음
            op, hi, lo, cl = candles[day]
            if close_entry and day_no == 1:
                paper.at[ix, "first_gap_pct"] = round((op / enter - 1) * 100, 3)
                paper.at[ix, "first_day_close_pct"] = round((cl / enter - 1) * 100, 3)
            mfe = max(mfe, (hi / enter - 1) * 100)
            mae = min(mae, (lo / enter - 1) * 100)
            paper.at[ix, "latest_close"] = cl
            paper.at[ix, "last_price_date"] = day
            paper.at[ix, "unrealized_pct"] = round((cl / enter - 1) * 100, 3)
            paper.at[ix, "max_favorable_pct"] = round(mfe, 3)
            paper.at[ix, "max_adverse_pct"] = round(mae, 3)
            exit_price, reason = None, ""
            if op <= stop:
                exit_price, reason = op, "손절(갭하락)"
            elif op >= take:
                exit_price, reason = op, "익절(갭상승)"
            elif lo <= stop:
                exit_price, reason = stop, "손절"
            elif hi >= take:
                exit_price, reason = take, "익절"
            elif day_no >= PAPER_MAX_HOLD_SESSIONS:
                exit_price, reason = cl, "기간만료"
            if exit_price is not None:
                gross = (exit_price / enter - 1) * 100
                for k, v in {"status": "모의청산", "exit_date": day,
                             "exit_price": round(exit_price, 4), "exit_reason": reason,
                             "gross_pct": round(gross, 3),
                             "net_pct": round(gross - PAPER_ROUNDTRIP_COST_PCT, 3)}.items():
                    paper.at[ix, k] = v
                break
    return paper


def sim_add_v2_paper(events, paper, calendar, prices, base_date):
    """신호일 조회 종가로만 진입하는 별도 실험. 가격 미확보 시 제외(소급 매수 금지)."""
    existing = set(paper["event_id"])
    active = set(paper.loc[paper["status"] == "보유중", "code"])
    rows = []
    for r in events.to_dict("records"):
        code = r["code"]
        eid = f"{PAPER_V2_VERSION}|{base_date}|{code}"
        if eid in existing or r["signal_type"] != "진입 후보" or r["base_date"] != base_date:
            continue
        existing.add(eid)
        d = {"event_id": eid, "base_date": base_date, "code": code, "name": r["name"],
             "sim_version": PAPER_V2_VERSION, "exit_notice_sent": "N",
             "price_basis": "KRX_저녁실행_조회종가_20시최종체결가아님"}
        candle = prices.get(code, {}).get(base_date) if base_date in calendar else None
        if code in active:
            d.update(status="중복진입 제외", skip_reason="동일종목 기존 V2 포지션 보유")
        elif candle is None:
            d.update(status="가격 미확보 제외", skip_reason="신호 당일 OHLC 미확보 또는 조회 한도")
            print("[모의매매 V2] 당일 진입 제외:", code, base_date)
        else:
            enter = candle[3]
            shares = int(PAPER_NOTIONAL_KRW // enter)
            if shares < 1:
                d.update(status="가상원금 초과 제외", skip_reason="가상 원금으로 1주도 매수 불가")
            else:
                d.update(status="보유중", entry_date=base_date, entry_price=round(enter, 4),
                         shares=shares, notional_krw=round(shares * enter, 2),
                         latest_close=enter, last_price_date=base_date, unrealized_pct=0.0,
                         max_favorable_pct=0.0, max_adverse_pct=0.0)
                active.add(code)
        rows.append(d)
    if rows:
        additions = pd.DataFrame(rows, columns=SIM_PAPER_V2_COLS).fillna("")
        paper = additions if paper.empty else pd.concat([paper, additions], ignore_index=True).fillna("")
    return paper


def sim_make_summary(events, outcomes, paper, asof):
    """조건 조합/기관집중도/기술추세별 완성된 구간의 표본만 집계."""
    if events.empty:
        return pd.DataFrame(columns=SIM_SUMMARY_COLS)
    retcols = ["event_id"] + [f"ret{n}_pct" for n in SIM_HORIZONS] + ["mfe5_pct", "mae5_pct"]
    j = events[["event_id", "signal_type", "conds", "concentration_pct", "ma_label"]].merge(
        outcomes[retcols], on="event_id", how="left")
    concentrate = pd.to_numeric(j["concentration_pct"], errors="coerce")
    j["집중도"] = concentrate.apply(lambda x: "미확인" if pd.isna(x) else
                                ("2% 미만" if x < 2 else ("2~5%" if x < 5 else "5% 이상")))
    segments = [("조건조합", "conds"), ("기관집중도", "집중도"), ("기술추세", "ma_label")]
    rows = []
    for kind, col in segments:
        for (typ, segment), g in j.groupby(["signal_type", col]):
            ids = set(g["event_id"])
            px = paper.loc[(paper["event_id"].isin(ids)) & (paper["status"] == "모의청산")]
            net = pd.to_numeric(px["net_pct"], errors="coerce").dropna()
            d = {"asof": asof, "sim_version": SIM_VERSION, "signal_type": typ,
                 "segment_type": kind, "segment": segment, "n_signals": len(g),
                 "paper_closed": len(net), "paper_win_pct": round((net > 0).mean()*100, 1) if len(net) else "",
                 "paper_avg_net_pct": round(net.mean(), 3) if len(net) else ""}
            for n in SIM_HORIZONS:
                vals = pd.to_numeric(g[f"ret{n}_pct"], errors="coerce").dropna()
                d[f"n_ret{n}"] = len(vals)
                d[f"avg_ret{n}_pct"] = round(vals.mean(), 3) if len(vals) else ""
                if n in (5, 10, 20):
                    d[f"win{n}_pct"] = round((vals > 0).mean()*100, 1) if len(vals) else ""
                if n == 5:
                    d["avg_mfe5_pct"] = round(pd.to_numeric(g["mfe5_pct"], errors="coerce").mean(), 3) if len(vals) else ""
                    d["avg_mae5_pct"] = round(pd.to_numeric(g["mae5_pct"], errors="coerce").mean(), 3) if len(vals) else ""
            rows.append(d)
    return pd.DataFrame(rows, columns=SIM_SUMMARY_COLS)


def paper_daily_pages(day, v1, v2):
    blocks = []
    for label, df in (("V1 · 익일 시가", v1), ("V2 · 신호일 조회 종가", v2)):
        held = df.loc[df.status == "보유중"]
        pending = df.loc[df.status == "진입 대기"]
        closed = df.loc[(df.status == "모의청산") & (df.exit_date == day)]
        cost = profit = 0.0
        details, missed = [], []
        for r in held.to_dict("records"):
            title = f"{r['name']} [{r.get('entry_group','')}]"
            buy, close, qty = map(sim_num,(r["entry_price"], r["latest_close"], r["shares"]))
            if r["last_price_date"] != day or not all(np.isfinite(n) and n > 0 for n in (buy,close,qty)):
                missed.append(f"⚠ {title} 미갱신 · 마지막 평가 {r['last_price_date'] or '없음'}")
                continue
            pnl = (close-buy)*qty
            cost += buy*qty
            profit += pnl
            pct = (close/buy-1)*100
            tag = " · 신규" if r["entry_date"] == day else ""
            details.append((pct, f"{title}{tag}\n{r['entry_date'][5:]} 매수 {buy:,.0f} → {close:,.0f}원 · {qty:,.0f}주\n{pct:+.2f}%  {pnl:+,.0f}원"))
        header = f"■ {label}\n보유 {len(held)} · 대기 {len(pending)} · 오늘 청산 {len(closed)}"
        if cost:
            header += f"\n평가 {profit/cost*100:+.2f}%  {profit:+,.0f}원 (갱신 {len(details)}종목)"
        if missed:
            header += f"\n미갱신 {len(missed)}종목은 합산 제외"
        blocks.append(header)
        blocks.extend(label[:2]+" | "+msg for _,msg in sorted(details,reverse=True))
        blocks.extend(label[:2]+" | "+msg for msg in missed)
        for r in closed.to_dict("records"):
            blocks.append(f"{label[:2]} 청산 · {r['name']} {r['exit_reason']} · 순수익률 {sim_num(r['net_pct']):+.2f}%")
    prefix = f"📊 가상매매 수익 현황 · {day}\n보유는 매수 이후 비용 전, 청산은 비용 {PAPER_ROUNDTRIP_COST_PCT:.2f}%p 반영"
    pages = []
    page = prefix
    for block in blocks:
        if len((page+"\n\n"+block).encode("utf-16-le")) > 7400:
            pages.append(page)
            page = prefix
        page += "\n\n"+block
    return pages+[page]


def send_paper_daily(day, v1, v2):
    path = "history/paper_daily_delivery.csv"
    cols = ["date","page"]
    log = sim_read_csv(path,cols)
    for i, page in enumerate(paper_daily_pages(day,v1,v2),1):
        if ((log["date"] == day) & (log["page"].astype(str) == str(i))).any():
            continue
        if not tg_send(page, use_html=False):
            print("[모의매매] 일일 수익 현황 발송 실패",day,i)
            return False
        log.loc[len(log)] = [day,str(i)]
        sim_write_csv(path,log,cols)
    return True


def sim_notify(events, paper, now_date, version_label="V1"):
    """성공한 텔레그램 알림에만 알림 상태 기록. 자동매매/주문은 일절 없음."""
    unnotified = events.index[events["alert_sent"] != "Y"]
    if len(unnotified):
        pending = events.loc[unnotified]
        entries = pending.loc[pending["signal_type"] == "진입 후보"]
        n_interest = int((pending["signal_type"] == "관심").sum())
        lines = ["🧪 <b>Stock Alarm | 실험용 매매 신호</b>",
                 f"신규 관심 {n_interest} / 진입 후보 {len(entries)}종목",
                 "진입 후보는 관찰 신호이며 매수 권유·실제 주문이 아닙니다."]
        for r in entries.to_dict("records"):
            lines.append(f"• <b>{esc(r['name'])}</b> ({esc(r['code'])}) · 조건 {esc(r['conds'])}"
                         f" / 신호종가 {sim_num(r['signal_close'],0):,.0f}원"
                         f" / {esc(r['reason'])}")
        lines.append("가상 진입: V1 익일 시가 / V2 신호일 조회 종가 · 손절 -7% / 익절 +12% / 최대 10일")
        if tg_send_long("\n".join(lines), use_html=True):
            events.loc[unnotified, "alert_sent"] = "Y"
        else:
            print("[모의매매] 신규 신호 알림 실패: 다음 실행에서 재시도")
    notify_exit = paper.index[(paper["status"] == "모의청산") & (paper["exit_notice_sent"] != "Y")]
    for ix in notify_exit:
        r = paper.loc[ix]
        msg = (f"📊 <b>가상 청산 {version_label}(실제 주문 아님)</b>\n{esc(r['name'])} ({r['code']})"
               f"\n{esc(r['exit_date'])} · {esc(r['exit_reason'])} · {esc(r['entry_group'])}"
               f"\n가상 매매 수익률 {sim_num(r['net_pct'],0):+.2f}% (임의 비용 {PAPER_ROUNDTRIP_COST_PCT:.2f}%p 반영)")
        if tg_send(msg, use_html=True):
            paper.at[ix, "exit_notice_sent"] = "Y"
    # 장중 실시간 알림이 아니라, 저녁 조회 OHLC 기준 하루 1회 주의 알림.
    for ix, r in paper.loc[paper["status"] == "보유중"].iterrows():
        pnl = sim_num(r["unrealized_pct"])
        if (np.isfinite(pnl) and pnl <= -PAPER_WATCH_PCT and r.get("last_price_date", "")
                and r["risk_notice_date"] != r["last_price_date"]):
            msg = (f"⚠ <b>모의 보유 매도 주의 {version_label}</b>\n{esc(r['name'])} ({r['code']})"
                   f"\n {esc(r['entry_group'])} · 모의 평가손익 {pnl:+.2f}%, 실제 매도 주문 없음")
            if tg_send(msg, use_html=True):
                paper.at[ix, "risk_notice_date"] = r["last_price_date"]


def process_virtual_signals(results, base_date, krx_stock, now):
    """기존 18:40 실행 내 V1/V2 독립 모의매매. 실제 주문 없음."""
    if krx_stock is None:
        print("[모의매매] KRX 조회기 없음: 모의매매 보류")
        return
    events = sim_read_csv(SIGNAL_EVENT_PATH, SIM_EVENT_COLS)
    outcomes = sim_read_csv(SIGNAL_OUTCOME_PATH, SIM_OUTCOME_COLS)
    paper = sim_read_csv(PAPER_TRADE_PATH, SIM_PAPER_COLS)
    paper2 = sim_read_csv(PAPER_V2_PATH, SIM_PAPER_V2_COLS)
    _ = sim_read_csv(SIGNAL_SUMMARY_PATH, SIM_SUMMARY_COLS)
    # 다른 거래일에 뒤늦게 조회된 종목을 신규 신호로 소급 등록하지 않는다.
    fresh = [r for r in results if r["date"] == base_date == now.date().isoformat()
             and (now.hour, now.minute) >= (15, 30)]
    events, new_rows = sim_new_events(fresh, events)
    outcomes = sim_add_missing_outcomes(events, outcomes)
    asof = dt.date.fromisoformat(base_date)
    # 기존 장기 신호성과는 전일까지의 확정 자료 기준 유지. 모의매매만 당일 평가.
    outcome_asof = asof - dt.timedelta(days=1) if now.date() == asof and now.hour < 20 else asof
    active = events.loc[events["base_date"] <= asof.isoformat()]
    v2_today = events.loc[(events["base_date"] == base_date) & (events["signal_type"] == "진입 후보")]
    if base_date < PAPER_V2_START or base_date != now.date().isoformat():
        v2_today = v2_today.iloc[0:0]  # 과거/휴장일 수동 실행으로 V2 진입 금지
    calendar, prices = [], {}
    if len(active):
        earliest = min(dt.date.fromisoformat(d) for d in active["base_date"])
        begin = max(earliest - dt.timedelta(days=7), asof - dt.timedelta(days=180))
        calendar = sim_calendar(krx_stock, begin, asof)
    if not calendar and len(active):
        print("[모의매매] 거래일 확보 불가: 성과·체결 보류")
    if calendar:
        if calendar[-1] != base_date:
            print(f"[모의매매] 당일 거래일 미확보: 요청 {base_date} / 실제 {calendar[-1]}")
        complete_ids = set(outcomes.loc[outcomes["ret20_pct"] != "", "event_id"])
        todo = events.loc[(~events["event_id"].isin(complete_ids)) &
                          (events["base_date"] < calendar[-1]), ["base_date", "code"]]
        # 보유/진입 대기 먼저, 오늘 V2 신규 후보, 장기 성과 순으로 기존 조회 한도 공유.
        ordered = list(dict.fromkeys(list(paper.loc[paper["status"].isin(["진입 대기", "보유중"]), "code"]) +
                                     list(paper2.loc[paper2["status"] == "보유중", "code"]) +
                                     list(v2_today["code"]) + list(todo.sort_values("base_date")["code"])))
        limited = ordered[:PAPER_MAX_CODES_PER_RUN]
        if len(ordered) > len(limited):
            print(f"[모의매매] 조회 제한: {len(limited)}/{len(ordered)}종목")
        for code in limited:
            bases = list(events.loc[events["code"] == code, "base_date"])
            min_date = max(min(dt.date.fromisoformat(d) for d in bases) - dt.timedelta(days=5), begin)
            prices[code] = sim_candles(krx_stock, code, min_date, asof)
        confirmed_calendar = [d for d in calendar if d <= outcome_asof.isoformat()]
        outcomes = sim_update_outcomes(outcomes, confirmed_calendar, prices)
        paper = sim_update_paper(paper, calendar, prices)
        paper2 = sim_update_paper(paper2, calendar, prices, close_entry=True)
    paper = sim_add_pending_paper(events, paper)
    paper2 = sim_add_v2_paper(v2_today, paper2, calendar, prices, base_date)
    summary = sim_make_summary(events, outcomes, paper, base_date)
    groups = sim_group_report(events, paper, paper2, base_date)
    sim_write_csv(SIGNAL_EVENT_PATH, events, SIM_EVENT_COLS)
    sim_write_csv(SIGNAL_OUTCOME_PATH, outcomes, SIM_OUTCOME_COLS)
    sim_write_csv(PAPER_TRADE_PATH, paper, SIM_PAPER_COLS + ["entry_group"])
    sim_write_csv(PAPER_V2_PATH, paper2, SIM_PAPER_V2_COLS + ["entry_group"])
    sim_write_csv(SIGNAL_SUMMARY_PATH, summary, SIM_SUMMARY_COLS)
    sim_write_csv(SIM_GROUP_PATH, groups, list(groups.columns))
    sim_notify(events, paper, now.date().isoformat(), "V1")
    sim_notify(events.iloc[0:0], paper2, now.date().isoformat(), "V2")
    sim_write_csv(SIGNAL_EVENT_PATH, events, SIM_EVENT_COLS)
    sim_write_csv(PAPER_TRADE_PATH, paper, SIM_PAPER_COLS + ["entry_group"])
    sim_write_csv(PAPER_V2_PATH, paper2, SIM_PAPER_V2_COLS + ["entry_group"])
    if base_date == now.date().isoformat() and now.hour >= 16:
        try:
            send_paper_daily(base_date, paper, paper2)
        except Exception as exc:
            print("[모의매매] 일일 보고 오류", _tg_error(exc))
    for label, trades in (("V1", paper), ("V2", paper2)):
        for _, r in trades.loc[trades["status"] == "보유중"].iterrows():
            print(f"[모의매매 {label}] {r['name']}({r['code']}) 평가일 {r['last_price_date']} / "
                  f"종가 {r['latest_close']} / 평가수익률 {r['unrealized_pct']}%" +
                  (" / 당일 미갱신" if r['last_price_date'] != base_date else ""))
        print(f"[모의매매 {label}] 가상 보유 {int((trades['status']=='보유중').sum())} / "
              f"가상 청산 {int((trades['status']=='모의청산').sum())} / 실제 주문 0")
    print(f"[모의매매] 신규 신호 {len(new_rows)} / 누적 신호 {len(events)} / "
          "당일 KRX 조회 일봉 사용(20시 최종 체결가 아님)")

# ---------------------------------------------------------------- 실행
# 저녁 main은 GitHub Actions 예약 시각(18:40)에 KRX 조회·계산을 시작하며,
# 모든 계산이 완료되면 시각 대기 없이 즉시 텔레그램 결과를 전송한다.
# 장중 intraday는 기존 11:30 실행을 유지한다.

def is_market_closed(today):
    if today.weekday() >= 5:
        return True
    if (today.month, today.day) == (12, 31):  # 연말 휴장
        return True
    try:
        import holidays
        return today in holidays.KR(years=today.year)
    except Exception:
        return False


def fail_message(prefix):
    lines = [f"⚠ {prefix}"]
    for x in FAIL_LOG:
        lines.append("- " + x)
    if not FAIL_LOG:
        lines.append(f"진단: {LAST_INFO['msg'] or '원인 기록 없음'}")
    lines.append(f"응답 항목: {LAST_INFO['keys'] or '없음'}")
    return "\n".join(lines)


def scan_naver():
    """1순위: 네이버 증권. 실패하면 None (알림은 보내지 않고 다음 출처로 넘김)"""
    LAST_INFO["msg"] = ""
    stocks = get_universe()
    if not stocks:
        FAIL_LOG.append("네이버: 종목 목록 실패 / " + (LAST_INFO["msg"] or "원인 기록 없음"))
        return None
    print("[네이버] 검사 종목 수:", len(stocks))

    results, nodata, base_dates = [], 0, []
    top_rows = {}  # TOP 40 현황판용 (코드 -> (이름, 21일 데이터))
    for i, (code, name) in enumerate(stocks, 1):
        try:
            d21 = get_rows(code)
            if d21 is not None:
                top_rows[code] = (name, d21)
            r, status, last = analyze_rows(code, name, d21)
        except Exception as e:
            print("오류", code, e)
            r, status, last = None, "nodata", None
        if status == "nodata":
            nodata += 1
        if last:
            base_dates.append(last)
        if r:
            results.append(r)
        if i == 30 and nodata >= 28:  # 처음부터 거의 다 실패 -> 빨리 중단
            FAIL_LOG.append("네이버: 종목별 데이터를 거의 읽지 못함 / " + (LAST_INFO["msg"] or "원인 기록 없음"))
            return None
        if i % 100 == 0:
            print(f"  진행 {i}/{len(stocks)}")
    if nodata > len(stocks) * 0.5:
        FAIL_LOG.append(f"네이버: 데이터 수집 실패 {nodata}/{len(stocks)} / " + (LAST_INFO["msg"] or ""))
        return None
    return {"results": results, "total": len(stocks), "nodata": nodata, "base_dates": base_dates,
            "top_rows": top_rows, "krx_stock": None}


def scan_krx():
    """2순위(또는 지정 시): 한국거래소 KRX (pykrx). 실패하면 None"""
    LAST_INFO["msg"] = ""
    stock = krx_import()
    if stock is None:
        FAIL_LOG.append("KRX: " + LAST_INFO["msg"])
        return None
    try:
        data = krx_collect(stock)
    except Exception as e:
        FAIL_LOG.append(f"KRX: 수집 오류 {type(e).__name__}: {str(e)[:150]}"
                        + (f" / {LAST_INFO['msg']}" if LAST_INFO["msg"] else "") + krx_cred_hint())
        return None
    if not data:
        FAIL_LOG.append("KRX: " + (LAST_INFO["msg"] or "자료 없음 (KRX 로그인/접속 확인 필요)") + krx_cred_hint())
        return None
    print("[KRX] 검사 종목 수:", len(data))

    results, nodata, base_dates = [], 0, []
    top_rows = krx_top_rows() or {}  # KRX 실제 금액 부재 시 추정치로 TOP40 위장하지 않음
    for code, d21 in data.items():
        try:
            r, status, last = analyze_rows(code, code, d21)
        except Exception as e:
            print("오류", code, e)
            r, status, last = None, "nodata", None
        if status == "nodata":
            nodata += 1
        if last:
            base_dates.append(last)
        if r:
            results.append(r)
    # 종목명 확인 + ETF/스팩/리츠 등 제외 (후보 종목에만 조회)
    final = []
    for r in results:
        name = krx_name(stock, r["code"])
        if is_excluded(name):
            continue
        r["name"] = name
        final.append(r)
    if nodata > len(data) * 0.5:
        FAIL_LOG.append(f"KRX: 데이터 수집 실패 {nodata}/{len(data)}")
        return None
    return {"results": final, "total": len(data), "nodata": nodata, "base_dates": base_dates,
            "top_rows": top_rows, "krx_stock": stock}


def main():
    # Check automatic-run time window & success marker again at actual Python start,
    # as setup steps can take minutes after the cheap workflow preflight.
    from schedule_gate import allowed as schedule_allowed, mark_success as mark_schedule_success
    auto_run = os.environ.get("AUTO_TRIGGER", "false").lower() == "true"
    if auto_run:
        permitted, message = schedule_allowed(MODE)
        print("[예약보호]", message)
        if not permitted:
            return
    if MODE == "probe":
        run_probe()
        return
    if MODE == "intraday":
        intraday_ok = run_intraday()
        if auto_run and intraday_ok is True:
            mark_schedule_success("intraday", dt.datetime.now(KST).date().isoformat())
        return
    t0 = time.time()
    now = dt.datetime.now(KST)
    if not FORCE and is_market_closed(now.date()):
        print("휴장일이라 건너뜁니다:", now.date())
        return

    # 기관 순매수금액은 KRX 실제 체결금액이 필수이므로 네이버 대체 검색은 금지.
    # MODE=intraday와 MODE=probe는 위에서 별도로 처리하므로 기존 방식 유지.
    order = ["krx"]
    print("검색 기준: 조건①②③ KRX 기관 일별 순매수금액 / 기관 10일 누적 순매수 양수 / 유동성 최근 10일 전체 거래대금 평균 30억")
    # KRX 자료 확인을 위해 추가로 대기하지 않고 현재 시점의 자료를 바로 수집한다.
    out, label = None, ""
    for i, src in enumerate(order):
        out = scan_krx() if src == "krx" else scan_naver()
        label = "한국거래소(KRX) 정보데이터시스템" if src == "krx" else "네이버 증권"
        if out is not None:
            if i > 0:
                label += " ※" + ("네이버" if src == "krx" else "KRX") + " 실패로 전환"
            PRIMARY["src"] = src
            break
        if i + 1 < len(order):
            print(f"{label} 수집 실패 -> 다음 출처로 전환합니다.")
    NOTES_EXTRA["provisional"] = ""
    if out is None:
        record_freshness(now, "-", [], 0, 0, 0, "fail", t0)
        send_plain(fail_message("모든 데이터 출처에서 수집에 실패했습니다."))
        raise RuntimeError("KRX 자료 수집 실패: GitHub Actions 상태를 실패로 기록합니다")

    results, total, nodata = out["results"], out["total"], out["nodata"]
    base_dates = out["base_dates"]
    base_date = max(base_dates) if base_dates else "알 수 없음"
    FRESH.clear()
    FRESH.update(compute_fresh(now, base_date))
    if label.startswith("한국거래소") and base_date == dt.datetime.now(KST).date().isoformat() \
            and dt.datetime.now(KST).hour < 20:
        NOTES_EXTRA["provisional"] = "기관 순매수금액은 20시 최종 확정 전 잠정 자료로 이후 변경될 수 있습니다"
    if FRESH.get("lag", 0) > 0:
        print(f"⚠ 최신 수급 미반영: 예상 {FRESH['expected']} / 실제 {FRESH['base']} ({FRESH['lag']}거래일)")
    # 기준 거래일이 기대와 다르면 정상 검색 결과처럼 기록하거나 전송하지 않는다.
    if base_date != FRESH.get("expected"):
        record_freshness(now, label, base_dates, total, nodata, len(results), "stale", t0)
        send_plain(f"⚠ KRX 기준일 불일치: 예상 {FRESH.get('expected')} / 실제 {base_date}. "
                   "이전 거래일 자료를 오늘 검색 결과로 보내지 않았습니다.")
        raise RuntimeError("KRX 기준일 불일치: 오래된 검색 결과 전송 차단")

    # 후보 종목에만 60일선 분석 (요청 수를 아끼기 위해)
    print(f"60일선 분석: {len(results)}종목")
    for r in results:
        try:
            enrich_ma(r)
        except Exception as e:
            print("60일선 분석 오류", r["code"], e)
            r["ma_label"] = "부족"
        r["pullback"] = is_pullback(r)
        r["pullback_rebound"] = bool(r["pullback"] and r.get("rebound_signal"))
        r["pullback_stage"] = ("반등 시도" if r["pullback_rebound"] else
                              "눌림목 후보" if r["pullback"] else "")
    print("⭐ 눌림목 후보:", sum(1 for r in results if r["pullback"]), "종목 / ↗ 반등 시도:",
          sum(1 for r in results if r["pullback_rebound"]), "종목")

    # 전송 성공 여부와 검색 성공 여부를 분리한다.
    print("KRX 조회·분석 완료 — 텔레그램 즉시 전송 시작:", dt.datetime.now(KST).strftime("%H:%M:%S"))
    try:
        condition_delivery_ok = bool(send_condition_messages(results, total, nodata, base_date, label))
    except Exception as exc:
        print("조건표 전송 중 오류:", type(exc).__name__, _tg_error(exc))
        condition_delivery_ok = False

    if not condition_delivery_ok:
        record_freshness(now, label, base_dates, total, nodata, len(results), "send_fail", t0)
        raise RuntimeError("조건표 사진 및 문자 전송 실패: 검색 성공과 전송 성공을 구분합니다")

    snapshot_ok = save_evening_snapshot(results, base_date, now, label)
    if not snapshot_ok:
        print("⚠ 스냅샷 갱신 실패/보류: 기존 정상 목록 보존")
    try:
        hist = load_history()
        hist = record_history(hist, results)
        save_history(hist)
    except Exception as exc:
        print("검색 결과 이력 보존을 위해 저장 중단:", type(exc).__name__, _tg_error(exc))
        record_freshness(now, label, base_dates, total, nodata, len(results), "history_fail", t0)
        raise
    record_freshness(now, label, base_dates, total, nodata, len(results),
                     "condition_sent" if snapshot_ok else "condition_sent_snapshot_not_updated", t0)
    try:
        send_weekly_tech_guide(now, base_date)
    except Exception as e:
        print("주간 기술 라벨 안내 처리 오류:", type(e).__name__, e)
    picked_inst = []
    try:  # 별도 현황판: 실패해도 기존 알림에는 영향 없음
        picked_inst = send_top40_messages(out.get("top_rows") or {}, base_date, label, out.get("krx_stock")) or []
    except Exception as e:
        print("TOP 40 처리 오류:", type(e).__name__, e)
    try:  # 연기금 TOP 40 + 기관·연기금 겹침 종목
        send_pf_messages(out.get("krx_stock"), base_date, label, picked_inst)
    except Exception as e:
        print("연기금 TOP 40 처리 오류:", type(e).__name__, e)
    # 결과 전송 완료 후 수익률 기록 갱신: 알림의 첫 도착을 지연시키지 않음.
    try:
        hist = load_history()
        hist = update_returns(hist)
        save_history(hist)
        if SEND_PERFORMANCE and (FORCE or now.hour >= 12):
            perf_msg = build_performance_message(hist)
            if perf_msg:
                tg_send_long(perf_msg, use_html=True)
    except Exception as e:
        print("성과 기록 처리 오류:", e)
    # 조건 검색 결과와 별도: 실험용 매매 신호 및 과거 신호의 가상 성과(실제 주문 없음).
    try:
        process_virtual_signals(results, base_date, out.get("krx_stock"), now)
    except Exception as exc:
        print("[모의매매] 신호/가상성과 처리 오류: 기존 검색·텔레그램·이력 보존:",
              type(exc).__name__, _tg_error(exc))
        # 별도 부가 기능의 오류가 기존 조건표/주간 보고를 막지 않는다.
        tg_send("⚠ Stock Alarm 실험용 신호·모의매매 처리 오류. "
                "기존 조건표는 유지되었지만 새 성과 기록이 갱신되지 않았습니다. GitHub 로그를 확인해주세요.")
    # 조건표·기관/연기금 현황판 발송 후 누락된 최신 주간 보고도 복구한다.
    # 성과 조회에 실패하더라도 이 부분은 기존 검색 알림을 막지 않도록 별도로 보호한다.
    try:
        if SEND_WEEKLY_PERFORMANCE:
            send_friday_performance(load_history(), now, base_date)
    except Exception as e:
        print("금요일 성과 보고 처리 오류:", type(e).__name__, e)
    print("완료. 해당 종목:", len(results))
    if auto_run:
        mark_schedule_success("main", base_date)


if __name__ == "__main__":
    main()
