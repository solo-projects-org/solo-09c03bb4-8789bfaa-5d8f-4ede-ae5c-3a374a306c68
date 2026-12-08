"""FastAPI 网页层：上传、核查、名单、发布、撤回、图块换报与核对。"""
import math
import os
from collections import Counter
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import core, db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


@asynccontextmanager
async def lifespan(_app):
    db.init_db()
    yield


app = FastAPI(title="巡天复测候选管理", lifespan=lifespan)
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


def _back(msg=None, err=None):
    parts = []
    if msg:
        parts.append("msg=" + quote(msg))
    if err:
        parts.append("err=" + quote(err))
    return RedirectResponse("/" + ("?" + "&".join(parts) if parts else ""), status_code=303)


def _redirect(path, msg=None, err=None):
    parts = []
    if msg:
        parts.append("msg=" + quote(msg))
    if err:
        parts.append("err=" + quote(err))
    return RedirectResponse(path + ("?" + "&".join(parts) if parts else ""), status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def index(request: Request, msg: str = "", err: str = ""):
    conn = db.connect()
    try:
        batches = conn.execute("SELECT * FROM batches ORDER BY id").fetchall()
        groups = conn.execute(
            "SELECT * FROM groups WHERE active=1 ORDER BY group_no").fetchall()
        reviews = conn.execute(
            "SELECT * FROM reviews ORDER BY id DESC LIMIT 10").fetchall()
        withdrawals = conn.execute(
            """SELECT w.*, b.name AS batch_name FROM withdrawals w
               JOIN batches b ON b.id = w.batch_id
               ORDER BY w.id DESC LIMIT 10""").fetchall()
        publications = conn.execute(
            "SELECT * FROM publications ORDER BY id DESC LIMIT 10").fetchall()
        tile_sets = conn.execute(
            "SELECT * FROM tile_sets ORDER BY id DESC LIMIT 10").fetchall()
    finally:
        conn.close()
    current_tile_set = tile_sets[0] if tile_sets else None

    selected = [dict(g) for g in groups if g["selected"]]
    others = []
    for g in groups:
        if not g["selected"]:
            d = dict(g)
            d["reasons"] = core.reasons(g)
            others.append(d)

    last = reviews[0] if reviews else None
    defaults = {
        "radius": last["radius"] if last else 3.0,
        "mag_threshold": last["mag_threshold"] if last else 0.5,
    }
    return templates.TemplateResponse(request, "index.html", {
        "msg": msg, "err": err,
        "batches": batches, "selected": selected, "others": others,
        "reviews": reviews, "withdrawals": withdrawals,
        "publications": publications, "defaults": defaults,
        "tile_sets": tile_sets, "current_tile_set": current_tile_set,
    })


@app.post("/batches")
async def upload_batch(name: str = Form(""), file: UploadFile = File(...)):
    raw = await file.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _back(err="文件不是 UTF-8 编码，整批退回")
    batch_name = name.strip() or (file.filename or "未命名批次")
    try:
        with db.tx() as conn:
            _, n = core.create_batch(conn, batch_name, file.filename or "", text, db.utcnow())
    except ValueError as exc:
        return _back(err=f"批次「{batch_name}」已整批退回：{exc}")
    return _back(msg=f"批次「{batch_name}」上传成功（{n} 行），将在下次核查时纳入")


@app.post("/tiles/upload")
async def upload_tiles(batch_id: str = Form(""), file: UploadFile = File(...)):
    """batch_id 留空 → 整份换报（CSV 需 batch 列）；填写 → 单批换报。"""
    raw = await file.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _back(err="图块文件不是 UTF-8 编码，换报失败，照用上次成功图块")
    target = batch_id.strip()
    if target:
        try:
            bid = int(target)
        except ValueError:
            return _back(err=f"批次 id「{target}」非法，换报失败，照用上次成功图块")
        mode, label = "batch", f"批次 {bid} 单批换报"
    else:
        bid, mode, label = None, "all", "整份换报"
    try:
        with db.tx() as conn:
            res = core.create_tile_set(conn, mode, bid, file.filename or "", text, db.utcnow())
    except ValueError as exc:
        return _back(err=f"{label}失败，照用上次成功图块：{exc}")
    return _back(msg=(
        f"{label}成功：图块集 #{res['id']}，共 {res['n_tiles']} 块图块，"
        f"覆盖 {res['n_batches']} 个在用批次"))


@app.post("/groups/{group_id}/checks")
def run_check(group_id: int, batch_id: int = Form(...), margin: str = Form(...)):
    try:
        m = float(margin)
    except ValueError:
        return _redirect(f"/groups/{group_id}", err=f"余量「{margin}」不是数值，必须是大于 0 的有限数")
    if not math.isfinite(m) or m <= 0:
        return _redirect(f"/groups/{group_id}", err="余量必须是大于 0 的有限数")
    try:
        with db.tx() as conn:
            res = core.run_check(conn, group_id, batch_id, m)
    except ValueError as exc:
        return _redirect(f"/groups/{group_id}", err=str(exc))
    if res["status"] == "limit":
        msg = (f"核对完成（批次「{res['batch_name']}」）：未检出极限 "
               f"{res['limiting_mag']:.6g}（图块集 #{res['tile_set_id']}）")
    else:
        msg = f"核对完成（批次「{res['batch_name']}」）：{res['detail']}"
    return _redirect(f"/groups/{group_id}", msg=msg)


@app.post("/review")
def run_review(radius: float = Form(...), mag_threshold: float = Form(...)):
    if radius <= 0:
        return _back(err="匹配半径必须大于 0")
    if mag_threshold < 0:
        return _back(err="星等差阈值不能为负")
    with db.tx() as conn:
        review_id, n_groups, n_selected = core.run_review(conn, radius, mag_threshold)
    return _back(msg=f"核查 #{review_id} 完成：{n_groups} 个分组，{n_selected} 个入选现行名单")


@app.post("/batches/{batch_id}/withdraw")
def withdraw_batch(batch_id: int):
    try:
        with db.tx() as conn:
            result = core.withdraw_batch(conn, batch_id)
    except ValueError as exc:
        return _back(err=str(exc))
    except Exception as exc:  # 事务已回滚：批次与现行名单照旧
        return _back(err=f"撤回失败，批次状态与现行名单均未改动（{exc}）")
    return _back(msg=(
        f"批次「{result['batch_name']}」已撤回：按原参数重算 "
        f"{result['n_affected']} 个原分组，产生 {result['n_new']} 个新分组，"
        "其余分组保留原结果和编号"))


@app.post("/publish")
def publish_list():
    with db.tx() as conn:
        publish_no, n = core.publish(conn)
    return _back(msg=f"现行名单已发布，发布号 {publish_no}（{n} 个候选）")


@app.get("/groups/{group_id}")
def group_detail(request: Request, group_id: int, msg: str = "", err: str = ""):
    conn = db.connect()
    try:
        g = conn.execute("SELECT * FROM groups WHERE id=?", (group_id,)).fetchone()
        if g is None:
            return _back(err=f"分组 {group_id} 不存在")
        members = conn.execute(
            """SELECT o.*, b.name AS batch_name, b.status AS batch_status
               FROM group_members gm
               JOIN observations o ON o.id = gm.observation_id
               JOIN batches b ON b.id = o.batch_id
               WHERE gm.group_id = ?
               ORDER BY b.id, o.row_no""", (group_id,)).fetchall()
        member_batches = conn.execute(
            """SELECT DISTINCT o.batch_id FROM group_members gm
               JOIN observations o ON o.id = gm.observation_id
               WHERE gm.group_id=?""", (group_id,)).fetchall()
        used_ids = {r["batch_id"] for r in member_batches}
        candidates = conn.execute(
            "SELECT * FROM batches WHERE status='active' ORDER BY id").fetchall()
        eligible_batches = [b for b in candidates if b["id"] not in used_ids]
        checks = conn.execute(
            """SELECT c.*, b.name AS batch_name, b.status AS batch_status,
                      ts.n_tiles AS tile_set_tiles, ts.created_at AS tile_set_at
               FROM checks c
               JOIN batches b ON b.id = c.batch_id
               LEFT JOIN tile_sets ts ON ts.id = c.tile_set_id
               WHERE c.group_id=? ORDER BY c.id DESC""", (group_id,)).fetchall()
    finally:
        conn.close()
    counts = Counter(m["batch_id"] for m in members)
    dup_batch_ids = {bid for bid, n in counts.items() if n > 1}
    return templates.TemplateResponse(request, "group.html", {
        "g": g, "members": members,
        "dup_batch_ids": dup_batch_ids, "reasons": core.reasons(g),
        "eligible_batches": eligible_batches, "checks": checks,
        "msg": msg, "err": err,
    })


@app.get("/publications/{publish_no}")
def publication_detail(request: Request, publish_no: str):
    conn = db.connect()
    try:
        p = conn.execute(
            "SELECT * FROM publications WHERE publish_no=?", (publish_no,)).fetchone()
        if p is None:
            return _back(err=f"发布号 {publish_no} 不存在")
        items = conn.execute(
            """SELECT pi.*, g.active AS group_active FROM publication_items pi
               JOIN groups g ON g.id = pi.group_id
               WHERE pi.publication_id=? ORDER BY pi.group_no""",
            (p["id"],)).fetchall()
    finally:
        conn.close()
    return templates.TemplateResponse(request, "publication.html", {
        "p": p, "items": items,
    })
