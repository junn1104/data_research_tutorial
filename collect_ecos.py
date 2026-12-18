"""
한국은행 ECOS에서 메모리·컴퓨터 관련 물가지수와 환율을 월별로 내려받는다.

사용법
    1) 인증키를 환경변수로 넣는다.
         macOS/Linux:  export ECOS_API_KEY=발급받은키
         Windows PowerShell:  $env:ECOS_API_KEY="발급받은키"
       환경변수가 없으면 실행 중에 키를 물어본다(화면에 표시되지 않음).
    2) python collect_ecos.py
    3) data/ecos/ 폴더에 CSV가 생긴다. 맨 끝에 출력되는 요약을 확인한다.

하는 일
    - 아래 TABLES에 적은 통계표(수출·수입·생산자 물가지수의 기본분류와 품목별, 소비자물가지수,
      원/달러 월평균 환율)를 대상으로 한다. 표 코드는 2026년 11월 ECOS 통계표 목록에서 확인한 값이다.
    - 각 표의 항목 목록에서 D램, 플래시메모리, 컴퓨터 등 관련 품목을 키워드로 고른다.
    - 고른 품목의 월별 값을 2015년 1월부터 최신까지 받아 하나의 tidy 표로 저장한다.
    - 표마다 전체 항목 목록도 따로 저장해 두어, 키워드에 걸리지 않은 품목을 나중에 찾아볼 수 있게 한다.
"""
import getpass
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

BASE = "https://ecos.bok.or.kr/api"
OUT = Path("data/ecos")
START, END = "201501", datetime.now().strftime("%Y%m")
PAUSE = 0.3  # 호출 사이 대기(초): 서버에 부담을 주지 않도록

# 받을 통계표 (코드: 설명). D램·플래시메모리는 기본분류에는 없고 '품목별' 표에만 있다.
TABLES = {
    "402Y016": "수출물가지수(품목별)",
    "401Y017": "수입물가지수(품목별)",
    "404Y016": "생산자물가지수(품목별)",
    "402Y014": "수출물가지수(기본분류)",
    "401Y015": "수입물가지수(기본분류)",
    "404Y014": "생산자물가지수(기본분류)",
    "901Y009": "소비자물가지수",
    "731Y004": "주요국 통화의 대원화환율(월)",
}
# 첫 번째 분류(품목)에서 고를 키워드
ITEM_KEYWORDS = ["D램", "디램", "DRAM", "플래시", "낸드", "메모리", "반도체", "집적회로", "기억장치", "인쇄회로",
                 "컴퓨터", "노트북", "태블릿", "모니터", "그래픽", "프로세서", "휴대전화", "휴대폰", "스마트폰",
                 "저장장치", "게임기", "전자부품", "데스크탑", "휴대용전화기", "PC", "멀티미디어", "실리콘웨이퍼"]
FX_KEYWORDS = ["미국달러", "미국 달러", "원/미국", "USD"]
MAX_OTHER_GROUP_ITEMS = 6  # 두 번째 분류(예: 원화기준·계약통화기준)를 몇 개까지 받을지


def get_key():
    key = os.environ.get("ECOS_API_KEY", "").strip()
    if not key:
        key = getpass.getpass("ECOS 인증키 입력(화면에 표시되지 않음): ").strip()
    if not key:
        sys.exit("인증키가 없다.")
    return key


def call(key, service, *parts, start=1, end=10000):
    """ECOS API를 호출해 (row 목록, 원본 JSON)을 돌려준다. 데이터가 없으면 빈 목록."""
    path = "/".join(urllib.parse.quote(str(p), safe="*") for p in (service, key, "json", "kr", start, end, *parts))
    url = f"{BASE}/{path}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, TimeoutError) as err:
            if attempt == 2:
                raise RuntimeError(f"{service} 호출 실패: {err}") from None
            time.sleep(2 * (attempt + 1))
    time.sleep(PAUSE)
    if "RESULT" in payload:  # 오류 또는 '데이터 없음'
        code, msg = payload["RESULT"].get("CODE", ""), payload["RESULT"].get("MESSAGE", "")
        if code == "INFO-200":  # 해당하는 데이터가 없음
            return [], payload
        raise RuntimeError(f"{service} 오류 {code}: {msg}")
    body = payload.get(service, {})
    return body.get("row", []), payload


def find_tables(key):
    """통계표 전체 목록을 저장하고, TABLES에 적은 표가 실제로 있는지 확인한다."""
    rows, _ = call(key, "StatisticTableList", start=1, end=100000)
    catalog = pd.DataFrame(rows)
    catalog.to_csv(OUT / "catalog_all_tables.csv", index=False, encoding="utf-8-sig")
    picked = catalog[catalog["STAT_CODE"].isin(TABLES)][["STAT_CODE", "STAT_NAME"]].drop_duplicates("STAT_CODE")
    for code, desc in TABLES.items():
        if code not in set(picked["STAT_CODE"]):
            print(f"  ! 목록에 없는 표: {code} {desc} (코드가 바뀌었을 수 있음)")
    picked["rule"] = picked["STAT_NAME"]
    return picked


def pick_series(key, table):
    """한 통계표에서 받을 (항목코드1, 항목코드2) 조합을 고른다."""
    rows, _ = call(key, "StatisticItemList", table["STAT_CODE"], start=1, end=100000)
    items = pd.DataFrame(rows)
    if items.empty:
        return items, []
    items.to_csv(OUT / f"items_{table['STAT_CODE']}.csv", index=False, encoding="utf-8-sig")
    monthly = items[items["CYCLE"] == "M"]
    groups = sorted(monthly["GRP_CODE"].unique())
    if not groups:
        return items, []

    first = monthly[monthly["GRP_CODE"] == groups[0]]
    keywords = FX_KEYWORDS if "환율" in table["rule"] else ITEM_KEYWORDS
    norm = first["ITEM_NAME"].str.replace(" ", "")
    chosen = first[norm.apply(lambda s: any(k.replace(" ", "") in s for k in keywords))]
    # 총지수도 같이 받아 둔다(비교 기준)
    total = first[first["ITEM_NAME"].str.contains("총지수", na=False)]
    chosen = pd.concat([total, chosen]).drop_duplicates("ITEM_CODE")

    others = [None]
    if len(groups) > 1:
        second = monthly[monthly["GRP_CODE"] == groups[1]].drop_duplicates("ITEM_CODE")
        if len(second) > MAX_OTHER_GROUP_ITEMS:
            print(f"  ! {table['STAT_NAME']}: 두 번째 분류 항목이 {len(second)}개라 앞의 {MAX_OTHER_GROUP_ITEMS}개만 받음")
        others = list(second["ITEM_CODE"].head(MAX_OTHER_GROUP_ITEMS))
    combos = [(c, o) for c in chosen["ITEM_CODE"] for o in others]
    return items, combos


def download(key, stat_code, item1, item2):
    parts = [stat_code, "M", START, END, item1] + ([item2] if item2 else [])
    rows, _ = call(key, "StatisticSearch", *parts, start=1, end=100000)
    return rows


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    key = get_key()
    started = datetime.now(timezone.utc)

    print("1) 통계표 찾는 중")
    try:
        tables = find_tables(key)
    except RuntimeError as err:
        sys.exit(f"ECOS 호출 실패: {err}\n인증키와 인터넷 연결을 확인할 것.")
    print(tables.to_string(index=False))
    tables.to_csv(OUT / "catalog_tables.csv", index=False, encoding="utf-8-sig")

    print("\n2) 표마다 받을 품목 고르는 중")
    jobs = []
    for _, table in tables.iterrows():
        _, combos = pick_series(key, table)
        print(f"  {table['STAT_CODE']} {table['STAT_NAME']}: {len(combos)}개 시계열")
        jobs += [(table["STAT_CODE"], a, b) for a, b in combos]

    print(f"\n3) 월별 값 내려받는 중 ({len(jobs)}개)")
    frames, failed = [], []
    for i, (stat, a, b) in enumerate(jobs, 1):
        try:
            rows = download(key, stat, a, b)
        except RuntimeError as err:
            failed.append((stat, a, b, str(err)))
            continue
        if rows:
            frames.append(pd.DataFrame(rows))
        if i % 10 == 0:
            print(f"  {i}/{len(jobs)}")

    if not frames:
        sys.exit("받은 데이터가 없다. 위의 메시지와 catalog_*.csv를 확인할 것.")
    data = pd.concat(frames, ignore_index=True)
    keep = [c for c in ["STAT_CODE", "STAT_NAME", "ITEM_CODE1", "ITEM_NAME1", "ITEM_CODE2", "ITEM_NAME2",
                        "UNIT_NAME", "TIME", "DATA_VALUE"] if c in data.columns]
    data = data[keep].rename(columns=str.lower)
    data["value"] = pd.to_numeric(data.pop("data_value"), errors="coerce")
    data["date"] = pd.to_datetime(data["time"], format="%Y%m")
    data = data.drop_duplicates().sort_values(["stat_code", "item_code1", "item_code2", "date"]
                                              if "item_code2" in data else ["stat_code", "item_code1", "date"])
    data.to_csv(OUT / "series_long.csv", index=False, encoding="utf-8-sig")

    meta = {"retrieved_at_utc": started.isoformat(timespec="seconds"), "period": [START, END],
            "n_series": int(data.groupby([c for c in ["stat_code", "item_code1", "item_code2"] if c in data], dropna=False).ngroups),
            "n_rows": int(len(data)), "failed": failed, "python": sys.version.split()[0], "pandas": pd.__version__}
    (OUT / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n4) 요약 (시계열별 마지막 값과 1년 전 대비)")
    group_cols = [c for c in ["stat_name", "item_code1", "item_name1", "item_name2"] if c in data]
    summary = []
    for keys, g in data.dropna(subset=["value"]).groupby(group_cols, dropna=False):
        g = g.sort_values("date")
        last = g.iloc[-1]
        year_ago = g[g["date"] == last["date"] - pd.DateOffset(years=1)]
        yoy = (last["value"] / year_ago["value"].iloc[0] - 1) * 100 if len(year_ago) else float("nan")
        summary.append(dict(zip(group_cols, keys if isinstance(keys, tuple) else (keys,)),
                            first=g["date"].iloc[0].strftime("%Y-%m"), last=last["date"].strftime("%Y-%m"),
                            last_value=last["value"], yoy_pct=round(yoy, 1)))
    summary = pd.DataFrame(summary)
    summary.to_csv(OUT / "summary.csv", index=False, encoding="utf-8-sig")
    with pd.option_context("display.max_rows", 200, "display.width", 200, "display.max_colwidth", 30):
        print(summary.to_string(index=False))
    if failed:
        print(f"\n실패 {len(failed)}건은 meta.json에 기록하였다.")
    print(f"\n완료: {OUT.resolve()}")


if __name__ == "__main__":
    main()