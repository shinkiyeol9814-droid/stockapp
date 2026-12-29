"""KRX 종목별 투자자 순매수 확인용 (임시, 로그인 없이)."""
import json, os, time
from pykrx import stock
from pykrx.website.krx.market.core import 전종목시세
os.makedirs("probe_out", exist_ok=True)
num = lambda s: float(str(s).replace(",", "") or 0) if str(s) not in ("-", "") else 0.0
for day in ["20261116", "20261218", "20261223", "20261224", "20261228"]:
    out = {}
    for inv in ["개인", "외국인", "기타외국인", "기관합계", "기타법인", "투신"]:
        d = {}
        for m in ("KOSPI", "KOSDAQ"):
            try:
                df = stock.get_market_net_purchases_of_equities_by_ticker(day, day, m, inv)
                part = {str(c): float(v) for c, v in df["순매수거래대금"].items()} if df is not None and not df.empty else {}
                print(day, inv, m, len(part), f"{sum(part.values()):,.0f}")
                d.update(part)
            except Exception as e:
                print(day, inv, m, "ERR", type(e).__name__, str(e)[:200])
            time.sleep(0.6)
        out[inv] = d
    ls = {}
    for mid, tag in (("STK", "K"), ("KSQ", "Q")):
        try:
            df = 전종목시세().fetch(day, mid)
            for r in df.to_dict("records"):
                ls[str(r["ISU_SRT_CD"])] = [r["ISU_ABBRV"], tag, num(r["TDD_CLSPRC"]), num(r["FLUC_RT"]), num(r["MKTCAP"])]
        except Exception as e:
            print(day, mid, "ERR", type(e).__name__, str(e)[:200])
        time.sleep(0.6)
    print(day, "listing", len(ls))
    json.dump({"inv": out, "ls": ls}, open(f"probe_out/{day}.json", "w"), ensure_ascii=False)
