"""核心业务：CSV 校验、跨批分组（连通分量）、核查、撤回重算、发布快照、
图块换报与未检出极限核对。"""
import csv
import io
import json
import math
import re
from collections import Counter
from datetime import datetime

from . import db

# 质检标记视为“合格”的取值（大小写不敏感），其余一律按不合格处理
QC_PASS_VALUES = {"PASS", "OK", "1", "TRUE", "YES"}

COLUMN_ALIASES = {
    "x": {"x"},
    "y": {"y"},
    "obs_time": {"obs_time", "time", "datetime", "timestamp", "observed_at"},
    "mag": {"mag", "magnitude"},
    "qc": {"qc", "qc_flag", "quality", "quality_flag", "flag"},
}
REQUIRED_FIELDS = ["x", "y", "obs_time", "mag", "qc"]


def qc_is_pass(value):
    return value.strip().upper() in QC_PASS_VALUES


# ---------------------------------------------------------------- CSV 校验

def validate_csv(text):
    """返回 (rows, errors)。任何错误都导致整批退回。"""
    try:
        records = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        return None, [f"CSV 解析失败：{exc}"]
    records = [r for r in records if any((c or "").strip() for c in r)]
    if not records:
        return None, ["CSV 文件为空"]

    header = [(h or "").strip().lower() for h in records[0]]
    col = {}
    for field, aliases in COLUMN_ALIASES.items():
        for i, h in enumerate(header):
            if h in aliases:
                col[field] = i
                break
    missing = [f for f in REQUIRED_FIELDS if f not in col]
    if missing:
        return None, ["缺少必需列：" + "、".join(missing) + "（需要列：x, y, obs_time, mag, qc）"]

    errors, rows, seen = [], [], {}
    for ln, rec in enumerate(records[1:], start=2):
        if len(rec) != len(header):
            errors.append(f"第{ln}行：字段数 {len(rec)} 与表头 {len(header)} 不一致")
            continue
        val = {f: (rec[i] or "").strip() for f, i in col.items()}
        empty = [f for f in REQUIRED_FIELDS if val[f] == ""]
        if empty:
            errors.append(f"第{ln}行：缺字段 {'、'.join(empty)}")
            continue
        try:
            x = float(val["x"])
            y = float(val["y"])
        except ValueError:
            errors.append(f"第{ln}行：坐标不是数值（x={val['x']!r}, y={val['y']!r}）")
            continue
        try:
            mag = float(val["mag"])
        except ValueError:
            errors.append(f"第{ln}行：星等不是数值（{val['mag']!r}）")
            continue
        t = val["obs_time"]
        try:
            datetime.fromisoformat(t[:-1] + "+00:00" if t.endswith("Z") else t)
        except ValueError:
            errors.append(f"第{ln}行：观测时刻无法解析（{t!r}）")
            continue
        key = (x, y)
        if key in seen:
            errors.append(f"第{ln}行：坐标 ({x}, {y}) 与第{seen[key]}行重复")
            continue
        seen[key] = ln
        rows.append({"x": x, "y": y, "obs_time": t, "mag": mag,
                     "qc": val["qc"], "qc_pass": qc_is_pass(val["qc"])})
    if errors:
        return None, errors
    if not rows:
        return None, ["没有数据行"]
    return rows, []


def format_errors(errors, limit=8):
    shown = errors[:limit]
    suffix = f" …共 {len(errors)} 处问题" if len(errors) > limit else ""
    return "；".join(shown) + suffix


# ---------------------------------------------------------------- 分组

def connected_components(obs, radius):
    """跨批观测距离不超过半径则直接相连；间接相连归为一组（并查集）。
    仅保留规模 >= 2 的组；同批观测之间不直接连边。"""
    parent = {o["id"]: o["id"] for o in obs}

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    r2 = radius * radius
    n = len(obs)
    for i in range(n):
        oi = obs[i]
        for j in range(i + 1, n):
            oj = obs[j]
            if oi["batch_id"] == oj["batch_id"]:
                continue  # 同批不直接相连
            dx = oi["x"] - oj["x"]
            dy = oi["y"] - oj["y"]
            if dx * dx + dy * dy <= r2:
                union(oi["id"], oj["id"])

    comps = {}
    for o in obs:
        comps.setdefault(find(o["id"]), []).append(o)
    return [members for members in comps.values() if len(members) >= 2]


def group_stats(members, mag_threshold):
    counts = Counter(m["batch_id"] for m in members)
    n_batches = len(counts)
    has_conflict = any(v > 1 for v in counts.values())
    all_qc = all(m["qc_pass"] for m in members)
    mags = [m["mag"] for m in members]
    mag_range = max(mags) - min(mags)
    selected = (n_batches >= 3 and not has_conflict and all_qc
                and mag_range >= mag_threshold)
    return {
        "n_obs": len(members),
        "n_batches": n_batches,
        "has_conflict": int(has_conflict),
        "all_qc": int(all_qc),
        "mag_range": mag_range,
        "selected": int(selected),
    }


def insert_group(conn, review_id, origin, radius, mag_threshold, members, now):
    stats = group_stats(members, mag_threshold)
    group_no = db.next_seq(conn, "group")
    cur = conn.execute(
        """INSERT INTO groups(group_no, review_id, origin, radius, mag_threshold,
                              n_obs, n_batches, has_conflict, all_qc, mag_range,
                              selected, active, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?)""",
        (group_no, review_id, origin, radius, mag_threshold,
         stats["n_obs"], stats["n_batches"], stats["has_conflict"],
         stats["all_qc"], stats["mag_range"], stats["selected"], now))
    gid = cur.lastrowid
    conn.executemany(
        "INSERT INTO group_members(group_id, observation_id) VALUES (?,?)",
        [(gid, m["id"]) for m in members])
    return gid


def reasons(group):
    """未入选原因（用于页面展示）。"""
    out = []
    if group["has_conflict"]:
        out.append("同批冲突")
    if group["n_batches"] < 3:
        out.append("批次不足3个")
    if not group["all_qc"]:
        out.append("有质检不合格行")
    if group["mag_range"] < group["mag_threshold"]:
        out.append("星等极差未达阈值")
    return out


# ---------------------------------------------------------------- 批次

def create_batch(conn, name, filename, text, now):
    rows, errors = validate_csv(text)
    if errors:
        raise ValueError(format_errors(errors))
    cur = conn.execute(
        "INSERT INTO batches(name, filename, n_rows, status, uploaded_at, raw_csv)"
        " VALUES (?,?,?,'active',?,?)",
        (name, filename, len(rows), now, text))
    bid = cur.lastrowid
    conn.executemany(
        "INSERT INTO observations(batch_id,row_no,x,y,obs_time,mag,qc,qc_pass)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [(bid, i + 1, r["x"], r["y"], r["obs_time"], r["mag"], r["qc"],
          1 if r["qc_pass"] else 0) for i, r in enumerate(rows)])
    return bid, len(rows)


# ---------------------------------------------------------------- 核查

def run_review(conn, radius, mag_threshold):
    """全量重算：现行分组全部作废，对所有在用批次的观测重新分组。"""
    now = db.utcnow()
    conn.execute(
        "UPDATE groups SET active=0, superseded_at=?, superseded_reason='被新核查取代'"
        " WHERE active=1", (now,))
    cur = conn.execute(
        "INSERT INTO reviews(created_at, radius, mag_threshold) VALUES (?,?,?)",
        (now, radius, mag_threshold))
    review_id = cur.lastrowid
    obs = conn.execute(
        """SELECT o.* FROM observations o
           JOIN batches b ON b.id = o.batch_id
           WHERE b.status = 'active'""").fetchall()
    n_selected = 0
    comps = connected_components(obs, radius)
    for members in comps:
        gid = insert_group(conn, review_id, "review", radius, mag_threshold, members, now)
        n_selected += conn.execute("SELECT selected FROM groups WHERE id=?",
                                   (gid,)).fetchone()["selected"]
    return review_id, len(comps), n_selected


# ---------------------------------------------------------------- 撤回

def withdraw_batch(conn, batch_id):
    """撤回一批：按原参数只重算该批原来所在的各组，其余组保留原结果和编号。
    与现行名单更新在同一事务内生效；任何失败整体回滚。"""
    now = db.utcnow()
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        raise ValueError(f"批次 {batch_id} 不存在")
    if batch["status"] != "active":
        raise ValueError(f"批次「{batch['name']}」已是撤回状态，不能重复撤回")

    affected = conn.execute(
        """SELECT DISTINCT g.* FROM groups g
           JOIN group_members gm ON gm.group_id = g.id
           JOIN observations o ON o.id = gm.observation_id
           WHERE g.active = 1 AND o.batch_id = ?
           ORDER BY g.group_no""", (batch_id,)).fetchall()

    new_group_ids = []
    for g in affected:
        remaining = conn.execute(
            """SELECT o.* FROM group_members gm
               JOIN observations o ON o.id = gm.observation_id
               WHERE gm.group_id = ? AND o.batch_id <> ?""",
            (g["id"], batch_id)).fetchall()
        # 按该组原参数重算；剩余观测可能拆成多组，也可能不再成组
        for members in connected_components(remaining, g["radius"]):
            gid = insert_group(conn, g["review_id"], "withdrawal",
                               g["radius"], g["mag_threshold"], members, now)
            new_group_ids.append(gid)
        conn.execute(
            "UPDATE groups SET active=0, superseded_at=?, superseded_reason=?"
            " WHERE id=?",
            (now, f"批次「{batch['name']}」撤回后重算", g["id"]))

    conn.execute("UPDATE batches SET status='withdrawn', withdrawn_at=? WHERE id=?",
                 (now, batch_id))
    conn.execute(
        "INSERT INTO withdrawals(batch_id, created_at, affected_group_ids, new_group_ids)"
        " VALUES (?,?,?,?)",
        (batch_id, now,
         json.dumps([g["id"] for g in affected]), json.dumps(new_group_ids)))
    return {
        "batch_name": batch["name"],
        "n_affected": len(affected),
        "n_new": len(new_group_ids),
    }


# ---------------------------------------------------------------- 发布

def publish(conn):
    """把现行入选名单固化为一份发布快照，返回 (发布号, 条目数)。"""
    now = db.utcnow()
    no = f"PUB-{db.next_seq(conn, 'publish'):04d}"
    selected = conn.execute(
        "SELECT * FROM groups WHERE active=1 AND selected=1 ORDER BY group_no").fetchall()
    cur = conn.execute(
        "INSERT INTO publications(publish_no, created_at, n_items) VALUES (?,?,?)",
        (no, now, len(selected)))
    pid = cur.lastrowid
    conn.executemany(
        """INSERT INTO publication_items(publication_id, group_id, group_no,
                                         n_obs, n_batches, mag_range)
           VALUES (?,?,?,?,?,?)""",
        [(pid, g["id"], g["group_no"], g["n_obs"], g["n_batches"], g["mag_range"])
         for g in selected])
    return no, len(selected)


# ---------------------------------------------------------------- 图块换报

# 图块 CSV 每行：同坐标系下轴对齐矩形四边 + 该图块极限星等。
# 整份换报另需 batch 列（批次 id 或批次名称），指明图块属于哪个在用批次。
TILE_COLUMN_ALIASES = {
    "x_min": {"x_min", "xmin", "min_x"},
    "x_max": {"x_max", "xmax", "max_x"},
    "y_min": {"y_min", "ymin", "min_y"},
    "y_max": {"y_max", "ymax", "max_y"},
    "limiting_mag": {"limiting_mag", "limmag", "mag_limit", "limit_mag", "mag"},
    "batch": {"batch", "batch_id", "batch_name"},
}
TILE_REQUIRED = ["x_min", "x_max", "y_min", "y_max", "limiting_mag"]


def parse_tile_csv(text, require_batch):
    """校验图块 CSV，返回 (rows, errors)。任何错误整份换报退回。
    rows 含行号与可选 batch_key；数值须为有限数，矩形须有正面积。"""
    try:
        records = list(csv.reader(io.StringIO(text)))
    except csv.Error as exc:
        return None, [f"CSV 解析失败：{exc}"]
    records = [r for r in records if any((c or "").strip() for c in r)]
    if not records:
        return None, ["CSV 文件为空"]

    header = [(h or "").strip().lower() for h in records[0]]
    col = {}
    for field, aliases in TILE_COLUMN_ALIASES.items():
        for i, h in enumerate(header):
            if h in aliases:
                col[field] = i
                break
    required = TILE_REQUIRED + (["batch"] if require_batch else [])
    missing = [f for f in required if f not in col]
    if missing:
        cols = "x_min, x_max, y_min, y_max, limiting_mag" + (
            "，以及 batch（批次 id 或名称）" if require_batch else "")
        return None, ["缺少必需列：" + "、".join(missing) + f"（需要列：{cols}）"]

    errors, rows = [], []
    for ln, rec in enumerate(records[1:], start=2):
        if len(rec) != len(header):
            errors.append(f"第{ln}行：字段数 {len(rec)} 与表头 {len(header)} 不一致")
            continue
        val = {f: (rec[i] or "").strip() for f, i in col.items()}
        empty = [f for f in required if val[f] == ""]
        if empty:
            errors.append(f"第{ln}行：缺字段 {'、'.join(empty)}")
            continue
        nums = {}
        bad = []
        for f in TILE_REQUIRED:
            try:
                v = float(val[f])
            except ValueError:
                bad.append(f"{f}={val[f]!r}")
                continue
            if not math.isfinite(v):
                bad.append(f"{f}={val[f]!r}（不是有限数）")
                continue
            nums[f] = v
        if bad:
            errors.append(f"第{ln}行：数值非法（{'、'.join(bad)}）")
            continue
        if nums["x_min"] >= nums["x_max"] or nums["y_min"] >= nums["y_max"]:
            errors.append(
                f"第{ln}行：矩形没有正面积（x {nums['x_min']}→{nums['x_max']}，"
                f"y {nums['y_min']}→{nums['y_max']}）")
            continue
        rows.append({
            "ln": ln,
            "batch_key": val.get("batch") if require_batch else None,
            **nums,
        })
    if errors:
        return None, errors
    if not rows:
        return None, ["没有数据行"]
    return rows, []


def _resolve_active_batch(conn, key):
    """把整份换报中的 batch 值（批次 id 或名称）解析为在用批次 id。"""
    key = (key or "").strip()
    active = conn.execute(
        "SELECT id, name FROM batches WHERE status='active' ORDER BY id").fetchall()
    hits = set()
    if re.fullmatch(r"[0-9]+", key):
        hits |= {b["id"] for b in active if b["id"] == int(key)}
    hits |= {b["id"] for b in active if b["name"] == key}
    if len(hits) == 1:
        return next(iter(hits))
    if len(hits) > 1:
        raise ValueError(f"批次标识「{key}」有歧义（同时匹配多个在用批次）")
    all_batches = conn.execute("SELECT id, name, status FROM batches").fetchall()
    hit_any = [b for b in all_batches
               if (re.fullmatch(r"[0-9]+", key) and b["id"] == int(key)) or b["name"] == key]
    if hit_any:
        raise ValueError(f"批次「{key}」已撤回，不能换报图块")
    raise ValueError(f"批次「{key}」不存在或不是在用批次")


def create_tile_set(conn, mode, batch_id, filename, text, now):
    """成功换报生成新的不可变图块集；失败抛出 ValueError，上一份成功图块集保持现行。
    单批换报：该批图块整体替换成新行，其余批次的图块原样沿用。
    整份换报：以 CSV 行重建全部图块；未出现的在用批次即未登记图块。"""
    if mode not in ("batch", "all"):
        raise ValueError("未知换报方式")

    if mode == "batch":
        batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if batch is None:
            raise ValueError(f"批次 {batch_id} 不存在")
        if batch["status"] != "active":
            raise ValueError(f"批次「{batch['name']}」已撤回，不能换报图块")
        rows, errors = parse_tile_csv(text, require_batch=False)
        if errors:
            raise ValueError(format_errors(errors))
        for r in rows:
            r["batch_id"] = batch["id"]
    else:
        rows, errors = parse_tile_csv(text, require_batch=True)
        if errors:
            raise ValueError(format_errors(errors))
        for r in rows:
            try:
                r["batch_id"] = _resolve_active_batch(conn, r["batch_key"])
            except ValueError as exc:
                raise ValueError(f"第{r['ln']}行：{exc}")

    cur = conn.execute(
        """INSERT INTO tile_sets(created_at, mode, batch_id, filename, n_tiles, n_batches)
           VALUES (?,?,?,?,?,?)""",
        (now, mode, batch_id if mode == "batch" else None, filename,
         len(rows), len({r["batch_id"] for r in rows})))
    set_id = cur.lastrowid

    if mode == "batch":
        prev = conn.execute(
            "SELECT id FROM tile_sets ORDER BY id DESC LIMIT 1 OFFSET 1").fetchone()
        if prev is not None:
            old = conn.execute(
                """SELECT t.* FROM tiles t
                   JOIN batches b ON b.id = t.batch_id
                   WHERE t.tile_set_id=? AND t.batch_id<>? AND b.status='active'""",
                (prev["id"], batch_id)).fetchall()
            conn.executemany(
                """INSERT INTO tiles(tile_set_id, batch_id, x_min, x_max,
                                     y_min, y_max, limiting_mag)
                   VALUES (?,?,?,?,?,?,?)""",
                [(set_id, t["batch_id"], t["x_min"], t["x_max"], t["y_min"],
                  t["y_max"], t["limiting_mag"]) for t in old])

    conn.executemany(
        """INSERT INTO tiles(tile_set_id, batch_id, x_min, x_max,
                             y_min, y_max, limiting_mag)
           VALUES (?,?,?,?,?,?,?)""",
        [(set_id, r["batch_id"], r["x_min"], r["x_max"], r["y_min"],
          r["y_max"], r["limiting_mag"]) for r in rows])

    total = conn.execute("SELECT COUNT(*) c FROM tiles WHERE tile_set_id=?",
                         (set_id,)).fetchone()["c"]
    n_batches = conn.execute(
        "SELECT COUNT(DISTINCT batch_id) c FROM tiles WHERE tile_set_id=?",
        (set_id,)).fetchone()["c"]
    conn.execute("UPDATE tile_sets SET n_tiles=?, n_batches=? WHERE id=?",
                 (total, n_batches, set_id))
    return {"id": set_id, "n_tiles": total, "n_batches": n_batches,
            "n_new_rows": len(rows), "mode": mode}


# ---------------------------------------------------------------- 未检出极限核对

def _coverage(tiles, box):
    """精确判定轴对齐图块并集是否铺满核对框，并给出极限星等。
    重叠处取覆盖该点的最大极限星等，再取全框所有格子的最小值。
    用所有矩形边坐标切分网格，每个格子的中点必然整体在/不在同一组图块内。"""
    clipped = []
    for t in tiles:
        x0, x1 = max(box["x_min"], t["x_min"]), min(box["x_max"], t["x_max"])
        y0, y1 = max(box["y_min"], t["y_min"]), min(box["y_max"], t["y_max"])
        if x0 < x1 and y0 < y1:  # 只保留与核对框有正面积交集的部分
            clipped.append((x0, x1, y0, y1, t["limiting_mag"]))

    xs = sorted({box["x_min"], box["x_max"]} | {c[0] for c in clipped} | {c[1] for c in clipped})
    ys = sorted({box["y_min"], box["y_max"]} | {c[2] for c in clipped} | {c[3] for c in clipped})
    total = (box["x_max"] - box["x_min"]) * (box["y_max"] - box["y_min"])

    uncovered = 0.0
    uncovered_rects = []
    limits = []
    for i in range(len(xs) - 1):
        x0, x1 = xs[i], xs[i + 1]
        cx = (x0 + x1) / 2
        for j in range(len(ys) - 1):
            y0, y1 = ys[j], ys[j + 1]
            cy = (y0 + y1) / 2
            mags = [c[4] for c in clipped
                    if c[0] <= cx <= c[1] and c[2] <= cy <= c[3]]
            area = (x1 - x0) * (y1 - y0)
            if mags:
                limits.append(max(mags))
            else:
                uncovered += area
                uncovered_rects.append((x0, x1, y0, y1, area))

    limit = min(limits) if limits and not uncovered else None
    gap = None
    if uncovered_rects:
        worst = max(uncovered_rects, key=lambda r: r[4])
        gx = (worst[0] + worst[1]) / 2
        gy = (worst[2] + worst[3]) / 2
        gap = {
            "pct": uncovered / total * 100,
            "point": (gx, gy),
            "rect": (min(r[0] for r in uncovered_rects), max(r[1] for r in uncovered_rects),
                     min(r[2] for r in uncovered_rects), max(r[3] for r in uncovered_rects)),
        }
    return {"covered": not uncovered_rects, "limit": limit,
            "uncovered_pct": uncovered / total * 100, "gap": gap}


def _fmt(v):
    return f"{v:.6g}"


def run_check(conn, group_id, batch_id, margin):
    """对现行组做一次未检出核对。全部读写在同一事务快照内完成；
    结果行固化本次所用的图块集与核对框，此后换报/撤回不会改写它。"""
    if not math.isfinite(margin) or margin <= 0:
        raise ValueError("余量必须是大于 0 的有限数")

    g = conn.execute("SELECT * FROM groups WHERE id=? AND active=1",
                     (group_id,)).fetchone()
    if g is None:
        raise ValueError(f"组 {group_id} 不在现行名单，不能核对")
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    if batch is None:
        raise ValueError(f"批次 {batch_id} 不存在")
    if batch["status"] != "active":
        raise ValueError(f"批次「{batch['name']}」已撤回，退出核对")
    in_group = conn.execute(
        """SELECT COUNT(DISTINCT o.batch_id) c FROM group_members gm
           JOIN observations o ON o.id = gm.observation_id
           WHERE gm.group_id=? AND o.batch_id=?""", (group_id, batch_id)).fetchone()["c"]
    if in_group:
        raise ValueError(f"批次「{batch['name']}」已有观测归入本组，不能作为未检出核对批次")

    members = conn.execute(
        """SELECT o.x, o.y FROM group_members gm
           JOIN observations o ON o.id = gm.observation_id
           WHERE gm.group_id=?""", (group_id,)).fetchall()
    box = {
        "x_min": min(m["x"] for m in members) - margin,
        "x_max": max(m["x"] for m in members) + margin,
        "y_min": min(m["y"] for m in members) - margin,
        "y_max": max(m["y"] for m in members) + margin,
    }

    obs = conn.execute(
        "SELECT row_no, x, y FROM observations WHERE batch_id=? ORDER BY row_no",
        (batch_id,)).fetchall()
    inside = [o for o in obs
              if box["x_min"] <= o["x"] <= box["x_max"]
              and box["y_min"] <= o["y"] <= box["y_max"]]

    set_row = conn.execute(
        "SELECT id FROM tile_sets ORDER BY id DESC LIMIT 1").fetchone()
    tile_set_id = set_row["id"] if set_row else None
    tiles = []
    if tile_set_id is not None:
        tiles = conn.execute(
            "SELECT * FROM tiles WHERE tile_set_id=? AND batch_id=?",
            (tile_set_id, batch_id)).fetchall()

    uncovered_pct = None
    if inside:
        status = "pending"
        limit = None
        shown = "、".join(f"第{o['row_no']}行({_fmt(o['x'])}, {_fmt(o['y'])})"
                         for o in inside[:5])
        more = f" 等 {len(inside)} 条" if len(inside) > 5 else ""
        detail = (f"待核对：核对框内或框边有该批 {len(inside)} 条原始观测"
                  f"（{shown}{more}），不能给出未检出极限")
    elif tile_set_id is None:
        status = "no_tiles"
        limit = None
        detail = "未登记图块：尚未提交过任何图块换报，不能给出未检出极限"
    elif not tiles:
        status = "no_tiles"
        limit = None
        detail = f"未登记图块：现行图块集 #{tile_set_id} 未登记该批图块"
    else:
        cov = _coverage([dict(t) for t in tiles], box)
        if cov["covered"]:
            status = "limit"
            limit = cov["limit"]
            detail = (f"核对框由现行图块集 #{tile_set_id} 的 {len(tiles)} 块图块铺满；"
                      f"重叠处取最大极限星等，全框取最小值 = {_fmt(limit)}")
        else:
            status = "gap"
            limit = None
            uncovered_pct = cov["uncovered_pct"]
            gap = cov["gap"]
            detail = (f"覆盖有缺口：核对框约 {_fmt(uncovered_pct)}% 面积无图块覆盖"
                      f"（示例 x={_fmt(gap['point'][0])}, y={_fmt(gap['point'][1])}；"
                      f"缺口范围 x∈[{_fmt(gap['rect'][0])}, {_fmt(gap['rect'][1])}]，"
                      f"y∈[{_fmt(gap['rect'][2])}, {_fmt(gap['rect'][3])}]），"
                      "不能给出未检出极限")

    cur = conn.execute(
        """INSERT INTO checks(group_id, batch_id, tile_set_id, margin,
                               box_x_min, box_x_max, box_y_min, box_y_max,
                               status, limiting_mag, obs_in_box, uncovered_pct,
                               detail, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (group_id, batch_id, tile_set_id, margin,
         box["x_min"], box["x_max"], box["y_min"], box["y_max"],
         status, limit, len(inside), uncovered_pct, detail, db.utcnow()))
    return {
        "id": cur.lastrowid, "status": status, "limiting_mag": limit,
        "detail": detail, "batch_name": batch["name"],
        "tile_set_id": tile_set_id, "obs_in_box": len(inside),
    }
