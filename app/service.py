from app import deltas, feedback, inventory, journal, observability, policies, release_checks, releases, renewal
from app.access import Actor
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
import platform
from app.mutations import operate
from app.search import live_search


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    # ------------------------------------------------------------------
    # 月底续约排名：复盘批次导入、复评、冻结发布与历史回看
    # ------------------------------------------------------------------
    def renewal_import(self, actor, payload, key=None):
        actor.require("edit")
        with self.store.transaction(write=True) as db:
            def apply():
                result = renewal.ingest_payload(db, payload, actor.name)
                journal.append(db, actor.name, "renewal-import", None,
                               {"batch_count": result["batch_count"],
                                "accepted": result["accepted"],
                                "duplicates": result["duplicates"],
                                "counted_pages": result["counted_pages"]})
                return result
            if key:
                return journal.once(db, actor.name, key, "renewal-import", payload, apply)
            return apply()

    def renewal_evaluate(self, actor, payload=None):
        actor.require("search")
        payload = payload if isinstance(payload, dict) else {}
        with self.store.transaction() as db:
            return renewal.draft_ranking(db, payload.get("month"), payload.get("policy"))

    def renewal_publish(self, actor, payload, key=None):
        actor.require("publish")
        payload = object_value(payload, "renewal publish body")
        with self.store.transaction(write=True) as db:
            def apply():
                result = renewal.publish(db, actor.name, payload)
                journal.append(db, actor.name, "renewal-publish", result["version"],
                               {"month": result["month"], "created": result["created"],
                                "checksum": result["checksum"], "item_count": result["item_count"],
                                "total_pages": result["total_pages"]})
                return result
            if key:
                return journal.once(db, actor.name, key, "renewal-publish", payload, apply)
            return apply()

    def renewal_current(self, actor, month=None):
        actor.require("search")
        with self.store.transaction() as db:
            snapshot = renewal.current_snapshot(db, month)
            if snapshot is None:
                return {"month": renewal.normalize_month(month) if month else None,
                        "published": False, "release": None, "items": []}
            return {"published": True, "month": snapshot["release"]["month"],
                    "release": snapshot["release"], "items": snapshot["items"]}

    def renewal_versions(self, actor, month=None):
        actor.require("search")
        with self.store.transaction() as db:
            return {"versions": renewal.all_versions(db, month)}

    def renewal_show(self, actor, version):
        actor.require("search")
        with self.store.transaction() as db:
            release = renewal.get_release(db, version)
            items = renewal.stored_items(db, version)
            return {"release": release, "items": items, "checksum_ok": True}

    def renewal_handover(self, actor, version, key=None):
        actor.require("publish")
        with self.store.transaction(write=True) as db:
            def apply():
                result = renewal.hand_over(db, actor.name, version)
                journal.append(db, actor.name, "renewal-handover", version,
                               {"version": version, "actor": actor.name})
                return result
            if key:
                return journal.once(db, actor.name, key, "renewal-handover",
                                    {"version": version}, apply)
            return apply()

    def renewal_rollback(self, actor, payload, key=None):
        actor.require("publish")
        payload = object_value(payload, "renewal rollback body")
        with self.store.transaction(write=True) as db:
            def apply():
                result = renewal.rollback_live(db, actor.name, payload)
                journal.append(db, actor.name, "renewal-rollback", result["version"],
                               {"target": result["version"],
                                "previous": result.get("previous_version")})
                return result
            if key:
                return journal.once(db, actor.name, key, "renewal-rollback", payload, apply)
            return apply()

    def renewal_demo(self, actor):
        actor.require("publish")
        payload = renewal.demo_payload()
        with self.store.transaction(write=True) as db:
            imported = renewal.ingest_payload(db, payload, actor.name)
            ranking = renewal.draft_ranking(db, "2026-12")
            published = renewal.publish(db, actor.name,
                                        {"month": "2026-12", "policy": {"method": "wilson"}})
            journal.append(db, actor.name, "renewal-demo", published["version"],
                           {"imported": imported["accepted"], "duplicates": imported["duplicates"]})
            return {"import": imported, "ranking": ranking, "published": published}

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
