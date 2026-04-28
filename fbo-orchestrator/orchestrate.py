#!/usr/bin/env python3
"""fbo-orchestrator/orchestrate.py — 端到端 FBO 决策入口.

四种 mode 出统一 plan.json (list_pending 的 emit_plan 同结构), 直接喂 create_fbo_plan.py:
  1. safety_days       — 4180 /api/rows[].FBO安全天数, 算每集群 gap
  2. force_dispatch    — 跳到老 ozon-restock-force-dispatch skill (Bitable HITL), 不出 plan.json
  3. manual_matrix     — 用户给 {SKU: 总箱数}, 按各集群 need_pieces 占比分摊
  4. missing_sku_top_up — 4180 inventory==0 的 SKU + 4181 plan.allocations 件数

用法:
  python3 orchestrate.py --mode safety_days       --account 丝绸生活 --skus Q_MeiGongDao-HeiSe-Free,Q_ChongQiZui-HuangSe-Free --out /tmp/orch_plan.json
  python3 orchestrate.py --mode manual_matrix     --account 丝绸生活 --boxes 'Q_MeiGongDao-HeiSe-Free=24' --out /tmp/orch_plan.json
  python3 orchestrate.py --mode missing_sku_top_up --account 丝绸生活                                     --out /tmp/orch_plan.json
  python3 orchestrate.py --mode force_dispatch    --account 丝绸生活
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date


API_4180 = "http://127.0.0.1:4180"
API_4181 = "http://127.0.0.1:4181"
DEFAULT_BOX_SIZE = 300
DEFAULT_SOURCE = "ЖУКОВСКИЙ_РФЦ"
DEFAULT_DROPOFF = "ЩЕРБИНКА"


def _get(url: str, params: dict | None = None, timeout: int = 30) -> dict:
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _floor_box(pieces: int, box_size: int) -> int:
    """整箱 floor + 残箱 ≥ box/2 规则.

    残箱 < box/2 砍掉; ≥ box/2 进位为整箱 (但用户硬规则一般是 floor; 跟现有 create_fbo_plan 入口一致, 按 floor + 残箱保留语义实现).
    实际用户规则 (`feedback_partial_box_residue_rule.md`): 残箱必须 ≥ box/2, 否则 floor 砍掉.
    """
    if pieces <= 0:
        return 0
    full = pieces // box_size
    rem = pieces % box_size
    if rem == 0:
        return full * box_size
    if rem < box_size // 2:
        return full * box_size
    return (full + 1) * box_size


def fetch_4180_rows(date_str: str, sku: str) -> list[dict]:
    data = _get(f"{API_4180}/api/rows", {"date": date_str, "sku": sku})
    return data.get("rows", []) or []


def fetch_4180_inventory(date_str: str, sku: str) -> float:
    data = _get(f"{API_4180}/api/overseas_inventory", {"date": date_str, "sku": sku})
    return float(data.get("value", 0) or 0)


def fetch_4181_plans(account: str) -> list[dict]:
    """4181 /plans, status=approved/dispatched 视为有效 cap."""
    data = _get(f"{API_4181}/plans", {"account": account, "limit": 500})
    if isinstance(data, dict):
        data = data.get("plans") or data.get("items") or []
    return data or []


def fetch_4181_plan_detail(plan_id: str) -> dict:
    return _get(f"{API_4181}/plans/{plan_id}")


# ============================================================
# Mode 1: safety_days
# ============================================================
def mode_safety_days(account: str, skus: list[str], date_str: str, box_size: int) -> dict:
    matrix: dict[str, dict[str, int]] = defaultdict(dict)
    for sku in skus:
        rows = fetch_4180_rows(date_str, sku)
        for r in rows:
            cluster = r.get("集群", "")
            if not cluster:
                continue
            safety_days = int(r.get("FBO安全天数", 0) or 0)
            daily = float(r.get("每日销量", 0) or 0)
            on_shelf = float(r.get("FBO上架数量(万)", 0) or 0)
            in_transit = float(r.get("FBO越库在途数量(万)", 0) or 0)
            target = safety_days * daily
            gap = max(0, target - on_shelf - in_transit)
            effective = _floor_box(int(gap), box_size)
            if effective > 0:
                matrix[cluster][sku] = effective
    return {
        "source_warehouse_keyword": DEFAULT_SOURCE,
        "drop_off_keyword": DEFAULT_DROPOFF,
        "matrix": dict(matrix),
    }


# ============================================================
# Mode 2: manual_matrix
# ============================================================
def parse_boxes_arg(s: str) -> dict[str, int]:
    """'sku1=24,sku2=12' → {'sku1': 24, 'sku2': 12}."""
    out: dict[str, int] = {}
    for kv in s.split(","):
        kv = kv.strip()
        if not kv:
            continue
        if "=" not in kv:
            raise ValueError(f"--boxes 格式: SKU=N, 收到 {kv!r}")
        k, v = kv.split("=", 1)
        out[k.strip()] = int(v.strip())
    return out


def mode_manual_matrix(account: str, boxes_map: dict[str, int], date_str: str, box_size: int) -> dict:
    """用户给 {SKU: 总箱数}, 按 4180 决策模型 (Phase1 need + Phase2 daily_sales) 分配各集群.

    跟 restock_planner.py 决策模型一致:
      Phase1 — 各集群按 need_pieces 上限填 (need 大优先), 总和 ≤ sum_need
      Phase2 — total_pieces - phase1_total 余量按 daily_sales 占比分到 ALL 有销量集群
      合并后整箱 floor (≥ box/2 残保留, 否则砍)
    避免单集群独吞: phase2 让所有有销量的集群都拿到比例件数, 不再"砸单".
    """
    matrix: dict[str, dict[str, int]] = defaultdict(dict)
    for sku, total_boxes in boxes_map.items():
        total_pieces = total_boxes * box_size
        rows = fetch_4180_rows(date_str, sku)
        if not rows:
            print(f"[warn] SKU {sku}: 4180 无 rows, 跳过", file=sys.stderr)
            continue

        # Phase 1: 按 need_pieces 占比分 (上限 sum_need)
        sum_need = sum(float(r.get("集群需补货数量", 0) or 0) for r in rows)
        phase1_alloc: dict[str, float] = {}
        phase1_total = 0.0
        if sum_need > 0:
            phase1_target = float(min(total_pieces, sum_need))
            for r in rows:
                need = float(r.get("集群需补货数量", 0) or 0)
                if need <= 0:
                    continue
                share = need / sum_need
                pieces = phase1_target * share
                pieces = min(pieces, need)  # 单集群不超 need
                if pieces > 0:
                    cl = r.get("集群", "")
                    if cl:
                        phase1_alloc[cl] = phase1_alloc.get(cl, 0) + pieces
                        phase1_total += pieces

        # Phase 2: 余量按 daily_sales 比例分到 ALL 有销量集群
        remaining = float(total_pieces) - phase1_total
        phase2_alloc: dict[str, float] = {}
        sum_daily = sum(float(r.get("每日销量", 0) or 0) for r in rows)
        if remaining > 0 and sum_daily > 0:
            for r in rows:
                daily = float(r.get("每日销量", 0) or 0)
                if daily <= 0:
                    continue
                share = daily / sum_daily
                pieces = remaining * share
                if pieces > 0:
                    cl = r.get("集群", "")
                    if cl:
                        phase2_alloc[cl] = phase2_alloc.get(cl, 0) + pieces

        # 合并 phase1 + phase2, 整箱 floor (大→小排序, 大集群先拿整箱)
        per_cluster = {
            cl: phase1_alloc.get(cl, 0) + phase2_alloc.get(cl, 0)
            for cl in set(phase1_alloc) | set(phase2_alloc)
        }
        if not per_cluster:
            print(f"[warn] SKU {sku}: 4180 既无 need 也无 daily_sales, 跳过", file=sys.stderr)
            continue
        sorted_cl = sorted(per_cluster.items(), key=lambda kv: -kv[1])
        used = 0
        for cluster, raw in sorted_cl:
            raw_int = int(round(raw))
            effective = _floor_box(raw_int, box_size)
            if effective <= 0:
                continue
            # 不超 total_pieces (累计)
            if used + effective > total_pieces:
                cap = total_pieces - used
                effective = (cap // box_size) * box_size
            if effective <= 0:
                continue
            matrix[cluster][sku] = matrix[cluster].get(sku, 0) + effective
            used += effective
        if used < total_pieces:
            print(f"[info] SKU {sku}: 实分 {used}/{total_pieces} (差 {total_pieces - used} 件; 整箱+残 ≥ box/2 规则)", file=sys.stderr)
    return {
        "source_warehouse_keyword": DEFAULT_SOURCE,
        "drop_off_keyword": DEFAULT_DROPOFF,
        "matrix": dict(matrix),
    }


# ============================================================
# Mode 3: missing_sku_top_up
# ============================================================
def mode_missing_sku_top_up(account: str, date_str: str, box_size: int) -> dict:
    plans = fetch_4181_plans(account)
    sku_to_plan: dict[str, dict] = {}
    for meta in plans:
        sku = meta.get("sku")
        if not sku:
            continue
        if meta.get("status") not in ("approved", "dispatched"):
            continue
        prev = sku_to_plan.get(sku)
        if prev is None or (meta.get("created_at", "") > prev.get("created_at", "")):
            sku_to_plan[sku] = meta
    matrix: dict[str, dict[str, int]] = defaultdict(dict)
    for sku, meta in sku_to_plan.items():
        try:
            inv = fetch_4180_inventory(date_str, sku)
        except Exception as e:
            print(f"[warn] 4180 inventory {sku}: {e}, 当作有货跳过", file=sys.stderr)
            continue
        if inv > 0:
            continue  # 海外仓有货, 不强补
        try:
            detail = fetch_4181_plan_detail(meta["plan_id"])
        except Exception as e:
            print(f"[warn] 4181 plan detail {meta['plan_id']}: {e}", file=sys.stderr)
            continue
        for a in detail.get("allocations", []) or []:
            cluster = a.get("cluster", "")
            pieces = int(a.get("pieces") or 0)
            if not cluster or pieces <= 0:
                continue
            effective = _floor_box(pieces, box_size)
            if effective > 0:
                matrix[cluster][sku] = matrix[cluster].get(sku, 0) + effective
    return {
        "source_warehouse_keyword": DEFAULT_SOURCE,
        "drop_off_keyword": DEFAULT_DROPOFF,
        "matrix": dict(matrix),
    }


# ============================================================
# Mode 4: force_dispatch (跳到老 skill)
# ============================================================
def mode_force_dispatch(account: str) -> int:
    print(
        f"[force_dispatch] 此 mode 走老 ozon-restock-force-dispatch skill (Bitable HITL).\n"
        f"在 Claude session 里调:\n"
        f"  /ozon-restock-force-dispatch  --account {account}\n"
        f"该 skill 内部: POST 4181 /decide/batch + force_all_overseas=true → Bitable 审批 → pull → 自动 transition approved → dispatched.",
        file=sys.stderr,
    )
    return 0


# ============================================================
# Main
# ============================================================
def main() -> int:
    p = argparse.ArgumentParser(prog="orchestrate.py", description="FBO 端到端发货决策入口 (4 mode)")
    p.add_argument("--mode", required=True, choices=["safety_days", "manual_matrix", "missing_sku_top_up", "force_dispatch"])
    p.add_argument("--account", default="丝绸生活")
    p.add_argument("--skus", default="", help="逗号分隔; safety_days 模式必填")
    p.add_argument("--boxes", default="", help="manual_matrix 必填: SKU=总箱数,SKU2=N")
    p.add_argument("--date", default="", help="YYYY/MM/DD; 默认今日")
    p.add_argument("--box-size", type=int, default=DEFAULT_BOX_SIZE)
    p.add_argument("--out", default="/tmp/orch_plan.json")
    p.add_argument("--source-warehouse-keyword", default=DEFAULT_SOURCE)
    p.add_argument("--drop-off-keyword", default=DEFAULT_DROPOFF)
    args = p.parse_args()

    date_str = args.date or date.today().strftime("%Y/%m/%d")

    if args.mode == "force_dispatch":
        return mode_force_dispatch(args.account)

    if args.mode == "safety_days":
        if not args.skus:
            p.error("--skus 必填 (safety_days 模式)")
        skus = [s.strip() for s in args.skus.split(",") if s.strip()]
        plan = mode_safety_days(args.account, skus, date_str, args.box_size)
    elif args.mode == "manual_matrix":
        if not args.boxes:
            p.error("--boxes 必填 (manual_matrix 模式)")
        boxes_map = parse_boxes_arg(args.boxes)
        plan = mode_manual_matrix(args.account, boxes_map, date_str, args.box_size)
    elif args.mode == "missing_sku_top_up":
        plan = mode_missing_sku_top_up(args.account, date_str, args.box_size)
    else:
        p.error(f"未知 mode {args.mode}")
        return 2

    plan["source_warehouse_keyword"] = args.source_warehouse_keyword
    plan["drop_off_keyword"] = args.drop_off_keyword

    matrix = plan["matrix"]
    total_clusters = len(matrix)
    total_pieces = sum(q for cl in matrix.values() for q in cl.values())
    total_skus = len({sku for cl in matrix.values() for sku in cl})

    print(f"=== {args.mode} → {args.out} ===")
    print(f"  集群: {total_clusters}, SKU: {total_skus}, 总件数: {total_pieces}")
    if total_clusters == 0:
        print("[warn] matrix 为空, 无可发. 看上面 stderr 提示.", file=sys.stderr)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)
    print(f"[done] 已写: {args.out}")
    print(f"  下一步: cd /Users/mac/Documents/ozns/丝绸生活/海外仓发货表/2026-04-23海外仓发货 && \\\n         python3 create_fbo_plan.py --config {args.out} --box-size {args.box_size} --account {args.account}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
