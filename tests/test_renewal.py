"""月底续约排名能力的行为与保证测试。

覆盖：顺序无关、小样本保护、多批合并与换设备旧记录、批次幂等与冲突回滚、
发布快照冻结、历史原样回看、月份隔离、角色权限、幂等键、CLI/HTTP 入口与
十万页性能预算。
"""

import http.client
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from threading import Thread

from app import renewal
from app.access import Actor
from app.errors import Conflict, Forbidden, BusinessError
from app.http_api import create_server
from tests.support import CatalogCase, PUBLISHER, VIEWER

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_BATCHES = REPO_ROOT / "examples" / "renewal-batches.json"

EDITOR = Actor("renewal-editor", "editor")


def page_rows(small_pages=12, small_ok=12, big_pages=420, big_ok=400):
    """构造上月事故的极端对照：十几页全中厂 vs 几百页稳定大厂。"""
    rows = [{"vendor_id": "VN-SMALL", "pages": small_pages,
             "fulfilled_pages": small_ok, "equipment": "tiny"}]
    # 大厂的几百页来自多批/多条稳定记录。
    chunk = big_pages // 3
    rows.append({"vendor_id": "VN-BIG", "pages": chunk, "fulfilled_pages": chunk - 8,
                 "equipment": "new-a"})
    rows.append({"vendor_id": "VN-BIG", "pages": chunk, "fulfilled_pages": chunk - 6,
                 "equipment": "new-a"})
    rows.append({"vendor_id": "VN-BIG", "pages": big_pages - 2 * chunk,
                 "fulfilled_pages": big_ok - (chunk - 8) - (chunk - 6),
                 "equipment": "old-b"})
    return rows


class RenewalRankingTests(unittest.TestCase):
    def test_headline_scenario_small_perfect_batch_does_not_top_big_stable(self):
        result = renewal.evaluate_reviews(page_rows(), month="2026-12")
        items = result["items"]
        self.assertEqual([i["vendor_id"] for i in items[:2]], ["VN-BIG", "VN-SMALL"])
        big, small = items[0], next(i for i in items if i["vendor_id"] == "VN-SMALL")
        # 原始履约率如实保留：小厂确实是满格。
        self.assertEqual(small["fulfillment_rate"], 1.0)
        self.assertEqual(big["fulfillment_rate"], round(400 / 420, 6))
        # 但排名分（Wilson 下界）让几百页稳定大厂居首。
        self.assertGreater(big["rank_score"], small["rank_score"])
        self.assertEqual(big["rank"], 1)
        self.assertGreater(small["rank"], big["rank"])
        self.assertLess(small["wilson_lower_bound"], 0.8)

    def test_result_is_identical_regardless_of_batch_and_row_order(self):
        payload = json.loads(EXAMPLE_BATCHES.read_text(encoding="utf-8"))
        batches = renewal.parse_payload(payload)
        first = renewal.evaluate_batches(batches, month="2026-12")

        shuffled = json.loads(json.dumps(payload))
        import random
        rng = random.Random(20261208)
        rng.shuffle(shuffled["batches"])
        for batch in shuffled["batches"]:
            rng.shuffle(batch["reviews"])
        reversed_payload = json.loads(json.dumps(payload))
        reversed_payload["batches"] = list(reversed(reversed_payload["batches"]))
        for batch in reversed_payload["batches"]:
            batch["reviews"] = list(reversed(batch["reviews"]))

        second = renewal.evaluate_batches(renewal.parse_payload(shuffled), month="2026-12")
        third = renewal.evaluate_batches(renewal.parse_payload(reversed_payload), month="2026-12")
        self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                         json.dumps(second, sort_keys=True, ensure_ascii=False))
        self.assertEqual(json.dumps(first, sort_keys=True, ensure_ascii=False),
                         json.dumps(third, sort_keys=True, ensure_ascii=False))
        # 顺序无关也意味着重复提交同一批数据不会改变聚合（纯函数层相加幂等由调用方去重保证）。
        doubled = renewal.evaluate_reviews(
            [row for _ in range(2) for batch in payload["batches"] for row in batch["reviews"]],
            month="2026-12")
        self.assertEqual(doubled["summary"]["pages"], first["summary"]["pages"] * 2)

    def test_multiple_reports_merge_and_old_equipment_records_are_kept(self):
        rows = [
            {"vendor_id": "VN-201", "pages": 120, "fulfilled_pages": 108, "equipment": "old-press"},
            {"vendor_id": "VN-201", "pages": 260, "fulfilled_pages": 244, "equipment": "new-press"},
            {"vendor_id": "VN-201", "pages": 40, "fulfilled_pages": 38},
        ]
        result = renewal.evaluate_reviews(rows, month="2026-12")
        item = result["items"][0]
        self.assertEqual(item["pages"], 420)
        self.assertEqual(item["fulfilled_pages"], 390)
        self.assertEqual(item["reports"], 3)
        # 换设备前的旧记录仍在整月口径内，并按设备留痕。
        self.assertEqual(item["equipment_pages"], {"new-press": 260, "old-press": 120})

    def test_page_level_outcomes_and_alias_shapes_aggregate_same(self):
        canonical = renewal.evaluate_reviews([
            {"vendor_id": "V1", "pages": 4, "fulfilled_pages": 3},
            {"vendor_id": "V2", "pages": 2, "fulfilled_pages": 2},
        ], month="2026-12")
        aliased = renewal.evaluate_reviews([
            {"factory_id": "V1", "page_count": 4, "met_pages": 3},
            {"factory_id": "V2", "page_results": [True, "yes"]},
            {"factory": {"id": "V3"}, "status": "fulfilled"},
            {"vendor": "V3", "fulfilled": False},
        ], month="2026-12")
        by_id = {i["vendor_id"]: i for i in aliased["items"]}
        self.assertEqual((by_id["V1"]["pages"], by_id["V1"]["fulfilled_pages"]), (4, 3))
        self.assertEqual((by_id["V2"]["pages"], by_id["V2"]["fulfilled_pages"]), (2, 2))
        self.assertEqual((by_id["V3"]["pages"], by_id["V3"]["fulfilled_pages"]), (2, 1))
        self.assertEqual(canonical["summary"]["vendors"], 2)

    def test_wilson_lower_bound_properties(self):
        self.assertAlmostEqual(renewal.wilson_lower_bound(12, 12), 0.7575, places=3)
        perfect_tiny = renewal.wilson_lower_bound(10, 10)
        perfect_large = renewal.wilson_lower_bound(500, 500)
        self.assertLess(perfect_tiny, perfect_large)
        self.assertLessEqual(renewal.wilson_lower_bound(1, 100), 0.02)
        self.assertEqual(renewal.wilson_lower_bound(0, 0), 0.0)

    def test_policy_methods_switch_score_and_tie_break_is_deterministic(self):
        rows = page_rows()
        wilson = renewal.evaluate_reviews(rows, month="2026-12", policy={"method": "wilson"})
        rate = renewal.evaluate_reviews(rows, month="2026-12", policy={"method": "rate"})
        # 原始率方法会让满格小厂排第一——这正是上月事故；默认 Wilson 修正它。
        self.assertEqual(rate["items"][0]["vendor_id"], "VN-SMALL")
        self.assertEqual(wilson["items"][0]["vendor_id"], "VN-BIG")
        shrink = renewal.evaluate_reviews(rows, month="2026-12",
                                          policy={"method": "shrinkage",
                                                  "prior_strength": 100,
                                                  "prior_rate": 0.9})
        self.assertEqual(shrink["items"][0]["vendor_id"], "VN-BIG")
        # 公共池先验下收缩对“满格小样本 vs 略低于池均值的大厂”重排能力有限，
        # 因此默认排名采用带不确定性的 Wilson 下界；收缩法留给显式保守先验的场景。
        pooled_shrink = renewal.evaluate_reviews(
            rows, month="2026-12",
            policy={"method": "shrinkage", "prior_strength": 100})
        self.assertTrue(all("rank_score" in i for i in pooled_shrink["items"]))
        # 相同输入多次排名逐字节一致。
        again = renewal.evaluate_reviews(list(reversed(rows)), month="2026-12",
                                         policy={"method": "wilson"})
        self.assertEqual(json.dumps(wilson, sort_keys=True), json.dumps(again, sort_keys=True))

    def test_invalid_inputs_raise_business_errors(self):
        bad_rows = [
            [{"vendor_id": "V", "pages": 0, "fulfilled_pages": 0}],
            [{"vendor_id": "V", "pages": 3, "fulfilled_pages": 4}],
            [{"vendor_id": "V", "pages": 3}],
            [{"vendor_id": "V", "page_results": [True, "maybe"]}],
            [{"pages": 2, "fulfilled_pages": 2}],
            [{"vendor_id": "V", "pages": "two", "fulfilled_pages": 2}],
        ]
        for rows in bad_rows:
            with self.subTest(rows=rows), self.assertRaises(BusinessError):
                renewal.evaluate_reviews(rows, month="2026-12")
        with self.assertRaises(BusinessError):
            renewal.normalize_month("2026-13")
        with self.assertRaises(BusinessError):
            renewal.ranking_policy({"method": "bogus"})
        with self.assertRaises(BusinessError):
            renewal.parse_payload({"month": "2026-12", "batch_id": "B", "reviews": []},
                                  require_batch_id=True)


class RenewalStoreTests(CatalogCase):
    def import_batch(self, batch_id="B1", month="2026-12", rows=None, key=None, actor=PUBLISHER):
        payload = {"month": month, "batch_id": batch_id,
                   "reviews": rows if rows is not None else [
                       {"vendor_id": "VN-BIG", "pages": 300, "fulfilled_pages": 288},
                       {"vendor_id": "VN-SMALL", "pages": 12, "fulfilled_pages": 12}]}
        return self.catalog.renewal_import(actor, payload, key=key)

    def totals(self, month="2026-12"):
        return self.catalog.renewal_evaluate(PUBLISHER, {"month": month})

    def test_batch_retry_counts_pages_once(self):
        first = self.import_batch()
        self.assertEqual(first["accepted"], ["B1"])
        self.assertEqual(first["counted_pages"], 312)
        # 同一批原样重试（新请求键）：批级幂等，全部记为 duplicate，页数不重复。
        retry = self.import_batch(key="retry-key-2")
        self.assertEqual(retry["accepted"], [])
        self.assertEqual(retry["duplicates"], ["B1"])
        self.assertEqual(retry["counted_pages"], 0)
        ranking = self.totals()
        by_id = {i["vendor_id"]: i for i in ranking["items"]}
        self.assertEqual(by_id["VN-BIG"]["pages"], 300)
        self.assertEqual(by_id["VN-SMALL"]["pages"], 12)
        with self.catalog.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM review_entries").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM review_batches").fetchone()[0], 1)

    def test_same_batch_id_different_content_conflicts_and_rolls_back(self):
        self.import_batch()
        conflicting = {"month": "2026-12", "batch_id": "B1",
                        "reviews": [{"vendor_id": "VN-BIG", "pages": 999,
                                     "fulfilled_pages": 999}]}
        with self.assertRaisesRegex(Conflict, "different content"):
            self.catalog.renewal_import(PUBLISHER, conflicting)
        self.assertEqual(self.totals()["summary"]["pages"], 312)

        # 同一提交内后一个批次与已存在批次同号冲突：整事务回滚，新批次 B2 也不落库。
        payload = {"month": "2026-12", "batches": [
            {"batch_id": "B2", "reviews": [{"vendor_id": "VN-NEW", "pages": 50,
                                            "fulfilled_pages": 50}]},
            {"batch_id": "B1", "reviews": [{"vendor_id": "VN-BIG", "pages": 1,
                                            "fulfilled_pages": 1}]},
        ]}
        with self.assertRaises(Conflict):
            self.catalog.renewal_import(PUBLISHER, payload)
        ids = {i["vendor_id"] for i in self.totals()["items"]}
        self.assertNotIn("VN-NEW", ids)
        self.assertEqual(self.totals()["summary"]["pages"], 312)

    def test_published_list_is_frozen_and_old_version_replays_verbatim(self):
        self.import_batch()
        published = self.catalog.renewal_publish(
            PUBLISHER, {"month": "2026-12", "policy": {"method": "wilson"}}, key="pub1")
        version1 = published["version"]
        handed = self.catalog.renewal_handover(PUBLISHER, version1, key="hand1")
        self.assertTrue(handed["handed_at"])
        current_before = self.catalog.renewal_current(VIEWER, "2026-12")
        frozen_items = json.loads(json.dumps(current_before["items"]))

        # 名单交给触读组后，月底前又到一批新数据。
        late = {"month": "2026-12", "batch_id": "B-LATE",
                "reviews": [{"vendor_id": "VN-SMALL", "pages": 400,
                             "fulfilled_pages": 398}]}
        self.catalog.renewal_import(PUBLISHER, late, key="late1")

        current_after = self.catalog.renewal_current(VIEWER, "2026-12")
        self.assertEqual(current_after["release"]["version"], version1)
        self.assertEqual(current_after["items"], frozen_items)
        # 草稿复评已包含新页，但已发布版本指针不动。
        draft = self.totals()
        small = next(i for i in draft["items"] if i["vendor_id"] == "VN-SMALL")
        self.assertEqual(small["pages"], 412)
        self.assertEqual(draft["published_version"], version1)

        # 月底发布新版本后才切换。
        published2 = self.catalog.renewal_publish(
            PUBLISHER, {"month": "2026-12"}, key="pub2")
        self.assertGreater(published2["version"], version1)
        current_now = self.catalog.renewal_current(PUBLISHER, "2026-12")
        self.assertEqual(current_now["release"]["version"], published2["version"])

        # 旧名单仍能原样回看，校验和通过且内容与交接时完全一致。
        old = self.catalog.renewal_show(VIEWER, version1)
        self.assertTrue(old["checksum_ok"])
        self.assertEqual(old["items"], frozen_items)
        versions = self.catalog.renewal_versions(PUBLISHER, "2026-12")["versions"]
        self.assertEqual([v["version"] for v in versions], [published2["version"], version1])
        current_flags = {v["version"]: v["is_current"] for v in versions}
        self.assertTrue(current_flags[published2["version"]])
        self.assertFalse(current_flags[version1])

    def test_identical_republish_is_noop_and_tamper_detected(self):
        self.import_batch()
        first = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-12"}, key="p1")
        again = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-12"}, key="p2")
        self.assertEqual(again["version"], first["version"])
        self.assertFalse(again["created"])
        with self.catalog.store.transaction(write=True) as db:
            db.execute("UPDATE renewal_items SET body=? WHERE version=?",
                       (json.dumps({"rank": 99, "vendor_id": "HACK"}), first["version"]))
        with self.assertRaisesRegex(Conflict, "checksum"):
            self.catalog.renewal_show(PUBLISHER, first["version"])

    def test_months_are_scoped_independently(self):
        self.import_batch(month="2026-11", batch_id="B-NOV",
                          rows=[{"vendor_id": "VN-NOV", "pages": 100, "fulfilled_pages": 90}])
        self.import_batch(month="2026-12", batch_id="B-DEC")
        nov = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-11"}, key="n")
        dec = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-12"}, key="d")
        self.assertEqual(
            [i["vendor_id"] for i in self.catalog.renewal_current(PUBLISHER, "2026-11")["items"]],
            ["VN-NOV"])
        self.assertEqual(
            [i["vendor_id"] for i in self.catalog.renewal_current(PUBLISHER, "2026-12")["items"]],
            ["VN-BIG", "VN-SMALL"])
        latest = self.catalog.renewal_current(PUBLISHER, None)
        self.assertEqual(latest["release"]["month"], "2026-12")
        self.assertEqual(nov["version"], 1)
        self.assertEqual(dec["version"], 2)

    def test_role_gates_read_and_write(self):
        self.import_batch()
        self.catalog.renewal_evaluate(VIEWER, {"month": "2026-12"})
        self.catalog.renewal_current(VIEWER, "2026-12")
        with self.assertRaises(Forbidden):
            self.catalog.renewal_import(VIEWER, {"month": "2026-12", "batch_id": "X",
                                                "reviews": []})
        with self.assertRaises(Forbidden):
            self.catalog.renewal_publish(EDITOR, {"month": "2026-12"})
        published = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-12"}, key="ok")
        with self.assertRaises(Forbidden):
            self.catalog.renewal_handover(EDITOR, published["version"])
        self.catalog.renewal_handover(PUBLISHER, published["version"], key="h")

    def test_request_idempotency_key_replays_and_rejects_content_change(self):
        payload = {"month": "2026-12", "batch_id": "BKEY",
                   "reviews": [{"vendor_id": "V1", "pages": 10, "fulfilled_pages": 10}]}
        first = self.catalog.renewal_import(PUBLISHER, payload, key="shared-key")
        second = self.catalog.renewal_import(PUBLISHER, json.loads(json.dumps(payload)),
                                             key="shared-key")
        self.assertEqual(first, second)
        events = [e for e in self.catalog.events(PUBLISHER)
                  if e["action"] == "renewal-import"]
        self.assertEqual(len(events), 1)
        changed = dict(payload, reviews=[{"vendor_id": "V1", "pages": 11,
                                           "fulfilled_pages": 11}])
        with self.assertRaises(Conflict):
            self.catalog.renewal_import(PUBLISHER, changed, key="shared-key")

    def test_rollback_repoints_live_without_rewriting_snapshot(self):
        self.import_batch()
        v1 = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-12"}, key="p1")["version"]
        self.catalog.renewal_import(PUBLISHER, {"month": "2026-12", "batch_id": "B2",
            "reviews": [{"vendor_id": "VN-X", "pages": 10, "fulfilled_pages": 10}]}, key="b2")
        v2 = self.catalog.renewal_publish(PUBLISHER, {"month": "2026-12"}, key="p2")["version"]
        rb = self.catalog.renewal_rollback(PUBLISHER, {"version": v1}, key="r1")
        self.assertEqual(rb["version"], v1)
        self.assertEqual(self.catalog.renewal_current(PUBLISHER, "2026-12")["release"]["version"], v1)
        self.assertEqual(
            [i["vendor_id"] for i in self.catalog.renewal_show(PUBLISHER, v2)["items"]][-1],
            "VN-X")

    def test_demo_command_publishes_headline_order(self):
        result = self.catalog.renewal_demo(PUBLISHER)
        order = [i["vendor_id"] for i in result["published"]["items"]]
        self.assertEqual(order[0], "VN-101")
        self.assertLess(order.index("VN-900"), len(order))
        # 演示数据固定批次号，重复运行只去重、不产生重复页或新版本。
        again = self.catalog.renewal_demo(PUBLISHER)
        self.assertEqual(again["import"]["duplicates"],
                         [f"DEMO-2026-12-B0{i}" for i in range(1, 5)])


class RenewalCliTests(CatalogCase):
    def run_cli(self, *args, input_text=None):
        return subprocess.run(
            [sys.executable, "-m", "app", "--db", str(self.database), *args],
            input=input_text, capture_output=True, text=True, timeout=30, cwd=str(REPO_ROOT))

    def test_cli_file_rank_is_order_invariant_and_import_publish_show_flow(self):
        original = EXAMPLE_BATCHES.read_text(encoding="utf-8")
        shuffled = json.loads(original)
        import random
        rng = random.Random(7)
        rng.shuffle(shuffled["batches"])
        shuffled_path = self._tmp_path("shuffled.json")
        shuffled_path.write_text(json.dumps(shuffled, ensure_ascii=False), encoding="utf-8")

        ranked = self.run_cli("renewal", "rank", str(EXAMPLE_BATCHES), "--month", "2026-12")
        self.assertEqual(ranked.returncode, 0, ranked.stderr)
        shuffled_ranked = self.run_cli("renewal", "rank", str(shuffled_path), "--month", "2026-12")
        self.assertEqual(shuffled_ranked.returncode, 0, shuffled_ranked.stderr)
        self.assertEqual(json.loads(ranked.stdout)["items"],
                         json.loads(shuffled_ranked.stdout)["items"])
        top = json.loads(ranked.stdout)["items"][0]
        self.assertEqual(top["vendor_id"], "VN-101")

        imported = self.run_cli("renewal", "import", str(EXAMPLE_BATCHES), "--key", "cli-imp")
        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertEqual(len(json.loads(imported.stdout)["accepted"]), 4)
        retry = self.run_cli("renewal", "import", str(EXAMPLE_BATCHES), "--key", "cli-imp")
        self.assertEqual(json.loads(retry.stdout)["accepted"],
                         json.loads(imported.stdout)["accepted"])

        published = self.run_cli("renewal", "publish", "--month", "2026-12", "--key", "cli-pub")
        self.assertEqual(published.returncode, 0, published.stderr)
        version = json.loads(published.stdout)["version"]
        current = self.run_cli("renewal", "current", "--month", "2026-12")
        self.assertEqual(json.loads(current.stdout)["release"]["version"], version)
        shown = self.run_cli("renewal", "show", str(version))
        self.assertEqual(json.loads(shown.stdout)["checksum_ok"], True)

        denied = self.run_cli("--role", "viewer", "renewal", "publish", "--month", "2026-12")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("forbidden", json.loads(denied.stderr)["error"])

    def test_cli_rank_reads_stdin_jsonl(self):
        jsonl = '{"vendor_id":"V1","pages":10,"fulfilled_pages":10}\n' \
                '{"vendor_id":"V2","page_results":[true,false,false]}\n'
        result = self.run_cli("renewal", "rank", "-", "--month", "2026-12", input_text=jsonl)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["summary"]["pages"], 13)
        self.assertEqual([i["vendor_id"] for i in data["items"]], ["V1", "V2"])

    def _tmp_path(self, name):
        path = self.database.parent / name
        return path


VIEW_TOKEN = "renewal-viewer-token-local-only-0001"
PUB_TOKEN = "renewal-publisher-token-local-only-0002"


class RenewalHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, PUB_TOKEN: PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self._close)

    def _close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        data = json.dumps(body) if body is not None else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(verb, path, data, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_renewal_http_flow_and_auth(self):
        payload = {"month": "2026-12", "batch_id": "HTTP-B1",
                   "reviews": [{"vendor_id": "VN-BIG", "pages": 300, "fulfilled_pages": 290},
                               {"vendor_id": "VN-TINY", "pages": 10, "fulfilled_pages": 10}]}
        status, body = self.request("POST", "/v1/renewal/import", VIEW_TOKEN, payload)
        self.assertEqual(status, 403)
        status, body = self.request("POST", "/v1/renewal/import", PUB_TOKEN, payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["accepted"], ["HTTP-B1"])
        status, ranked = self.request("POST", "/v1/renewal/evaluate", VIEW_TOKEN,
                                      {"month": "2026-12"})
        self.assertEqual(status, 200)
        self.assertEqual(ranked["items"][0]["vendor_id"], "VN-BIG")
        status, published = self.request("POST", "/v1/renewal/publish", PUB_TOKEN,
                                         {"month": "2026-12"})
        self.assertEqual(status, 200, published)
        status, current = self.request("GET", "/v1/renewal/current?month=2026-12", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(current["release"]["version"], published["version"])
        status, shown = self.request("GET", f"/v1/renewal/show?version={published['version']}",
                                     VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertTrue(shown["checksum_ok"])
        status, _ = self.request("GET", "/v1/renewal/show?version=999", VIEW_TOKEN)
        self.assertEqual(status, 404)


class RenewalScaleTests(unittest.TestCase):
    """十万页复评预算：纯函数单遍聚合必须在 2 秒内完成。"""

    def test_100k_pages_reevaluation_under_2_seconds(self):
        vendors = [f"VN-{i:03d}" for i in range(24)]
        rows = []
        total = 0
        # 24 家各约 4166/4167 个单页复盘，合计恰好 100000 页。
        per = 100_000 // len(vendors)
        remainder = 100_000 - per * len(vendors)
        for vi, vendor in enumerate(vendors):
            count = per + (1 if vi < remainder else 0)
            for i in range(count):
                # 确定性的履约模式：约 95% 履约，个别厂更低。
                fulfilled = (i * 7 + vi * 13) % 100 < (90 + (vi % 8))
                rows.append({"vendor_id": vendor, "fulfilled": fulfilled})
                total += 1
        self.assertEqual(total, 100_000)
        started = time.perf_counter()
        result = renewal.evaluate_reviews(rows, month="2026-12")
        elapsed = time.perf_counter() - started
        self.assertEqual(result["summary"]["pages"], 100_000)
        self.assertEqual(result["summary"]["vendors"], 24)
        self.assertLess(elapsed, 2.0, f"100k-page re-evaluation took {elapsed:.3f}s")
        # 结果仍确定性可复算。
        again = renewal.evaluate_reviews(rows, month="2026-12")
        self.assertEqual([i["vendor_id"] for i in result["items"]],
                         [i["vendor_id"] for i in again["items"]])


if __name__ == "__main__":
    unittest.main()
