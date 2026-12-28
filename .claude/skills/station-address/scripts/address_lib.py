"""station-address スキルの確認スクリプトの共通処理。

references/matching-rules.md の照合ルール（文字の正規化・住所の分解）を実装する。
照合のときだけ使い、正規化した文字列をデータに書き込まない。
"""

from __future__ import annotations

import csv
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = SKILL_DIR / "data"
REPO_DIR = SKILL_DIR.parent.parent.parent
STATION_CSV = REPO_DIR / "src" / "station.csv"
PREFECTURE_CSV = REPO_DIR / "src" / "prefecture.csv"


# ---------------------------------------------------------------- 1. 文字の正規化

_HYPHENS = "−‐‑–—"  # − ‐ ‑ – —
_KE = "ヶヵ"  # ｹ（半角）は NFKC で ケ になる
_NO = "の之"
_VARIANTS = {"髙": "高", "﨑": "崎", "𠮷": "吉", "澤": "沢", "靱": "靭", "鷆": "鷏"}
_KANJI_DIGITS = {"〇": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_KANJI_UNITS = {"十": 10, "百": 100, "千": 1000}
_KANJI_NUM_BEFORE = re.compile(r"([〇一二三四五六七八九十百千]+)(?=丁目|条|線|号|地割)")


def kanji_to_int(s: str) -> int | None:
    """漢数字の並び（例: 十二、二十四、百五）を整数にする。読めなければ None。"""
    if any(ch not in _KANJI_DIGITS and ch not in _KANJI_UNITS for ch in s):
        return None
    if not any(ch in _KANJI_UNITS for ch in s):
        # 位取りの書き方（例: 二〇 → 20）
        return int("".join(str(_KANJI_DIGITS[ch]) for ch in s))
    total, cur = 0, 0
    for ch in s:
        if ch in _KANJI_DIGITS:
            cur = _KANJI_DIGITS[ch]
        else:
            total += (cur or 1) * _KANJI_UNITS[ch]
            cur = 0
    return total + cur


def normalize(s: str) -> str:
    """照合用の正規化（matching-rules.md の 1）。"""
    s = unicodedata.normalize("NFKC", s)
    for h in _HYPHENS:
        s = s.replace(h, "-")
    s = re.sub(r"(?<=\d)ー(?=\d)", "-", s)
    s = re.sub(r"\s+", "", s)
    for k in _KE:
        s = s.replace(k, "ケ")
    for n in _NO:
        s = s.replace(n, "ノ")
    for a, b in _VARIANTS.items():
        s = s.replace(a, b)

    def _num(m: re.Match[str]) -> str:
        v = kanji_to_int(m.group(1))
        return str(v) if v is not None else m.group(1)

    return _KANJI_NUM_BEFORE.sub(_num, s)


# ---------------------------------------------------------------- データの読み込み

def load_prefectures() -> dict[int, str]:
    """都道府県コード → 都道府県名。"""
    out: dict[int, str] = {}
    for line in PREFECTURE_CSV.read_text(encoding="utf-8").splitlines():
        code, name = line.split(",")[:2]
        out[int(code)] = name
    return out


def load_stations(path: Path = STATION_CSV) -> list[dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@dataclass
class City:
    """市区町村マスターの 1 行（政令市は市の行と区の行がある）。"""
    lg_code: str
    pref: str
    county: str
    city: str
    ward: str

    @property
    def full_name(self) -> str:
        """郡を除いた市区町村名（政令市の区は {市}{区}）。"""
        return self.city + self.ward

    @property
    def is_designated_city_base(self) -> bool:
        """政令市の「市の行」か（区の行がある市の、区を持たない行）。外から設定する。"""
        return self._base

    _base: bool = field(default=False, repr=False)


def load_cities() -> dict[str, list[City]]:
    """都道府県名 → 市区町村マスターの行の一覧。"""
    path = DATA_DIR / "abr_city" / "mt_city_all.csv"
    if not path.exists():
        raise FileNotFoundError(f"市区町村マスターがありません: {path}（fetch_data.py fetch abr_city で取得する）")
    by_pref: dict[str, list[City]] = {}
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("ablt_date"):
                continue
            by_pref.setdefault(r["pref"], []).append(City(r["lg_code"], r["pref"], r["county"], r["city"], r["ward"]))
    for cities in by_pref.values():
        with_ward = {c.city for c in cities if c.ward}
        for c in cities:
            c._base = not c.ward and c.city in with_ward
    return by_pref


# ---------------------------------------------------------------- 2. 住所の分解（都道府県〜市区町村）

@dataclass
class ParsedCity:
    status: str  # ok / ward_missing / ward_unknown / pref_mismatch / city_not_found
    pref: str | None = None  # 住所の先頭にあった都道府県名（無ければ None）
    city: City | None = None  # 一致した市区町村マスターの行
    rest: str = ""  # 市区町村より後ろ（正規化済み）
    note: str = ""


def parse_city(address: str, pref_name: str, cities: list[City], all_pref_names: list[str]) -> ParsedCity:
    """住所の先頭から都道府県・郡・市区町村（政令市は区まで）を分解する（matching-rules.md の 2.1〜2.2）。"""
    a = normalize(address)
    p = normalize(pref_name)
    found_pref = None
    if a.startswith(p):
        a = a[len(p):]
        found_pref = pref_name
    else:
        for other in all_pref_names:
            if other != pref_name and a.startswith(normalize(other)):
                return ParsedCity("pref_mismatch", pref=other, note=f"住所の都道府県（{other}）が駅の都道府県（{pref_name}）と違う")

    best: tuple[int, City] | None = None
    for c in cities:
        names = [c.full_name]
        if c.county:
            names.append(c.county + c.full_name)
        for n in names:
            n = normalize(n)
            if a.startswith(n) and (best is None or len(n) > best[0]):
                best = (len(n), c)
    if best is None:
        return ParsedCity("city_not_found", pref=found_pref, rest=a, note="住所の市区町村名が市区町村マスターに無い（旧市区町村名の可能性）")

    length, city = best
    rest = a[length:]
    if city.is_designated_city_base:
        m = re.match(r"^([^市区町村0-9\-]{1,4}区)", rest)
        if m:
            return ParsedCity("ward_unknown", pref=found_pref, city=city, rest=rest[len(m.group(1)):],
                              note=f"区名（{m.group(1)}）が市区町村マスターに無い（旧区名の可能性）")
        return ParsedCity("ward_missing", pref=found_pref, city=city, rest=rest, note="政令市の区名が無い")
    return ParsedCity("ok", pref=found_pref, city=city, rest=rest)


# ---------------------------------------------------------------- 2. 住所の分解（大字・町、丁目）

def strip_aza(s: str) -> str:
    """先頭の「大字」「字」を取り除く（正規化済みの文字列に使う）。"""
    if s.startswith("大字"):
        return s[2:]
    if s.startswith("字"):
        return s[1:]
    return s


@dataclass
class TownIndex:
    """1 つの市区町村（政令市は区）の町字の一覧（照合用に正規化した名前で引く）。"""
    oaza: dict[str, str] = field(default_factory=dict)  # 正規化した大字・町名（大字/字を除く）→ 町字マスターの表記
    chome: dict[str, set[str]] = field(default_factory=dict)  # 正規化した大字・町名 → 正規化した丁目の集合
    koaza: set[str] = field(default_factory=set)  # oaza のうち、大字の列が空の小字から加えたもの（正規化した名前）


def load_towns(lg_codes: set[str]) -> dict[str, TownIndex]:
    """町字マスターから、指定した市区町村（6 桁の団体コード）の町字の一覧を読み込む。"""
    path = DATA_DIR / "abr_town" / "mt_town_all.csv"
    if not path.exists():
        raise FileNotFoundError(f"町字マスターがありません: {path}（fetch_data.py fetch abr_town で取得する）")
    out: dict[str, TownIndex] = {c: TownIndex() for c in lg_codes}
    koaza_only: dict[str, dict[str, str]] = {}  # 大字の列が空で小字だけの行（市区町村 → 正規化した小字名 → 表記）
    oaza_names: dict[str, set[str]] = {}  # 市区町村 → 大字の列の値（数を比べるため）
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            idx = out.get(r["lg_code"])
            if idx is None or r.get("ablt_date"):
                continue
            if not r["oaza_cho"]:
                if r["koaza"]:
                    koaza_only.setdefault(r["lg_code"], {}).setdefault(strip_aza(normalize(r["koaza"])), r["koaza"])
                continue
            key = strip_aza(normalize(r["oaza_cho"]))
            oaza_names.setdefault(r["lg_code"], set()).add(r["oaza_cho"])
            idx.oaza.setdefault(key, r["oaza_cho"])
            if r["chome"]:
                idx.chome.setdefault(key, set()).add(normalize(r["chome"]))
            # 大字名に小字が付いたまま登録されているもの（例: 下原田町字堀）は、小字を外した名前も候補にする
            pos = key.find("字", 1)
            if pos > 0:
                idx.oaza.setdefault(key[:pos], key[:pos])
            # 大字が甲・乙・丙・丁などで分かれているもの（例: 大字一勝地甲）は、それを外した名前も候補にする
            if len(key) > 1 and key[-1] in _SUBDIVISIONS:
                idx.oaza.setdefault(key[:-1], key[:-1])
    # 大字の列が空の小字が大字より多い市区町村（例: 大字の無い球磨郡湯前町、大字が「字三厩」だけの東津軽郡外ヶ浜町）は、
    # 町字マスターで町の大半が小字の列に登録されているので、小字を大字・町と同じに扱う。
    # 大字の多い市区町村では扱わない（例: 西宮市の「字安井」。旧町名などの誤りを見逃さないため）
    for code, names in koaza_only.items():
        idx = out[code]
        if len(names) > len(oaza_names.get(code, set())):
            for key, raw in names.items():
                if key not in idx.oaza:
                    idx.oaza[key] = raw
                    idx.koaza.add(key)
    return out


_SUBDIVISIONS = "甲乙丙丁戊己庚辛壬癸"


@dataclass
class ParsedTown:
    status: str  # ok / city_only / town_not_found / chome_not_found
    oaza: str = ""  # 一致した大字・町（正規化済み、大字/字を除く）
    oaza_raw: str = ""  # 町字マスターの表記
    chome: str = ""  # 住所の丁目（正規化済み。例: 2丁目）。書かれていなければ空
    rest: str = ""  # 大字・町（丁目）より後ろ（小字・番地など。照合しない）
    note: str = ""


_CHOME = re.compile(r"^(\d+丁目)")


def parse_town(rest: str, towns: TownIndex, kyoto: bool = False) -> ParsedTown:
    """市区町村より後ろ（parse_city の rest）から大字・町と丁目を分解する（matching-rules.md の 2.3〜2.4）。"""
    s = strip_aza(rest)
    if not s:
        return ParsedTown("city_only", note="住所が市区町村までしかない")
    best: tuple[int, int, str] | None = None  # (長さ, 位置, 名前)
    for name in towns.oaza:
        if not name:
            continue
        if kyoto:
            pos = s.find(name)
            if pos >= 0 and (best is None or len(name) > best[0]):
                best = (len(name), pos, name)
        elif s.startswith(name) and (best is None or len(name) > best[0]):
            best = (len(name), 0, name)
    if best is None:
        return ParsedTown("town_not_found", rest=s, note="住所の町名が町字マスターに無い")
    length, pos, name = best
    after = s[pos + length:]
    if after.startswith("町"):
        # 例: 住所「北安江町」が町字マスターの「北安江」と途中までしか一致していない
        return ParsedTown("town_not_found", rest=s,
                          note=f"住所の町名（{name}町）が町字マスターに無い（「{towns.oaza[name]}」と途中まで一致）")
    m = _CHOME.match(after)
    if not m:
        note = "町字マスターの小字の列（大字の列が空）で一致" if name in towns.koaza else ""
        return ParsedTown("ok", oaza=name, oaza_raw=towns.oaza[name], rest=after, note=note)
    chome = m.group(1)
    status = "ok" if chome in towns.chome.get(name, set()) else "chome_not_found"
    note = "" if status == "ok" else f"町字マスターに「{towns.oaza[name]}{chome}」が無い"
    return ParsedTown(status, oaza=name, oaza_raw=towns.oaza[name], chome=chome, rest=after[len(chome):], note=note)


def _town_token(s: str) -> str:
    """住所の町名らしき部分（数字・ハイフンの手前まで。末尾の「地先」は除く）。"""
    m = re.match(r"^[^\d\-]+", s)
    token = m.group(0) if m else ""
    return token[:-2] if token.endswith("地先") else token


HINT_PREFIX = ""
HINT_PARTIAL = "町名の先頭が一致"
HINT_CONTAIN = "町名の一部が一致"
HINT_NO_CHO = "「町」を除いて一致"


def keep_best_hints(hints: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(表示用の名前, 注記) の一覧から、丸ごと一致（注記なし）があればそれだけを残す。無ければすべて残す。"""
    exact = [h for h in hints if h[1] == HINT_PREFIX]
    return exact if exact else hints


def find_town_hint(rest: str, towns: TownIndex, kyoto: bool = False,
                   own_len: int = 0) -> tuple[ParsedTown, str] | None:
    """直す先の手がかりを探すために、住所の町名に当たる町を探す（手順 4・5 の手がかり用。判定には使わない）。

    次の順に探し、見つかれば (分解結果, 注記) を返す。注記は丸ごと一致なら空。
    1. 先頭一致: 住所の町名の部分（数字・ハイフンの手前まで）と丸ごと一致するか、続きが「字」なら丸ごと一致とする。
       own_len（住所の市区町村で一致した町名の長さ）以上の長さでも丸ごと一致とする。
       それ以外の先頭一致（例: 住所「下伊福上町」に対する「下」）は「町名の先頭が一致」とする
    2. 住所の中に含まれる町名（2 文字以上）。旧町名が左に付く住所に対応するため、長いもの・後ろにあるものを優先する
       （例: 灘崎町彦崎 → 彦崎、龍田町大字弓削平ノ上 → 弓削）
    3. 住所の町名から末尾の「町」を除くと一致する町名（例: 押野町 → 押野）

    呼び出す側は、複数の市区町村で探した結果に keep_best_hints をかけ、丸ごと一致があればそれだけを出す。
    """
    s = strip_aza(rest)
    if not s:
        return None
    token = _town_token(s)
    partial: ParsedTown | None = None
    t = parse_town(s, towns, kyoto=kyoto)
    if t.status in ("ok", "chome_not_found"):
        whole = t.oaza == token or token[len(t.oaza):].startswith("字")
        if whole or (own_len and len(t.oaza) >= own_len):
            return t, HINT_PREFIX
        if len(t.oaza) >= 2:  # 1 文字の町名（例: 町、下）の先頭一致は手がかりにしない
            partial = t
    # 2. 住所の中に含まれる町名
    best: tuple[int, int, str] | None = None
    for name in towns.oaza:
        if len(name) < 2:
            continue
        pos = s.find(name, 1)
        while pos > 0:
            if not s[pos + len(name):].startswith("町") and (best is None or (len(name), pos) > best[:2]):
                best = (len(name), pos, name)
            pos = s.find(name, pos + 1)
    if best is not None:
        t = parse_town(s[best[1]:], towns)
        if t.oaza:
            return t, HINT_CONTAIN
    # 3. 末尾の「町」を除くと一致する町名
    if token.endswith("町") and token[:-1] in towns.oaza:
        name = token[:-1]
        return ParsedTown("ok", oaza=name, oaza_raw=towns.oaza[name], rest=s[len(token):]), HINT_NO_CHO
    if partial is not None:
        return partial, HINT_PARTIAL
    return None


# ---------------------------------------------------------------- 郵便番号（KEN_ALL・町字・郵便番号変換表）

def load_ken_all() -> dict[str, set[str]]:
    """郵便番号（7 桁）→ 市区町村名（KEN_ALL の表記。郡・政令市の区を含む）の集合。町域名は使わない。"""
    path = DATA_DIR / "ken_all" / "utf_ken_all.csv"
    if not path.exists():
        raise FileNotFoundError(f"KEN_ALL がありません: {path}（fetch_data.py fetch ken_all で取得する）")
    out: dict[str, set[str]] = {}
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
            out.setdefault(row[2], set()).add(row[7])
    return out


def load_post_codes(lg_codes: set[str]) -> dict[tuple[str, str, str], set[str]]:
    """町字・郵便番号変換表から (団体コード, 正規化した大字・町名, 正規化した丁目) → 郵便番号の集合 を読み込む。

    丁目を問わず引けるよう、丁目を空にしたキーにも同じ郵便番号を入れる。
    """
    path = DATA_DIR / "abr_post" / "abr_post_code.csv"
    if not path.exists():
        raise FileNotFoundError(f"町字・郵便番号変換表がありません: {path}（fetch_data.py fetch abr_post で取得する）")
    out: dict[tuple[str, str, str], set[str]] = {}
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r["lg_code"] not in lg_codes or r.get("dlt_date") or not r["oaza_cho"]:
                continue
            oaza = strip_aza(normalize(r["oaza_cho"]))
            chome = normalize(r["chome"]) if r["chome"] else ""
            out.setdefault((r["lg_code"], oaza, chome), set()).add(r["post_code"])
            if chome:
                out.setdefault((r["lg_code"], oaza, ""), set()).add(r["post_code"])
    return out


# ---------------------------------------------------------------- 行政区域（国土数値情報 N03）

Ring = list[tuple[float, float]]


@dataclass
class Area:
    """行政区域の 1 つのポリゴン（外周と穴）。"""
    lg_code5: str
    county: str
    city: str
    ward: str
    outer: Ring
    holes: list[Ring]
    bbox: tuple[float, float, float, float]  # min_lng, min_lat, max_lng, max_lat

    @property
    def full_name(self) -> str:
        return self.city + self.ward


def _ring(coords: list[list[float]]) -> Ring:
    return [(float(x), float(y)) for x, y, *_ in coords]


def load_areas(pref_code: int, year: int) -> list[Area]:
    path = DATA_DIR / "n03" / str(year) / f"N03-{year}0101_{pref_code:02d}.geojson"
    if not path.exists():
        raise FileNotFoundError(
            f"行政区域のデータがありません: {path}（fetch_data.py fetch --n03 {pref_code:02d} で取得する）")
    d = json.loads(path.read_text(encoding="utf-8"))
    areas: list[Area] = []
    for f in d["features"]:
        pr = f["properties"]
        g = f["geometry"]
        if g is None:
            continue
        polys = g["coordinates"] if g["type"] == "MultiPolygon" else [g["coordinates"]]
        for poly in polys:
            outer = _ring(poly[0])
            xs = [x for x, _ in outer]
            ys = [y for _, y in outer]
            areas.append(Area(pr.get("N03_007") or "", pr.get("N03_003") or "", pr.get("N03_004") or "",
                              pr.get("N03_005") or "", outer, [_ring(h) for h in poly[1:]],
                              (min(xs), min(ys), max(xs), max(ys))))
    return areas


def _in_ring(x: float, y: float, ring: Ring) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def distance_to_area(lng: float, lat: float, areas: list[Area], name: str,
                     radii_m: tuple[int, ...] = (25, 50, 100, 200, 400)) -> int | None:
    """座標の周りを 16 方向に探し、市区町村名（{市}{区}、正規化済みで比べる）が name のポリゴンに入る最小の半径（m）を返す。

    radii_m の範囲で見つからなければ None。境界までのおおよその距離の目安に使う。
    """
    import math
    target = normalize(name)
    cand = [a for a in areas if normalize(a.full_name) == target]
    if not cand:
        return None
    dlat = 1 / 111_000
    dlng = 1 / (111_000 * math.cos(math.radians(lat)))
    for r in radii_m:
        for k in range(16):
            t = 2 * math.pi * k / 16
            if locate(lng + r * math.cos(t) * dlng, lat + r * math.sin(t) * dlat, cand):
                return r
    return None


def locate(lng: float, lat: float, areas: list[Area]) -> Area | None:
    """座標が入る行政区域のポリゴンを返す。どれにも入らなければ None。"""
    for a in areas:
        x0, y0, x1, y1 = a.bbox
        if not (x0 <= lng <= x1 and y0 <= lat <= y1):
            continue
        if _in_ring(lng, lat, a.outer) and not any(_in_ring(lng, lat, h) for h in a.holes):
            return a
    return None
