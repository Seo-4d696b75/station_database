#!/usr/bin/env python3
"""手順 4: 町名レベルの確認（候補を出し、人が確認する）。

住所の大字・町（と丁目）が、アドレス・ベース・レジストリの町字マスターに今もあるかを確かめる。
照合ルールは references/matching-rules.md の 2.3〜2.4 と 3「手順 4」。

使い方:
    python3 -I check_town.py --pref 43                 # 都道府県コードで範囲を指定
    python3 -I check_town.py --code 1192308 1170909    # 駅コードで指定
    python3 -I check_town.py --pref 43 --out <DIR>     # 全駅の判定結果を <DIR>/town.csv に書く
    python3 -I check_town.py --pref 43 --stations <CSV> # 別の station.csv（例: 過去のリビジョン）で確かめる

使うデータ: 市区町村マスター、町字マスター（行政区域は使わない）。
要確認の駅があれば終了コード 1 を返す。自動で住所を置き換えることはしない。
"""

from __future__ import annotations

import argparse
import csv
import difflib
import os
import re
import sys
from collections import Counter
from pathlib import Path

# python3 -I ではスクリプトのディレクトリが sys.path に入らないため明示的に追加する
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from address_lib import (  # noqa: E402
    STATION_CSV, City, TownIndex, find_town_hint, keep_best_hints, load_cities, load_prefectures, load_stations, load_towns, parse_city,
    parse_town, strip_aza,
)

RESULT_OK = "一致"
RESULT_CHECK = "要確認"
RESULT_SKIP = "判定しない"

FIELDS = ["code", "name", "extra", "prefecture", "address", "address_city", "town", "result", "reason",
          "suggestions", "note"]

MAX_SUGGESTIONS = 5


def suggest(rest: str, towns: TownIndex) -> list[str]:
    """住所の町名に近い町名を最大 5 件返す（町字マスターの表記）。人が判断する手がかりにする。"""
    s = strip_aza(rest)
    m = re.match(r"^[^\d\-字]+", s)
    token = m.group(0) if m else ""  # 住所の町名らしき部分（数字・ハイフン・「字」の手前まで）
    scored: list[tuple[int, float, str]] = []
    for name, raw in towns.oaza.items():
        if not name:
            continue
        head = s[: len(name) + 2]
        if name in s:
            rank = 0  # 住所の中に町名が含まれる（例: 灘崎町彦崎 に 彦崎）
        elif s.startswith(name[:2]) or name.startswith(s[:2]) or (len(token) >= 2 and token in name):
            rank = 1  # 先頭 2 文字が一致する、または住所の町名が町名に含まれる（例: 中央 と 久喜中央）
        else:
            rank = 2
        ratio = difflib.SequenceMatcher(None, name, head).ratio()
        if rank < 2 or ratio >= 0.5:
            scored.append((rank, -ratio, raw))
    scored.sort()
    out: list[str] = []
    for _, _, raw in scored:
        if raw not in out:
            out.append(raw)
        if len(out) >= MAX_SUGGESTIONS:
            break
    return out


def wards_with_town(rest: str, city: City, cities: list[City], towns: dict[str, TownIndex]) -> list[str]:
    """政令市で区名が無い住所について、住所の町名がある区を返す（手順 5 の手がかり）。

    探し方は address_lib.find_town_hint のとおり。先頭一致以外で見つけたものには注記を付ける。
    """
    hints: list[tuple[str, str]] = []
    for c in cities:
        if c.city == city.city and c.ward:
            hit = find_town_hint(rest, towns.get(c.lg_code, TownIndex()), kyoto=(c.city == "京都市"))
            if hit:
                t, how = hit
                hints.append((c.ward + t.oaza_raw + t.chome, how))
    return [name + (f"（{how}）" if how else "") for name, how in keep_best_hints(hints)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pref", nargs="+", metavar="NN", help="都道府県コード（01〜47）")
    ap.add_argument("--code", nargs="+", metavar="CODE", help="駅コード")
    ap.add_argument("--include-extra", action="store_true",
                    help="extra の駅（独自追加の廃駅）も含める。修正はしないので、確認結果の報告用")
    ap.add_argument("--stations", type=Path, default=STATION_CSV, help="station.csv のパス（既定: src/station.csv）")
    ap.add_argument("--out", type=Path, help="判定結果の CSV（town.csv）を書くディレクトリ")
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
        parsed = {}
        for s in stations:
            pname = prefs[int(s["prefecture"])]
            parsed[s["code"]] = parse_city(s["address"], pname, cities_by_pref.get(pname, []), pref_names)
        lg_codes = {p.city.lg_code for p in parsed.values() if p.status == "ok" and p.city}
        # 区名が無い政令市の住所は、町名がある区を探すため、その市のすべての区の町字を読む
        for p in parsed.values():
            if p.status == "ward_missing" and p.city:
                lg_codes |= {c.lg_code for c in cities_by_pref[p.city.pref] if c.city == p.city.city and c.ward}
        towns = load_towns(lg_codes)
    except FileNotFoundError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2

    rows: list[dict[str, str]] = []
    for s in stations:
        pname = prefs[int(s["prefecture"])]
        pc = parsed[s["code"]]
        city = pc.city
        address_city = (city.county + city.full_name) if city else ""
        town_name = suggestions = note = ""
        if pc.status == "ok" and city is not None:
            idx = towns.get(city.lg_code, TownIndex())
            t = parse_town(pc.rest, idx, kyoto=(city.city == "京都市"))
            town_name = t.oaza_raw + t.chome
            note = t.note
            if t.status == "ok":
                result, reason = RESULT_OK, ""
            elif t.status == "city_only":
                result, reason = RESULT_SKIP, "住所が市区町村まで"
            elif t.status == "town_not_found":
                result, reason = RESULT_CHECK, "町名が見つからない"
                suggestions = " / ".join(suggest(pc.rest, idx))
            else:  # chome_not_found
                result, reason = RESULT_CHECK, "丁目が見つからない"
                chomes = sorted(idx.chome.get(t.oaza, set()), key=lambda c: (len(c), c))
                if chomes:
                    suggestions = "、".join(chomes)
                else:
                    reason = "丁目が見つからない（町字マスターではこの町に丁目が無い）"
        elif pc.status == "ward_missing" and city is not None:
            result, reason = RESULT_SKIP, "政令市の区名が無い（手順 2 で確認）"
            found = wards_with_town(pc.rest, city, cities_by_pref.get(pname, []), towns)
            if found:
                suggestions = " / ".join(city.city + w for w in found)
                note = "町名がある区を候補に出した"
        else:
            result, reason = RESULT_SKIP, "住所の市区町村を分解できない（手順 2 で確認）"
            note = pc.note
        rows.append({
            "code": s["code"], "name": s["name"], "extra": s["extra"], "prefecture": pname,
            "address": s["address"], "address_city": address_city, "town": town_name, "result": result,
            "reason": reason, "suggestions": suggestions, "note": note,
        })

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        out = args.out / "town.csv"
        with open(out, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            w.writerows(rows)
        print(f"判定結果: {out}")

    count = Counter(r["result"] for r in rows)
    reasons = Counter(r["reason"] for r in rows if r["reason"])
    print(f"対象 {len(rows)} 駅: " + "、".join(f"{k} {v}" for k, v in count.most_common()))
    if reasons:
        print("  内訳: " + "、".join(f"{k} {v}" for k, v in reasons.most_common()))
    bad = [r for r in rows if r["result"] == RESULT_CHECK]
    if bad:
        print()
        print("| code | 駅名 | 住所 | 判定 | 近い町名・ある丁目 | 備考 |")
        print("|--|--|--|--|--|--|")
        for r in bad[: args.limit]:
            print(f"| {r['code']} | {r['name']} | {r['address']} | {r['reason']} | {r['suggestions']} | {r['note']} |")
        if len(bad) > args.limit:
            print(f"... ほか {len(bad) - args.limit} 駅（--out で全件を CSV に書ける）")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
