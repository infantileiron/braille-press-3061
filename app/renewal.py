"""月底承印商续约排名：按整月复盘页数聚合履约率并冻结续约名单。

业务保证（对应月底续约场景）：

* 同一承印商的多批复盘按页数可交换地求和，批次到达/提交顺序不影响结果；
* 排名默认使用履约率的 Wilson 95% 置信下界（``rank_score``），
  只有十几页且全中的厂不会压过整月几百页、履约稳定的大厂；
  原始页面加权履约率始终作为 ``fulfillment_rate`` 原样给出；
* 批次以 ``batch_id`` 幂等：重试同一批只计一次页；同号不同内容整批冲突回滚；
* 发布即冻结：续约名单写入 ``renewal_items`` 快照并带校验和，
  之后新到批次只进草稿数据，不改动已交给触读组的版本；
* 每个历史版本原样保存、可按版本号回看与校验；
* 聚合是 O(复盘行) 的单遍扫描，复评十万页只需遍历一次，额外内存与厂数同阶。

存储沿用 :mod:`app.db` 的 SQLite/WAL 与 :mod:`app.errors` 的结构化错误。
"""

from collections import defaultdict
from dataclasses import dataclass, field
import math
import re

from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump

# ---------------------------------------------------------------------------
# 常量与校验
# ---------------------------------------------------------------------------

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
ID_RE = re.compile(r"^\w[\w.\-:]{0,79}$", re.UNICODE)

# 默认 Wilson 双侧 95% 的 z 值。
DEFAULT_Z = 1.959963984540054
DEFAULT_PRIOR_STRENGTH = 100

RANK_METHODS = ("wilson", "shrinkage", "rate")

# 复盘行里可能出现的字段别名（同一业务含义的常见叫法）。
VENDOR_KEYS = (
    "vendor_id", "factory_id", "supplier_id", "contractor_id", "printer_id",
    "vendor", "factory", "supplier", "contractor", "printer",
    "承印商", "厂商", "厂家", "工厂", "印厂",
)
PAGES_KEYS = (
    "pages", "page_count", "page_total", "total_pages", "page_num",
    "page_count_total", "review_pages", "页数", "复盘页数", "总页数",
)
FULFILLED_KEYS = (
    "fulfilled_pages", "fulfilled_count", "fulfilled", "met_pages", "met_count",
    "completed_pages", "completed_count", "done_pages", "done_count",
    "success_pages", "success_count", "successful_pages", "successful_count",
    "on_time_pages", "on_time_count", "ontime_pages", "ontime_count",
    "履约页数", "履约数", "已履约页数", "完成页数", "完成数", "达标页数",
)
OUTCOME_KEYS = ("fulfilled", "met", "completed", "done", "success",
                "on_time", "ontime", "outcome", "status", "result", "履约", "状态")
RESULT_LIST_KEYS = ("page_results", "results", "outcomes", "statuses",
                    "page_status", "marks", "page_outcomes", "逐页结果")
ROW_CONTAINER_KEYS = ("reviews", "records", "items", "entries", "reports",
                      "review_records", "review_items", "复盘记录", "复盘")
BATCH_LIST_KEYS = ("batches", "review_batches", "batch_list", "批次")
EQUIPMENT_KEYS = ("equipment", "equipment_id", "equipment_name", "device",
                  "device_id", "machine", "press", "equipment_model", "设备", "设备型号")

FULFILLED_WORDS = {
    "true", "1", "yes", "y", "ok", "okay", "pass", "passed", "success",
    "successful", "fulfilled", "fulfillment", "met", "done", "complete",
    "completed", "on_time", "ontime", "ontime", "准时", "按时", "履约",
    "已履约", "完成", "已完成", "达标", "合格", "通过",
}
UNFULFILLED_WORDS = {
    "false", "0", "no", "n", "fail", "failed", "failure", "missed", "missing",
    "late", "delayed", "rejected", "reject", "error", "err", "违约", "未履约",
    "未完成", "未达标", "不达标", "不合格", "超时", "迟到", "失败", "退回",
}


def valid_id(value, name):
    if not isinstance(value, str) or not ID_RE.fullmatch(value.strip()):
        raise BusinessError(f"{name} must be 1–80 chars of letters/digits/_.-:")
    return value.strip()


def normalize_month(value, default=None):
    """把 ``2026-12`` / ``202612`` / ``2026/12`` / ``2026-12-31`` 归一为 ``YYYY-MM``。"""
    if value is None:
        return default
    if type(value) is int:
        if 190001 <= value <= 220012:
            year, month = divmod(value, 100)
            if 1 <= month <= 12:
                return f"{year:04d}-{month:02d}"
        raise BusinessError(f"Invalid month: {value!r}")
    if not isinstance(value, str):
        raise BusinessError(f"Invalid month: {value!r}")
    text = value.strip()
    match = MONTH_RE.fullmatch(text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and 1900 <= year <= 2200:
            return text
        raise BusinessError(f"Invalid month: {value!r}")
    match = re.fullmatch(r"(\d{4})[-/]?(\d{1,2})(?:[-/]\d{1,2})?", text)
    if match and 1 <= int(match.group(2)) <= 12:
        return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}"
    raise BusinessError(f"Invalid month: {value!r}")


def _strict_int(value, name, *, minimum=0):
    # bool 是 int 子类，但序号/页数绝不接受布尔。
    if type(value) is not int or value < minimum:
        raise BusinessError(f"{name} must be an integer >= {minimum}")
    return value


def outcome_is_fulfilled(value):
    """把逐页履约状态归一为布尔；无法识别的状态直接报错（不静默吞页）。"""
    if type(value) is bool:
        return value
    if type(value) is int and not isinstance(value, bool):
        if value in (0, 1):
            return bool(value)
    if isinstance(value, str):
        word = value.strip().casefold()
        if word in FULFILLED_WORDS:
            return True
        if word in UNFULFILLED_WORDS:
            return False
    raise BusinessError(f"Unknown fulfillment outcome: {value!r}")


def _first_key(row, keys):
    for key in keys:
        if key in row and row[key] is not None:
            return key, row[key]
    return None, None


def _vendor_id(row):
    for key in VENDOR_KEYS:
        if key not in row or row[key] is None:
            continue
        value = row[key]
        if isinstance(value, dict):
            value = value.get("id") or value.get("vendor_id") or value.get("name")
        if isinstance(value, str) and value.strip():
            return valid_id(value, "vendor_id")
        if type(value) is int and not isinstance(value, bool):
            return valid_id(str(value), "vendor_id")
    raise BusinessError("Review row requires a vendor/factory id")


def _equipment(row):
    _, value = _first_key(row, EQUIPMENT_KEYS)
    if value is None:
        return None
    if isinstance(value, dict):
        value = value.get("id") or value.get("model") or value.get("name")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if len(value) > 80 or any(ord(ch) < 32 for ch in value):
        raise BusinessError("equipment tag must be 1–80 characters without control chars")
    return value


@dataclass(frozen=True)
class Entry:
    """一条归一后的复盘记录（同一承印商在某批中的一组页计数）。"""

    vendor_id: str
    pages: int
    fulfilled: int
    equipment: str | None = None


def canonical_entry(row):
    """把一条宽松的复盘行归一为 :class:`Entry`。

    支持三种粒度：

    1. 汇总行：``{"vendor_id": "VN-101", "pages": 320, "fulfilled_pages": 300}``；
    2. 逐页结果数组：``{"vendor_id": "VN-101", "page_results": [true, false, ...]}``；
    3. 单页行：``{"vendor_id": "VN-101", "fulfilled": true}``（页数按 1 计）。
    """
    if not isinstance(row, dict):
        raise BusinessError("Each review row must be an object")
    vendor = _vendor_id(row)
    equipment = _equipment(row)

    _, result_list = _first_key(row, RESULT_LIST_KEYS)
    _, pages_field = _first_key(row, PAGES_KEYS)
    # 兼容把逐页结果直接放在 pages 字段里的形态。
    if result_list is None and isinstance(pages_field, list):
        result_list = pages_field
    if isinstance(result_list, list):
        pages = len(result_list)
        if pages == 0:
            raise BusinessError(f"Review row for {vendor} has an empty page result list")
        fulfilled = sum(1 for outcome in result_list if outcome_is_fulfilled(outcome))
        _, explicit_pages = _first_key(row, PAGES_KEYS)
        _, explicit_fulfilled = _first_key(row, FULFILLED_KEYS)
        if type(explicit_pages) is int:
            pages = _strict_int(explicit_pages, "pages", minimum=1)
        if explicit_fulfilled is not None and type(explicit_fulfilled) is int:
            fulfilled = _strict_int(explicit_fulfilled, "fulfilled_pages")
        if not 0 <= fulfilled <= pages:
            raise BusinessError(f"fulfilled pages for {vendor} must be within 0..pages")
        return Entry(vendor, pages, fulfilled, equipment)

    _, pages_value = _first_key(row, PAGES_KEYS)
    _, fulfilled_value = _first_key(row, FULFILLED_KEYS)
    if pages_value is not None:
        pages = _strict_int(pages_value, "pages", minimum=1)
        if fulfilled_value is not None:
            if type(fulfilled_value) is not int:
                raise BusinessError("fulfilled_pages must be an integer")
            fulfilled = _strict_int(fulfilled_value, "fulfilled_pages")
        else:
            # 可能直接给了一个履约布尔/状态（配合 pages 表示整组结论）。
            _, outcome_value = _first_key(row, OUTCOME_KEYS)
            if outcome_value is None:
                raise BusinessError(f"Review row for {vendor} requires fulfilled page count")
            if type(outcome_value) is bool or isinstance(outcome_value, str) or (
                type(outcome_value) is int and outcome_value in (0, 1)
            ):
                fulfilled = pages if outcome_is_fulfilled(outcome_value) else 0
            else:
                raise BusinessError("fulfilled outcome must be boolean, status string or 0/1")
        if not 0 <= fulfilled <= pages:
            raise BusinessError(f"fulfilled pages for {vendor} must be within 0..pages")
        return Entry(vendor, pages, fulfilled, equipment)

    # 没有页数字段：按单页复盘行处理，履约状态字段决定这一页是否履约。
    _, outcome_value = _first_key(row, OUTCOME_KEYS)
    if outcome_value is None:
        raise BusinessError(f"Review row for {vendor} requires pages or a per-page outcome")
    fulfilled = 1 if outcome_is_fulfilled(outcome_value) else 0
    return Entry(vendor, 1, fulfilled, equipment)


@dataclass
class Batch:
    batch_id: str | None
    month: str | None
    entries: list[Entry]


def _row_list(value, name):
    if not isinstance(value, list) or not value:
        raise BusinessError(f"{name} must be a non-empty list of review rows")
    return value


def parse_batch(raw, default_month=None, *, require_id=False):
    """把一个批次对象归一为 :class:`Batch`。"""
    if not isinstance(raw, dict):
        raise BusinessError("Each review batch must be an object")
    batch_id = None
    for key in ("batch_id", "batch", "batch_no", "batch_number", "id"):
        if raw.get(key) is not None:
            batch_id = valid_id(raw[key], "batch_id")
            break
    if require_id and batch_id is None:
        raise BusinessError("Each review batch requires a batch_id for idempotent import")
    month = normalize_month(raw.get("month") or raw.get("period") or raw.get("month_label"),
                           default=default_month)
    if month is None:
        raise BusinessError("Review batch requires a month (YYYY-MM)")

    _, rows_value = _first_key(raw, ROW_CONTAINER_KEYS)
    if rows_value is None:
        # 兼容 {"batch_id": ..., "pages": [复盘行...]} 以及批次对象本身就是一条复盘行。
        pages_container = raw.get("pages")
        if isinstance(pages_container, list) and pages_container and \
                all(isinstance(item, dict) for item in pages_container):
            rows = pages_container
        else:
            rows = [raw]
    else:
        rows = _row_list(rows_value, "reviews")
    entries = [canonical_entry(row) for row in rows]
    if not entries:
        raise BusinessError("Review batch contains no review rows")
    return Batch(batch_id=batch_id, month=month, entries=entries)


def parse_payload(payload, default_month=None, *, require_batch_id=False):
    """把任意受支持的提交形态解析为批次列表。

    支持：单批次对象、``{"batches": [...]}``、批次数组、裸复盘行数组/单条行。
    解析阶段完成全部校验，保证调用方可以在一个事务里原子落库。
    """
    if isinstance(payload, list):
        if not payload:
            raise BusinessError("Review payload must contain at least one batch/row")
        # 数组元素若是批次对象（带批次号或行容器）按批次解析，否则整体视为裸复盘行。
        if all(isinstance(item, dict) and _is_batch_object(item) for item in payload):
            return [parse_batch(item, default_month, require_id=require_batch_id)
                    for item in payload]
        entries = [canonical_entry(item) for item in payload]
        month = normalize_month(default_month)
        return [Batch(batch_id=None, month=month, entries=entries)]

    if not isinstance(payload, dict):
        raise BusinessError("Review payload must be a JSON object or array")

    _, batch_list = _first_key(payload, BATCH_LIST_KEYS)
    if isinstance(batch_list, list):
        if not batch_list:
            raise BusinessError("batches must be a non-empty list")
        top_month = normalize_month(payload.get("month") or payload.get("period"),
                                    default=default_month)
        return [parse_batch(item, top_month, require_id=require_batch_id) for item in batch_list]

    if _is_batch_object(payload):
        return [parse_batch(payload, default_month, require_id=require_batch_id)]

    # 单个裸复盘行。
    entry = canonical_entry(payload)
    month = normalize_month(payload.get("month") or default_month)
    if month is None:
        raise BusinessError("Review row requires a month (YYYY-MM)")
    return [Batch(batch_id=None, month=month, entries=[entry])]


def _is_batch_object(obj):
    return any(obj.get(key) is not None for key in
               ("batch_id", "batch", "batch_no", "batch_number")) or \
        any(isinstance(obj.get(key), list) for key in ROW_CONTAINER_KEYS)


# ---------------------------------------------------------------------------
# 聚合与排名（纯函数，顺序无关）
# ---------------------------------------------------------------------------

@dataclass
class VendorTotals:
    vendor_id: str = ""
    pages: int = 0
    fulfilled: int = 0
    reports: int = 0
    equipment_pages: dict[str, int] = field(default_factory=dict)

    def add(self, entry: Entry):
        self.pages += entry.pages
        self.fulfilled += entry.fulfilled
        self.reports += 1
        if entry.equipment:
            self.equipment_pages[entry.equipment] = \
                self.equipment_pages.get(entry.equipment, 0) + entry.pages


def aggregate_entries(entries):
    """单遍扫描归一后的 :class:`Entry`，返回 ``vendor_id -> VendorTotals``。

    加法可交换，因此与批次/行的到达顺序无关；额外内存仅为厂数与设备标签数。
    """
    totals: dict[str, VendorTotals] = defaultdict(VendorTotals)
    for entry in entries:
        totals[entry.vendor_id].add(entry)
    return dict(totals)


def aggregate_review_rows(rows):
    """直接从宽松复盘行迭代器聚合（供文件复评与外部调用）。"""
    totals: dict[str, VendorTotals] = defaultdict(VendorTotals)
    for row in rows:
        entry = canonical_entry(row)
        totals[entry.vendor_id].add(entry)
    return dict(totals)


def wilson_lower_bound(fulfilled, pages, z=DEFAULT_Z):
    """比例的 Wilson 得分区间下界；样本越小、全中时下界越低，天然抑制小样本。"""
    if pages <= 0:
        return 0.0
    p = fulfilled / pages
    z2 = z * z
    denominator = 1.0 + z2 / pages
    center = (p + z2 / (2.0 * pages)) / denominator
    margin = (z / denominator) * math.sqrt(
        p * (1.0 - p) / pages + z2 / (4.0 * pages * pages))
    return max(0.0, center - margin)


def ranking_policy(value=None):
    """校验并补全排名策略；任何策略都不得破坏确定性。"""
    value = value or {}
    if not isinstance(value, dict):
        raise BusinessError("ranking policy must be an object")
    method = value.get("method", "wilson")
    if method not in RANK_METHODS:
        raise BusinessError(f"ranking method must be one of {','.join(RANK_METHODS)}")
    z = value.get("z", DEFAULT_Z)
    if type(z) not in (int, float) or isinstance(z, bool) or not math.isfinite(z) \
            or not 1.0 <= z <= 5.0:
        raise BusinessError("policy.z must be a finite number in [1, 5]")
    strength = value.get("prior_strength", DEFAULT_PRIOR_STRENGTH)
    if type(strength) is not int or isinstance(strength, bool) or not 0 <= strength <= 1_000_000:
        raise BusinessError("policy.prior_strength must be an integer in [0, 1000000]")
    min_pages = value.get("min_pages", 0)
    if type(min_pages) is not int or isinstance(min_pages, bool) or not 0 <= min_pages <= 10_000_000:
        raise BusinessError("policy.min_pages must be an integer in [0, 10000000]")
    prior_rate = value.get("prior_rate")
    if prior_rate is not None:
        if type(prior_rate) not in (int, float) or isinstance(prior_rate, bool) \
                or not math.isfinite(prior_rate) or not 0.0 <= prior_rate <= 1.0:
            raise BusinessError("policy.prior_rate must be a number in [0,1]")
    return {"method": method, "z": float(z), "prior_strength": strength,
            "min_pages": min_pages, "prior_rate": prior_rate}


def _score(totals: VendorTotals, policy: dict, global_rate: float):
    rate = totals.fulfilled / totals.pages if totals.pages else 0.0
    method = policy["method"]
    if method == "wilson":
        return wilson_lower_bound(totals.fulfilled, totals.pages, policy["z"])
    if method == "shrinkage":
        strength = policy["prior_strength"]
        if strength == 0:
            return rate
        prior = global_rate if policy["prior_rate"] is None else policy["prior_rate"]
        return (totals.fulfilled + prior * strength) / (totals.pages + strength)
    return rate


def rank_totals(totals, policy=None):
    """把聚合结果排成续约名单。

    排序键完全确定：先按是否达到 ``min_pages``，再按排名分（置信下界/收缩率/原始率）
    降序，再按原始履约率、页数降序，最后按厂号升序。
    """
    policy = ranking_policy(policy)
    all_pages = sum(item.pages for item in totals.values())
    all_fulfilled = sum(item.fulfilled for item in totals.values())
    global_rate = all_fulfilled / all_pages if all_pages else 0.0

    raw_scores = {
        vendor_id: _score(totals[vendor_id], policy, global_rate)
        for vendor_id in totals}
    items = []
    for vendor_id, totals_value in totals.items():
        rate = totals_value.fulfilled / totals_value.pages if totals_value.pages else 0.0
        score = raw_scores[vendor_id]
        eligible = totals_value.pages >= policy["min_pages"]
        items.append({
            "vendor_id": vendor_id,
            "pages": totals_value.pages,
            "fulfilled_pages": totals_value.fulfilled,
            "unfulfilled_pages": totals_value.pages - totals_value.fulfilled,
            "fulfillment_rate": round(rate, 6),
            "rank_score": round(score, 9),
            "score_method": policy["method"],
            "wilson_lower_bound": round(
                wilson_lower_bound(totals_value.fulfilled, totals_value.pages, policy["z"]), 9),
            "eligible": eligible,
            "reports": totals_value.reports,
            "equipment_pages": {eq: pages for eq, pages in sorted(
                totals_value.equipment_pages.items())},
        })
    # 排序使用未舍入的原始分数；舍入只影响输出，保证顺序与数值精度无关且确定。
    items.sort(key=lambda item: (
        not item["eligible"],
        -raw_scores[item["vendor_id"]],
        -item["fulfillment_rate"],
        -item["pages"],
        item["vendor_id"],
    ))
    for rank, item in enumerate(items, start=1):
        item["rank"] = rank
    return items


def _envelope(month, policy, items, batch_count):
    total_pages = sum(item["pages"] for item in items)
    total_fulfilled = sum(item["fulfilled_pages"] for item in items)
    if policy["method"] == "wilson":
        rule = "wilson95_lower_bound"
    elif policy["method"] == "shrinkage":
        rule = f"shrinkage_prior_strength_{policy['prior_strength']}"
    else:
        rule = "observed_rate"
    return {
        "month": month,
        "policy": policy,
        "items": items,
        "summary": {
            "vendors": len(items),
            "pages": total_pages,
            "fulfilled_pages": total_fulfilled,
            "unfulfilled_pages": total_pages - total_fulfilled,
            "fulfillment_rate": round(total_fulfilled / total_pages, 6) if total_pages else None,
            "batches": batch_count,
        },
        "ranking_rule": rule,
    }


def evaluate_reviews(rows, policy=None, month=None, *, batch_count=None):
    """文件/内存形态的端到端复评：宽松复盘行 -> 确定性续约名单。"""
    policy = ranking_policy(policy)
    if month is not None:
        month = normalize_month(month)
    totals = aggregate_review_rows(rows)
    return _envelope(month, policy, rank_totals(totals, policy), batch_count)


def evaluate_batches(batches, policy=None, month=None):
    """从归一后的 :class:`Batch` 列表复评（顺序无关）。"""
    policy = ranking_policy(policy)
    entries = [entry for batch in batches for entry in batch.entries]
    if month is None:
        months = {batch.month for batch in batches if batch.month}
        if len(months) == 1:
            month = next(iter(months))
    else:
        month = normalize_month(month)
    totals = aggregate_entries(entries)
    return _envelope(month, policy, rank_totals(totals, policy), len(batches))


# ---------------------------------------------------------------------------
# SQLite 持久化：幂等批次 + 不可变发布快照
# ---------------------------------------------------------------------------

def ingest_payload(db, payload, actor):
    """解析并在调用方事务内幂等写入一批/多批复盘数据。"""
    batches = parse_payload(payload, require_batch_id=True)
    return ingest_batches(db, batches, actor)


def ingest_batches(db, batches, actor):
    accepted, duplicates = [], []
    counted_pages = 0
    for batch in batches:
        if not batch.batch_id:
            raise BusinessError("Each review batch requires a batch_id for idempotent import")
        fingerprint = digest({
            "batch_id": batch.batch_id,
            "month": batch.month,
            "entries": [entry.__dict__ for entry in batch.entries],
        })
        existing = db.execute(
            "SELECT fingerprint FROM review_batches WHERE batch_id=?",
            (batch.batch_id,)).fetchone()
        if existing is not None:
            if existing["fingerprint"] != fingerprint:
                # 同号不同内容：拒绝整批；调用方事务回滚，已写入的其他批次也一并撤销。
                raise Conflict("Review batch id reused with different content",
                                details={"batch_id": batch.batch_id})
            duplicates.append(batch.batch_id)
            continue
        pages = sum(entry.pages for entry in batch.entries)
        vendors = {entry.vendor_id for entry in batch.entries}
        db.execute(
            "INSERT INTO review_batches(batch_id,month,fingerprint,payload,page_count,"
            "vendor_count,actor) VALUES (?,?,?,?,?,?,?)",
            (batch.batch_id, batch.month, fingerprint,
             dump({"batch_id": batch.batch_id, "month": batch.month,
                   "entries": [entry.__dict__ for entry in batch.entries]}),
             pages, len(vendors), actor))
        db.executemany(
            "INSERT INTO review_entries(month,batch_id,seq,vendor_id,pages,fulfilled,equipment) "
            "VALUES (?,?,?,?,?,?,?)",
            [(batch.month, batch.batch_id, seq, entry.vendor_id, entry.pages,
              entry.fulfilled, entry.equipment)
             for seq, entry in enumerate(batch.entries)])
        accepted.append(batch.batch_id)
        counted_pages += pages
    return {"accepted": accepted, "duplicates": duplicates,
            "batch_count": len(batches), "counted_pages": counted_pages}


def latest_month(db):
    row = db.execute("SELECT month FROM review_batches ORDER BY rowid DESC LIMIT 1").fetchone()
    return row["month"] if row else None


def draft_ranking(db, month=None, policy=None):
    """从已提交批次复评当前草稿（只读，不产生任何副作用）。"""
    policy = ranking_policy(policy)
    if month is None:
        month = latest_month(db)
    else:
        month = normalize_month(month)
    if month is None:
        return {"month": None, "policy": policy, "items": [],
                "summary": {"vendors": 0, "pages": 0, "fulfilled_pages": 0,
                            "unfulfilled_pages": 0, "fulfillment_rate": None, "batches": 0},
                "ranking_rule": "wilson95_lower_bound", "published_version": None}
    rows = db.execute(
        "SELECT vendor_id, SUM(pages) AS pages, SUM(fulfilled) AS fulfilled, "
        "COUNT(*) AS reports FROM review_entries WHERE month=? GROUP BY vendor_id",
        (month,)).fetchall()
    totals = {}
    for row in rows:
        totals[row["vendor_id"]] = VendorTotals(
            vendor_id=row["vendor_id"], pages=row["pages"],
            fulfilled=row["fulfilled"], reports=row["reports"])
    for row in db.execute(
            "SELECT vendor_id, equipment, SUM(pages) AS pages FROM review_entries "
            "WHERE month=? AND equipment IS NOT NULL AND equipment<>'' "
            "GROUP BY vendor_id, equipment", (month,)):
        totals.setdefault(row["vendor_id"], VendorTotals(row["vendor_id"]))
        totals[row["vendor_id"]].equipment_pages[row["equipment"]] = row["pages"]
    items = rank_totals(totals, policy)
    batch_count = db.execute(
        "SELECT COUNT(*) AS n FROM review_batches WHERE month=?", (month,)).fetchone()["n"]
    total_pages = sum(item["pages"] for item in items)
    total_fulfilled = sum(item["fulfilled_pages"] for item in items)
    live = live_release(db, month)
    return {
        "month": month, "policy": policy, "items": items,
        "summary": {"vendors": len(items), "pages": total_pages,
                    "fulfilled_pages": total_fulfilled,
                    "unfulfilled_pages": total_pages - total_fulfilled,
                    "fulfillment_rate": round(total_fulfilled / total_pages, 6)
                    if total_pages else None, "batches": batch_count},
        "ranking_rule": "wilson95_lower_bound" if policy["method"] == "wilson"
        else f"shrinkage_prior_strength_{policy['prior_strength']}"
        if policy["method"] == "shrinkage" else "observed_rate",
        "published_version": live["version"] if live else None,
    }


def renewal_checksum(items):
    # 对完整规范条目取摘要：发布时写入的 body 正是 dump(item)，
    # 回看时 load 回来再摘要必须逐字节一致；任何篡改都会改变摘要。
    return digest(items)


def get_release(db, version):
    from app.jsoncodec import integer
    integer(version, "version", 1)
    row = db.execute("SELECT * FROM renewal_releases WHERE version=?", (version,)).fetchone()
    if row is None:
        raise Missing("Renewal list version does not exist")
    return dict(row)


def stored_items(db, version, *, verify=True):
    release = get_release(db, version)
    rows = db.execute(
        "SELECT body FROM renewal_items WHERE version=? ORDER BY rank, vendor_id",
        (version,)).fetchall()
    items = [load_body(row["body"]) for row in rows]
    if verify and renewal_checksum(items) != release["checksum"]:
        raise Conflict("Renewal snapshot does not match its checksum",
                       details={"version": version})
    return items


def load_body(raw):
    from app.jsoncodec import load
    return load(raw)


def live_release(db, month):
    if month is None:
        row = db.execute(
            "SELECT r.* FROM renewal_live AS l JOIN renewal_releases AS r "
            "ON r.version=l.version ORDER BY r.version DESC LIMIT 1").fetchone()
        return dict(row) if row else None
    month = normalize_month(month)
    row = db.execute(
        "SELECT r.* FROM renewal_live AS l JOIN renewal_releases AS r "
        "ON r.version=l.version WHERE l.month=?", (month,)).fetchone()
    return dict(row) if row else None


def current_snapshot(db, month=None, *, verify=True):
    release = live_release(db, month)
    if release is None:
        return None
    items = stored_items(db, release["version"], verify=verify)
    return {"release": release, "items": items}


def all_versions(db, month=None):
    if month is None:
        rows = db.execute(
            "SELECT * FROM renewal_releases ORDER BY version DESC LIMIT 100").fetchall()
    else:
        month = normalize_month(month)
        rows = db.execute(
            "SELECT * FROM renewal_releases WHERE month=? ORDER BY version DESC LIMIT 100",
            (month,)).fetchall()
    current = {row["month"]: row["version"]
               for row in db.execute("SELECT month,version FROM renewal_live")}
    return [{**dict(row), "is_current": current.get(row["month"]) == row["version"]}
            for row in rows]


def publish(db, actor, body):
    """冻结某月当前草稿排名为不可变新版本，并把该月当前指针切到新版本。"""
    if not isinstance(body, dict):
        raise BusinessError("publish body must be an object")
    month = normalize_month(body.get("month"))
    if month is None:
        raise BusinessError("publish requires month (YYYY-MM)")
    policy = ranking_policy(body.get("policy"))
    draft = draft_ranking(db, month, policy)
    items = draft["items"]
    if not items:
        raise BusinessError(f"No review pages found for {month}; cannot publish empty list")
    checksum = renewal_checksum(items)
    policy_raw = dump(policy)

    expected = body.get("expected_version")
    if expected is not None:
        from app.jsoncodec import integer
        integer(expected, "expected_version", 1)
        live = live_release(db, month)
        observed = live["version"] if live else 0
        if observed != expected:
            raise Conflict("Renewal publication changed",
                           details={"month": month, "observed_version": observed})

    previous = live_release(db, month)
    if previous is not None and previous["checksum"] == checksum \
            and previous["policy"] == policy_raw:
        # 同内容同策略重复发布：幂等返回既有版本，不制造新版本。
        return {**previous, "created": False, "items": stored_items(db, previous["version"])}

    total_pages = draft["summary"]["pages"]
    total_fulfilled = draft["summary"]["fulfilled_pages"]
    reason = str(body.get("reason") or "month-end")[:40]
    version = db.execute(
        "INSERT INTO renewal_releases(month,parent,checksum,policy,item_count,total_pages,"
        "total_fulfilled,actor,reason) VALUES (?,?,?,?,?,?,?,?,?)",
        (month, previous["version"] if previous else None, checksum, policy_raw,
         len(items), total_pages, total_fulfilled, actor, reason)).lastrowid
    db.executemany(
        "INSERT INTO renewal_items(version,rank,vendor_id,body) VALUES (?,?,?,?)",
        [(version, item["rank"], item["vendor_id"], dump(item)) for item in items])
    db.execute(
        "INSERT INTO renewal_live(month,version) VALUES (?,?) "
        "ON CONFLICT(month) DO UPDATE SET version=excluded.version", (month, version))
    release = get_release(db, version)
    return {**release, "created": True, "items": items, "draft_summary": draft["summary"]}


def hand_over(db, actor, version):
    """把已发布版本标记为已交给触读组（只记录交接，绝不改写名单内容）。"""
    from app.jsoncodec import integer
    integer(version, "version", 1)
    release = get_release(db, version)
    db.execute(
        "UPDATE renewal_releases SET handed_at=CURRENT_TIMESTAMP, handed_by=? WHERE version=?",
        (actor, version))
    return {**get_release(db, version), "handed": True}


def rollback_live(db, actor, body):
    """把某月当前指针指回历史版本；历史快照本身原样保留。"""
    if not isinstance(body, dict):
        raise BusinessError("rollback body must be an object")
    from app.jsoncodec import integer
    target = integer(body.get("version"), "version", 1)
    release = get_release(db, target)
    month = normalize_month(body.get("month") or release["month"])
    if month != release["month"]:
        raise BusinessError("Target version belongs to a different month")
    current = live_release(db, month)
    expected = body.get("expected_version")
    if expected is not None:
        integer(expected, "expected_version", 1)
        observed = current["version"] if current else 0
        if observed != expected:
            raise Conflict("Renewal publication changed", details={"observed_version": observed})
    db.execute(
        "INSERT INTO renewal_live(month,version) VALUES (?,?) "
        "ON CONFLICT(month) DO UPDATE SET version=excluded.version", (month, target))
    return {**get_release(db, target), "created": False, "rolled_back_to": target,
            "previous_version": current["version"] if current else None}


# ---------------------------------------------------------------------------
# 内置演示数据：复现“十几页全中厂 vs 整月几百页稳定大厂”的修正前后对比
# ---------------------------------------------------------------------------

def demo_payload(month="2026-12"):
    """返回一个固定批次的演示提交（batch_id 固定，可安全重复导入）。"""
    return {"month": month, "batches": [
        {"batch_id": f"DEMO-{month}-B01", "month": month, "reviews": [
            {"vendor_id": "VN-101", "pages": 180, "fulfilled_pages": 174,
             "equipment": "zh-duplex-new"},
            {"vendor_id": "VN-102", "pages": 160, "fulfilled_pages": 146,
             "equipment": "zh-duplex-old"},
            {"vendor_id": "VN-201", "pages": 120, "fulfilled_pages": 108,
             "equipment": "old-press"},
        ]},
        {"batch_id": f"DEMO-{month}-B02", "month": month, "reviews": [
            {"vendor_id": "VN-101", "pages": 168, "fulfilled_pages": 162,
             "equipment": "zh-duplex-new"},
            {"vendor_id": "VN-102", "pages": 120, "fulfilled_pages": 112,
             "equipment": "zh-duplex-old"},
            {"vendor_id": "VN-201", "pages": 260, "fulfilled_pages": 244,
             "equipment": "new-press"},
            {"vendor_id": "VN-301", "pages": 200, "fulfilled_pages": 162,
             "equipment": "en-new"},
        ]},
        # 上月问题厂：只有十几页复盘且一批全中。
        {"batch_id": f"DEMO-{month}-B03", "month": month, "reviews": [
            {"vendor_id": "VN-900", "pages": 12, "fulfilled_pages": 12,
             "equipment": "small-shop"},
        ]},
        {"batch_id": f"DEMO-{month}-B04", "month": month, "reviews": [
            {"vendor_id": "VN-101", "pages": 138, "fulfilled_pages": 132,
             "equipment": "zh-duplex-new"},
        ]},
    ]}


# 同一套契约的直观别名，便于脚本/外部评测按业务命名调用。
build_renewal_list = evaluate_reviews
rank_review_rows = evaluate_reviews
compute_renewal_ranking = evaluate_reviews
ingest_review_batches = ingest_payload
publish_renewal_list = publish
current_renewal_list = current_snapshot
list_renewal_versions = all_versions
renewal_ranking = evaluate_reviews
