#!/usr/bin/env python3
"""手順 5 の補助: 1 駅について、3 つの情報源の中身をまとめて表示する。

手順 2〜4 で要確認になった駅を、人（とエージェント）が一件ずつ判断するための材料を Markdown で出す。
データを書き換えることはしない。

表示する内容:
- 市区町村: 住所の分解結果、座標が入る市区町村、座標の周り（25〜400m）にある市区町村の分布
- 町名: 住所の町名の判定、近い町名・ある丁目、同じ都道府県で同じ町名がある市区町村
- 郵便番号: KEN_ALL での中身（町域名を含む）、町字・郵便番号変換表で住所の町に載っている郵便番号

使い方:
    python3 -I inspect_station.py 9930619                     # 駅コード（複数可）
    python3 -I inspect_station.py 9930619 --stations <CSV>    # 別の station.csv（例: 過去のリビジョン）で見る
"""

from __future__ import annotations

import argparse
import csv
import math
import os
import re
import sys
from collections import OrderedDict
from pathlib import Path

# python3 -I ではスクリプトのディレクトリが sys.path に入らないため明示的に追加する
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from address_lib import (  # noqa: E402
    DATA_DIR, STATION_CSV, City, TownIndex, distance_to_area, load_areas, load_cities, load_post_codes,
    load_prefectures, load_stations, load_towns, locate, normalize, parse_city, parse_town, strip_aza,
)
from check_town import suggest, wards_with_town  # noqa: E402
from fetch_data import N03_YEAR  # noqa: E402

RADII_M = (25, 50, 100, 200, 400)


def fmt_postal(code7: str) -> str:
    return f"{code7[:3]}-{code7[3:]}" if len(code7) == 7 else code7


def load_ken_rows(codes: set[str]) -> dict[str, list[tuple[str, str]]]:
    """KEN_ALL から、指定した郵便番号の (市区町村名, 町域名) を読む（表示用。照合には使わない）。"""
    path = DATA_DIR / "ken_all" / "utf_ken_all.csv"
    if not path.exists():
        raise FileNotFoundError(f"KEN_ALL がありません: {path}（fetch_data.py fetch ken_all で取得する）")
    out: dict[str, list[tuple[str, str]]] = {}
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            if row[2] in codes:
                out.setdefault(row[2], []).append((row[7], row[8]))
    return out


def surroundings(lng: float, lat: float, areas: list) -> "OrderedDict[int, list[str]]":
    """座標の周り（16 方向 × 半径 25〜400m）にある市区町村を、半径ごとに返す。"""
    dlat = 1 / 111_000
    dlng = 1 / (111_000 * math.cos(math.radians(lat)))
    out: OrderedDict[int, list[str]] = OrderedDict()
    for r in RADII_M:
        names: list[str] = []
        for k in range(16):
            t = 2 * math.pi * k / 16
            a = locate(lng + r * math.cos(t) * dlng, lat + r * math.sin(t) * dlat, areas)
            n = (a.county + a.full_name) if a else "（行政区域の外）"
            if n not in names:
                names.append(n)
        out[r] = names
    return out


def rest_guesses(address: str, pref_name: str) -> list[str]:
    """市区町村名が分解できない住所（旧市区町村名など）について、市区町村より後ろの候補を推測する。

    例: 下都賀郡岩舟町大字静 → [静, 岩舟町静]（旧町名を町名の一部として残す合併に対応するため、後者も試す）
    """
    a = normalize(address)
    p = normalize(pref_name)
    if a.startswith(p):
        a = a[len(p):]
    m = re.match(r"^(.{1,5}?郡)?(.{1,6}?[市町村])(.*)$", a)
    if not m:
        return []
    old_city, rest = m.group(2), strip_aza(m.group(3))
    return [rest, old_city + rest]


def find_same_town(rests: list[str], cities: list[City], towns: dict[str, TownIndex],
                   own_len: int = 0) -> list[tuple[str, str, str, str]]:
    """都道府県内の市区町村の中から、住所の町名と一致する町名がある市区町村を探す。

    (表示用の名前, 団体コード, 正規化した大字・町名, 正規化した丁目) の一覧を返す。
    住所の頭の一部とだけ一致する短い町名（例: 住所「西川田町」に対する「西川」）は除く。
    own_len は、住所の市区町村で一致した町名の長さ（一致しなければ 0）。
    """
    found: list[tuple[str, str, str, str]] = []
    for c in cities:
        idx = towns.get(c.lg_code)
        if not idx or c.is_designated_city_base:
            continue
        for rest in rests:
            t = parse_town(rest, idx, kyoto=(c.city == "京都市"))
            if t.status not in ("ok", "chome_not_found"):
                continue
            m = re.match(r"^[^\d\-]+", strip_aza(rest))
            token = m.group(0) if m else ""
            whole = t.oaza == token or token[len(t.oaza):].startswith("字")  # 町名の部分と丸ごと一致
            if (own_len and len(t.oaza) >= own_len) or whole:
                found.append((f"{c.county}{c.full_name}{t.oaza_raw}{t.chome}", c.lg_code, t.oaza, t.chome))
                break
    return found


TOWN_STATUS = {"ok": "一致", "town_not_found": "町名が見つからない", "chome_not_found": "丁目が見つからない",
               "city_only": "住所が市区町村まで"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("codes", nargs="+", metavar="CODE", help="駅コード")
    ap.add_argument("--stations", type=Path, default=STATION_CSV, help="station.csv のパス（既定: src/station.csv）")
    args = ap.parse_args()

    prefs = load_prefectures()
    pref_names = list(prefs.values())
    by_code = {s["code"]: s for s in load_stations(args.stations)}
    stations = [by_code[c] for c in args.codes if c in by_code]
    for c in args.codes:
        if c not in by_code:
            print(f"警告: 見つからない駅コード: {c}", file=sys.stderr)
    if not stations:
        return 1

    try:
        cities_by_pref = load_cities()
        pcodes = sorted({int(s["prefecture"]) for s in stations})
        areas_by_pref = {pc: load_areas(pc, N03_YEAR) for pc in pcodes}
        # 同じ町名を都道府県内で探すため、範囲の都道府県のすべての市区町村の町字を読む
        lg_codes = {c.lg_code for pc in pcodes for c in cities_by_pref.get(prefs[pc], [])}
        towns = load_towns(lg_codes)
        post_codes = load_post_codes(lg_codes)
        ken = load_ken_rows({s["postal_code"].replace("-", "") for s in stations})
    except FileNotFoundError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    for s in stations:
        pc = int(s["prefecture"])
        pname = prefs[pc]
        cities = cities_by_pref.get(pname, [])
        lng, lat = float(s["lng"]), float(s["lat"])
        code7 = s["postal_code"].replace("-", "")
        p = parse_city(s["address"], pname, cities, pref_names)
        area = locate(lng, lat, areas_by_pref[pc])
        geo_name = (area.county + area.full_name) if area else "（行政区域の外）"

        print(f"## {s['name']}（{s['code']}）")
        print()
        print(f"- 住所: `{s['address']}`")
        print(f"- 郵便番号: `{s['postal_code']}`")
        print(f"- 座標: {s['lat']}, {s['lng']}（{pname}）")
        if s["extra"] == "1":
            print("- extra の駅（独自追加の廃駅）。修正はしない")
        print()

        # ---- 市区町村
        print("### 市区町村")
        print()
        addr_city = (p.city.county + p.city.full_name) if p.city else "（分解できない）"
        print(f"- 住所の市区町村: {addr_city}{'（' + p.note + '）' if p.note else ''}")
        print(f"- 座標の市区町村: {geo_name}（行政区域 {N03_YEAR} 年版）")
        if p.city and area and p.status == "ok":
            if normalize(p.city.full_name) == normalize(area.full_name):
                print("- 判定: 一致")
            else:
                d = distance_to_area(lng, lat, areas_by_pref[pc], p.city.full_name)
                print(f"- 判定: 不一致（住所の市区町村の境界まで {d}m 以内）" if d is not None
                      else "- 判定: 不一致（400m 以内に住所の市区町村が無い）")
        print("- 座標の周りの市区町村（16 方向）:")
        for r, names in surroundings(lng, lat, areas_by_pref[pc]).items():
            print(f"  - {r}m: {'、'.join(names)}")
        print()

        # ---- 町名
        print("### 町名")
        print()
        rests: list[str] = []
        own_len = 0
        if p.status == "ok" and p.city:
            idx = towns.get(p.city.lg_code, TownIndex())
            t = parse_town(p.rest, idx, kyoto=(p.city.city == "京都市"))
            rests = [p.rest]
            own_len = len(t.oaza)
            print(f"- 判定: {TOWN_STATUS[t.status]}（町字マスターの町名: {t.oaza_raw + t.chome or 'なし'}"
                  f"{'。' + t.note if t.note else ''}）")
            if t.status == "town_not_found":
                print(f"- 同じ市区町村の近い町名: {' / '.join(suggest(p.rest, idx)) or 'なし'}")
            if t.oaza:
                chomes = sorted(idx.chome.get(t.oaza, set()), key=lambda c: (len(c), c))
                print(f"- 「{t.oaza_raw}」の丁目: {'、'.join(chomes) if chomes else 'なし（丁目の無い町）'}")
        elif p.status in ("ward_missing", "ward_unknown") and p.city:
            rests = [p.rest]
            found = wards_with_town(p.rest, p.city, cities, towns)
            print(f"- 判定しない（{p.note}）")
            print(f"- 町名がある区: {' / '.join(p.city.city + w for w in found) or 'なし'}")
        else:
            rests = rest_guesses(s["address"], pname)
            print(f"- 判定しない（{p.note}）")
        same = find_same_town(rests, cities, towns, own_len) if rests else []
        print(f"- 同じ都道府県で、住所の町名と一致する町がある市区町村: {' / '.join(x[0] for x in same) or 'なし'}")
        print()

        # ---- 郵便番号
        print("### 郵便番号")
        print()
        rows = ken.get(code7, [])
        if rows:
            print(f"- KEN_ALL の `{s['postal_code']}`: " + " / ".join(f"{c} {t}" for c, t in rows))
        else:
            print(f"- KEN_ALL に `{s['postal_code']}` は無い")
        # 一致した町ごとに、町字・郵便番号変換表の郵便番号を出す
        for label, lg, oaza, chome in same[:5]:
            cand = post_codes.get((lg, oaza, chome)) or post_codes.get((lg, oaza, ""))
            if cand:
                mark = "（駅の郵便番号と一致）" if code7 in cand else ""
                print(f"- 町字・郵便番号変換表の {label}: {' / '.join(fmt_postal(x) for x in sorted(cand))}{mark}")
            else:
                print(f"- 町字・郵便番号変換表に {label} は無い")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
