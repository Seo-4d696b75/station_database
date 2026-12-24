#!/usr/bin/env python3
"""手順 3: 郵便番号の確認。

駅の郵便番号を、次の 3 段階で確かめる（references/matching-rules.md の 3「手順 3」）。

1. 存在: 郵便番号が KEN_ALL にあるか
2. 市区町村: 郵便番号の市区町村（KEN_ALL の市区町村名）が、座標から判定した市区町村（行政区域）と一致するか
3. 町域: 住所の大字・町（丁目）について、町字・郵便番号変換表に載っている郵便番号の中に、駅の郵便番号が含まれるか

使い方:
    python3 -I check_postal.py --pref 43                 # 都道府県コードで範囲を指定
    python3 -I check_postal.py --code 9930619 9950528    # 駅コードで指定
    python3 -I check_postal.py --pref 43 --out <DIR>     # 全駅の判定結果を <DIR>/postal.csv に書く
    python3 -I check_postal.py --pref 43 --stations <CSV> # 別の station.csv（例: 過去のリビジョン）で確かめる

使うデータ: 行政区域（範囲の都道府県）、市区町村マスター、町字マスター、町字・郵便番号変換表、KEN_ALL。
要確認の駅があれば終了コード 1 を返す。
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from collections import Counter
from pathlib import Path

# python3 -I ではスクリプトのディレクトリが sys.path に入らないため明示的に追加する
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from address_lib import (  # noqa: E402
    STATION_CSV, TownIndex, distance_to_area, load_areas, load_cities, load_ken_all, load_post_codes, load_prefectures,
    load_stations, load_towns, locate, normalize, parse_city, parse_town,
)
from fetch_data import N03_YEAR  # noqa: E402

OK, NG, SKIP = "OK", "NG", "-"
RESULT_OK = "一致"
RESULT_CHECK = "要確認"

FIELDS = ["code", "name", "extra", "prefecture", "address", "postal_code", "ken_city", "geo_city", "town",
          "abr_post_codes", "stage1_exists", "stage2_city", "stage3_town", "result", "note"]

_POSTAL = re.compile(r"^\d{3}-\d{4}$")


def fmt_postal(code7: str) -> str:
    return f"{code7[:3]}-{code7[3:]}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pref", nargs="+", metavar="NN", help="都道府県コード（01〜47）")
    ap.add_argument("--code", nargs="+", metavar="CODE", help="駅コード")
    ap.add_argument("--include-extra", action="store_true",
                    help="extra の駅（独自追加の廃駅）も含める。修正はしないので、確認結果の報告用")
    ap.add_argument("--stations", type=Path, default=STATION_CSV, help="station.csv のパス（既定: src/station.csv）")
    ap.add_argument("--out", type=Path, help="判定結果の CSV（postal.csv）を書くディレクトリ")
    ap.add_argument("--limit", type=int, default=100, help="標準出力に表示する要確認の駅の最大件数（既定: 100）")
    args = ap.parse_args()
    if not args.pref and not args.code:
        ap.error("--pref か --code で範囲を指定してください")

    prefs = load_prefectures()
    pref_names = list(prefs.values())
    stations = load_stations(args.stations)
    if args.code:
        codes = set(args.code)
        stations = [s for s in stations if s["code"] in codes]
        missing = codes - {s["code"] for s in stations}
        if missing:
            print(f"警告: 見つからない駅コード: {sorted(missing)}", file=sys.stderr)
    if args.pref:
        pcodes = {int(p) for p in args.pref}
        stations = [s for s in stations if int(s["prefecture"]) in pcodes]
    if not args.include_extra:
        stations = [s for s in stations if s["extra"] != "1"]
    if not stations:
        print("対象の駅がありません")
        return 0

    try:
        cities_by_pref = load_cities()
        areas_by_pref = {pc: load_areas(pc, N03_YEAR) for pc in sorted({int(s["prefecture"]) for s in stations})}
        parsed = {s["code"]: parse_city(s["address"], prefs[int(s["prefecture"])],
                                        cities_by_pref.get(prefs[int(s["prefecture"])], []), pref_names)
                  for s in stations}
        lg_codes = {p.city.lg_code for p in parsed.values() if p.status == "ok" and p.city}
        towns = load_towns(lg_codes)
        post_codes = load_post_codes(lg_codes)
        ken = load_ken_all()
    except FileNotFoundError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    rows: list[dict[str, str]] = []
    for s in stations:
        pc = int(s["prefecture"])
        pc_city = parsed[s["code"]]
        raw = s["postal_code"].strip()
        notes: list[str] = []
        stage1 = stage2 = stage3 = SKIP
        ken_city = geo_city = town_name = abr_codes = ""

        # 1. 存在
        code7 = raw.replace("-", "")
        if not _POSTAL.match(raw):
            stage1 = NG
            notes.append(f"郵便番号の形式が不正（{raw}）")
        elif code7 not in ken:
            stage1 = NG
            notes.append("郵便番号が KEN_ALL に無い")
        else:
            stage1 = OK
            ken_city = " / ".join(sorted(ken[code7]))

        # 2. 市区町村（座標の市区町村と照合）
        area = locate(float(s["lng"]), float(s["lat"]), areas_by_pref[pc])
        if area is not None:
            geo_city = area.county + area.full_name
        if stage1 == OK and area is not None:
            geo_names = {normalize(area.county + area.full_name), normalize(area.full_name)}
            if any(normalize(c) in geo_names for c in ken[code7]):
                stage2 = OK
            else:
                stage2 = NG
                notes.append(f"郵便番号の市区町村（{ken_city}）が座標の市区町村（{geo_city}）と違う")
                if pc_city.status == "ok" and pc_city.city is not None:
                    addr_names = {normalize(pc_city.city.county + pc_city.city.full_name),
                                  normalize(pc_city.city.full_name)}
                    if any(normalize(c) in addr_names for c in ken[code7]):
                        d = distance_to_area(float(s["lng"]), float(s["lat"]), areas_by_pref[pc],
                                             pc_city.city.full_name)
                        if d is not None:
                            notes.append(f"郵便番号は住所の市区町村と一致し、その境界まで {d}m 以内（座標のずれの可能性）")
                        else:
                            notes.append("郵便番号は住所の市区町村と一致するが、近くに住所の市区町村が無い"
                                         "（住所と郵便番号がそろって誤っている可能性）")
        elif area is None:
            notes.append("座標が行政区域のどれにも入らないため、段階 2 を判定しない")

        # 3. 町域（町字・郵便番号変換表と照合）
        if pc_city.status == "ok" and pc_city.city is not None:
            city = pc_city.city
            t = parse_town(pc_city.rest, towns.get(city.lg_code, TownIndex()), kyoto=(city.city == "京都市"))
            if t.oaza:
                town_name = t.oaza_raw + (t.chome or "")
                cand = post_codes.get((city.lg_code, t.oaza, t.chome)) or post_codes.get((city.lg_code, t.oaza, ""))
                if cand:
                    abr_codes = " / ".join(fmt_postal(c) for c in sorted(cand))
                    if stage1 == NG and not _POSTAL.match(raw):
                        stage3 = NG
                    elif code7 in cand:
                        stage3 = OK
                    else:
                        stage3 = NG
                        notes.append(f"町域に専用の郵便番号がある（{abr_codes}）")
                else:
                    notes.append("町字・郵便番号変換表に該当する町字が無いため、段階 3 を判定しない")
            elif t.status == "city_only":
                notes.append("住所が市区町村までのため、段階 3 を判定しない")
            else:
                notes.append("住所の町名が町字マスターに無いため、段階 3 を判定しない（手順 4 で確認）")
        else:
            notes.append("住所の市区町村を分解できないため、段階 3 を判定しない（手順 2 で確認）")

        result = RESULT_CHECK if NG in (stage1, stage2, stage3) else RESULT_OK
        rows.append({
            "code": s["code"], "name": s["name"], "extra": s["extra"], "prefecture": prefs[pc],
            "address": s["address"], "postal_code": raw, "ken_city": ken_city, "geo_city": geo_city,
            "town": town_name, "abr_post_codes": abr_codes, "stage1_exists": stage1, "stage2_city": stage2,
            "stage3_town": stage3, "result": result, "note": " / ".join(notes),
        })

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        out = args.out / "postal.csv"
        with open(out, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        print(f"判定結果: {out}")

    count = Counter(r["result"] for r in rows)
    stage = {k: Counter(r[k] for r in rows) for k in ("stage1_exists", "stage2_city", "stage3_town")}
    print(f"行政区域: {N03_YEAR} 年版 / 対象 {len(rows)} 駅: " + "、".join(f"{k} {v}" for k, v in count.most_common()))
    print("  段階 1 存在: " + "、".join(f"{k} {v}" for k, v in sorted(stage["stage1_exists"].items())) +
          " / 段階 2 市区町村: " + "、".join(f"{k} {v}" for k, v in sorted(stage["stage2_city"].items())) +
          " / 段階 3 町域: " + "、".join(f"{k} {v}" for k, v in sorted(stage["stage3_town"].items())) +
          "（- は判定しない）")
    bad = [r for r in rows if r["result"] != RESULT_OK]
    if bad:
        print()
        print("| code | 駅名 | 住所 | 郵便番号 | 段階 1/2/3 | 備考 |")
        print("|--|--|--|--|--|--|")
        for r in bad[: args.limit]:
            stages = f"{r['stage1_exists']}/{r['stage2_city']}/{r['stage3_town']}"
            note = " / ".join(n for n in r["note"].split(" / ") if "判定しない" not in n)
            print(f"| {r['code']} | {r['name']} | {r['address']} | {r['postal_code']} | {stages} | {note} |")
        if len(bad) > args.limit:
            print(f"... ほか {len(bad) - args.limit} 駅（--out で全件を CSV に書ける）")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
