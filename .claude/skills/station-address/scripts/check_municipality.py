#!/usr/bin/env python3
"""手順 2: 市区町村レベルの確認。

駅の座標が入る行政区域（国土数値情報 N03）の市区町村（政令市は区まで）と、住所の市区町村を照合する。
照合ルールは references/matching-rules.md の 2.1〜2.2 と 3「手順 2」。

使い方:
    python3 -I check_municipality.py --pref 43                 # 都道府県コードで範囲を指定
    python3 -I check_municipality.py --code 1190342 1192308    # 駅コードで指定
    python3 -I check_municipality.py --pref 43 --out <DIR>     # 全駅の判定結果を <DIR>/municipality.csv に書く
    python3 -I check_municipality.py --pref 43 --stations <CSV> # 別の station.csv（例: 過去のリビジョン）で確かめる

範囲の都道府県の行政区域が無いときは、fetch_data.py fetch --n03 NN で取得してから実行する。
不一致・分解できない駅があれば終了コード 1 を返す。
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import Counter
from pathlib import Path

# python3 -I ではスクリプトのディレクトリが sys.path に入らないため明示的に追加する
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from address_lib import (  # noqa: E402
    STATION_CSV, City, distance_to_area, load_areas, load_cities, load_prefectures, load_stations, locate, normalize,
    parse_city,
)
from fetch_data import N03_YEAR  # noqa: E402

RESULT_OK = "一致"
RESULT_MISMATCH = "不一致"
RESULT_UNPARSED = "分解できない"
RESULT_OUTSIDE = "座標がポリゴン外"

FIELDS = ["code", "name", "extra", "prefecture", "address", "address_city", "parse_status",
          "geo_city", "geo_lg_code", "result", "note"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pref", nargs="+", metavar="NN", help="都道府県コード（01〜47）")
    ap.add_argument("--code", nargs="+", metavar="CODE", help="駅コード")
    ap.add_argument("--include-extra", action="store_true",
                    help="extra の駅（独自追加の廃駅）も含める。修正はしないので、確認結果の報告用")
    ap.add_argument("--stations", type=Path, default=STATION_CSV, help="station.csv のパス（既定: src/station.csv）")
    ap.add_argument("--out", type=Path, help="判定結果の CSV（municipality.csv）を書くディレクトリ")
    ap.add_argument("--limit", type=int, default=100, help="標準出力に表示する不一致の最大件数（既定: 100）")
    args = ap.parse_args()
    if not args.pref and not args.code:
        ap.error("--pref か --code で範囲を指定してください")

    prefs = load_prefectures()
    pref_names = list(prefs.values())
    cities_by_pref = load_cities()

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

    # 必要な都道府県の行政区域を読み込む
    areas_by_pref = {}
    for pc in sorted({int(s["prefecture"]) for s in stations}):
        try:
            areas_by_pref[pc] = load_areas(pc, N03_YEAR)
        except FileNotFoundError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return 2

    # 市区町村マスターにある名前（座標側の市区町村が今もあるかの確認用）
    current_names = {(c.pref, normalize(c.full_name)) for cs in cities_by_pref.values() for c in cs}

    rows: list[dict[str, str]] = []
    for s in stations:
        pc = int(s["prefecture"])
        pref_name = prefs[pc]
        parsed = parse_city(s["address"], pref_name, cities_by_pref.get(pref_name, []), pref_names)
        area = locate(float(s["lng"]), float(s["lat"]), areas_by_pref[pc])
        city: City | None = parsed.city
        address_city = (city.county + city.full_name) if city else ""
        notes = [parsed.note] if parsed.note else []

        if area is None:
            result = RESULT_OUTSIDE
            notes.append("座標が駅の都道府県の行政区域のどれにも入らない（海上・境界の未確定地域、または都道府県の誤りの可能性）")
            geo_city = geo_code = ""
        else:
            geo_city = area.county + area.full_name
            geo_code = area.lg_code5
            if parsed.status == "pref_mismatch":
                result = RESULT_UNPARSED
            elif parsed.status == "ok" and city is not None and normalize(city.full_name) == normalize(area.full_name):
                result = RESULT_OK
            else:
                result = RESULT_MISMATCH
                if (pref_name, normalize(area.full_name)) not in current_names:
                    notes.append("座標の市区町村が市区町村マスターに無い（行政区域の基準日より後に変わった可能性）")
                if parsed.status == "ok" and city is not None:
                    d = distance_to_area(float(s["lng"]), float(s["lat"]), areas_by_pref[pc], city.full_name)
                    if d is not None:
                        notes.append(f"住所の市区町村の境界まで {d}m 以内（座標のずれの可能性）")

        rows.append({
            "code": s["code"], "name": s["name"], "extra": s["extra"], "prefecture": pref_name,
            "address": s["address"], "address_city": address_city, "parse_status": parsed.status,
            "geo_city": geo_city, "geo_lg_code": geo_code, "result": result, "note": " / ".join(notes),
        })

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        out = args.out / "municipality.csv"
        with open(out, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        print(f"判定結果: {out}")

    count = Counter(r["result"] for r in rows)
    print(f"行政区域: {N03_YEAR} 年版 / 対象 {len(rows)} 駅: " + "、".join(f"{k} {v}" for k, v in count.most_common()))
    bad = [r for r in rows if r["result"] != RESULT_OK]
    if bad:
        print()
        print("| code | 駅名 | 住所 | 住所の市区町村 | 座標の市区町村 | 判定 | 備考 |")
        print("|--|--|--|--|--|--|--|")
        for r in bad[: args.limit]:
            print(f"| {r['code']} | {r['name']} | {r['address']} | {r['address_city']} | {r['geo_city']} | {r['result']} | {r['note']} |")
        if len(bad) > args.limit:
            print(f"... ほか {len(bad) - args.limit} 駅（--out で全件を CSV に書ける）")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
