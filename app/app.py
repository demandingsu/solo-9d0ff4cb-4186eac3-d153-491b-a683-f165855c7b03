"""巡展装箱管理系统

馆员登记内/外箱，录入内箱展品与封条号，把封好的内箱装入敞开的外箱，
核对清单后填外封条号封箱；历史外封条号可回查当时清单。

并发与一致性设计：
- 所有"检查+写入"的变更都在 BEGIN IMMEDIATE 事务内完成，SQLite 写锁把
  并发请求串行化，杜绝"封箱与移装同时提交时一只内箱归入两只外箱"。
- 移装用 UPDATE ... WHERE outer_box_id=? 原子占位，失败即回滚，
  内箱归属不变。
- 封外箱采用乐观核对：页面渲染时给出清单摘要哈希，提交时重算比对，
  本箱清单变了就退回重核；哈希只含本箱内容，别的箱变动不影响。
"""

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

from flask import (Flask, abort, flash, g, redirect, render_template,
                   request, url_for)

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "..", "data", "app.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS outer_boxes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code       TEXT NOT NULL UNIQUE,
    status     TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'sealed')),
    seal_no    TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inner_boxes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'sealed')),
    seal_no      TEXT,
    outer_box_id INTEGER REFERENCES outer_boxes (id),
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exhibits (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    inner_box_id INTEGER NOT NULL REFERENCES inner_boxes (id),
    name         TEXT NOT NULL,
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outer_seals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    outer_box_id  INTEGER NOT NULL REFERENCES outer_boxes (id),
    seal_no       TEXT NOT NULL,
    sealed_at     TEXT NOT NULL,
    opened_at     TEXT,
    manifest_json TEXT NOT NULL
);
"""


def now():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def create_app(db_path=None):
    app = Flask(__name__)
    app.config["DB_PATH"] = os.path.abspath(db_path or DB_PATH)
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key")

    os.makedirs(os.path.dirname(app.config["DB_PATH"]), exist_ok=True)
    with sqlite3.connect(app.config["DB_PATH"]) as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)

    def get_db():
        if "db" not in g:
            conn = sqlite3.connect(app.config["DB_PATH"], isolation_level=None, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=8000")
            g.db = conn
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    # ---------- 清单快照 ----------

    def manifest_snapshot(conn, outer_id):
        """外箱当前清单：{内箱号: {seal_no, exhibits:[...]}}，键序固定。"""
        rows = conn.execute(
            """SELECT i.code AS icode, i.seal_no AS iseal, e.name, e.note, e.id AS eid
                 FROM inner_boxes i
                 LEFT JOIN exhibits e ON e.inner_box_id = i.id
                WHERE i.outer_box_id = ?
                ORDER BY i.code, e.id""",
            (outer_id,),
        ).fetchall()
        manifest = {}
        for r in rows:
            slot = manifest.setdefault(r["icode"], {"seal_no": r["iseal"], "exhibits": []})
            if r["name"] is not None:
                slot["exhibits"].append({"name": r["name"], "note": r["note"]})
        return manifest

    def manifest_hash(manifest):
        blob = json.dumps(manifest, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    # ---------- 页面 ----------

    @app.route("/")
    def index():
        conn = get_db()
        outers = conn.execute(
            """SELECT o.*, (SELECT COUNT(*) FROM inner_boxes i WHERE i.outer_box_id = o.id) AS inner_count
                 FROM outer_boxes o ORDER BY o.id"""
        ).fetchall()
        inners = conn.execute(
            """SELECT i.*, o.code AS outer_code
                 FROM inner_boxes i LEFT JOIN outer_boxes o ON o.id = i.outer_box_id
                ORDER BY i.id"""
        ).fetchall()
        return render_template("index.html", outers=outers, inners=inners)

    @app.route("/outer/<int:oid>")
    def outer_detail(oid):
        conn = get_db()
        outer = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (oid,)).fetchone()
        if outer is None:
            abort(404)
        inners = conn.execute(
            "SELECT * FROM inner_boxes WHERE outer_box_id=? ORDER BY code", (oid,)
        ).fetchall()
        # 每只内箱的展品列表
        ex_map = {}
        for r in conn.execute(
            """SELECT e.* FROM exhibits e JOIN inner_boxes i ON i.id=e.inner_box_id
                WHERE i.outer_box_id=? ORDER BY e.id""",
            (oid,),
        ).fetchall():
            ex_map.setdefault(r["inner_box_id"], []).append(r)
        loadable = conn.execute(
            "SELECT * FROM inner_boxes WHERE status='sealed' AND outer_box_id IS NULL ORDER BY code"
        ).fetchall()
        other_open = conn.execute(
            "SELECT * FROM outer_boxes WHERE status='open' AND id<>? ORDER BY code", (oid,)
        ).fetchall()
        seals = conn.execute(
            "SELECT * FROM outer_seals WHERE outer_box_id=? ORDER BY id DESC", (oid,)
        ).fetchall()
        manifest = manifest_snapshot(conn, oid)
        return render_template(
            "outer_detail.html",
            outer=outer,
            inners=inners,
            ex_map=ex_map,
            loadable=loadable,
            other_open=other_open,
            seals=seals,
            manifest=manifest,
            manifest_hash=manifest_hash(manifest),
        )

    @app.route("/inner/<int:iid>")
    def inner_detail(iid):
        conn = get_db()
        inner = conn.execute(
            """SELECT i.*, o.code AS outer_code, o.status AS outer_status
                 FROM inner_boxes i LEFT JOIN outer_boxes o ON o.id=i.outer_box_id
                WHERE i.id=?""",
            (iid,),
        ).fetchone()
        if inner is None:
            abort(404)
        exhibits = conn.execute(
            "SELECT * FROM exhibits WHERE inner_box_id=? ORDER BY id", (iid,)
        ).fetchall()
        return render_template("inner_detail.html", inner=inner, exhibits=exhibits)

    @app.route("/seals")
    def seal_query():
        seal_no = request.args.get("seal_no", "").strip()
        records = []
        if seal_no:
            conn = get_db()
            records = conn.execute(
                """SELECT s.*, o.code AS outer_code FROM outer_seals s
                     JOIN outer_boxes o ON o.id=s.outer_box_id
                    WHERE s.seal_no=? ORDER BY s.id DESC""",
                (seal_no,),
            ).fetchall()
        return render_template("seal_query.html", seal_no=seal_no, records=records)

    @app.route("/seals/<int:sid>")
    def seal_snapshot(sid):
        conn = get_db()
        rec = conn.execute(
            """SELECT s.*, o.code AS outer_code FROM outer_seals s
                 JOIN outer_boxes o ON o.id=s.outer_box_id WHERE s.id=?""",
            (sid,),
        ).fetchone()
        if rec is None:
            abort(404)
        manifest = json.loads(rec["manifest_json"])
        return render_template("seal_snapshot.html", rec=rec, manifest=manifest)

    # ---------- 登记 ----------

    @app.route("/outer", methods=["POST"])
    def create_outer():
        code = request.form.get("code", "").strip()
        if not code:
            flash("外箱编号不能为空", "error")
            return redirect(url_for("index"))
        conn = get_db()
        try:
            conn.execute("INSERT INTO outer_boxes (code, created_at) VALUES (?,?)", (code, now()))
            flash(f"外箱 {code} 已登记（敞开）", "ok")
        except sqlite3.IntegrityError:
            flash(f"外箱编号 {code} 已存在", "error")
        return redirect(url_for("index"))

    @app.route("/inner", methods=["POST"])
    def create_inner():
        code = request.form.get("code", "").strip()
        if not code:
            flash("内箱编号不能为空", "error")
            return redirect(url_for("index"))
        conn = get_db()
        try:
            conn.execute("INSERT INTO inner_boxes (code, created_at) VALUES (?,?)", (code, now()))
            flash(f"内箱 {code} 已登记（未封）", "ok")
        except sqlite3.IntegrityError:
            flash(f"内箱编号 {code} 已存在", "error")
        return redirect(url_for("index"))

    # ---------- 内箱：展品 / 封条 ----------

    @app.route("/inner/<int:iid>/exhibits", methods=["POST"])
    def add_exhibit(iid):
        name = request.form.get("name", "").strip()
        note = request.form.get("note", "").strip()
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (iid,)).fetchone()
            if inner is None:
                abort(404)
            if inner["status"] != "open":
                flash("内箱已封，不能再增删展品；须先取出并拆封", "error")
            elif not name:
                flash("展品名称不能为空", "error")
            else:
                conn.execute(
                    "INSERT INTO exhibits (inner_box_id, name, note, created_at) VALUES (?,?,?,?)",
                    (iid, name, note, now()),
                )
                flash(f"展品「{name}」已录入内箱 {inner['code']}", "ok")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("inner_detail", iid=iid))

    @app.route("/inner/<int:iid>/exhibits/<int:eid>/delete", methods=["POST"])
    def del_exhibit(iid, eid):
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (iid,)).fetchone()
            if inner is None:
                abort(404)
            if inner["status"] != "open":
                flash("内箱已封，不能删除展品；须先取出并拆封", "error")
            else:
                cur = conn.execute("DELETE FROM exhibits WHERE id=? AND inner_box_id=?", (eid, iid))
                flash("展品已移除" if cur.rowcount else "展品不存在", "ok" if cur.rowcount else "error")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("inner_detail", iid=iid))

    @app.route("/inner/<int:iid>/seal", methods=["POST"])
    def seal_inner(iid):
        seal_no = request.form.get("seal_no", "").strip()
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (iid,)).fetchone()
            if inner is None:
                abort(404)
            if inner["status"] != "open":
                flash("内箱已是封存状态", "error")
            elif not seal_no:
                flash("请填写内封条号", "error")
            else:
                conn.execute(
                    "UPDATE inner_boxes SET status='sealed', seal_no=? WHERE id=?",
                    (seal_no, iid),
                )
                flash(f"内箱 {inner['code']} 已加封，封条号 {seal_no}", "ok")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("inner_detail", iid=iid))

    @app.route("/inner/<int:iid>/unseal", methods=["POST"])
    def unseal_inner(iid):
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (iid,)).fetchone()
            if inner is None:
                abort(404)
            if inner["status"] != "sealed":
                flash("内箱未封存，无需拆封", "error")
            elif inner["outer_box_id"] is not None:
                # 规则：内箱取出后才可拆封
                flash("内箱仍在外箱中，须先取出才可拆封", "error")
            else:
                conn.execute(
                    "UPDATE inner_boxes SET status='open', seal_no=NULL WHERE id=?", (iid,)
                )
                flash(f"内箱 {inner['code']} 已拆封，可修改展品", "ok")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("inner_detail", iid=iid))

    # ---------- 装箱 / 移装 / 取出 ----------

    @app.route("/outer/<int:oid>/load", methods=["POST"])
    def load_inner(oid):
        inner_id = request.form.get("inner_id", type=int)
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            outer = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (oid,)).fetchone()
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (inner_id,)).fetchone()
            if outer is None or inner is None:
                abort(404)
            if outer["status"] != "open":
                flash(f"外箱 {outer['code']} 已封箱，不能装入", "error")
            elif inner["status"] != "sealed":
                flash(f"内箱 {inner['code']} 未加封，不能装入外箱", "error")
            else:
                # 原子占位：仅当内箱不在任何外箱中才更新，并发装入只成功一次
                cur = conn.execute(
                    "UPDATE inner_boxes SET outer_box_id=? WHERE id=? AND outer_box_id IS NULL",
                    (oid, inner_id),
                )
                if cur.rowcount:
                    flash(f"内箱 {inner['code']} 已装入外箱 {outer['code']}", "ok")
                else:
                    flash(f"内箱 {inner['code']} 已在其他外箱中，装入失败", "error")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("outer_detail", oid=oid))

    @app.route("/outer/<int:oid>/remove", methods=["POST"])
    def remove_inner(oid):
        inner_id = request.form.get("inner_id", type=int)
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            outer = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (oid,)).fetchone()
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (inner_id,)).fetchone()
            if outer is None or inner is None:
                abort(404)
            if outer["status"] != "open":
                flash(f"外箱 {outer['code']} 已封箱，不能取出", "error")
            else:
                cur = conn.execute(
                    "UPDATE inner_boxes SET outer_box_id=NULL WHERE id=? AND outer_box_id=?",
                    (inner_id, oid),
                )
                if cur.rowcount:
                    flash(f"内箱 {inner['code']} 已从外箱 {outer['code']} 取出（内封条保留）", "ok")
                else:
                    flash("该内箱不在此外箱中", "error")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("outer_detail", oid=oid))

    @app.route("/outer/<int:oid>/transfer", methods=["POST"])
    def transfer_inner(oid):
        inner_id = request.form.get("inner_id", type=int)
        to_id = request.form.get("to_outer_id", type=int)
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            src = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (oid,)).fetchone()
            dst = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (to_id,)).fetchone()
            inner = conn.execute("SELECT * FROM inner_boxes WHERE id=?", (inner_id,)).fetchone()
            if src is None or dst is None or inner is None:
                abort(404)
            if src["id"] == dst["id"]:
                flash("源外箱与目标外箱相同", "error")
            elif src["status"] != "open" or dst["status"] != "open":
                # 规则：两只外箱都开着才可移装
                flash("移装要求源、目标两只外箱都处于敞开状态", "error")
            else:
                # 原子占位：仅当内箱确实在源箱中才移动；并发封箱/移装失败时
                # rowcount=0，事务回滚，内箱归属不变
                cur = conn.execute(
                    "UPDATE inner_boxes SET outer_box_id=? WHERE id=? AND outer_box_id=?",
                    (to_id, inner_id, oid),
                )
                if cur.rowcount:
                    flash(f"内箱 {inner['code']} 已从 {src['code']} 移装到 {dst['code']}", "ok")
                else:
                    flash(f"内箱 {inner['code']} 不在外箱 {src['code']} 中，移装失败，归属未变", "error")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("outer_detail", oid=oid))

    # ---------- 外箱：封箱 / 开箱 ----------

    @app.route("/outer/<int:oid>/seal", methods=["POST"])
    def seal_outer(oid):
        seal_no = request.form.get("seal_no", "").strip()
        seen_hash = request.form.get("manifest_hash", "")
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            outer = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (oid,)).fetchone()
            if outer is None:
                abort(404)
            if outer["status"] != "open":
                flash(f"外箱 {outer['code']} 已是封箱状态", "error")
            elif not seal_no:
                flash("请填写新的外封条号", "error")
            else:
                manifest = manifest_snapshot(conn, oid)
                if manifest_hash(manifest) != seen_hash:
                    # 规则：本箱清单已变动 → 退回重核（别箱变动不影响本哈希）
                    flash("本箱清单已变动，请重新核对内箱号、内封条号和展品后再封箱", "error")
                else:
                    conn.execute(
                        "INSERT INTO outer_seals (outer_box_id, seal_no, sealed_at, manifest_json) VALUES (?,?,?,?)",
                        (oid, seal_no, now(), json.dumps(manifest, ensure_ascii=False)),
                    )
                    conn.execute(
                        "UPDATE outer_boxes SET status='sealed', seal_no=? WHERE id=? AND status='open'",
                        (seal_no, oid),
                    )
                    flash(f"外箱 {outer['code']} 已封箱，外封条号 {seal_no}", "ok")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("outer_detail", oid=oid))

    @app.route("/outer/<int:oid>/open", methods=["POST"])
    def open_outer(oid):
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            outer = conn.execute("SELECT * FROM outer_boxes WHERE id=?", (oid,)).fetchone()
            if outer is None:
                abort(404)
            if outer["status"] != "sealed":
                flash("外箱未封箱", "error")
            else:
                conn.execute(
                    "UPDATE outer_seals SET opened_at=? WHERE outer_box_id=? AND opened_at IS NULL",
                    (now(), oid),
                )
                # 只动外箱状态与封条；内箱封条保持不动
                conn.execute(
                    "UPDATE outer_boxes SET status='open', seal_no=NULL WHERE id=?", (oid,)
                )
                flash(f"外箱 {outer['code']} 已开箱，内箱封条保持完好；旧外封条号仍可回查清单", "ok")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return redirect(url_for("outer_detail", oid=oid))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
