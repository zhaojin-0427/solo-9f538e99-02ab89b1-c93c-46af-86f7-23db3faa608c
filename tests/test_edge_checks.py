import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
import storage  # noqa: E402


class EdgeCheckTests(unittest.TestCase):
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.app = create_app(self.db)
        self.client = self.app.test_client()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db + suffix)
            except OSError:
                pass

    def _job(self, w=100, h=100):
        # One interior frame so the sheet stays cuttable on every side.
        return storage.create_job(
            self.db,
            "edge",
            w,
            h,
            [{"name": "F", "x": 20, "y": 20, "w": 60, "h": 60}],
        )

    def _cut(self, jid, piece, orient, pos):
        return storage.register_cut(self.db, jid, piece, orient, pos)

    def test_sheet_edge_has_no_counterpart(self):
        jid = self._job()
        pieces = storage.list_pieces(self.db, jid)
        root = pieces[0]["id"]
        # The root's four edges are original sheet boundaries.
        for edge, s, e in (("N", 10, 20), ("S", 10, 20), ("W", 10, 20), ("E", 10, 20)):
            with self.assertRaises(storage.CheckRejected) as cm:
                storage.create_edge_report(self.db, jid, root, edge, s, e)
            self.assertEqual(cm.exception.code, "sheet_edge")
        self.assertEqual(storage.list_edge_checks(self.db, jid), [])
        self.assertEqual(storage.list_edge_reports(self.db, jid), [])

    def test_report_opens_counterpart_check_with_local_marks(self):
        jid = self._job()
        pieces = storage.list_pieces(self.db, jid)
        root = pieces[0]["id"]
        cut = self._cut(jid, root, "V", 40)  # left child #2, right child #3
        left, right = cut["child_ids"]

        # Burr on the right child's W edge (the fresh cut), interval 10..50.
        res = storage.create_edge_report(self.db, jid, right, "W", 10, 50)
        self.assertEqual(res["cut_id"], cut["cut_id"])
        # The counterpart is the left child whose E edge keeps the same line.
        self.assertEqual(len(res["opened"]), 1)
        opened = res["opened"][0]
        self.assertEqual(opened["piece_id"], left)
        self.assertEqual(opened["edge"], "E")  # opposite-facing shared edge
        self.assertEqual((opened["start"], opened["end"]), (10, 50))

        checks = storage.list_edge_checks(self.db, jid)
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["status"], "pending")
        self.assertEqual(checks[0]["piece_id"], left)
        self.assertEqual(checks[0]["edge"], "E")

    def test_endpoint_touch_needs_no_recheck(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        cut = self._cut(jid, root, "V", 40)
        left, right = cut["child_ids"]
        # Split the left child horizontally at y=60: leaves span y 0..60 / 60..100.
        self._cut(jid, left, "H", 60)
        leaves = {p["id"]: p for p in storage.list_pieces(self.db, jid)}

        # Report 60..80 on the right W edge; only the lower leaf (y 60..100)
        # overlaps with positive length, the upper one only touches y=60.
        res = storage.create_edge_report(self.db, jid, right, "W", 60, 80)
        hit = sorted(o["piece_id"] for o in res["opened"])
        lower = [pid for pid, p in leaves.items() if p["y0"] == 60 and p["x1"] == 40]
        self.assertEqual(hit, lower)
        self.assertEqual(res["opened"][0]["start"], 60)
        self.assertEqual(res["opened"][0]["end"], 80)

    def test_interval_clipped_to_counterpart_segment(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        cut = self._cut(jid, root, "V", 40)
        left, right = cut["child_ids"]
        self._cut(jid, left, "H", 30)  # upper leaf y0..30, lower leaf y30..100
        res = storage.create_edge_report(self.db, jid, right, "W", 10, 90)
        by_piece = {o["piece_id"]: (o["start"], o["end"]) for o in res["opened"]}
        segs = sorted(by_piece.values())
        self.assertEqual(segs, [(10, 30), (30, 90)])

    def test_inspection_result_marks_done(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        cut = self._cut(jid, root, "V", 40)
        left, _right = cut["child_ids"]
        storage.create_edge_report(self.db, jid, cut["child_ids"][1], "W", 10, 50)
        check = storage.list_edge_checks(self.db, jid)[0]
        out = storage.update_edge_check(self.db, jid, check["id"], True)
        self.assertEqual(out["result"], "毛边")
        again = storage.list_edge_checks(self.db, jid)[0]
        self.assertEqual(again["status"], "done")
        self.assertEqual(again["result"], "毛边")
        self.assertIsNotNone(again["checked_at"])
        self.assertEqual(again["piece_id"], left)

    def test_checks_inherited_only_by_retained_edge(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        first = self._cut(jid, root, "V", 40)
        left, right = first["child_ids"]
        # A done check 10..40 and a pending check 60..90, both on the left
        # child's E edge (the shared cut line).
        storage.create_edge_report(self.db, jid, right, "W", 10, 40)
        done_check = storage.list_edge_checks(self.db, jid)[0]
        self.assertEqual(done_check["edge"], "E")
        storage.update_edge_check(self.db, jid, done_check["id"], False)  # 合格
        storage.create_edge_report(self.db, jid, right, "W", 60, 90)  # pending

        # Now cut the left child horizontally (perpendicular to the old edge).
        second = self._cut(jid, left, "H", 50)
        up, down = second["child_ids"]
        rows = storage.list_edge_checks(self.db, jid)
        # Both children keep the E edge, each with its clipped segment,
        # and the original statuses travel with them.
        by_piece = {r["piece_id"]: r for r in rows}
        self.assertEqual(set(by_piece), {up, down})
        up_row, down_row = by_piece[up], by_piece[down]
        self.assertEqual((up_row["seg_start"], up_row["seg_end"]), (10, 40))
        self.assertEqual(up_row["status"], "done")
        self.assertEqual(up_row["result"], "合格")
        self.assertEqual((down_row["seg_start"], down_row["seg_end"]), (60, 90))
        self.assertEqual(down_row["status"], "pending")
        # Live list excludes the superseded rows on the split parent.
        self.assertTrue(all(r["piece_id"] != left for r in rows))
        # But the parent row is retained so the stale id can be redirected.
        all_rows = storage.connect(self.db).execute(
            "SELECT * FROM edge_checks WHERE job_id=?", (jid,)
        ).fetchall()
        self.assertTrue(any(r["piece_id"] == left for r in all_rows))

    def test_parallel_cut_drops_edge_on_one_child(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        first = self._cut(jid, root, "V", 40)
        left, right = first["child_ids"]
        storage.create_edge_report(self.db, jid, right, "W", 10, 70)
        # The check lives on the left child's E edge (x=40). A second vertical
        # cut at x=15 keeps that E edge only on the inner (right) child
        # spanning 15..40; the left sliver's fresh edge inherits nothing.
        second = self._cut(jid, left, "V", 15)
        sliver, inner = second["child_ids"]
        rows = storage.list_edge_checks(self.db, jid)
        owners = {r["piece_id"] for r in rows}
        self.assertIn(inner, owners)
        self.assertNotIn(sliver, owners)
        self.assertEqual({r["edge"] for r in rows}, {"E"})
        # Interval is unchanged because the inner piece covers the full y span.
        self.assertEqual(
            sorted((r["seg_start"], r["seg_end"]) for r in rows),
            [(10, 70)],
        )

    def test_stale_check_after_cut_is_rejected_and_relocated(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        first = self._cut(jid, root, "V", 40)
        left, right = first["child_ids"]
        storage.create_edge_report(self.db, jid, right, "W", 10, 70)
        stale = storage.list_edge_checks(self.db, jid)[0]
        # Cut lands first: the left piece is split before inspection.
        self._cut(jid, left, "H", 50)
        with self.assertRaises(storage.CheckRejected) as cm:
            storage.update_edge_check(self.db, jid, stale["id"], True)
        self.assertEqual(cm.exception.code, "piece_split")
        relocated = cm.exception.extra["relocated"]
        self.assertEqual(len(relocated), 2)
        self.assertTrue(all(r["status"] == "pending" for r in relocated))
        # The new ids are the ones actually editable now.
        live = {r["id"] for r in storage.list_edge_checks(self.db, jid)}
        self.assertTrue({r["check_id"] for r in relocated}.issubset(live))
        # And those new entries accept results normally.
        storage.update_edge_check(self.db, jid, relocated[0]["check_id"], False)
        self.assertEqual(
            storage.list_edge_checks(self.db, jid)[0]["status"], "done"
        )

    def test_other_branch_not_recomputed_on_cut(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        first = self._cut(jid, root, "V", 40)
        left, right = first["child_ids"]
        storage.create_edge_report(self.db, jid, right, "W", 10, 70)
        before = [dict(r) for r in storage.list_edge_checks(self.db, jid)]
        # Cutting the *right* branch must not touch checks living on the left.
        self._cut(jid, right, "H", 55)
        after = storage.list_edge_checks(self.db, jid)
        self.assertEqual(len(after), len(before))
        self.assertEqual([r["id"] for r in after], [r["id"] for r in before])

    def test_reset_and_delete_clear_inspection(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        cut = self._cut(jid, root, "V", 40)
        storage.create_edge_report(
            self.db, jid, cut["child_ids"][1], "W", 10, 50
        )
        self.assertTrue(storage.list_edge_checks(self.db, jid))
        self.assertTrue(storage.list_edge_reports(self.db, jid))
        storage.reset_progress(self.db, jid)
        self.assertEqual(storage.list_edge_checks(self.db, jid), [])
        self.assertEqual(storage.list_edge_reports(self.db, jid), [])

        cut = self._cut(jid, storage.list_pieces(self.db, jid)[0]["id"], "V", 30)
        storage.create_edge_report(
            self.db, jid, cut["child_ids"][1], "W", 5, 20
        )
        storage.delete_job(self.db, jid)
        self.assertEqual(storage.list_edge_checks(self.db, jid), [])
        self.assertEqual(storage.list_edge_reports(self.db, jid), [])

    def test_old_sqlite_volume_gets_new_tables(self):
        # Build a database with the legacy four-table schema only.
        import sqlite3

        legacy = storage.SCHEMA.split("CREATE TABLE IF NOT EXISTS edge_checks")[0]
        conn = sqlite3.connect(self.db)
        conn.executescript(legacy)
        conn.commit()
        conn.close()
        # Re-init (simulating a restart against the old volume) migrates it.
        storage.init_db(self.db)
        conn = sqlite3.connect(self.db)
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        conn.close()
        self.assertIn("edge_checks", names)
        self.assertIn("edge_reports", names)
        # And the migrated app still works end to end.
        app2 = create_app(self.db)
        client2 = app2.test_client()
        r = client2.post("/samples/pinwheel", follow_redirects=False)
        self.assertEqual(r.status_code, 302)

    # ------------------------------------------------------------------ HTTP

    def test_http_report_and_check_flow(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        r = self.client.post(
            f"/jobs/{jid}/cuts",
            json={"piece_id": root, "orient": "V", "pos": 40},
        )
        self.assertEqual(r.status_code, 200)
        right = r.get_json()["result"]["child_ids"][1]
        rep = self.client.post(
            f"/jobs/{jid}/edge-reports",
            json={"piece_id": right, "edge": "W", "start": 10, "end": 50},
        )
        self.assertEqual(rep.status_code, 200)
        check_id = rep.get_json()["result"]["opened"][0]["check_id"]

        page = self.client.get(f"/jobs/{jid}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("待复检".encode(), page.data)

        ok = self.client.post(
            f"/jobs/{jid}/edge-checks/{check_id}",
            json={"has_burr": False},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["result"]["result"], "合格")

    def test_http_sheet_edge_rejected(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        r = self.client.post(
            f"/jobs/{jid}/edge-reports",
            json={"piece_id": root, "edge": "N", "start": 0, "end": 10},
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["error_code"], "sheet_edge")

    def test_http_stale_check_reports_new_locations(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        self.client.post(
            f"/jobs/{jid}/cuts",
            json={"piece_id": root, "orient": "V", "pos": 40},
        )
        pieces = {p["id"]: p for p in storage.list_pieces(self.db, jid)}
        left = [pid for pid, p in pieces.items() if p["x1"] == 40][0]
        right = [pid for pid, p in pieces.items() if p["x0"] == 40][0]
        rep = self.client.post(
            f"/jobs/{jid}/edge-reports",
            json={"piece_id": right, "edge": "W", "start": 10, "end": 70},
        )
        check_id = rep.get_json()["result"]["opened"][0]["check_id"]
        # The opened check sits on the left piece's E edge.
        self.assertEqual(
            storage.list_edge_checks(self.db, jid)[0]["edge"], "E"
        )
        # Cut lands first.
        self.client.post(
            f"/jobs/{jid}/cuts",
            json={"piece_id": left, "orient": "H", "pos": 50},
        )
        stale = self.client.post(
            f"/jobs/{jid}/edge-checks/{check_id}", json={"has_burr": True}
        )
        self.assertEqual(stale.status_code, 409)
        body = stale.get_json()
        self.assertEqual(body["error_code"], "piece_split")
        self.assertEqual(len(body["relocated"]), 2)

    def test_persistence_across_restart(self):
        jid = self._job()
        root = storage.list_pieces(self.db, jid)[0]["id"]
        cut = self._cut(jid, root, "V", 40)
        storage.create_edge_report(
            self.db, jid, cut["child_ids"][1], "W", 10, 50
        )
        app2 = create_app(self.db)  # new process, same SQLite file
        client2 = app2.test_client()
        page = client2.get(f"/jobs/{jid}")
        self.assertIn("待复检".encode(), page.data)
        self.assertIn(b"10", page.data)


if __name__ == "__main__":
    unittest.main()
