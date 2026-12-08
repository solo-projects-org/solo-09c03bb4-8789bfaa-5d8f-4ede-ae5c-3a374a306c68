"""图块换报与未检出极限核对：校验、覆盖、重叠、缺口、待核对、撤回与交错一致性。"""
import math
import os
import sys
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import core, db  # noqa: E402

# 批次1、2 在 (10,10) 附近成一组（半径 0.3）；批次3、4 是单行、远离该组的在用批。
T1 = """x,y,obs_time,mag,qc
10.0,10.0,2026-01-05T20:00:00,15.0,PASS
"""
T2 = """x,y,obs_time,mag,qc
10.2,10.1,2026-01-06T20:00:00,15.6,PASS
"""
T3 = """x,y,obs_time,mag,qc
11.0,10.5,2026-01-07T20:00:00,16.0,PASS
"""
T3_EDGE = """x,y,obs_time,mag,qc
11.2,10.5,2026-01-07T20:00:00,16.0,PASS
"""
T4 = """x,y,obs_time,mag,qc
150.0,150.0,2026-01-08T20:00:00,17.0,PASS
"""

BOX = "x_min,x_max,y_min,y_max,limiting_mag\n"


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


def upload_batch(client, name, text):
    r = client.post("/batches", data={"name": name},
                    files={"file": (f"{name}.csv", text, "text/csv")},
                    follow_redirects=False)
    assert r.status_code == 303 and "err=" not in r.headers["location"], unquote(r.headers["location"])


def seed(client, t3=T3):
    upload_batch(client, "夜1", T1)
    upload_batch(client, "夜2", T2)
    upload_batch(client, "巡天", t3)
    upload_batch(client, "夜4", T4)
    client.post("/review", data={"radius": 0.3, "mag_threshold": 0.5},
                follow_redirects=False)
    return group_row(), 4


def group_row():
    g = q("SELECT * FROM groups WHERE active=1")
    assert len(g) == 1 and g[0]["n_batches"] == 2
    return g[0]


def upload_tiles(client, text, batch_id=None, filename="tiles.csv"):
    data = {} if batch_id is None else {"batch_id": str(batch_id)}
    return client.post("/tiles/upload", data=data,
                       files={"file": (filename, text, "text/csv")},
                       follow_redirects=False)


def check(client, group_id, batch_id, margin=1.0):
    return client.post(f"/groups/{group_id}/checks",
                       data={"batch_id": batch_id, "margin": margin},
                       follow_redirects=False)


def last_check():
    rows = q("SELECT * FROM checks ORDER BY id DESC LIMIT 1")
    assert rows
    return rows[0]


def current_set():
    rows = q("SELECT * FROM tile_sets ORDER BY id DESC LIMIT 1")
    return rows[0] if rows else None


# ------------------------------------------------------------ 图块 CSV 校验

@pytest.mark.parametrize("text,frag", [
    (BOX + "1,2,3,4,\n", "缺字段"),
    (BOX + "1,1,3,4,22\n", "正面积"),
    (BOX + "1,2,3,3,22\n", "正面积"),
    (BOX + "1,2,3,4,nan\n", "有限数"),
    (BOX + "nan,2,3,4,22\n", "有限数"),
    (BOX + "inf,2,3,4,22\n", "有限数"),
    (BOX + "1,2,3,4,abc\n", "数值非法"),
])
def test_tile_csv_rejects_invalid_rows(client, text, frag):
    seed(client)
    r = upload_tiles(client, text, batch_id=4)
    loc = unquote(r.headers["location"])
    assert r.status_code == 303 and "err=" in loc and frag in loc
    assert current_set() is None  # 没有任何成功换报


def test_tile_csv_missing_columns_and_empty(client):
    seed(client)
    r = upload_tiles(client, "x_min,x_max,limiting_mag\n1,2,22\n", batch_id=4)
    assert "缺少必需列" in unquote(r.headers["location"])
    r = upload_tiles(client, "x_min,x_max,y_min,y_max,limiting_mag\n", batch_id=4)
    assert "没有数据行" in unquote(r.headers["location"])
    assert current_set() is None


def test_single_batch_upload_requires_active_batch(client):
    seed(client)
    r = upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=999)
    assert "不存在" in unquote(r.headers["location"])
    client.post("/batches/4/withdraw", follow_redirects=False)
    r = upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4)
    assert "已撤回" in unquote(r.headers["location"])
    assert current_set() is None


# ------------------------------------------------------------ 核对状态

def test_no_tiles_registered(client):
    seed(client)
    g = group_row()
    r = check(client, g["id"], 4)
    c = last_check()
    assert c["status"] == "no_tiles" and c["limiting_mag"] is None
    assert "尚未提交过任何图块换报" in unquote(r.headers["location"])
    assert c["tile_set_id"] is None


def test_full_coverage_gives_limit(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4)
    r = check(client, g["id"], 4)
    c = last_check()
    assert c["status"] == "limit" and c["limiting_mag"] == pytest.approx(22.0)
    assert "未检出极限 22" in unquote(r.headers["location"])


def test_overlap_takes_max_then_box_min(client):
    seed(client)
    g = group_row()
    # 两块图块完全重叠：重叠处取最大 24，故全框极限 24（不是 22）。
    upload_tiles(client, BOX + "8,12,8,12,22\n8,12,8,12,24\n", batch_id=4)
    check(client, g["id"], 4)
    assert last_check()["limiting_mag"] == pytest.approx(24.0)

    # 左半 24 / 右半 20 两块拼接：各点取最大后，全框取最小 = 20。
    upload_tiles(client, BOX + "8,10,8,12,24\n10,12,8,12,20\n", batch_id=4)
    check(client, g["id"], 4)
    assert last_check()["limiting_mag"] == pytest.approx(20.0)


def test_coverage_gap_reports_without_limit(client):
    seed(client)
    g = group_row()
    # 核对框 x∈[9,11.2], y∈[9,11.1]；只覆盖 x≤10.1，右侧留缺口。
    upload_tiles(client, BOX + "8,10.1,8,12,22\n", batch_id=4)
    check(client, g["id"], 4)
    c = last_check()
    assert c["status"] == "gap" and c["limiting_mag"] is None
    assert c["uncovered_pct"] == pytest.approx((11.2 - 10.1) / 2.2 * 100, rel=1e-6)
    assert "覆盖有缺口" in c["detail"] and "不能给出未检出极限" in c["detail"]


def test_observation_in_box_marks_pending(client):
    seed(client)
    g = group_row()
    # 批次3 的观测 (11.0,10.5) 在扩展后的框内，且该批未归入本组。
    check(client, g["id"], 3, margin=1.0)
    c = last_check()
    assert c["status"] == "pending" and c["obs_in_box"] == 1
    assert "待核对" in c["detail"] and "(11, 10.5)" in c["detail"]
    assert c["limiting_mag"] is None


def test_observation_on_box_edge_marks_pending(client):
    # 批次3 放在 x=11.2，正好是组框 x_max=10.2 加余量 1.0 的边界。
    upload_batch(client, "夜1", T1)
    upload_batch(client, "夜2", T2)
    upload_batch(client, "边界", T3_EDGE)
    client.post("/review", data={"radius": 0.3, "mag_threshold": 0.5},
                follow_redirects=False)
    g = group_row()
    check(client, g["id"], 3, margin=1.0)
    c = last_check()
    assert c["status"] == "pending" and c["obs_in_box"] == 1
    assert "框内或框边" in c["detail"]


def test_batch_in_group_or_nonpositive_margin_rejected(client):
    seed(client)
    g = group_row()
    r = check(client, g["id"], 1)  # 批次1 已归入本组
    assert "已有观测归入本组" in unquote(r.headers["location"])
    assert q("SELECT COUNT(*) c FROM checks")[0]["c"] == 0
    for margin in (0, -1, "inf", "nan"):
        r = check(client, g["id"], 4, margin=margin)
        assert "余量必须" in unquote(r.headers["location"])
    assert q("SELECT COUNT(*) c FROM checks")[0]["c"] == 0


# ------------------------------------------------------------ 换报语义与交错

def test_single_batch_replaces_only_that_batch(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4, filename="t4-old.csv")
    set1 = current_set()
    assert set1["n_tiles"] == 1 and set1["n_batches"] == 1

    # 给批次3 单批换报：批次4 的旧图块应被沿用，批次3 换上两块新图块。
    upload_tiles(client, BOX + "7,9,7,9,18\n9,11,9,11,19\n", batch_id=3, filename="t3.csv")
    set2 = current_set()
    assert set2["id"] == set1["id"] + 1
    assert set2["n_tiles"] == 3 and set2["n_batches"] == 2
    assert len(q("SELECT * FROM tiles WHERE tile_set_id=? AND batch_id=3", (set2["id"],))) == 2
    assert len(q("SELECT * FROM tiles WHERE tile_set_id=? AND batch_id=4", (set2["id"],))) == 1

    # 重复给批次4 单批换报，替换其旧 1 块为新的 1 块，总数仍为 3。
    upload_tiles(client, BOX + "8,12,8,12,24\n", batch_id=4, filename="t4-new.csv")
    set3 = current_set()
    assert set3["n_tiles"] == 3
    assert q("SELECT limiting_mag FROM tiles WHERE tile_set_id=? AND batch_id=4",
             (set3["id"],))[0]["limiting_mag"] == 24.0


def test_failed_replacement_keeps_last_good_tiles(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,24\n", batch_id=4)
    before = current_set()
    r = upload_tiles(client, BOX + "8,8,8,12,20\n", batch_id=4)
    assert "err=" in r.headers["location"]
    assert current_set()["id"] == before["id"]
    check(client, g["id"], 4)
    assert last_check()["limiting_mag"] == pytest.approx(24.0)
    assert last_check()["tile_set_id"] == before["id"]


def test_checks_use_their_submitted_tile_set(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4, filename="v1.csv")
    set1 = current_set()
    check(client, g["id"], 4)
    c1 = last_check()

    upload_tiles(client, BOX + "8,12,8,12,24\n", batch_id=4, filename="v2.csv")
    set2 = current_set()
    check(client, g["id"], 4)
    c2 = last_check()

    assert c1["tile_set_id"] == set1["id"] and c1["limiting_mag"] == 22.0
    assert c2["tile_set_id"] == set2["id"] and c2["limiting_mag"] == 24.0
    # 历史核对结果不被新换报改写
    again = q("SELECT * FROM checks WHERE id=?", (c1["id"],))[0]
    assert again["limiting_mag"] == pytest.approx(22.0)
    assert again["detail"] == c1["detail"]


def test_whole_replacement_by_id_or_name_and_omission(client):
    seed(client)
    g = group_row()
    whole = ("batch,x_min,x_max,y_min,y_max,limiting_mag\n"
             "巡天,8,12,8,12,20\n"
             "4,8,12,8,12,22\n")
    r = upload_tiles(client, whole)
    s = current_set()
    assert s["mode"] == "all" and s["n_tiles"] == 2 and s["n_batches"] == 2
    check(client, g["id"], 4)
    assert last_check()["limiting_mag"] == pytest.approx(22.0)

    # 整份换报只保留「巡天」：夜4 变成未登记图块，其余批次图块一并清掉。
    upload_tiles(client, "batch,x_min,x_max,y_min,y_max,limiting_mag\n巡天,8,12,8,12,20\n")
    check(client, g["id"], 4)
    c = last_check()
    assert c["status"] == "no_tiles" and c["limiting_mag"] is None
    assert "未登记该批图块" in c["detail"]


def test_whole_replacement_rejects_unknown_or_withdrawn_batch(client):
    seed(client)
    # 整份换报缺 batch 列
    r = upload_tiles(client, BOX + "8,12,8,12,22\n")
    assert "缺少必需列" in unquote(r.headers["location"])
    assert current_set() is None

    # 未知批次：不产生新图块集
    r = upload_tiles(client, "batch,x_min,x_max,y_min,y_max,limiting_mag\n999,8,12,8,12,22\n")
    assert "不存在或不是在用批次" in unquote(r.headers["location"])
    assert current_set() is None

    # 已撤回批次：不产生新图块集
    client.post("/batches/4/withdraw", follow_redirects=False)
    r = upload_tiles(client, "batch,x_min,x_max,y_min,y_max,limiting_mag\n夜4,8,12,8,12,22\n")
    assert "已撤回" in unquote(r.headers["location"])
    assert current_set() is None


def test_withdrawn_batch_leaves_check_and_rejects_new_checks(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4)
    check(client, g["id"], 4)
    assert last_check()["status"] == "limit"

    client.post("/batches/4/withdraw", follow_redirects=False)
    r = check(client, g["id"], 4)
    assert "已撤回，退出核对" in unquote(r.headers["location"])
    assert q("SELECT COUNT(*) c FROM checks")[0]["c"] == 1  # 历史结果保留

    page = client.get(f"/groups/{g['id']}")
    assert f'value="{4}"' not in page.text  # 撤回批次不再出现在核对下拉框
    assert "已撤回，结果仅历史" in page.text  # 历史记录有标注


def test_group_detail_lists_eligible_batches_and_limits(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4)
    check(client, g["id"], 4)
    page = client.get(f"/groups/{g['id']}")
    assert "未检出极限核对" in page.text
    assert 'value="3"' in page.text and 'value="4"' in page.text  # 未归入本组的在用批
    assert 'value="1"' not in page.text and 'value="2"' not in page.text  # 已归入本组
    assert "22" in page.text and "给出未检出极限" in page.text
    assert f"#{current_set()['id']}" in page.text


def test_single_batch_copy_skips_withdrawn_batch_tiles(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "7,9,7,9,18\n", batch_id=3)
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4)
    assert current_set()["n_batches"] == 2

    client.post("/batches/3/withdraw", follow_redirects=False)
    # 撤回后单批换报只沿用仍在用的其他批次图块
    upload_tiles(client, BOX + "8,12,8,12,24\n", batch_id=4)
    s = current_set()
    tile_batches = {r["batch_id"] for r in
                    q("SELECT batch_id FROM tiles WHERE tile_set_id=?", (s["id"],))}
    assert tile_batches == {4} and s["n_batches"] == 1


def test_coverage_edges_are_inclusive(client):
    """核对框边界处的图块边仍算铺满（闭矩形语义）。"""
    tiles = [{"x_min": 9.0, "x_max": 11.2, "y_min": 9.0, "y_max": 11.1,
              "limiting_mag": 21.5}]
    box = {"x_min": 9.0, "x_max": 11.2, "y_min": 9.0, "y_max": 11.1}
    cov = core._coverage(tiles, box)
    assert cov["covered"] is True and cov["limit"] == pytest.approx(21.5)
    assert cov["uncovered_pct"] == pytest.approx(0.0)
    assert math.isfinite(cov["limit"])


def test_check_requires_current_group_after_rereview(client):
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=4)
    check(client, g["id"], 4)
    old_check = last_check()
    assert old_check["status"] == "limit"

    # 再核查：旧组失效、新组取新编号；旧组不能发起核对，但历史结果仍在。
    client.post("/review", data={"radius": 0.3, "mag_threshold": 0.5},
                follow_redirects=False)
    assert q("SELECT active FROM groups WHERE id=?", (g["id"],))[0]["active"] == 0
    r = check(client, g["id"], 4)
    assert "不在现行名单" in unquote(r.headers["location"])
    assert q("SELECT status FROM checks WHERE id=?", (old_check["id"],))[0]["status"] == "limit"
    page = client.get(f"/groups/{g['id']}")
    assert "本组已不在现行名单，不能发起新的核对" in page.text
    assert "22" in page.text


def test_new_review_does_not_rewrite_check_snapshots(client):
    """再次核查/换报都不改写已固化核对记录（所用图块集与核对框保持不变）。"""
    seed(client)
    g = group_row()
    upload_tiles(client, BOX + "8,12,8,12,22\n", batch_id=3)
    gid, margin = g["id"], 1.0
    check(client, gid, 3, margin=margin)
    c = last_check()
    set_id, box = c["tile_set_id"], (c["box_x_min"], c["box_x_max"], c["box_y_min"], c["box_y_max"])

    upload_tiles(client, BOX + "8,12,8,12,25\n", batch_id=3)
    client.post("/review", data={"radius": 0.3, "mag_threshold": 0.5},
                follow_redirects=False)
    stored = q("SELECT * FROM checks WHERE id=?", (c["id"],))[0]
    assert stored["tile_set_id"] == set_id
    assert stored["margin"] == pytest.approx(margin)
    assert (stored["box_x_min"], stored["box_x_max"],
            stored["box_y_min"], stored["box_y_max"]) == pytest.approx(box)
    assert stored["detail"] == c["detail"]
