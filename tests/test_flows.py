#!/usr/bin/env python3
"""巡展装箱系统关键流程自测（端到端，HTTP + 数据库双重校验）。

用法: python tests/test_flows.py
自动拉起一个使用临时数据库的应用实例，跑完后关闭。
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = 5055
BASE = f"http://127.0.0.1:{PORT}"

passed, failed = [], []


def check(name, cond, detail=""):
    (passed if cond else failed).append(name)
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  | {detail}" if detail and not cond else ""))


def wait_up(timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if requests.get(BASE, timeout=1).status_code == 200:
                return True
        except requests.RequestException:
            time.sleep(0.2)
    return False


def db_one(db, sql, args=()):
    with sqlite3.connect(db) as c:
        return c.execute(sql, args).fetchone()


def manifest_hash_of(html):
    m = re.search(r'name="manifest_hash" value="([0-9a-f]+)"', html)
    return m.group(1) if m else None


def main():
    tmp = tempfile.mkdtemp(prefix="packtest-")
    db = os.path.join(tmp, "test.db")
    env = dict(os.environ, DB_PATH=db, PORT=str(PORT))
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "app", "app.py")],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        if not wait_up():
            print("应用未能启动")
            return 1
        s = requests.Session()

        # ---- T1 登记 ----
        s.post(f"{BASE}/outer", data={"code": "W-A"})
        s.post(f"{BASE}/outer", data={"code": "W-B"})
        s.post(f"{BASE}/inner", data={"code": "N-1"})
        r = s.post(f"{BASE}/inner", data={"code": "N-1"})
        check("T1 登记内外箱 / 重复编号被拒", "已存在" in r.text)

        # ---- T2 录展品、封内箱 ----
        s.post(f"{BASE}/inner/1/exhibits", data={"name": "青铜爵", "note": "一级"})
        s.post(f"{BASE}/inner/1/exhibits", data={"name": "玉璧"})
        r = s.post(f"{BASE}/inner/1/seal", data={"seal_no": "NS-100"})
        check("T2 录展品并加封内箱", "已加封" in r.text)
        r = s.post(f"{BASE}/inner/1/exhibits", data={"name": "陶罐"})
        check("T2 已封内箱禁止改展品", "不能再增删展品" in r.text)

        # ---- T3 装箱规则 ----
        s.post(f"{BASE}/inner", data={"code": "N-2"})  # 未封的内箱
        r = s.post(f"{BASE}/outer/1/load", data={"inner_id": "2"})
        check("T3 未加封内箱不能装入", "未加封" in r.text)
        r = s.post(f"{BASE}/outer/1/load", data={"inner_id": "1"})
        check("T3 已封内箱装入敞开外箱", "已装入" in r.text)
        loc = db_one(db, "SELECT outer_box_id FROM inner_boxes WHERE id=1")[0]
        check("T3 库中归属正确", loc == 1, f"loc={loc}")

        # ---- T4 箱中不可拆封，取出后可拆封 ----
        r = s.post(f"{BASE}/inner/1/unseal")
        check("T4 内箱在外箱中不可拆封", "须先取出" in r.text)
        st = db_one(db, "SELECT status FROM inner_boxes WHERE id=1")[0]
        check("T4 拆封失败后内箱仍封存", st == "sealed", st)
        s.post(f"{BASE}/outer/1/remove", data={"inner_id": "1"})
        r = s.post(f"{BASE}/inner/1/unseal")
        check("T4 取出后可拆封", "已拆封" in r.text)
        r = s.post(f"{BASE}/inner/1/exhibits", data={"name": "陶罐"})
        check("T4 拆封后可补录展品", "已录入" in r.text)
        s.post(f"{BASE}/inner/1/seal", data={"seal_no": "NS-101"})
        s.post(f"{BASE}/outer/1/load", data={"inner_id": "1"})

        # ---- T5 移装须两箱皆开；失败不改归属 ----
        h = manifest_hash_of(s.get(f"{BASE}/outer/2").text)
        s.post(f"{BASE}/outer/2/seal", data={"seal_no": "WS-200", "manifest_hash": h})  # 封 W-B
        r = s.post(f"{BASE}/outer/1/transfer", data={"inner_id": "1", "to_outer_id": "2"})
        check("T5 目标箱已封则移装被拒", "敞开" in r.text)
        loc = db_one(db, "SELECT outer_box_id FROM inner_boxes WHERE id=1")[0]
        check("T5 移装失败归属不变", loc == 1, f"loc={loc}")
        s.post(f"{BASE}/outer/2/open")  # 重新打开 W-B
        r = s.post(f"{BASE}/outer/1/transfer", data={"inner_id": "1", "to_outer_id": "2"})
        check("T5 两箱皆开可移装", "移装到" in r.text)
        loc = db_one(db, "SELECT outer_box_id FROM inner_boxes WHERE id=1")[0]
        check("T5 移装后归属目标箱", loc == 2, f"loc={loc}")
        s.post(f"{BASE}/outer/2/transfer", data={"inner_id": "1", "to_outer_id": "1"})  # 移回 W-A

        # ---- T6 封箱核对：本箱变动退回重核，别箱变动不影响 ----
        h = manifest_hash_of(s.get(f"{BASE}/outer/1").text)
        r = s.post(f"{BASE}/outer/1/seal", data={"seal_no": "WS-300", "manifest_hash": "0" * 64})
        check("T6 清单核对号不符被拒", "已变动" in r.text)
        st = db_one(db, "SELECT status FROM outer_boxes WHERE id=1")[0]
        check("T6 被拒后外箱仍敞开", st == "open", st)
        # 别箱变动（W-B 装入一只新的已封内箱）不影响 W-A 的核对号
        s.post(f"{BASE}/inner", data={"code": "N-3"})
        s.post(f"{BASE}/inner/3/seal", data={"seal_no": "NS-300"})
        s.post(f"{BASE}/outer/2/load", data={"inner_id": "3"})
        r = s.post(f"{BASE}/outer/1/seal", data={"seal_no": "WS-300", "manifest_hash": h})
        check("T6 别箱变动不影响本箱封箱", "已封箱" in r.text)
        st, seal = db_one(db, "SELECT status, seal_no FROM outer_boxes WHERE id=1")
        check("T6 封箱落库", (st, seal) == ("sealed", "WS-300"), f"{st},{seal}")

        # ---- T7 并发：封箱与移装同时提交，内箱只归一箱 ----
        race_ok, race_detail = True, ""
        for rnd in range(8):
            tag = f"R{rnd}"
            s.post(f"{BASE}/outer", data={"code": f"RA-{tag}"})
            s.post(f"{BASE}/outer", data={"code": f"RB-{tag}"})
            s.post(f"{BASE}/inner", data={"code": f"RI-{tag}"})
            iid = db_one(db, "SELECT id FROM inner_boxes WHERE code=?", (f"RI-{tag}",))[0]
            aid = db_one(db, "SELECT id FROM outer_boxes WHERE code=?", (f"RA-{tag}",))[0]
            bid = db_one(db, "SELECT id FROM outer_boxes WHERE code=?", (f"RB-{tag}",))[0]
            s.post(f"{BASE}/inner/{iid}/seal", data={"seal_no": f"NS-{tag}"})
            s.post(f"{BASE}/outer/{aid}/load", data={"inner_id": str(iid)})
            h = manifest_hash_of(s.get(f"{BASE}/outer/{aid}").text)

            barrier = threading.Barrier(2)
            resp = {}

            def do_seal():
                barrier.wait()
                resp["seal"] = s.post(f"{BASE}/outer/{aid}/seal",
                                      data={"seal_no": f"WS-{tag}", "manifest_hash": h}).text

            def do_transfer():
                barrier.wait()
                resp["xfer"] = s.post(f"{BASE}/outer/{aid}/transfer",
                                      data={"inner_id": str(iid), "to_outer_id": str(bid)}).text

            t1, t2 = threading.Thread(target=do_seal), threading.Thread(target=do_transfer)
            t1.start(); t2.start(); t1.join(); t2.join()

            loc = db_one(db, "SELECT outer_box_id FROM inner_boxes WHERE id=?", (iid,))[0]
            astat = db_one(db, "SELECT status FROM outer_boxes WHERE id=?", (aid,))[0]
            snap = db_one(db, "SELECT manifest_json FROM outer_seals WHERE outer_box_id=?", (aid,))
            if astat == "sealed":
                ok = (loc == aid and snap is not None
                      and f"RI-{tag}" in json.loads(snap[0])
                      and ("敞开" in resp["xfer"] or "不在外箱" in resp["xfer"]))
                race_detail += f" {tag}:seal先({'ok' if ok else 'BAD'})"
            else:
                ok = (loc == bid and "已变动" in resp["seal"])
                race_detail += f" {tag}:移装先({'ok' if ok else 'BAD'})"
            # 通用不变量：内箱必属且仅属一箱，且归属与封箱结果一致
            ok = ok and loc in (aid, bid)
            race_ok = race_ok and ok
        check("T7 并发封箱/移装：内箱只归一只外箱，结果自洽", race_ok, race_detail)

        # ---- T8 开箱保留内封条；旧外封条号可回查当时清单 ----
        r = s.post(f"{BASE}/outer/1/open")
        check("T8 开外箱", "已开箱" in r.text)
        st, seal = db_one(db, "SELECT status, seal_no FROM inner_boxes WHERE id=1")
        check("T8 开箱后内箱封条保留", (st, seal) == ("sealed", "NS-101"), f"{st},{seal}")
        r = s.get(f"{BASE}/seals", params={"seal_no": "WS-300"})
        check("T8 旧外封条号可查到记录", "WS-300" in r.text and "当时清单" in r.text or "查看当时清单" in r.text)
        sid = db_one(db, "SELECT id FROM outer_seals WHERE seal_no='WS-300'")[0]
        r = s.get(f"{BASE}/seals/{sid}")
        check("T8 快照含当时内箱/封条/展品",
              all(x in r.text for x in ("N-1", "NS-101", "青铜爵", "玉璧", "陶罐")))
        # 开箱后取出内箱再封新封条，旧快照不受影响
        s.post(f"{BASE}/outer/1/remove", data={"inner_id": "1"})
        h = manifest_hash_of(s.get(f"{BASE}/outer/1").text)
        s.post(f"{BASE}/outer/1/seal", data={"seal_no": "WS-301", "manifest_hash": h})
        r = s.get(f"{BASE}/seals/{sid}")
        check("T8 后续变动不影响旧快照", "N-1" in r.text and "青铜爵" in r.text)

        # ---- T9 封箱后不可再装箱/取出 ----
        r = s.post(f"{BASE}/outer/1/load", data={"inner_id": "1"})
        check("T9 已封外箱不能装入", "已封箱" in r.text or "不能装入" in r.text)
        h = manifest_hash_of(s.get(f"{BASE}/outer/2").text)
        s.post(f"{BASE}/outer/2/seal", data={"seal_no": "WS-201", "manifest_hash": h})  # 封 W-B（含 N-3）
        r = s.post(f"{BASE}/outer/2/remove", data={"inner_id": "3"})
        check("T9 已封外箱不能取出", "不能取出" in r.text)

        print(f"\n通过 {len(passed)} 项，失败 {len(failed)} 项")
        return 1 if failed else 0
    finally:
        proc.terminate()
        proc.wait(timeout=5)


if __name__ == "__main__":
    sys.exit(main())
