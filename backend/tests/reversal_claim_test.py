"""Regresi: reversal dokumen tidak boleh diposting dua kali untuk baris asli yang sama.

Latar: MI/2026/11/00041 (2026-11-17 03:33:43) mendapat DUA reversal (+12) terpaut 99 ms karena dua
proses membaca baris asli sebelum salah satunya menandai `reversed`. Perbaikan: setiap baris asli
diklaim atomik (`reversal_guard.claim_original`) sebelum kompensasi diposting.

Yang diuji:
- `claim_original`: klaim pertama berhasil; klaim kedua saat klaim masih segar ditolak; klaim basi
  boleh diambil alih; baris yang sudah `reversed` / `is_reversal` tidak bisa diklaim.
- `server.reverse_document_valuation` (fake DB, tanpa jaringan):
  * dua pemanggilan berurutan -> reversal hanya diposting SEKALI;
  * baris yang sedang diklaim proses lain dilewati (`skipped`);
  * klaim basi diambil alih dan reversal diposting;
  * bila posting gagal, klaim dilepas sehingga percobaan berikutnya berhasil.

Jalankan: cd backend && PYTHONPATH=. MONGO_URL=mongodb://localhost:27017/selftest DB_NAME=selftest \
          ../.venv/Scripts/python.exe tests/reversal_claim_test.py
"""
import asyncio
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import reversal_guard as G  # noqa: E402

FAILS = []
_MISSING = object()


def check(label, cond, extra=None):
    print(("PASS " if cond else "FAIL ") + label + ("" if cond or extra is None else f"  -> {extra!r}"))
    if not cond:
        FAILS.append(label)


def _match(doc, q):
    """Subset semantik Mongo yang dipakai klaim/query reversal."""
    for k, v in (q or {}).items():
        if k == "$or":
            if not any(_match(doc, c) for c in v):
                return False
            continue
        if k == "$and":
            if not all(_match(doc, c) for c in v):
                return False
            continue
        cur = doc.get(k, _MISSING)
        if isinstance(v, dict):
            for op, arg in v.items():
                if op == "$ne":
                    if cur is not _MISSING and cur == arg:
                        return False
                elif op == "$lt":
                    if cur is _MISSING or cur is None or not (cur < arg):
                        return False
                elif op == "$in":
                    if cur is _MISSING or cur not in arg:
                        return False
                else:  # pragma: no cover - operator tak terduga harus terlihat
                    raise NotImplementedError(op)
        elif cur is _MISSING or cur != v:
            return False
    return True


def _apply(doc, patch):
    for op, val in (patch or {}).items():
        if op == "$set":
            doc.update(deepcopy(val))
        elif op == "$unset":
            for k in val:
                doc.pop(k, None)
        else:  # pragma: no cover
            raise NotImplementedError(op)


def _project(doc, projection):
    if not doc:
        return doc
    out = deepcopy(doc)
    if projection and projection.get("_id") == 0:
        out.pop("_id", None)
    return out


class Coll:
    """Koleksi palsu: cukup untuk query & klaim pada modul reversal."""

    def __init__(self, rows=None):
        self.rows = [deepcopy(r) for r in (rows or [])]
        self.posts = 0

    def find(self, q, projection=None):
        return FindProxy(self, q, projection)

    async def find_one(self, q, projection=None, sort=None):
        rows = [r for r in self.rows if _match(r, q)]
        return _project(rows[0], projection) if rows else None

    async def find_one_and_update(self, q, patch, projection=None, **kwargs):
        for r in self.rows:
            if _match(r, q):
                before = deepcopy(r)
                _apply(r, patch)
                return _project(before, projection)
        return None

    async def update_one(self, q, patch, upsert=False):
        for r in self.rows:
            if _match(r, q):
                _apply(r, patch)
                return
        if upsert:  # pragma: no cover - tidak dipakai jalur ini
            doc = {k: v for k, v in q.items() if not isinstance(v, dict)}
            _apply(doc, patch)
            self.rows.append(doc)

    async def update_many(self, q, patch):
        for r in self.rows:
            if _match(r, q):
                _apply(r, patch)

    async def insert_one(self, doc):
        self.rows.append(deepcopy(doc))


class FindProxy:
    def __init__(self, coll, q, projection=None):
        self.coll, self.q, self.projection, self.sort_spec = coll, q, projection, None

    def sort(self, key, direction=1):
        self.sort_spec = [(key, direction)]
        return self

    async def to_list(self, n=None):
        rows = [r for r in self.coll.rows if _match(r, self.q)]
        for key, direction in reversed(self.sort_spec or []):
            rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction < 0)
        rows = [_project(r, self.projection) for r in rows]
        return rows[:n] if n is not None else rows


# ---------------------------------------------------------------- guard unit
def test_guard():
    now = datetime.now(timezone.utc)
    fresh = now.isoformat()
    stale_row = (now - timedelta(seconds=G.STALE_SECONDS + 60)).isoformat()
    stale_cut = (now - timedelta(seconds=G.STALE_SECONDS)).isoformat()
    old = (now - timedelta(seconds=G.STALE_SECONDS - 60)).isoformat()

    rows = [
        {"id": "a", "qty_in": 1},
        {"id": "b", "qty_in": 1, "reversing": True, "reversing_at": fresh},
        {"id": "c", "qty_in": 1, "reversing": True, "reversing_at": stale_row},
        {"id": "d", "qty_in": 1, "reversed": True},
        {"id": "e", "qty_in": 1, "is_reversal": True},
        {"id": "f", "qty_in": 1, "reversing": True, "reversing_at": old},
        {"id": "g", "qty_in": 1, "reversing": False, "reversing_at": fresh},
    ]
    coll = Coll(rows)
    run = lambda coro: asyncio.get_event_loop().run_until_complete(coro)  # noqa: E731

    got = run(G.claim_original(coll, "a", fresh, stale_cut))
    check("guard: klaim pertama berhasil", got is not None and got.get("id") == "a", got)
    check("guard: klaim pertama menandai reversing",
          coll.rows[0].get("reversing") is True and coll.rows[0].get("reversing_at") == fresh, coll.rows[0])

    got = run(G.claim_original(coll, "a", fresh, stale_cut))
    check("guard: klaim kedua (masih segar) ditolak", got is None, got)
    check("guard: klaim kedua tidak mengubah penanda",
          coll.rows[0].get("reversing") is True and coll.rows[0].get("reversing_at") == fresh, coll.rows[0])

    got = run(G.claim_original(coll, "b", fresh, stale_cut))
    check("guard: klaim proses lain yang masih segar ditolak", got is None, got)

    got = run(G.claim_original(coll, "c", fresh, stale_cut))
    check("guard: klaim basi boleh diambil alih",
          got is not None and coll.rows[2].get("reversing_at") == fresh, got)

    got = run(G.claim_original(coll, "d", fresh, stale_cut))
    check("guard: baris sudah reversed tidak bisa diklaim", got is None, got)

    got = run(G.claim_original(coll, "e", fresh, stale_cut))
    check("guard: baris is_reversal tidak bisa diklaim", got is None, got)

    got = run(G.claim_original(coll, "f", fresh, stale_cut))
    check("guard: klaim belum basi ditolak (reversing_at baru)", got is None, got)

    got = run(G.claim_original(coll, "g", fresh, stale_cut))
    check("guard: reversing=False boleh diklaim ulang",
          got is not None and coll.rows[6].get("reversing_at") == fresh, got)


# ------------------------------------------------- reverse_document_valuation
def _entry(eid, **kw):
    base = {"id": eid, "doc_id": "doc1", "doc_type": "MI", "doc_no": "MI/1", "item_id": "item1",
            "warehouse_id": "wh1", "line_id": f"line-{eid}", "qty_in": 12, "qty_out": 0,
            "value_in": 120000, "value_out": 0, "at": "2026-11-17T03:33:42+00:00"}
    base.update(kw)
    return base


def build(entries):
    import server

    vl = Coll(entries)
    sl = Coll([{"id": "sl1", "doc_id": "doc1", "item_id": "item1", "warehouse_id": "wh1"}])
    server.db = SimpleNamespace(valuation_ledger=vl, stock_ledger=sl, opname_locks=Coll())
    posted = []

    async def fake_post_movement(*args, **kwargs):
        posted.append({"args": args, "kwargs": kwargs})
        return {"idempotent": False}

    async def fake_stock_balance(*args, **kwargs):
        return 1e9

    server.post_movement = fake_post_movement
    server.stock_balance = fake_stock_balance
    return server, vl, sl, posted


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_reverse():
    # 1) Dua pemanggilan berurutan -> hanya satu reversal yang diposting.
    server, vl, sl, posted = build([_entry("e1")])
    res1 = run(server.reverse_document_valuation("doc1"))
    res2 = run(server.reverse_document_valuation("doc1"))
    check("reverse: panggilan pertama membalik 1 baris", res1.get("reversed") == 1, res1)
    check("reverse: panggilan kedua tidak memposting lagi",
          res2.get("reversed") == 0 and res2.get("already") is True, res2)
    check("reverse: total posting = 1", len(posted) == 1, len(posted))
    check("reverse: source_key deterministik rev::e1", posted[0]["kwargs"].get("source_key") == "rev::e1", posted[0])
    check("reverse: baris asli ditandai reversed & klaim dilepas",
          vl.rows[0].get("reversed") is True and vl.rows[0].get("reversing") is False, vl.rows[0])
    check("reverse: stock_ledger ikut ditandai reversed", sl.rows[0].get("reversed") is True, sl.rows[0])

    # 2) Baris sedang diklaim proses lain (segar) -> dilewati.
    now = datetime.now(timezone.utc).isoformat()
    server, vl, sl, posted = build([_entry("e1", reversing=True, reversing_at=now)])
    res = run(server.reverse_document_valuation("doc1"))
    check("reverse: klaim segar proses lain -> skipped",
          res.get("reversed") == 0 and res.get("skipped") == 1, res)
    check("reverse: tidak ada posting saat klaim ditolak", len(posted) == 0, len(posted))

    # 3) Klaim basi -> diambil alih dan reversal diposting.
    stale = (datetime.now(timezone.utc) - timedelta(seconds=G.STALE_SECONDS + 60)).isoformat()
    server, vl, sl, posted = build([_entry("e1", reversing=True, reversing_at=stale)])
    res = run(server.reverse_document_valuation("doc1"))
    check("reverse: klaim basi diambil alih", res.get("reversed") == 1 and len(posted) == 1, res)
    check("reverse: baris hasil ambil alih ditandai reversed", vl.rows[0].get("reversed") is True, vl.rows[0])

    # 4) Posting gagal -> klaim dilepas, retry berikutnya berhasil.
    server, vl, sl, posted = build([_entry("e1")])

    async def boom(*args, **kwargs):
        raise RuntimeError("simulasi gagal posting")

    orig_post = server.post_movement
    server.post_movement = boom
    try:
        run(server.reverse_document_valuation("doc1"))
        check("reverse: error posting diteruskan", False, "tidak melempar")
    except RuntimeError:
        check("reverse: error posting diteruskan", True)
    check("reverse: klaim dilepas setelah gagal",
          vl.rows[0].get("reversing") is False and vl.rows[0].get("reversed") is None, vl.rows[0])

    server.post_movement = orig_post
    res = run(server.reverse_document_valuation("doc1"))
    check("reverse: retry setelah gagal berhasil", res.get("reversed") == 1, res)

    # 5) Baris kedua yang sudah reversed tidak ikut dihitung (find mengecualikan).
    server, vl, sl, posted = build([_entry("e1"), _entry("e2", reversed=True)])
    res = run(server.reverse_document_valuation("doc1"))
    check("reverse: hanya baris belum reversed yang dibalik", res.get("reversed") == 1, res)


if __name__ == "__main__":
    test_guard()
    test_reverse()
    if FAILS:
        print(f"GAGAL: {len(FAILS)} -> {FAILS}")
        sys.exit(1)
    print("SEMUA LULUS")
