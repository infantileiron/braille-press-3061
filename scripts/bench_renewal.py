#!/usr/bin/env python3
"""月底续约复评的规模预算自检：十万页、<=2 秒、峰值内存 <=256 MiB。

用法（在仓库根目录）：
    python3 scripts/bench_renewal.py

三条路径都会被测量：
1. 纯内存单遍聚合（最坏形态：10 万条单页复盘行）；
2. CLI 对 10 万页 JSON 文件做文件复评（子进程，含解释器与 JSON 解析）；
3. SQLite 落库 + SQL 聚合复评（10 万条 review_entries）。
"""

import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from app import renewal  # noqa: E402
from app.access import Actor  # noqa: E402
from app.service import CatalogService  # noqa: E402

PAGES = 100_000
TIME_LIMIT = 2.0
MEM_LIMIT_MIB = 256


def make_rows(pages=PAGES):
    vendors = [f"VN-{i:03d}" for i in range(24)]
    per, remainder = divmod(pages, len(vendors))
    rows = []
    for vi, vendor in enumerate(vendors):
        count = per + (1 if vi < remainder else 0)
        for i in range(count):
            fulfilled = (i * 7 + vi * 13) % 100 < (90 + (vi % 8))
            rows.append({"vendor_id": vendor, "fulfilled": fulfilled})
    return rows


def rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def check(name, elapsed, peak_mib):
    ok_time = elapsed <= TIME_LIMIT
    ok_mem = peak_mib <= MEM_LIMIT_MIB
    print(f"[{name}] elapsed={elapsed:.3f}s (limit {TIME_LIMIT}s)  "
          f"peak_rss={peak_mib:.1f} MiB (limit {MEM_LIMIT_MIB} MiB)  "
          f"{'PASS' if ok_time and ok_mem else 'FAIL'}")
    return ok_time and ok_mem


def main():
    results = []

    # 1) 纯内存路径（含 10 万 dict 的生成开销单独不计入复评计时）。
    rows = make_rows()
    started = time.perf_counter()
    result = renewal.evaluate_reviews(rows, month="2026-12")
    elapsed = time.perf_counter() - started
    assert result["summary"]["pages"] == PAGES
    results.append(check("pure-evaluate-100k-pages", elapsed, rss_mib()))

    # 2) CLI 文件路径：写出 10 万页 JSON 后以子进程复评。
    with tempfile.TemporaryDirectory(prefix="renewal-bench-") as tmp:
        data_file = Path(tmp) / "reviews-100k.json"
        data_file.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        size_mib = data_file.stat().st_size / 1024 / 1024
        started = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "app", "renewal", "rank", str(data_file),
             "--month", "2026-12"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=30)
        elapsed = time.perf_counter() - started
        if proc.returncode != 0:
            print(proc.stderr)
            raise SystemExit("CLI benchmark failed")
        cli_result = json.loads(proc.stdout)
        assert cli_result["summary"]["pages"] == PAGES
        child_rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0
        print(f"[cli-file] input={size_mib:.1f} MiB; child peak_rss={child_rss:.1f} MiB")
        results.append(check("cli-rank-100k-pages", elapsed, max(rss_mib(), child_rss)))

        # 3) SQLite 路径：服务层导入 10 万条单页行，再从库复评。
        db_path = Path(tmp) / "renewal-bench.sqlite3"
        service = CatalogService(db_path)
        actor = Actor("bench", "publisher")
        payload = {"month": "2026-12", "batch_id": "BENCH-100K",
                   "reviews": rows}
        started = time.perf_counter()
        imported = service.renewal_import(actor, payload)
        ingest_elapsed = time.perf_counter() - started
        assert imported["counted_pages"] == PAGES
        started = time.perf_counter()
        db_result = service.renewal_evaluate(Actor("bench-viewer", "viewer"),
                                             {"month": "2026-12"})
        eval_elapsed = time.perf_counter() - started
        assert db_result["summary"]["pages"] == PAGES
        print(f"[sqlite] ingest={ingest_elapsed:.3f}s evaluate={eval_elapsed:.3f}s")
        results.append(check("sqlite-evaluate-100k-pages", eval_elapsed, rss_mib()))

    if not all(results):
        raise SystemExit(1)
    print("ALL BENCHMARK BUDGETS PASS")


if __name__ == "__main__":
    main()
