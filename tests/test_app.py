"""关键操作的端到端测试：上传校验、核查分组、入选规则、发布快照、撤回重算与事务。"""
import os
import sys
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import core, db  # noqa: E402

B1 = """x,y,obs_time,mag,qc
10.0,10.0,2026-01-05T20:00:00,15.0,PASS
50.0,50.0,2026-01-05T20:01:00,14.0,PASS
200.0,200.0,2026-01-05T20:02:00,16.0,PASS
20.0,60.0,2026-01-05T20:03:00,17.0,PASS
"""
B2 = """x,y,obs_time,mag,qc
10.2,10.1,2026-01-06T20:00:00,15.6,PASS
50.1,49.9,2026-01-06T20:01:00,14.05,PASS
200.0,202.0,2026-01-06T20:02:00,16.4,PASS
20.1,60.1,2026-01-06T20:03:00,17.6,FAIL
80.0,80.0,2026-01-06T20:04:00,18.0,PASS
80.5,80.2,2026-01-06T20:05:00,18.2,PASS
"""
B3 = """x,y,obs_time,mag,qc
9.9,10.2,2026-01-07T20:00:00,16.2,PASS
50.0,50.2,2026-01-07T20:01:00,13.95,PASS
200.0,204.0,2026-01-07T20:02:00,16.1,PASS
80.2,80.1,2026-01-07T20:03:00,17.9,PASS
"""
B4 = """x,y,obs_time,mag,qc
10.1,9.8,2026-01-08T20:00:00,15.8,PASS
200.0,206.0,2026-01-08T20:02:00,16.6,PASS
"""
B5 = """x,y,obs_time,mag,qc
10.0,10.0,2026-01-09T20:00:00,15.4,PASS
200.0,208.0,2026-01-09T20:02:00,15.9,PASS
"""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SKY_DB_PATH", str(tmp_path / "test.db"))
    from app.main import app
    with TestClient(app) as c:
        yield c


def q(sql, args=()):
    conn = db.connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def upload(client, name, text):
    return client.post("/batches", data={"name": name},
                       files={"file": (f"{name}.csv", text, "text/csv")},
                       follow_redirects=False)


def review(client, radius=3.0, thr=0.5):
    return client.post("/review", data={"radius": radius, "mag_threshold": thr},
                       follow_redirects=False)


def active_groups():
    return q("SELECT * FROM groups WHERE active=1 ORDER BY group_no")


def group_batch_sets():
    """现行名单 -> {group_no: (frozenset(batch_id), group_row)}"""
    out = {}
    for g in active_groups():
        bids = q("""SELECT DISTINCT o.batch_id FROM group_members gm
                    JOIN observations o ON o.id = gm.observation_id
                    WHERE gm.group_id=?""", (g["id"],))
        out[g["group_no"]] = (frozenset(b["batch_id"] for b in bids), g)
    return out


def group_summaries():
    """现行名单各组概要：编号、批次集合、平均 x、其余字段。"""
    out = []
    for g in active_groups():
        rows = q("""SELECT o.batch_id, o.x FROM group_members gm
                    JOIN observations o ON o.id = gm.observation_id
                    WHERE gm.group_id=?""", (g["id"],))
        out.append({
            "group_no": g["group_no"], "id": g["id"], "row": g,
            "batches": frozenset(r["batch_id"] for r in rows),
            "mean_x": sum(r["x"] for r in rows) / len(rows),
        })
    return out


def seed_four_batches(client):
    for name, text in [("夜1", B1), ("夜2", B2), ("夜3", B3), ("夜4", B4)]:
        r = upload(client, name, text)
        assert r.status_code == 303 and "err=" not in r.headers["location"]


# ------------------------------------------------------------ 上传校验

def test_upload_valid(client):
    r = upload(client, "夜1", B1)
    assert r.status_code == 303
    assert "err=" not in r.headers["location"]
    assert q("SELECT COUNT(*) c FROM batches")[0]["c"] == 1
    assert q("SELECT COUNT(*) c FROM observations")[0]["c"] == 4


@pytest.mark.parametrize("bad,frag", [
    ("x,y,obs_time,mag,qc\n10.0,10.0,2026-01-05T20:00:00,,PASS\n", "缺字段"),
    ("x,y,obs_time,mag,qc\n10.0,10.0,2026-01-05T20:00:00,15.0,PASS\n"
     "10.0,10.0,2026-01-05T20:05:00,15.2,PASS\n", "重复"),
    ("x,y,obs_time,mag\n10.0,10.0,2026-01-05T20:00:00,15.0\n", "缺少必需列"),
    ("x,y,obs_time,mag,qc\n10.0,abc,2026-01-05T20:00:00,15.0,PASS\n", "不是数值"),
    ("x,y,obs_time,mag,qc\n10.0,10.0,not-a-time,15.0,PASS\n", "无法解析"),
])
def test_upload_rejects_whole_batch(client, bad, frag):
    r = upload(client, "坏批", bad)
    assert r.status_code == 303
    loc = unquote(r.headers["location"])
    assert "err=" in loc and "退回" in loc and frag in loc
    assert q("SELECT COUNT(*) c FROM batches")[0]["c"] == 0
    assert q("SELECT COUNT(*) c FROM observations")[0]["c"] == 0


# ------------------------------------------------------------ 核查与入选规则

def test_review_grouping_and_selection(client):
    seed_four_batches(client)
    review(client, 3.0, 0.5)
    groups = active_groups()
    assert len(groups) == 5  # A变源 / B恒稳 / C质检坏 / D冲突 / 链式
    by_no = group_batch_sets()

    selected = [g for g in groups if g["selected"]]
    assert len(selected) == 2  # A(1,2,3,4) 与 链式(1,2,3,4)

    a = next(g for bs, g in by_no.values() if bs == frozenset({1, 2, 3, 4})
             and abs(g["mag_range"] - 1.2) < 1e-9)
    assert a["selected"] == 1 and a["n_batches"] == 4 and a["has_conflict"] == 0

    stable = next(g for g in groups if abs(g["mag_range"] - 0.1) < 1e-6)
    assert stable["selected"] == 0  # 极差不足

    qc_bad = next(g for g in groups if g["all_qc"] == 0)
    assert qc_bad["selected"] == 0  # 质检不合格

    conflict = next(g for g in groups if g["has_conflict"] == 1)
    assert conflict["selected"] == 0 and conflict["n_obs"] == 3 and conflict["n_batches"] == 2


def test_new_batch_only_in_next_review(client):
    seed_four_batches(client)
    review(client)
    before = [g["group_no"] for g in active_groups()]
    upload(client, "夜5", B5)
    # 未核查前名单不变
    assert [g["group_no"] for g in active_groups()] == before
    review(client)
    sets = [bs for bs, _ in group_batch_sets().values()]
    assert frozenset({1, 2, 3, 4, 5}) in sets  # 新批已纳入


def test_group_detail_page(client):
    seed_four_batches(client)
    review(client)
    g = next(g for g in active_groups() if g["selected"] and abs(g["mag_range"] - 1.2) < 1e-9)
    r = client.get(f"/groups/{g['id']}")
    assert r.status_code == 200
    assert "1.2000" in r.text          # 星等极差
    assert "2026-01-07T20:00:00" in r.text  # 原始观测行
    assert "16.2" in r.text


# ------------------------------------------------------------ 发布快照

def test_publish_and_snapshot_stable(client):
    seed_four_batches(client)
    upload(client, "夜5", B5)
    review(client)
    r = client.post("/publish", follow_redirects=False)
    assert "PUB-0001" in r.headers["location"]

    page = client.get("/publications/PUB-0001")
    assert page.status_code == 200 and "当时的入选名单" in page.text
    items = q("SELECT * FROM publication_items")
    assert len(items) == 2  # A 与 链式两组入选

    # 撤回改变现行名单后，旧发布快照保持不动
    client.post("/batches/3/withdraw", follow_redirects=False)
    page2 = client.get("/publications/PUB-0001")
    assert page2.status_code == 200
    assert q("SELECT COUNT(*) c FROM publication_items")[0]["c"] == 2
    nos = [it["group_no"] for it in q("SELECT * FROM publication_items ORDER BY group_no")]
    for no in nos:
        assert f"G{no:04d}" in page2.text

    r = client.post("/publish", follow_redirects=False)
    assert "PUB-0002" in r.headers["location"]


def test_publication_not_found(client):
    r = client.get("/publications/PUB-9999", follow_redirects=False)
    assert "err=" in r.headers["location"]


# ------------------------------------------------------------ 撤回

def test_withdraw_splits_and_keeps_other_groups(client):
    seed_four_batches(client)
    upload(client, "夜5", B5)
    review(client)
    before = group_batch_sets()
    qc_group_no = next(no for no, (bs, g) in before.items() if g["all_qc"] == 0)

    r = client.post("/batches/3/withdraw", follow_redirects=False)
    assert r.status_code == 303 and "err=" not in r.headers["location"]
    assert q("SELECT status FROM batches WHERE id=3")[0]["status"] == "withdrawn"

    after = group_summaries()
    after_by_no = {s["group_no"]: s for s in after}
    # 链式组 (x≈200) 撤掉夜3后拆成 {1,2} 与 {4,5} 两组
    chain = sorted(s["batches"] for s in after if abs(s["mean_x"] - 200) < 5)
    assert chain == [frozenset({1, 2}), frozenset({4, 5})]
    # 变源组剩余 {1,2,4,5} 仍入选，来源为撤回重算
    a = next(s for s in after if s["batches"] == frozenset({1, 2, 4, 5}))
    assert a["row"]["selected"] == 1 and a["row"]["origin"] == "withdrawal"
    # 与撤回批次无关的组保留原结果和编号
    assert qc_group_no in after_by_no
    assert after_by_no[qc_group_no]["id"] == before[qc_group_no][1]["id"]
    # 冲突组（夜2×2+夜3）撤掉夜3后只剩同批观测，不再成组
    assert all(not s["row"]["has_conflict"] for s in after)
    # 撤回记录已写入
    assert q("SELECT COUNT(*) c FROM withdrawals")[0]["c"] == 1


def test_withdraw_twice_rejected(client):
    seed_four_batches(client)
    review(client)
    client.post("/batches/3/withdraw", follow_redirects=False)
    r = client.post("/batches/3/withdraw", follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert q("SELECT COUNT(*) c FROM withdrawals")[0]["c"] == 1


def test_withdraw_is_atomic_on_failure(client, monkeypatch):
    seed_four_batches(client)
    review(client)
    before_groups = [(g["id"], g["group_no"]) for g in active_groups()]

    calls = {"n": 0}
    orig = core.insert_group

    def boom(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:  # 让重算中途失败
            raise RuntimeError("模拟故障")
        return orig(*args, **kwargs)

    monkeypatch.setattr(core, "insert_group", boom)
    r = client.post("/batches/3/withdraw", follow_redirects=False)
    assert "err=" in r.headers["location"]

    # 批次与现行名单都照旧
    assert q("SELECT status FROM batches WHERE id=3")[0]["status"] == "active"
    after_groups = [(g["id"], g["group_no"]) for g in active_groups()]
    assert after_groups == before_groups
    assert q("SELECT COUNT(*) c FROM withdrawals")[0]["c"] == 0


def test_withdraw_without_any_review(client):
    upload(client, "夜1", B1)
    r = client.post("/batches/1/withdraw", follow_redirects=False)
    assert "err=" not in r.headers["location"]
    assert q("SELECT status FROM batches WHERE id=1")[0]["status"] == "withdrawn"
    assert active_groups() == []
