"""``python3 -m app renewal ...`` 子命令处理与复盘文件加载。

文件复评路径不经过数据库，可直接对十万页批次文件做确定性排名；
导入/发布/回看走 :class:`app.service.CatalogService` 的事务与权限。
"""

import json
import sys
from pathlib import Path

from app import renewal
from app.errors import BusinessError
from app.jsoncodec import load


def load_review_file(path):
    """读取复盘提交文件：支持普通 JSON、JSON 数组与 JSONL（逐行 JSON）。

    不受 HTTP 1 MiB 请求体上限约束，因为月底复评文件可能包含十万页。
    """
    if path == "-":
        raw = sys.stdin.buffer.read()
        source = "stdin"
    else:
        try:
            raw = Path(path).read_bytes()
        except OSError as error:
            raise BusinessError(f"Cannot read review file {path}: {error}") from error
        source = path
    if not raw.strip():
        raise BusinessError("Review file is empty")
    try:
        return load(raw)
    except BusinessError:
        pass
    # 退化为 JSONL：每行一个 JSON 对象（批次或复盘行）。
    lines = []
    for line_no, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            lines.append(json.loads(line))
        except ValueError as error:
            raise BusinessError(f"Malformed JSON on line {line_no} of {source}") from error
    if not lines:
        raise BusinessError(f"Review file {source} contains no JSON values")
    return lines


def policy_from_args(args):
    policy = {}
    for flag, field in (("method", "method"), ("z", "z"),
                        ("prior_strength", "prior_strength"), ("min_pages", "min_pages")):
        value = getattr(args, flag, None)
        if value is not None:
            policy[field] = value
    return policy


def handle_renewal(args, service, actor):
    action = args.renewal_command
    if action == "import":
        payload = load_review_file(args.input)
        return service.renewal_import(actor, payload, args.key)

    if action == "rank":
        policy = policy_from_args(args) or None
        if args.input:
            payload = load_review_file(args.input)
            batches = renewal.parse_payload(payload, default_month=args.month,
                                            require_batch_id=False)
            return renewal.evaluate_batches(batches, policy, args.month)
        return service.renewal_evaluate(actor, {"month": args.month, "policy": policy})

    if action == "publish":
        body = {}
        if args.input:
            loaded = load_review_file(args.input)
            if not isinstance(loaded, dict):
                raise BusinessError("Publish input must be a JSON object with month/policy")
            body = loaded
        if args.month:
            body["month"] = args.month
        overrides = policy_from_args(args)
        if overrides:
            existing = body.get("policy")
            body["policy"] = {**(existing if isinstance(existing, dict) else {}), **overrides}
        if args.expected_version is not None:
            body["expected_version"] = args.expected_version
        return service.renewal_publish(actor, body, args.key)

    if action == "current":
        return service.renewal_current(actor, args.month)

    if action == "versions":
        return service.renewal_versions(actor, args.month)

    if action == "show":
        return service.renewal_show(actor, args.version)

    if action == "handover":
        return service.renewal_handover(actor, args.version, args.key)

    if action == "rollback":
        body = {"version": args.version}
        if args.month:
            body["month"] = args.month
        return service.renewal_rollback(actor, body, args.key)

    if action == "demo":
        return service.renewal_demo(actor)

    raise BusinessError(f"Unknown renewal command: {action}")
