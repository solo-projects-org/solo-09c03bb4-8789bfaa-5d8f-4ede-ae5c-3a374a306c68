"""核心业务：CSV 校验、跨批分组（连通分量）、核查、撤回重算、发布快照。"""
import csv
import io
import json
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
