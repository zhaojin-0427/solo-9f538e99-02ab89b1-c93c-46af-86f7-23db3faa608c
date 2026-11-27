"""SQLite persistence and cut-registration domain logic.

A *piece* row is a node of the cutting tree.  ``status='split'`` pieces have
already been cut and keep their two child rows; only ``active`` leaf pieces
may receive another cut; ``finished`` leaf pieces exactly match a frame and
must not be cut again.
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    paper_w    INTEGER NOT NULL,
    paper_h    INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS frames (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    ord    INTEGER NOT NULL,
    name   TEXT NOT NULL,
    x      INTEGER NOT NULL,
    y      INTEGER NOT NULL,
    w      INTEGER NOT NULL,
    h      INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
           CHECK (status IN ('pending','done','ruined'))
);

CREATE TABLE IF NOT EXISTS pieces (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id    INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES pieces(id) ON DELETE CASCADE,
    ord       INTEGER NOT NULL DEFAULT 0,
    x0        INTEGER NOT NULL,
    y0        INTEGER NOT NULL,
    x1        INTEGER NOT NULL,
    y1        INTEGER NOT NULL,
    status    TEXT NOT NULL DEFAULT 'active'
              CHECK (status IN ('active','split','finished')),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS cuts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    piece_id      INTEGER NOT NULL REFERENCES pieces(id),
    orient        TEXT NOT NULL CHECK (orient IN ('V','H')),
    pos           INTEGER NOT NULL,
    suggested_pos INTEGER,
    deviation     INTEGER,
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- Burr re-inspection.  A row is one *sub-segment to inspect* sitting on one
-- edge of one piece; coordinates are absolute sheet millimetres on the shared
-- cut axis (x for vertical edges N/S, y for horizontal edges E/W).
-- Rows are created by a burr report against the piece on the other side of
-- the knife, and are inherited (clipped to the retained edge segment) by the
-- children when their piece is cut again.  ``status='pending'`` still needs a
-- re-inspection result; ``done`` already carries one.
CREATE TABLE IF NOT EXISTS edge_checks (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    piece_id      INTEGER NOT NULL REFERENCES pieces(id) ON DELETE CASCADE,
    edge          TEXT NOT NULL CHECK (edge IN ('N','E','S','W')),
    axis          TEXT NOT NULL CHECK (axis IN ('x','y')),
    seg_start     INTEGER NOT NULL,
    seg_end       INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending','done')),
    result        TEXT,
    source_report_id INTEGER REFERENCES edge_reports(id) ON DELETE SET NULL,
    origin_check_id INTEGER REFERENCES edge_checks(id) ON DELETE CASCADE,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    checked_at    TEXT,
    CHECK (seg_start < seg_end)
);

-- One burr report from the framer.  The reported defective interval stays on
-- the reporting piece; matching pending checks are opened on the other side.
CREATE TABLE IF NOT EXISTS edge_reports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    piece_id   INTEGER NOT NULL REFERENCES pieces(id),
    edge       TEXT NOT NULL CHECK (edge IN ('N','E','S','W')),
    axis       TEXT NOT NULL CHECK (axis IN ('x','y')),
    rep_start  INTEGER NOT NULL,
    rep_end    INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    CHECK (rep_start < rep_end)
);

CREATE INDEX IF NOT EXISTS idx_frames_job ON frames(job_id);
CREATE INDEX IF NOT EXISTS idx_pieces_job ON pieces(job_id);
CREATE INDEX IF NOT EXISTS idx_cuts_job   ON cuts(job_id);
CREATE INDEX IF NOT EXISTS idx_checks_job ON edge_checks(job_id);
CREATE INDEX IF NOT EXISTS idx_reports_job ON edge_reports(job_id);
"""


# The four piece edges: name -> (axis measured along the edge, coordinate
# member that must equal the cut position, cut orientation that can create
# the edge, which child keeps it, 0=first/1=second).
EDGE_SPEC: Dict[str, Tuple[str, str, str, int]] = {
    "N": ("x", "y0", "H", 0),  # horizontal edge, kept by the upper child
    "S": ("x", "y1", "H", 1),  # horizontal edge, kept by the lower child
    "W": ("y", "x0", "V", 0),  # vertical edge, kept by the left child
    "E": ("y", "x1", "V", 1),  # vertical edge, kept by the right child
}
EDGE_NAME_CN = {"N": "横边(上)", "S": "横边(下)", "W": "竖边(左)", "E": "竖边(右)"}
# The matching edge on the other side of the knife faces the opposite way.
OPPOSITE_EDGE = {"N": "S", "S": "N", "W": "E", "E": "W"}


class CutRejected(Exception):
    """Raised when a cut registration violates one of the rejection rules."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class CheckRejected(Exception):
    """Raised when a burr report or inspection entry cannot be accepted."""

    def __init__(self, code: str, message: str, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        pass
    return conn


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Job / frame creation
# ---------------------------------------------------------------------------


def _mark_finished_matches(
    conn: sqlite3.Connection, job_id: int
) -> List[Dict[str, Any]]:
    """Mark leaf pieces that exactly equal a pending frame as finished."""
    frames = conn.execute(
        "SELECT * FROM frames WHERE job_id=? AND status='pending'", (job_id,)
    ).fetchall()
    finished: List[Dict[str, Any]] = []
    pieces = conn.execute(
        "SELECT * FROM pieces WHERE job_id=? AND status='active'", (job_id,)
    ).fetchall()
    for pc in pieces:
        for fr in frames:
            if (
                pc["x0"] == fr["x"]
                and pc["y0"] == fr["y"]
                and pc["x1"] == fr["x"] + fr["w"]
                and pc["y1"] == fr["y"] + fr["h"]
            ):
                conn.execute(
                    "UPDATE pieces SET status='finished' WHERE id=?", (pc["id"],)
                )
                conn.execute(
                    "UPDATE frames SET status='done' WHERE id=?", (fr["id"],)
                )
                finished.append(
                    {"piece_id": pc["id"], "frame_id": fr["id"], "name": fr["name"]}
                )
                break
    return finished


def create_job(
    db_path: str,
    name: str,
    paper_w: int,
    paper_h: int,
    frames: Sequence[Dict[str, Any]],
) -> int:
    conn = connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO jobs(name, paper_w, paper_h) VALUES (?,?,?)",
            (name, paper_w, paper_h),
        )
        job_id = int(cur.lastrowid)
        for i, fr in enumerate(frames):
            conn.execute(
                """INSERT INTO frames(job_id, ord, name, x, y, w, h)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    job_id,
                    i,
                    fr["name"],
                    fr["x"],
                    fr["y"],
                    fr["w"],
                    fr["h"],
                ),
            )
        conn.execute(
            """INSERT INTO pieces(job_id, parent_id, ord, x0, y0, x1, y1, status)
               VALUES (?,?,?,?,?,?,?, 'active')""",
            (job_id, None, 0, 0, 0, paper_w, paper_h),
        )
        _mark_finished_matches(conn, job_id)
        conn.commit()
        return job_id
    finally:
        conn.close()


def reset_progress(db_path: str, job_id: int) -> None:
    """Delete every registered cut and recreate the single sheet piece."""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if job is None:
            raise KeyError(job_id)
        conn.execute("DELETE FROM cuts WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM edge_checks WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM edge_reports WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM pieces WHERE job_id=?", (job_id,))
        conn.execute(
            "UPDATE frames SET status='pending' WHERE job_id=?", (job_id,)
        )
        conn.execute(
            """INSERT INTO pieces(job_id, parent_id, ord, x0, y0, x1, y1, status)
               VALUES (?,?,?,?,?,?,?, 'active')""",
            (job_id, None, 0, 0, 0, job["paper_w"], job["paper_h"]),
        )
        _mark_finished_matches(conn, job_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def delete_job(db_path: str, job_id: int) -> None:
    conn = connect(db_path)
    try:
        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def get_job(db_path: str, job_id: int) -> Optional[sqlite3.Row]:
    conn = connect(db_path)
    try:
        return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    finally:
        conn.close()


def list_jobs(db_path: str) -> List[sqlite3.Row]:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC"
        ).fetchall()
    finally:
        conn.close()


def list_frames(db_path: str, job_id: int) -> List[sqlite3.Row]:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT * FROM frames WHERE job_id=? ORDER BY ord, id", (job_id,)
        ).fetchall()
    finally:
        conn.close()


def list_pieces(db_path: str, job_id: int) -> List[sqlite3.Row]:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT * FROM pieces WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
    finally:
        conn.close()


def list_cuts(db_path: str, job_id: int) -> List[sqlite3.Row]:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT * FROM cuts WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Cut registration
# ---------------------------------------------------------------------------


def _segment_crosses_frame(
    orient: str,
    pos: int,
    px0: int,
    py0: int,
    px1: int,
    py1: int,
    fr: sqlite3.Row,
) -> bool:
    """True if the full cut segment passes through the frame *interior*."""
    fx0, fy0 = fr["x"], fr["y"]
    fx1, fy1 = fr["x"] + fr["w"], fr["y"] + fr["h"]
    if orient == "V":
        if not (fx0 < pos < fx1):
            return False
        # strict overlap of the segment's y interval with frame interior y
        return max(py0, fy0) < min(py1, fy1)
    else:
        if not (fy0 < pos < fy1):
            return False
        return max(px0, fx0) < min(px1, fx1)


def register_cut(
    db_path: str,
    job_id: int,
    piece_id: int,
    orient: str,
    pos: int,
    suggested_pos: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate and persist one actual cut.

    Raises :class:`CutRejected` on the three rejection conditions or on
    invalid arguments; the database is left untouched in that case.
    """
    if orient not in ("V", "H"):
        raise CutRejected("bad_orient", "方向必须是 V（竖切）或 H（横切）。")
    if not isinstance(pos, int):
        raise CutRejected("bad_pos", "刀位必须是整数毫米。")

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")

        job = conn.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if job is None:
            raise CutRejected("no_job", "印张不存在。")

        piece = conn.execute(
            "SELECT * FROM pieces WHERE id=? AND job_id=?",
            (piece_id, job_id),
        ).fetchone()
        if piece is None:
            raise CutRejected(
                "no_piece", f"找不到属于本印张的纸片 #{piece_id}。"
            )

        child = conn.execute(
            "SELECT 1 FROM pieces WHERE parent_id=? LIMIT 1", (piece_id,)
        ).fetchone()
        if piece["status"] == "split" or child is not None:
            raise CutRejected(
                "already_split",
                f"纸片 #{piece_id} 已经裁过并分成两片，不能在旧纸片上重复登记；"
                "请在当前的子纸片中选择下刀对象。",
            )

        if piece["status"] == "finished":
            raise CutRejected(
                "finished",
                f"纸片 #{piece_id} 已是四边与画框重合的成品，再下刀会裁坏版画，"
                "登记已拒绝。",
            )

        x0, y0, x1, y1 = (
            piece["x0"],
            piece["y0"],
            piece["x1"],
            piece["y1"],
        )
        if orient == "V" and not (x0 < pos < x1):
            raise CutRejected(
                "outside",
                f"竖切刀位 x={pos} 不在纸片 #{piece_id} 内部"
                f"（要求 {x0} < x < {x1} 的整数位置），登记已拒绝，进度未改动。",
            )
        if orient == "H" and not (y0 < pos < y1):
            raise CutRejected(
                "outside",
                f"横切刀位 y={pos} 不在纸片 #{piece_id} 内部"
                f"（要求 {y0} < y < {y1} 的整数位置），登记已拒绝，进度未改动。",
            )

        frames = conn.execute(
            "SELECT * FROM frames WHERE job_id=? AND status='pending'",
            (job_id,),
        ).fetchall()

        # Defensive: an active piece exactly matching a pending frame is a
        # finished product even if its status lagged behind.
        for fr in frames:
            if (
                x0 == fr["x"]
                and y0 == fr["y"]
                and x1 == fr["x"] + fr["w"]
                and y1 == fr["y"] + fr["h"]
            ):
                conn.execute(
                    "UPDATE pieces SET status='finished' WHERE id=?",
                    (piece_id,),
                )
                conn.execute(
                    "UPDATE frames SET status='done' WHERE id=?", (fr["id"],)
                )
                conn.commit()
                raise CutRejected(
                    "finished",
                    f"纸片 #{piece_id} 与画框「{fr['name']}」四边重合，已是成品，"
                    "登记已拒绝。",
                )

        crossed = [
            fr
            for fr in frames
            if _segment_crosses_frame(
                orient, pos, x0, y0, x1, y1, fr
            )
        ]

        deviation: Optional[int] = None
        if suggested_pos is not None:
            deviation = pos - suggested_pos

        cur = conn.execute(
            """INSERT INTO cuts(job_id, piece_id, orient, pos,
                                suggested_pos, deviation)
               VALUES (?,?,?,?,?,?)""",
            (job_id, piece_id, orient, pos, suggested_pos, deviation),
        )
        cut_id = int(cur.lastrowid)

        conn.execute(
            "UPDATE pieces SET status='split' WHERE id=?", (piece_id,)
        )

        if orient == "V":
            children_geom = [
                (x0, y0, pos, y1),
                (pos, y0, x1, y1),
            ]
        else:
            children_geom = [
                (x0, y0, x1, pos),
                (x0, pos, x1, y1),
            ]

        child_ids: List[int] = []
        for ord_i, (cx0, cy0, cx1, cy1) in enumerate(children_geom):
            cc = conn.execute(
                """INSERT INTO pieces(job_id, parent_id, ord,
                                      x0, y0, x1, y1, status)
                   VALUES (?,?,?,?,?,?,?, 'active')""",
                (job_id, piece_id, ord_i, cx0, cy0, cx1, cy1),
            )
            child_ids.append(int(cc.lastrowid))

        # Burr checks follow only the child that keeps each old edge; the
        # fresh cut edge and unrelated branches are untouched.
        _inherit_checks_for_cut(
            conn, job_id, piece, child_ids, children_geom
        )

        ruined_names: List[str] = []
        for fr in crossed:
            conn.execute(
                "UPDATE frames SET status='ruined' WHERE id=?", (fr["id"],)
            )
            ruined_names.append(fr["name"])

        finished = _mark_finished_matches(conn, job_id)

        note_parts: List[str] = []
        if deviation:
            note_parts.append(f"偏 {deviation:+d} mm")
        if ruined_names:
            note_parts.append("切坏 " + "、".join(ruined_names))
        if finished:
            note_parts.append(
                "成品 " + "、".join(x["name"] for x in finished)
            )
        note = "；".join(note_parts)
        conn.execute("UPDATE cuts SET note=? WHERE id=?", (note, cut_id))

        conn.commit()

        return {
            "cut_id": cut_id,
            "piece_id": piece_id,
            "orient": orient,
            "pos": pos,
            "deviation": deviation,
            "child_ids": child_ids,
            "ruined": ruined_names,
            "finished": finished,
            "note": note,
        }
    except CutRejected:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Burr re-inspection
# ---------------------------------------------------------------------------


def _edge_axis(edge: str) -> str:
    return EDGE_SPEC[edge][0]


def _piece_edge_interval(piece: sqlite3.Row, edge: str) -> Tuple[int, int]:
    """Absolute [start, end) interval measured along the edge."""
    axis = _edge_axis(edge)
    if axis == "x":
        return piece["x0"], piece["x1"]
    return piece["y0"], piece["y1"]


def _resolve_edge_origin(
    conn: sqlite3.Connection, piece: sqlite3.Row, edge: str
) -> Tuple[Optional[sqlite3.Row], Optional[sqlite3.Row]]:
    """Walk the cutting tree up to the cut that created this edge.

    Returns ``(cut, opposite_child_piece)``.  The opposite child is the root
    of the sibling subtree at that cut, i.e. the piece on the other side of
    that knife.  Returns ``(None, None)`` for an original sheet edge, which
    has no counterpart piece.
    """
    _axis, coord_attr, cut_orient, _kept_ord = EDGE_SPEC[edge]
    edge_coord = piece[coord_attr]
    cur_id = piece["id"]
    while cur_id is not None:
        cur = conn.execute(
            "SELECT * FROM pieces WHERE id=?", (cur_id,)
        ).fetchone()
        parent_id = cur["parent_id"]
        if parent_id is None:
            break
        parent = conn.execute(
            "SELECT * FROM pieces WHERE id=?", (parent_id,)
        ).fetchone()
        cut = conn.execute(
            "SELECT * FROM cuts WHERE piece_id=? AND job_id=? ORDER BY id LIMIT 1",
            (parent["id"], parent["job_id"]),
        ).fetchone()
        if (
            cut is not None
            and cut["orient"] == cut_orient
            and cut["pos"] == edge_coord
        ):
            # This cut produced the edge: our current subtree is on one side,
            # the sibling child is the counterpart on the other side.
            opp_ord = 1 - cur["ord"]
            opp = conn.execute(
                "SELECT * FROM pieces WHERE parent_id=? AND ord=?",
                (parent["id"], opp_ord),
            ).fetchone()
            return cut, opp
        # The edge predates this cut: climb into the parent and keep looking.
        cur_id = parent_id
    return None, None


def _leaf_descendants(
    conn: sqlite3.Connection, root_id: int
) -> List[sqlite3.Row]:
    """All current leaf pieces under *root_id* (inclusive)."""
    rows = conn.execute(
        """
        WITH RECURSIVE tree(id) AS (
            SELECT ?
            UNION ALL
            SELECT p.id FROM pieces p JOIN tree t ON p.parent_id = t.id
        )
        SELECT pc.* FROM pieces pc
        JOIN tree t ON pc.id = t.id
        WHERE NOT EXISTS (SELECT 1 FROM pieces c WHERE c.parent_id = pc.id)
        ORDER BY pc.id
        """,
        (root_id,),
    ).fetchall()
    return list(rows)


def list_edge_checks(
    db_path: str, job_id: int, status: Optional[str] = None
) -> List[sqlite3.Row]:
    """Live checks only: rows whose piece is still an unsplit leaf.

    Superseded rows on split ancestors are retained for stale-number
    redirection but excluded here.  Pass ``status='pending'``/``'done'`` to
    filter further.
    """
    conn = connect(db_path)
    try:
        sql = """
            SELECT c.* FROM edge_checks c
            WHERE c.job_id=?
              AND NOT EXISTS (SELECT 1 FROM pieces ch
                              WHERE ch.parent_id = c.piece_id)
        """
        params: List[Any] = [job_id]
        if status is not None:
            sql += " AND c.status=?"
            params.append(status)
        sql += " ORDER BY c.id"
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def list_edge_reports(db_path: str, job_id: int) -> List[sqlite3.Row]:
    conn = connect(db_path)
    try:
        return conn.execute(
            "SELECT * FROM edge_reports WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
    finally:
        conn.close()


def create_edge_report(
    db_path: str,
    job_id: int,
    piece_id: int,
    edge: str,
    start: int,
    end: int,
) -> Dict[str, Any]:
    """Register a burr interval and open pending checks on the counterpart side.

    The interval is given in edge-local integer millimetres measured from the
    horizontal edge's left end or the vertical edge's top end.
    """
    if edge not in EDGE_SPEC:
        raise CheckRejected("bad_edge", "边必须是 N/E/S/W 之一。")
    if not isinstance(start, int) or not isinstance(end, int):
        raise CheckRejected("bad_interval", "起止刻度必须是整数毫米。")
    if start >= end:
        raise CheckRejected("bad_interval", "区间起点必须严格小于终点。")

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)
        ).fetchone()
        if job is None:
            raise CheckRejected("no_job", "印张不存在。")
        piece = conn.execute(
            "SELECT * FROM pieces WHERE id=? AND job_id=?",
            (piece_id, job_id),
        ).fetchone()
        if piece is None:
            raise CheckRejected(
                "no_piece", f"找不到属于本印张的纸片 #{piece_id}。"
            )

        axis = _edge_axis(edge)
        lo, hi = _piece_edge_interval(piece, edge)
        if not (lo <= start and end <= hi):
            raise CheckRejected(
                "outside",
                f"毛边区间 [{start}, {end}) 不在纸片 #{piece_id} {EDGE_NAME_CN[edge]}"
                f"的刻度范围 [{lo}, {hi}] 内，登记已拒绝。",
            )

        cut, opposite = _resolve_edge_origin(conn, piece, edge)
        if cut is None or opposite is None:
            # Original sheet boundary: no counterpart, nothing to re-inspect.
            raise CheckRejected(
                "sheet_edge",
                f"纸片 #{piece_id} 的{EDGE_NAME_CN[edge]}是原纸边，没有对片，"
                "无需复检。",
            )

        rep = conn.execute(
            """INSERT INTO edge_reports(job_id, piece_id, edge, axis,
                                        rep_start, rep_end)
               VALUES (?,?,?,?,?,?)""",
            (job_id, piece_id, edge, axis, start, end),
        )
        report_id = int(rep.lastrowid)

        # The counterpart edge faces the opposite way but shares the knife
        # line, so the axis and its absolute local marks coincide on both
        # sides (e.g. a W edge at x=k faces the neighbour's E edge at x=k).
        match_edge = OPPOSITE_EDGE[edge]
        opened: List[Dict[str, Any]] = []
        leaves = _leaf_descendants(conn, opposite["id"])
        for leaf in leaves:
            llo, lhi = _piece_edge_interval(leaf, match_edge)
            s, e = max(start, llo), min(end, lhi)
            if s >= e:
                # Only touches an endpoint (or misses): no re-inspection.
                continue
            cur = conn.execute(
                """INSERT INTO edge_checks(job_id, piece_id, edge, axis,
                                           seg_start, seg_end, status,
                                           source_report_id)
                   VALUES (?,?,?,?,?,?,'pending',?)""",
                (job_id, leaf["id"], match_edge, axis, s, e, report_id),
            )
            opened.append(
                {
                    "check_id": int(cur.lastrowid),
                    "piece_id": leaf["id"],
                    "edge": match_edge,
                    "start": s,
                    "end": e,
                }
            )

        conn.commit()
        return {
            "report_id": report_id,
            "piece_id": piece_id,
            "edge": edge,
            "start": start,
            "end": end,
            "cut_id": cut["id"],
            "cut_orient": cut["orient"],
            "cut_pos": cut["pos"],
            "opened": opened,
        }
    except CheckRejected:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _inherit_checks_for_cut(
    conn: sqlite3.Connection,
    job_id: int,
    piece: sqlite3.Row,
    child_ids: List[int],
    children_geom: List[Tuple[int, int, int, int]],
) -> None:
    """Carry pending/done checks over onto the children's retained edges.

    A child inherits a check only when it keeps the matching edge; the
    interval is clipped to the segment that actually survives.  Fresh cut
    edges get nothing, and other branches are never recomputed.
    """
    rows = conn.execute(
        "SELECT * FROM edge_checks WHERE job_id=? AND piece_id=?",
        (job_id, piece["id"]),
    ).fetchall()
    if not rows:
        return
    children = [
        conn.execute("SELECT * FROM pieces WHERE id=?", (cid,)).fetchone()
        for cid in child_ids
    ]
    for chk in rows:
        edge = chk["edge"]
        # A child keeps the edge only if its geometry still contains that side
        # of the parent; the fresh cut edge never inherits an old check.
        for ord_i, child in enumerate(children):
            geom = children_geom[ord_i]
            cx0, cy0, cx1, cy1 = geom
            keeps = (
                (edge == "N" and cy0 == piece["y0"])
                or (edge == "S" and cy1 == piece["y1"])
                or (edge == "W" and cx0 == piece["x0"])
                or (edge == "E" and cx1 == piece["x1"])
            )
            if not keeps:
                continue
            if chk["axis"] == "x":
                clo, chi = cx0, cx1
            else:
                clo, chi = cy0, cy1
            s, e = max(chk["seg_start"], clo), min(chk["seg_end"], chi)
            if s >= e:
                continue  # endpoint touch only: nothing retained
            conn.execute(
                """INSERT INTO edge_checks(job_id, piece_id, edge, axis,
                                           seg_start, seg_end, status, result,
                                           source_report_id, origin_check_id,
                                           checked_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id,
                    child["id"],
                    edge,
                    chk["axis"],
                    s,
                    e,
                    chk["status"],
                    chk["result"],
                    chk["source_report_id"],
                    chk["id"],
                    chk["checked_at"],
                ),
            )
    # Keep the parent rows in place (now superseded) so an inspector who
    # submits the old piece number can be redirected to the inherited child
    # locations.  Live lists only show rows whose piece is still a leaf.


def update_edge_check(
    db_path: str, job_id: int, check_id: int, has_burr: bool
) -> Dict[str, Any]:
    """Record an inspector's result for one pending sub-segment."""
    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        chk = conn.execute(
            "SELECT * FROM edge_checks WHERE id=? AND job_id=?",
            (check_id, job_id),
        ).fetchone()
        if chk is None:
            raise CheckRejected("no_check", "找不到这条复检记录。")
        piece = conn.execute(
            "SELECT * FROM pieces WHERE id=? AND job_id=?",
            (chk["piece_id"], job_id),
        ).fetchone()
        inherited = conn.execute(
            "SELECT 1 FROM edge_checks WHERE origin_check_id=? LIMIT 1",
            (chk["id"],),
        ).fetchone()
        split_child = (
            conn.execute(
                "SELECT 1 FROM pieces WHERE parent_id=? LIMIT 1",
                (chk["piece_id"],),
            ).fetchone()
            if piece is not None
            else None
        )
        if piece is None or inherited is not None or split_child is not None:
            # A cut landed first: this row was inherited by the children, so
            # the old piece number is stale and the new locations are shown.
            relocated = _relocated_checks(conn, job_id, chk)
            raise CheckRejected(
                "piece_split",
                f"纸片 #{chk['piece_id']} 已再次落刀分成子片，"
                "请按新的复检位置登记。",
                {"relocated": relocated},
            )
        result = "毛边" if has_burr else "合格"
        conn.execute(
            """UPDATE edge_checks
               SET status='done', result=?,
                   checked_at=datetime('now','localtime')
               WHERE id=?""",
            (result, check_id),
        )
        conn.commit()
        return {
            "check_id": check_id,
            "piece_id": chk["piece_id"],
            "edge": chk["edge"],
            "start": chk["seg_start"],
            "end": chk["seg_end"],
            "result": result,
        }
    except CheckRejected:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _relocated_checks(
    conn: sqlite3.Connection, job_id: int, stale: sqlite3.Row
) -> List[Dict[str, Any]]:
    """Current descendant rows of a stale check (for error messages).

    Follows the ``origin_check_id`` inheritance chain across repeated cuts.
    """
    rows = conn.execute(
        """
        WITH RECURSIVE chain(id) AS (
            SELECT ?
            UNION ALL
            SELECT c.id FROM edge_checks c JOIN chain t ON c.origin_check_id = t.id
        )
        SELECT * FROM edge_checks
        WHERE job_id=? AND id IN (SELECT id FROM chain)
        ORDER BY id
        """,
        (stale["id"], job_id),
    ).fetchall()
    out = []
    for r in rows:
        if r["id"] == stale["id"]:
            continue
        out.append(
            {
                "check_id": r["id"],
                "piece_id": r["piece_id"],
                "edge": r["edge"],
                "start": r["seg_start"],
                "end": r["seg_end"],
                "status": r["status"],
                "result": r["result"],
            }
        )
    return out
