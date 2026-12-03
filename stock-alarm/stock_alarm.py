# -*- coding: utf-8 -*-
"""
박스권 + 기관 순매수금액 증가 종목 텔레그램 알림 (GitHub Actions용)
데이터 출처 : 저녁 main은 한국거래소 KRX 정보데이터시스템 (pykrx, KRX 회원 ID/PW 필요)
              장중 intraday는 네이버 시세 조회를 사용
  - 종목 목록 : 시장별 시가총액 상위 400 + 전체 우선주 추가 (ETF/ETN/레버리지/인버스/스팩/리츠 제외)
  - 종가/거래량/전체 거래대금/기관 순매수량/기관 순매수 거래대금
  - 저녁 조건①②③은 KRX 실제 기관 순매수 거래대금, 유동성 필터는 전체 거래대금으로 판정
알림 : 조건 1, 2, 3 각각 별도의 텔레그램 표 이미지 (기관 순매수 큰 순, 실패 시 글자 메시지로 대체)
저녁 : 한국시간 17:30 GitHub 실행 → KRX 조회 → 검색 완료 즉시 전송 (대기 없음)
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
COND3_COUNT = 3         #        하루 최소 +5억원 순매수한 날이 최근 10일 중 3회 이상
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

BASIS_MODE = "institution_10d_value30_cond1min1_spike3_v3"  # 변경된 검색식과 이전 성과기록 분리
MIN_AVG_VALUE_EOK = 30  # 유동성: 최근 10일 전체 거래대금 일평균 30억원 이상
USE_INSTITUTION = True  # True: 기관 20일 누적 순매수금액이 양수인 종목만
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
