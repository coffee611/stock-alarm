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
    if MODE == "probe":
        run_probe()
        return
    if MODE == "intraday":
        run_intraday()
        return
    t0 = time.time()
    now = dt.datetime.now(KST)
    if not FORCE and is_market_closed(now.date()):
        print("휴장일이라 건너뜁니다:", now.date())
        return

    # 기관 순매수금액은 KRX 실제 체결금액이 필수이므로 네이버 대체 검색은 금지.
    # MODE=intraday와 MODE=probe는 위에서 별도로 처리하므로 기존 방식 유지.
    order = ["krx"]
    print("검색 기준: 조건①②③ KRX 기관 일별 순매수금액 / 유동성 최근 10일 전체 거래대금 평균 30억")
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
        return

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

    # 마지막 정상 검색의 전종목 목록을 독립 스냅샷에 저장. 동일 날짜 재실행하면 마지막 결과로 교체.
    # alerts.csv의 이전 검색 종목은 성과 분석용으로 보존하고 장중 후보에는 섞지 않는다.
    save_evening_snapshot(results, base_date, now, label)

    # 검색 신호 히스토리는 기존처럼 누적한다.
    # 과거 종목의 5/10/20일 수익률 갱신은 API 조회가 오래 걸릴 수 있으므로
    # Telegram 전송 뒤로 이동하여 저녁 알림이 늦어지는 것을 방지한다.
    try:
        hist = load_history()
        hist = record_history(hist, results)
        save_history(hist)
    except Exception as e:
        print("검색 결과 기록 오류:", e)

    record_freshness(now, label, base_dates, total, nodata, len(results), "ok", t0)
    # 19:00까지 대기하지 않고, 검색·60일선 분석·당일 기록이 끝나면 바로 발송한다.
    print("KRX 조회·분석 완료 — 텔레그램 즉시 전송 시작:", dt.datetime.now(KST).strftime("%H:%M:%S"))
    send_condition_messages(results, total, nodata, base_date, label)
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
    # 기존 17:30 검색 결과·기관/연기금 현황판 발송이 끝난 다음에만 금요일 보고를 보낸다.
    # 성과 조회에 실패하더라도 이 부분은 기존 검색 알림을 막지 않도록 별도로 보호한다.
    try:
        if SEND_WEEKLY_PERFORMANCE and now.weekday() == 4:
            send_friday_performance(load_history(), now, base_date)
    except Exception as e:
        print("금요일 성과 보고 처리 오류:", type(e).__name__, e)
