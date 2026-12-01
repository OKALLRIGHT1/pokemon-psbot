"""Official Pokemon Showdown high-ELO replay fetcher.

Uses Showdown's public replay search API:
  https://replay.pokemonshowdown.com/search.json?format=gen9nationaldex&sort=rating&page=N
and downloads full replay JSONs into ``pokemon_ai_engine/data/replays/``.
Resumable, politely rate-limited, and filters by minimum ELO rating.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPLAY_DIR = ENGINE_ROOT / "data" / "replays"

SEARCH_URL = "https://replay.pokemonshowdown.com/search.json"
DETAIL_URL = "https://replay.pokemonshowdown.com/{battle_id}.json"


def _http_get_json(url: str, timeout: float = 12.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; PokemonAIEngine/0.2)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def collect_replay_ids(
    *,
    formats: List[str],
    min_rating: int = 1450,
    target_count: int = 400,
    max_pages_per_format: int = 35,
) -> List[Dict[str, Any]]:
    """Collect unique high-ELO replay metadata entries sorted by rating (plus recent high-rated)."""
    seen: set = set()
    collected: List[Dict[str, Any]] = []

    for fmt in formats:
        # Pass 1: sort=rating (pulls 1990 -> 1500+ top ladder games!)
        for page in range(1, max_pages_per_format + 1):
            if len(collected) >= target_count:
                break
            url = f"{SEARCH_URL}?format={fmt}&sort=rating&page={page}"
            try:
                rows = _http_get_json(url)
            except Exception as exc:
                print(f"[fetcher] search error ({fmt} p{page}): {exc}")
                break
            if not isinstance(rows, list) or not rows:
                break
            page_max_rating = 0
            added_this_page = 0
            for row in rows:
                rid = str(row.get("id") or "").strip()
                rating = int(row.get("rating") or 0)
                if rating > page_max_rating:
                    page_max_rating = rating
                if not rid or rid in seen or rating < min_rating:
                    continue
                seen.add(rid)
                collected.append(
                    {
                        "id": rid,
                        "format": fmt,
                        "rating": rating,
                        "players": row.get("players") or [],
                        "uploadtime": row.get("uploadtime") or 0,
                    }
                )
                added_this_page += 1
                if len(collected) >= target_count:
                    break
            print(
                f"[fetcher] {fmt} sort=rating page={page}: +{added_this_page} "
                f"(total={len(collected)}, page_max_elo={page_max_rating})"
            )
            if page_max_rating < min_rating:
                break
            time.sleep(0.25)

    return collected


def download_one_replay(
    entry: Dict[str, Any],
    save_dir: Path,
) -> Optional[Path]:
    rid = entry["id"]
    out_path = save_dir / f"{rid}.json"
    if out_path.exists() and out_path.stat().st_size > 200:
        return out_path
    url = DETAIL_URL.format(battle_id=rid)
    for attempt in range(2):
        try:
            data = _http_get_json(url, timeout=12.0)
            if isinstance(data, dict) and data.get("log"):
                data["_meta_rating"] = entry.get("rating", 0)
                out_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                return out_path
        except Exception:
            time.sleep(0.4 * (attempt + 1))
    return None


def fetch_high_elo_replays(
    *,
    formats: Optional[List[str]] = None,
    min_rating: int = 1450,
    limit: int = 400,
    save_dir: Path = DEFAULT_REPLAY_DIR,
    workers: int = 6,
) -> Dict[str, Any]:
    save_dir.mkdir(parents=True, exist_ok=True)
    fmts = formats or ["gen9nationaldex"]
    entries = collect_replay_ids(
        formats=fmts,
        min_rating=min_rating,
        target_count=limit,
    )
    ok = 0
    skipped = 0
    failed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(10, workers))) as pool:
        futs = []
        for entry in entries:
            out_path = save_dir / f"{entry['id']}.json"
            if out_path.exists() and out_path.stat().st_size > 200:
                skipped += 1
                continue
            futs.append(pool.submit(download_one_replay, entry, save_dir))
        for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            res = fut.result()
            if res is not None:
                ok += 1
            else:
                failed += 1
            if idx % 50 == 0 or idx == len(futs):
                print(f"[fetcher] downloaded {ok}/{len(futs)} (failed={failed}, cached={skipped})")
    total_files = len(list(save_dir.glob("*.json")))
    return {
        "discovered": len(entries),
        "downloaded": ok,
        "cached": skipped,
        "failed": failed,
        "total_on_disk": total_files,
        "save_dir": str(save_dir),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Fetch high-ELO replays from official Pokemon Showdown")
    ap.add_argument("--format", dest="formats", action="append", default=None, help="Showdown format id (repeatable)")
    ap.add_argument("--min-rating", type=int, default=1500, help="Minimum replay ELO rating")
    ap.add_argument("--limit", type=int, default=400, help="Target number of replays")
    ap.add_argument("--workers", type=int, default=6, help="Concurrent download threads")
    ap.add_argument("--out", type=str, default=str(DEFAULT_REPLAY_DIR), help="Output directory")
    args = ap.parse_args()
    summary = fetch_high_elo_replays(
        formats=args.formats or ["gen9nationaldex"],
        min_rating=args.min_rating,
        limit=args.limit,
        save_dir=Path(args.out),
        workers=args.workers,
    )
    print("[fetcher] DONE:", json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
