#!/usr/bin/env python3
"""
Portable HLTV Demo Pipeline — download, parse to parquet, delete .dem in one shot.

Usage (from USB or any machine):
    python run_pipeline.py
    python run_pipeline.py --config hltv_config.yaml
    python run_pipeline.py --dry-run

Each demo is:
  1. Downloaded & extracted to a temp dir
  2. Parsed to parquet -> data/processed/
  3. .dem deleted immediately (no disk accumulation)

Requires: pip install -r requirements_pipeline.txt
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import functools

import yaml

print = functools.partial(print, flush=True)  # type: ignore[assignment]

from hltv.manifest import log_failure
from hltv.parser import get_map_from_dem_filename, parse_match_page, parse_results_page
from hltv.scraper import HLTVScraper
from hltv.downloader import extract_archive
from parsing.demo_parser import parse_demo


def _seen_demos_from_parquets(processed_dir: Path) -> set[str]:
    """Return set of 'matchid_mapname' keys from existing parquets."""
    seen = set()
    for p in processed_dir.glob("*.parquet"):
        # e.g. "2391141_de_mirage.parquet" -> "2391141_de_mirage"
        seen.add(p.stem)
    return seen


def load_config(path: str) -> dict:
    path = os.path.abspath(path)
    cfg_dir = os.path.dirname(path)
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    out = cfg.setdefault("output", {})
    for key in ("demos_dir", "processed_dir", "manifest", "failed_log"):
        if key in out and not os.path.isabs(out[key]):
            out[key] = os.path.normpath(os.path.join(cfg_dir, out[key]))
    return cfg


def build_results_url(offset: int) -> str:
    return f"https://www.hltv.org/results?offset={offset}"


def _event_allowed(event_name: str, allowed_events: list[str]) -> bool:
    event_lower = event_name.lower()
    return any(allowed.lower() in event_lower for allowed in allowed_events)


def run(cfg: dict, dry_run: bool = False) -> None:
    rate_cfg = cfg["rate_limit"]
    out_cfg = cfg["output"]
    processed_dir = Path(out_cfg["processed_dir"])
    processed_dir.mkdir(parents=True, exist_ok=True)

    scraper = HLTVScraper(rate_cfg, proxy=cfg.get("proxy"))
    # Track at (match_id, map_name) level so partial BO3/BO5 can resume
    seen_demos = _seen_demos_from_parquets(processed_dir)  # set of "matchid_mapname"
    # visited_matches: only tracks matches visited THIS run to avoid duplicate requests
    visited_matches: set[str] = set()
    supported_maps = set(cfg["maps"])
    allowed_events = cfg.get("allowed_events") or []

    cutoff_date = datetime.now(tz=timezone.utc) - timedelta(days=cfg["cutoff_days"])
    start_date = cutoff_date.strftime("%Y-%m-%d")

    existing_parquets = len(seen_demos)
    target = cfg["target_demos"]
    downloads_since_pause = 0
    new_parquets = 0
    parsed_count = 0
    skipped_count = 0
    failed_count = 0

    print(f"=== Portable HLTV Pipeline (download -> parse -> delete) ===")
    print(f"Existing parquets: {existing_parquets}  |  Target new parquets: {target}")
    print(f"Cutoff date: {start_date}")
    print(f"Allowed events: {'all (no filter)' if not allowed_events else len(allowed_events)}")
    print(f"Output: {processed_dir}")
    print()

    offset = 0
    while new_parquets < target:
        url = build_results_url(offset)
        print(f"Fetching results page offset={offset} ...")
        try:
            html = scraper.get(url)
        except Exception as e:
            print(f"  [error] results page failed: {e}")
            break

        matches = parse_results_page(html)
        if not matches:
            print("  No more matches on this page.")
            break

        if all(m["date"] and m["date"] < start_date for m in matches if m["date"]):
            print("  All matches on page predate cutoff. Stopping.")
            break

        for match in matches:
            if new_parquets >= target:
                break
            match_id = match["match_id"]
            if match_id in visited_matches:
                continue
            if match.get("date") and match["date"] < start_date:
                continue
            if allowed_events and not _event_allowed(match["event"], allowed_events):
                continue

            print(f"  Match {match_id} ({match['event']}) ...")
            if dry_run:
                print(f"    [dry-run] would download & parse match {match_id}")
                visited_matches.add(match_id)
                continue

            try:
                match_html = scraper.get(match["url"])
            except Exception as e:
                print(f"    [error] match page failed: {e}")
                log_failure(out_cfg["failed_log"], match_id, f"match page: {e}")
                failed_count += 1
                continue

            match_data = parse_match_page(match_html)
            if not match_data:
                print(f"    [skip] no demo link for {match_id}")
                log_failure(out_cfg["failed_log"], match_id, "no demo link")
                skipped_count += 1
                visited_matches.add(match_id)
                continue

            with tempfile.TemporaryDirectory() as tmp:
                demo_url = match_data["demo_url"]
                archive_ext = ".zip" if demo_url.lower().endswith(".zip") else ".rar"
                archive_path = os.path.join(tmp, f"{match_id}{archive_ext}")
                match_url = scraper.BASE + match["url"]
                try:
                    scraper.download_file(demo_url, archive_path, referer=match_url)
                    dem_paths = extract_archive(archive_path, tmp)
                except Exception as e:
                    log_failure(out_cfg["failed_log"], match_id, f"download/extract: {e}")
                    failed_count += 1
                    continue

                if not dem_paths:
                    log_failure(out_cfg["failed_log"], match_id, "no .dem files in archive")
                    failed_count += 1
                    continue

                for dem_path in dem_paths:
                    dem_filename = os.path.basename(dem_path)
                    map_name = get_map_from_dem_filename(dem_filename)
                    if map_name not in supported_maps:
                        print(f"    [skip] {dem_filename}: unsupported map")
                        continue

                    demo_key = f"{match_id}_{map_name}"
                    if demo_key in seen_demos:
                        print(f"    [skip] {demo_key}: already parsed")
                        continue

                    renamed = Path(tmp) / f"{demo_key}.dem"
                    shutil.move(dem_path, renamed)

                    try:
                        result = parse_demo(renamed, processed_dir)
                        if result:
                            size_kb = result.stat().st_size / 1024
                            print(f"    + {result.name} ({size_kb:.0f} KB)")
                            seen_demos.add(demo_key)
                            new_parquets += 1
                            parsed_count += 1

                            downloads_since_pause += 1
                            if downloads_since_pause >= rate_cfg["pause_every"]:
                                print(f"  Pausing {rate_cfg['pause_duration']}s ...")
                                time.sleep(rate_cfg["pause_duration"])
                                downloads_since_pause = 0
                        else:
                            print(f"    [skip] {demo_key}: no valid rounds")
                            skipped_count += 1
                    except Exception as e:
                        print(f"    [fail] {demo_key}: {str(e)[:100]}")
                        failed_count += 1

                visited_matches.add(match_id)

        offset += 100

    print(f"\nDone. Parsed: {parsed_count}  Skipped: {skipped_count}  Failed: {failed_count}")
    total_parquets = len(list(processed_dir.glob("*.parquet")))
    total_mb = sum(p.stat().st_size for p in processed_dir.glob("*.parquet")) / 1024 / 1024
    print(f"Total parquets: {total_parquets}  ({total_mb:.1f} MB)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Portable HLTV pipeline: download -> parse -> cleanup")
    parser.add_argument(
        "--config",
        default=os.path.join(SCRIPT_DIR, "hltv_config.yaml"),
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    cfg = load_config(args.config)
    run(cfg, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
