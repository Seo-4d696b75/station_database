#!/usr/bin/env python3
"""station-address スキルで使う情報源のデータをダウンロードし、キャッシュを管理する。

データは .claude/skills/station-address/data/ に置く（git 管理外）。取得した版は data/manifest.json に記録する。

使い方:
    python3 -I fetch_data.py status                  # キャッシュの状態（取得日・版・古いかどうか）を表示する
    python3 -I fetch_data.py check-update            # 新しい版が出ているかを確かめる（データ本体はダウンロードしない）
    python3 -I fetch_data.py fetch ken_all abr_town  # 指定したデータをダウンロードする
    python3 -I fetch_data.py fetch --n03 43 22       # 行政区域を都道府県コードで指定してダウンロードする
    python3 -I fetch_data.py fetch --all             # 行政区域以外をすべてダウンロードする（行政区域は --n03 で指定）
    python3 -I fetch_data.py trailer --n03 11        # 修正コミットのメッセージに書く、使ったデータの版を出力する
    python3 -I fetch_data.py trailer abr_town --n03 11  # 使ったデータだけを指定する

HTTP の取得には curl を使う（環境によっては Python の urllib で証明書の検証に失敗するため）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import email.utils
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = SKILL_DIR / "data"
MANIFEST = DATA_DIR / "manifest.json"

# 行政区域（国土数値情報 N03）の年版。新しい年版が出たらここを更新する
N03_YEAR = 2026

# KEN_ALL・アドレス・ベース・レジストリを「古い」とみなす日数
STALE_DAYS = 90

SOURCES: dict[str, dict[str, object]] = {
    "ken_all": {
        "title": "日本郵便 郵便番号データ（KEN_ALL）",
        "url": "https://www.post.japanpost.jp/service/search/zipcode/download/utf/zip/utf_ken_all.zip",
        "extract": ["utf_ken_all.csv"],
    },
    "abr_town": {
        "title": "アドレス・ベース・レジストリ 町字マスター（全国）",
        "url": "https://data.address-br.digital.go.jp/mt_town/mt_town_all.csv.zip",
        "extract": ["mt_town_all.csv"],
    },
    "abr_city": {
        "title": "アドレス・ベース・レジストリ 市区町村マスター（全国）",
        "url": "https://data.address-br.digital.go.jp/mt_city/mt_city_all.csv.zip",
        "extract": ["mt_city_all.csv"],
    },
    "abr_post": {
        "title": "アドレス・ベース・レジストリ 町字・郵便番号変換表",
        "url": "https://www.arcgis.com/sharing/rest/content/items/1098a4f61dab4f52997839d04245132a/data",
        # 配信元（ArcGIS）は Last-Modified を返さないので、更新日は item の情報（JSON）から取る
        "item_info": "https://www.arcgis.com/sharing/rest/content/items/1098a4f61dab4f52997839d04245132a?f=json",
        "extract": ["abr_post_code.csv", "metadata.txt"],
    },
}


def n03_url(year: int, pref: str) -> str:
    return f"https://nlftp.mlit.go.jp/ksj/gml/data/N03/N03-{year}/N03-{year}0101_{pref}_GML.zip"


def n03_page_url(year: int) -> str:
    return f"https://nlftp.mlit.go.jp/ksj/gml/datalist/KsjTmplt-N03-{year}.html"


# ---------------------------------------------------------------- manifest

def load_manifest() -> dict:
    if MANIFEST.exists():
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    return {}


def save_manifest(m: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MANIFEST.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def today() -> str:
    return dt.date.today().isoformat()


# ---------------------------------------------------------------- HTTP（curl）

def head(url: str) -> dict[str, str]:
    """HEAD リクエストの最終レスポンスのヘッダ（小文字のキー）と status を返す。"""
    r = subprocess.run(
        ["curl", "-sIL", "--max-time", "60", "-A", "Mozilla/5.0", url],
        capture_output=True, text=True, check=False,
    )
    headers: dict[str, str] = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.upper().startswith("HTTP/"):
            headers = {"status": line.split()[1] if len(line.split()) > 1 else ""}
        elif ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers


def last_modified_date(headers: dict[str, str]) -> str | None:
    v = headers.get("last-modified")
    if not v:
        return None
    try:
        return email.utils.parsedate_to_datetime(v).date().isoformat()
    except (TypeError, ValueError):
        return None


def arcgis_modified_date(info_url: str) -> str | None:
    """ArcGIS の item の情報（JSON）から最終更新日を取る。"""
    r = subprocess.run(
        ["curl", "-sSfL", "--max-time", "60", info_url], capture_output=True, text=True, check=False,
    )
    try:
        ms = json.loads(r.stdout)["modified"]
        return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).date().isoformat()
    except (ValueError, KeyError, TypeError):
        return None


def remote_updated(src: dict[str, object]) -> tuple[str | None, str | None]:
    """取得元の (HTTP status, 更新日) を返す。"""
    headers = head(str(src["url"]))
    if "item_info" in src:
        return headers.get("status"), arcgis_modified_date(str(src["item_info"]))
    return headers.get("status"), last_modified_date(headers)


def download(url: str, dest: Path) -> None:
    r = subprocess.run(
        ["curl", "-sSfL", "--max-time", "1800", "-A", "Mozilla/5.0", "-o", str(dest), url],
        capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ダウンロードに失敗しました: {url}\n{r.stderr.strip()}")
    if not zipfile.is_zipfile(dest):
        raise RuntimeError(f"ZIP ではないファイルが返りました（取得元の URL が変わった可能性があります）: {url}")


def extract(zip_path: Path, names: list[str], out_dir: Path) -> list[Path]:
    """ZIP から指定した名前のファイルだけを out_dir 直下に取り出す（ZIP 内のディレクトリ構成は無視する）。"""
    out: list[Path] = []
    with zipfile.ZipFile(zip_path) as z:
        members = {Path(i.filename).name: i for i in z.infolist() if not i.is_dir()}
        for name in names:
            info = members.get(name)
            if info is None:
                raise RuntimeError(f"ZIP に {name} が見つかりません（中身が変わった可能性があります）: {sorted(members)}")
            dest = out_dir / name
            with z.open(info) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(dest)
    return out


# ---------------------------------------------------------------- fetch

def abr_post_version(metadata: Path) -> str | None:
    for line in metadata.read_text(encoding="utf-8").splitlines():
        if line.startswith("郵便番号データ更新日:"):
            return line.split(":", 1)[1].strip()
    return None


def fetch_source(key: str, manifest: dict) -> None:
    src = SOURCES[key]
    url = str(src["url"])
    out_dir = DATA_DIR / key
    print(f"[{key}] {src['title']}\n  {url}")
    _, version = remote_updated(src)
    with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
        tmp_dir = Path(tmp)
        zip_path = tmp_dir / "download.zip"
        download(url, zip_path)
        size = zip_path.stat().st_size
        files = extract(zip_path, list(src["extract"]), tmp_dir)  # type: ignore[arg-type]
        if key == "abr_post":
            version = abr_post_version(tmp_dir / "metadata.txt") or version
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True)
        for f in files:
            shutil.move(str(f), out_dir / f.name)
    manifest[key] = {
        "title": src["title"],
        "url": url,
        "downloaded": today(),
        "version": version,
        "zip_bytes": size,
        "files": list(src["extract"]),
    }
    save_manifest(manifest)
    print(f"  -> {out_dir}（版: {version}、ZIP {size / 1e6:.1f}MB）")


def fetch_n03(prefs: list[str], year: int, manifest: dict) -> None:
    out_dir = DATA_DIR / "n03" / str(year)
    out_dir.mkdir(parents=True, exist_ok=True)
    entry = manifest.get("n03", {})
    if entry.get("year") != year:
        entry = {"title": "国土数値情報 行政区域", "year": year, "prefectures": {}}
    for pref in prefs:
        url = n03_url(year, pref)
        print(f"[n03] {year} 年版 都道府県 {pref}\n  {url}")
        with tempfile.TemporaryDirectory(dir=DATA_DIR) as tmp:
            zip_path = Path(tmp) / "download.zip"
            download(url, zip_path)
            size = zip_path.stat().st_size
            name = f"N03-{year}0101_{pref}.geojson"
            (f,) = extract(zip_path, [name], Path(tmp))
            shutil.move(str(f), out_dir / name)
        entry["prefectures"][pref] = {"downloaded": today(), "zip_bytes": size}
        manifest["n03"] = entry
        save_manifest(manifest)
        print(f"  -> {out_dir / name}（ZIP {size / 1e6:.1f}MB）")
    # 年版を切り替えたら古い年版のディレクトリを消す
    for d in (DATA_DIR / "n03").iterdir():
        if d.is_dir() and d.name != str(year):
            shutil.rmtree(d)


# ---------------------------------------------------------------- status / check-update

def age_days(date: str | None) -> int | None:
    if not date:
        return None
    try:
        return (dt.date.today() - dt.date.fromisoformat(date)).days
    except ValueError:
        return None


def cmd_status(manifest: dict) -> int:
    print(f"データの置き場所: {DATA_DIR}")
    stale = False
    for key, src in SOURCES.items():
        e = manifest.get(key)
        if not e or not (DATA_DIR / key).exists():
            print(f"- {key}: 未取得（{src['title']}）")
            stale = True
            continue
        a = age_days(e.get("version")) or age_days(e.get("downloaded"))
        mark = "古い" if a is not None and a > STALE_DAYS else "OK"
        stale |= mark != "OK"
        print(f"- {key}: 版 {e.get('version')}（取得 {e.get('downloaded')}、{a} 日前）[{mark}]")
    n = manifest.get("n03")
    if not n:
        print("- n03: 未取得（必要な都道府県を --n03 で指定してダウンロードする）")
    else:
        prefs = ", ".join(sorted(n.get("prefectures", {})))
        mark = "OK" if n.get("year") == N03_YEAR else f"古い（スクリプトの年版は {N03_YEAR}）"
        stale |= mark != "OK"
        print(f"- n03: {n.get('year')} 年版、都道府県 [{prefs}] [{mark}]")
    if stale:
        print("\n未取得または古いデータがあります。更新する場合はユーザーの許可を得てから fetch を実行してください。")
    return 0


def cmd_check_update(manifest: dict) -> int:
    print("新しい版が出ているかを確認します（更新日だけを問い合わせ、データ本体はダウンロードしません）")
    for key, src in SOURCES.items():
        status, remote = remote_updated(src)
        local = (manifest.get(key) or {}).get("downloaded")
        if status != "200":
            state = f"取得元にアクセスできません（HTTP {status}）"
        elif not local:
            state = "未取得"
        elif not remote:
            state = "取得元の更新日が分かりません"
        elif remote > local:
            state = "新しい版があります"
        else:
            state = "最新"
        print(f"- {key}: 取得元の更新日 {remote} / 手元の取得日 {local} → {state}")
    nxt = N03_YEAR + 1
    status = head(n03_page_url(nxt)).get("status")
    if status == "200":
        print(f"- n03: {nxt} 年版のページがあります。scripts/fetch_data.py の N03_YEAR の更新を検討してください")
    else:
        print(f"- n03: {nxt} 年版はまだありません（{N03_YEAR} 年版が最新）")
    return 0


TRAILER_KEY = "Address-Source"


def cmd_trailer(manifest: dict, keys: list[str], prefs: list[str]) -> int:
    """住所・郵便番号を修正するコミットのメッセージに書く trailer（使ったデータの版）を出力する。"""
    lines: list[str] = []
    errors: list[str] = []
    if prefs:
        n = manifest.get("n03")
        have = set((n or {}).get("prefectures", {}))
        lack = [p for p in prefs if p not in have]
        if not n or lack:
            errors.append(f"行政区域の都道府県 {lack or prefs} が未取得です")
        else:
            lines.append(f"{TRAILER_KEY}: {n['title']} {n['year']} 年版（都道府県 {', '.join(prefs)}）")
    for k in keys:
        e = manifest.get(k)
        if not e:
            errors.append(f"{k} が未取得です")
            continue
        lines.append(f"{TRAILER_KEY}: {e['title']} {e.get('version')}（取得 {e.get('downloaded')}）")
    if errors:
        for msg in errors:
            print(f"エラー: {msg}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="キャッシュの状態を表示する")
    sub.add_parser("check-update", help="新しい版が出ているかを確かめる（データ本体はダウンロードしない）")
    f = sub.add_parser("fetch", help="データをダウンロードする")
    f.add_argument("keys", nargs="*", metavar="KEY", help=f"ダウンロードするデータ（{', '.join(SOURCES)}）")
    f.add_argument("--all", action="store_true", help="行政区域以外をすべてダウンロードする")
    f.add_argument("--n03", nargs="+", metavar="PREF", help="行政区域をダウンロードする都道府県コード（01〜47）")
    t = sub.add_parser("trailer", help="修正コミットのメッセージに書く、使ったデータの版（trailer）を出力する")
    t.add_argument("keys", nargs="*", metavar="KEY",
                   help=f"使ったデータ（{', '.join(SOURCES)}）。省略すると 4 つすべて")
    t.add_argument("--n03", nargs="+", metavar="PREF", help="使った行政区域の都道府県コード（01〜47）")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest()
    if args.cmd == "status":
        return cmd_status(manifest)
    if args.cmd == "check-update":
        return cmd_check_update(manifest)

    unknown = [k for k in args.keys if k not in SOURCES]
    if unknown:
        ap.error(f"不明なデータです: {unknown}（指定できるのは {', '.join(SOURCES)}）")
    prefs = [p.zfill(2) for p in (args.n03 or [])]
    bad = [p for p in prefs if not (p.isdigit() and 1 <= int(p) <= 47)]
    if bad:
        ap.error(f"都道府県コードが不正です: {bad}")
    if args.cmd == "trailer":
        return cmd_trailer(manifest, list(dict.fromkeys(args.keys)) or list(SOURCES), prefs)

    keys = list(SOURCES) if args.all else list(dict.fromkeys(args.keys))
    if not keys and not prefs:
        ap.error("ダウンロードするデータを指定してください（例: fetch ken_all / fetch --all / fetch --n03 43）")
    try:
        for k in keys:
            fetch_source(k, manifest)
        if prefs:
            fetch_n03(prefs, N03_YEAR, manifest)
    except RuntimeError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
