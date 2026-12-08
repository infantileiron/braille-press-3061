# 月底承印商续约排名

每月底把本月**整月复盘页数**汇总为承印商履约率，并生成下月续约排名单。
本能力是 `app.renewal` 模块，复用项目的 SQLite/WAL 存储、结构化错误、
角色权限、审计日志与幂等请求表，只使用 Python 标准库。

## 要解决的问题

上月名单让一家只有十几页复盘、履约率满格的厂排第一，次月实际只有八成多，
整月几百页、表现稳定的大厂反被压下。本月的硬性要求：

1. 按整月复盘页数汇总，给出续约名单与履约率；
2. 复盘分批到达、同一家多次上报，批次/提交顺序不同结果必须一致；
3. 页数少的厂不能靠“一批全中”压过整月几百页稳定的厂；
4. 十万页复评 ≤ 2 秒、内存峰值 ≤ 256 MiB；
5. 已交给触读组的名单不可被新批次改动，月底发布后才换版；
6. 复评中途重试同一批不重复计页；
7. 旧名单能按版本原样回看。

## 复盘数据契约

提交体支持三种形态，字段名提供常见别名（`vendor_id/factory_id/承印商`、
`pages/page_count/页数`、`fulfilled_pages/met_pages/履约页数` 等）：

```json
{
  "month": "2026-12",
  "batches": [
    {
      "batch_id": "RB-202612-001",
      "month": "2026-12",
      "reviews": [
        {"vendor_id": "VN-101", "pages": 180, "fulfilled_pages": 174,
         "equipment": "zh-duplex-new"},
        {"vendor_id": "VN-201", "pages": 120, "fulfilled_pages": 108,
         "equipment": "old-press"}
      ]
    }
  ]
}
```

- `batch_id` 是批级幂等键（1–80 字符）。同一 `batch_id` 重放且内容归一化摘要
  相同 → 记为 `duplicates`，不写页；同号不同内容 → `409 conflict`，
  整个提交在一个事务里回滚。
- 复盘行支持三种粒度：汇总页计数（`pages` + `fulfilled_pages`）、
  逐页结果数组（`page_results: [true, "fulfilled", false, ...]`）、
  单页行（`{"vendor_id": "V", "fulfilled": true}`，按 1 页计）。
- `equipment` 只是留痕维度（如换设备前后的 `old-press`/`new-press`）。
  换过设备的旧记录**仍计入整月口径**，并在结果的 `equipment_pages` 中
  按设备标签拆分，不会被丢弃或当成新厂。
- `month` 格式 `YYYY-MM`（也接受 `202612`、`2026/12` 等写法）；不同月份
  的批次与名单互相隔离。

## 排名方法

每家厂的原始履约率按页面加权：

```
fulfillment_rate = Σ fulfilled_pages / Σ pages
```

原始率如实输出（保留 6 位小数），但**默认排序分**是该比例的 Wilson 95%
置信下界（`rank_score`，同时输出 `wilson_lower_bound`）：

```
center = (p + z²/(2n)) / (1 + z²/n)
half   = z / (1 + z²/n) · sqrt(p(1-p)/n + z²/(4n²))
score  = center - half
```

样本页数越小，置信区间越宽、下界越低。例如 12 页全中的下界约 `0.758`，
而 420 页履约 400（95.2%）的大厂下界约 `0.94+`，因此十几页全中厂不可能
仅凭一批全中占据榜首；当小厂真的积累到几百页稳定高履约（如补发 500 页
495 履约），其下界自然升高并合法登顶——机制只惩罚小样本不确定性，
不永久压低任何厂。

排序键完全确定：`eligible`（`pages >= policy.min_pages`，默认 0）→
排名分降序 → 原始率降序 → 页数降序 → `vendor_id` 升序。策略可切换
`method=wilson|shrinkage|rate`、`z`、`prior_strength`、`prior_rate`、
`min_pages`；`rate` 即上月的原始率口径，保留用于对照。

## 命令行

```sh
# 直接对文件复评（不碰数据库，适合月底大规模复评；支持 JSON / JSON 数组 / JSONL）
python3 -m app renewal rank examples/renewal-batches.json --month 2026-12

# 导入批次（幂等；--key 是请求级幂等键，可选）
python3 -m app renewal import examples/renewal-batches.json --key rb-202612-import

# 从库中草稿复评
python3 -m app renewal rank --month 2026-12

# 月底冻结发布（可带策略与乐观锁 expected_version）
python3 -m app renewal publish --month 2026-12 --key rb-202612-publish
python3 -m app renewal publish body.json --key rb-pub

# 交给触读组登记 / 查看当前名单 / 历史版本 / 原样回看旧版
python3 -m app renewal handover 1 --key hand-1
python3 -m app renewal current --month 2026-12
python3 -m app renewal versions --month 2026-12
python3 -m app renewal show 1

# 把某月当前指针指回历史版本（快照内容不变）
python3 -m app renewal rollback 1 --month 2026-12 --key rb-rollback

# 内置演示（固定批次号，可重复运行）
python3 -m app renewal demo
```

`renew` 是 `renewal` 的别名。读命令需要 `search` 权限（viewer 即可），
导入需要 `edit`，发布/交接/回滚需要 `publish`。

## HTTP 接口

鉴权与错误格式同主服务（`Authorization: Bearer …`，400/401/403/404/409）。
变更请求建议带 `Idempotency-Key`。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/renewal/import` | 导入批次体（单批/`{"batches":[...]}`/数组），批级幂等 |
| POST | `/v1/renewal/evaluate` | `{month, policy}` 只读复评草稿排名 |
| POST | `/v1/renewal/publish` | 冻结发布某月名单，返回含 `items` 的版本 |
| POST | `/v1/renewal/handover` | `{version}` 登记已交给触读组 |
| POST | `/v1/renewal/rollback` | `{version, month?}` 当前指针回指历史版 |
| POST | `/v1/renewal/demo` | 写入演示数据并发布 |
| GET | `/v1/renewal/current?month=YYYY-MM` | 当前已发布名单（带校验和校验） |
| GET | `/v1/renewal/versions?month=YYYY-MM` | 版本元数据与 `is_current` |
| GET | `/v1/renewal/show?version=N` | 原样返回历史名单条目并校验摘要 |

HTTP 请求体受全局 1 MiB 上限约束；十万页级文件复评请使用 CLI 文件模式
或直接调用 `app.renewal` 的 Python API。

## 冻结与历史

- 批次落库在 `review_batches` / `review_entries`；发布把当时排名逐条写入
  `renewal_items`，并在 `renewal_releases` 记录 `checksum`、策略、页数与
  操作人，`renewal_live` 维护每个月的当前版本指针。
- 发布后再导入的批次只进入草稿表；`current` 与 `show` 读取的是不可变快照，
  并重新计算摘要，存储被改写会返回 `409 conflict`。
- 同月份同内容同策略重复发布返回同一版本（`created=false`），不产生空版本。
- `handover` 只记录交接时间/人，不修改名单内容；`rollback` 只移动指针，
  旧快照始终可 `show` 原样回看。

## 规模预算

`scripts/bench_renewal.py` 用 10 万条单页复盘行自检：

| 路径 | 耗时 | 峰值 RSS |
|---|---|---|
| 纯函数单遍聚合复评 | ~0.13 s | ~38 MiB |
| CLI 文件复评（含解释器与 4.2 MiB JSON 解析） | ~0.22 s | ~60 MiB |
| SQLite 聚合复评（10 万行已落库） | ~0.02 s | 进程峰值 < 90 MiB |

预算为 ≤ 2 s、≤ 256 MiB，均有充足余量。聚合是 O(复盘行) 单遍扫描，
额外内存与承印商数、设备标签数同阶；SQL 路径用 `GROUP BY` 下推求和。

## 测试

`tests/test_renewal.py`（20 个用例）覆盖：头条事故排序、顺序/打乱一致性、
多批合并与换设备旧记录、逐页/别名形态、非法输入、策略切换、批次重试幂等、
同号冲突整批回滚、发布冻结与迟到批次、旧版原样回看、校验和篡改、月份隔离、
角色权限、请求幂等键、交接与回滚、CLI 全流程与 JSONL、HTTP 流程与鉴权、
十万页 2 秒预算。全套 `python3 -m pytest`（或 `python3 -m unittest`）共 63 个用例通过。
