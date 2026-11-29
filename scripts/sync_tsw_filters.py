"""
Fetch Median XL filter list from tsw.vn.cz and save each filter API payload to public/tsw_filters/.
Run locally: python scripts/sync_tsw_filters.py
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://tsw.vn.cz/filters/"
LIST_URL = f"{BASE}?mode=show"
API_TMPL = f"{BASE}?mode=api&id={{id}}"
OUT_DIR = Path(__file__).resolve().parent.parent / "public" / "tsw_filters"
FILTERS_SUB = "filters"

ID_RE = re.compile(r"mode=view&id=(\d+)", re.IGNORECASE)
USER_AGENT = "medianxl-db-filter-sync/1.0"
SSL_CTX = ssl.create_default_context()
FETCH_TIMEOUT_S = 20.0
FETCH_ATTEMPTS = 2
MAX_WORKERS = 6


def fetch(url: str, timeout: float = FETCH_TIMEOUT_S, attempts: int = FETCH_ATTEMPTS) -> bytes:
    last_err: BaseException | None = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code < 500 or i + 1 >= attempts:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            if i + 1 >= attempts:
                raise
        time.sleep(0.5)
    assert last_err is not None
    raise last_err


def script_json(html: str, element_id: str) -> object | None:
    """Return the JSON held by <script type="application/json" id="...">, if present."""

    class ElementJSONParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.found = False
            self._capturing = False
            self._chunks: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if self.found or tag != "script":
                return
            if dict(attrs).get("id") == element_id:
                self.found = True
                self._capturing = True

        def handle_endtag(self, tag: str) -> None:
            if tag == "script":
                self._capturing = False

        def handle_data(self, data: str) -> None:
            if self._capturing:
                self._chunks.append(data)

        def text(self) -> str:
            return "".join(self._chunks)

    parser = ElementJSONParser()
    parser.feed(html)
    if not parser.found:
        return None
    raw = parser.text().strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"#{element_id} does not hold valid JSON: {e}") from e


def row_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_listing_meta(html: str) -> dict[int, dict[str, str]]:
    """
    Parse the listing page's embedded filters payload (#fxData): filter id -> title, author, last_update.

    The Filter Exchange renders its table client-side from that JSON (filters.js / rank-table.js), so
    the listing markup has no rows to scrape. Positional rows are named by the payload's "fields"
    list, which keeps the mapping stable when columns are added or reordered.
    """
    payload = script_json(html, "fxData")
    if not isinstance(payload, dict):
        return {}
    fields = payload.get("fields")
    rows = payload.get("rows")
    if not isinstance(fields, list) or not isinstance(rows, list):
        return {}

    by_id: dict[int, dict[str, str]] = {}
    for raw in rows:
        if not isinstance(raw, list):
            continue
        row = dict(zip(fields, raw))
        try:
            fid = int(row["id"])
        except (KeyError, TypeError, ValueError):
            continue
        meta = {
            "title": row_text(row.get("title")),
            "author": row_text(row.get("user")),
        }
        day = row.get("day")
        if isinstance(day, str) and day.strip():
            meta["last_update"] = day.strip()
        else:
            updated = row.get("updated")
            if isinstance(updated, (int, float)):
                meta["last_update"] = datetime.fromtimestamp(updated, timezone.utc).date().isoformat()
        by_id[fid] = meta
    return by_id


def load_previous_manifest(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def previous_by_id(manifest: dict) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for entry in manifest.get("filters") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), int):
            out[entry["id"]] = entry
    return out


def apply_listing_meta(rec: dict, lm: dict[str, str] | None) -> None:
    if not lm:
        return
    rec["title"] = lm["title"]
    rec["author"] = lm["author"]
    if lm.get("last_update"):
        rec["last_update"] = lm["last_update"]


def should_refetch(
    fid: int,
    lm: dict[str, str] | None,
    prev: dict | None,
    filters_dir: Path,
    today: str,
) -> bool:
    if not prev or not prev.get("ok"):
        return True
    if not (filters_dir / f"{fid}.json").is_file():
        return True
    last_update = (lm or {}).get("last_update") or ""
    if not last_update:
        return True
    if last_update != (prev.get("last_update") or ""):
        return True
    # Listing date has day resolution; re-check filters updated today.
    return last_update == today


def save_filter_payload(out_path: Path, data: object) -> None:
    if isinstance(data, (dict, list)):
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    else:
        text = json.dumps(data, ensure_ascii=False) + "\n"
    if out_path.is_file() and out_path.read_text(encoding="utf-8") == text:
        return
    out_path.write_text(text, encoding="utf-8")


def fetch_one(fid: int) -> tuple[int, bytes]:
    return fid, fetch(API_TMPL.format(id=fid))


def record_from_body(fid: int, body: bytes, lm: dict[str, str] | None) -> dict:
    rec: dict = {"id": fid, "url": API_TMPL.format(id=fid)}
    apply_listing_meta(rec, lm)
    rec["bytes"] = len(body)
    try:
        data = json.loads(body.decode("utf-8"))
    except json.JSONDecodeError:
        data = {"_raw_text": body.decode("utf-8", errors="replace")}
        rec["format"] = "text"
    else:
        rec["format"] = "json"
    if isinstance(data, dict) and isinstance(data.get("name"), str):
        rec["name"] = data["name"]
    save_filter_payload(OUT_DIR / FILTERS_SUB / f"{fid}.json", data)
    rec["ok"] = True
    return rec


def reused_record(fid: int, prev: dict, lm: dict[str, str] | None) -> dict:
    rec = dict(prev)
    rec["id"] = fid
    rec["url"] = API_TMPL.format(id=fid)
    apply_listing_meta(rec, lm)
    rec["ok"] = True
    rec.pop("error", None)
    return rec


def failed_record(fid: int, lm: dict[str, str] | None, error: BaseException) -> dict:
    rec: dict = {"id": fid, "url": API_TMPL.format(id=fid), "ok": False, "error": str(error)}
    apply_listing_meta(rec, lm)
    return rec


def write_json(path: Path, data: object) -> bool:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def main() -> None:
    raw = fetch(LIST_URL)
    text = raw.decode("utf-8", errors="replace")
    listing_meta = parse_listing_meta(text)
    ids = sorted(listing_meta)
    if not ids:
        # Older layouts also linked every filter with ?mode=view&id= in the table markup.
        ids = sorted({int(m.group(1)) for m in ID_RE.finditer(text)})
    if not ids:
        raise SystemExit(
            "No filters found on the listing page: #fxData is missing, null or empty and there "
            "are no ?mode=view&id= links; the page layout may have changed."
        )

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    filters_dir = OUT_DIR / FILTERS_SUB
    filters_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = OUT_DIR / "manifest.json"
    prev_manifest = load_previous_manifest(manifest_path)
    prev_map = previous_by_id(prev_manifest)
    today = datetime.now(timezone.utc).date().isoformat()
    synced_at = datetime.now(timezone.utc).isoformat()

    to_fetch: list[int] = []
    entries_by_id: dict[int, dict] = {}
    reused = 0
    for fid in ids:
        lm = listing_meta.get(fid)
        prev = prev_map.get(fid)
        if should_refetch(fid, lm, prev, filters_dir, today):
            to_fetch.append(fid)
        else:
            entries_by_id[fid] = reused_record(fid, prev, lm)
            reused += 1

    workers = max(1, min(MAX_WORKERS, len(to_fetch)))
    if to_fetch:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_one, fid): fid for fid in to_fetch}
            for fut in as_completed(futures):
                fid = futures[fut]
                lm = listing_meta.get(fid)
                try:
                    _, body = fut.result()
                    entries_by_id[fid] = record_from_body(fid, body, lm)
                except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as e:
                    entries_by_id[fid] = failed_record(fid, lm, e)

    listed = set(ids)
    removed = 0
    for path in filters_dir.glob("*.json"):
        if path.stem.isdigit() and int(path.stem) not in listed:
            path.unlink()
            removed += 1

    entries = [entries_by_id[fid] for fid in ids]
    manifest = {
        "source": "https://tsw.vn.cz/filters/",
        "listing_url": LIST_URL,
        "synced_at": synced_at,
        "filter_count_listed": len(ids),
        "filter_count_saved": sum(1 for e in entries if e.get("ok")),
        "filters": entries,
    }

    previous_filters = prev_manifest.get("filters") if isinstance(prev_manifest.get("filters"), list) else None
    payload_changed = previous_filters != entries or removed > 0
    wrote_manifest = False
    if payload_changed:
        wrote_manifest = write_json(manifest_path, manifest)
    elif not manifest_path.is_file():
        wrote_manifest = write_json(manifest_path, manifest)

    ok = manifest["filter_count_saved"]
    print(
        f"Listed {len(ids)} ids; fetched {len(to_fetch)}; reused {reused}; "
        f"removed {removed}; saved {ok}; manifest_updated={wrote_manifest}"
    )
    if ok < len(ids):
        bad = [e["id"] for e in entries if not e.get("ok")]
        print(f"Failed ids: {bad}")


if __name__ == "__main__":
    main()
