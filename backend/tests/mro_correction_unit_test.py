"""Unit test Koreksi MRO setelah submit (cascade RO/PO) — fake DB, tanpa jaringan.

Menguji `backend/mro_correction_layer.py`:
- atribut (gudang/proyek/unit) mengalir MRO -> RO -> PO, approval PO direset, audit + notifikasi;
- qty berubah proporsional di alokasi/RO/PO dan total PO dihitung ulang;
- barang berubah -> item RO/PO ikut, harga PO direset 0 + wajib isi ulang, PO Draft;
- guard: PO sudah Approved, DO aktif, divisi berubah, baris gabungan multi-sumber, SPK;
- hapus baris MRO tanpa turunan; baris baru tanpa turunan; PO tidak boleh menjadi kosong.

Jalankan: cd backend && PYTHONPATH=. MONGO_URL=mongodb://localhost:27017/selftest DB_NAME=selftest \
          ../.venv/Scripts/python.exe tests/mro_correction_unit_test.py
"""
import asyncio
import sys
import types
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FAILS = []
_MISSING = object()


def check(label, cond, extra=None):
    print(("PASS " if cond else "FAIL ") + label + ("" if cond or extra is None else f"  -> {extra!r}"))
    if not cond:
        FAILS.append(label)


def _match(doc, q):
    for k, v in (q or {}).items():
        cur = doc.get(k, _MISSING)
        if isinstance(v, dict):
            if "$in" in v and (cur is _MISSING or cur not in v["$in"]):
                return False
            if "$ne" in v and cur is not _MISSING and cur == v["$ne"]:
                return False
            if "$exists" in v and bool(v["$exists"]) != (cur is not _MISSING):
                return False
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


class Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.spec = []

    def sort(self, key, direction=1):
        self.spec.append((key, direction))
        return self

    async def to_list(self, n=None):
        rows = deepcopy(self.rows)
        for key, direction in reversed(self.spec):
            rows.sort(key=lambda r: str(r.get(key) or ""), reverse=direction < 0)
        return rows[:n] if n is not None else rows


class Coll:
    def __init__(self, rows=None):
        self.rows = [deepcopy(r) for r in (rows or [])]

    def find(self, q=None, projection=None, *a, **k):
        return Cursor([r for r in self.rows if _match(r, q or {})])

    async def find_one(self, q=None, projection=None, *a, **k):
        for r in self.rows:
            if _match(r, q or {}):
                return deepcopy(r)
        return None

    async def update_one(self, q, patch, upsert=False):
        for r in self.rows:
            if _match(r, q):
                _apply(r, patch)
                return
        if upsert:
            doc = {k: v for k, v in q.items() if not isinstance(v, dict)}
            _apply(doc, patch)
            self.rows.append(doc)

    async def update_many(self, q, patch):
        for r in self.rows:
            if _match(r, q):
                _apply(r, patch)

    async def insert_one(self, doc):
        self.rows.append(deepcopy(doc))

    async def delete_one(self, q):
        for i, r in enumerate(self.rows):
            if _match(r, q):
                self.rows.pop(i)
                return

    async def delete_many(self, q):
        self.rows = [r for r in self.rows if not _match(r, q)]


class Server:
    def __init__(self):
        self.db = SimpleNamespace(**{
            name: Coll() for name in (
                "mro", "mro_lines", "ro", "ro_lines", "po", "po_lines", "do", "mi",
                "allocations", "procurement_item_spk_allocations", "approval_tasks", "po_approvals",
                "items", "warehouses", "projects", "units",
            )
        })
        self.audits, self.notes, self._n = [], [], 0

    def gid(self):
        self._n += 1
        return f"new-{self._n}"

    def now_iso(self):
        return "2026-12-09T00:00:00+00:00"

    async def audit(self, *a, **k):
        self.audits.append((a, k))

    async def notify(self, *a, **k):
        self.notes.append((a, k))


USER = {"id": "u1", "email": "korektor@test", "name": "Korektor", "role": "corrector"}


class FakeUOM:
    async def _normalize_body(self, server, body):
        out = deepcopy(body)
        metas = []
        for line in out.get("lines") or []:
            line["qty"] = float(line.get("qty") or 0)
            line["unit"] = line.get("unit") or "PCS"
            metas.append({"display_qty": line["qty"], "conversion_factor": 1.0,
                          "display_unit": line["unit"], "base_unit": line["unit"],
                          "uom_id": None, "base_qty": line["qty"], "base_uom_id": None})
        return out, metas


class FakeTax:
    async def prepare_po(self, db, body, doc=None, old_lines=None):
        return 2

    def header_outputs(self, totals):
        return {}


class FakeDPM:
    @staticmethod
    def compute_po_totals(header, lines):
        out, gross = [], 0.0
        for l in lines:
            q, p = float(l.get("qty") or 0), float(l.get("price") or 0)
            total = q * p
            gross += total
            x = dict(l)
            x.update({"dpp": total, "tax_amount": 0.0, "tax_inclusive": False, "total": total})
            out.append(x)
        return out, {"gross_total": gross, "item_discount_total": 0.0,
                     "subtotal_after_item_discount": gross, "final_discount_type": header.get("final_discount_type"),
                     "final_discount_value": 0.0, "final_discount_amount": 0.0, "subtotal_after_discount": gross,
                     "tax_total": 0.0, "grand_total": gross}

    @staticmethod
    def compute_po_dp(header, grand_total):
        return {"dp_enabled": False, "dp_type": None, "dp_value": None, "dp_amount": None,
                "dp_remaining": None, "payment_notes": None}

    @staticmethod
    def po_dp_source(po, body):
        return {}


fake_dpm = types.ModuleType("doc_procurement")
fake_dpm.compute_po_totals = FakeDPM.compute_po_totals
fake_dpm.compute_po_dp = FakeDPM.compute_po_dp
fake_dpm.po_dp_source = FakeDPM.po_dp_source
sys.modules["doc_procurement"] = fake_dpm

import mro_correction_layer as M  # noqa: E402

M.uom_layer = FakeUOM()
M.po_tax = FakeTax()


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def expect_http(label, code, fn):
    from fastapi import HTTPException
    try:
        fn()
    except HTTPException as e:
        check(label, e.status_code == code, f"HTTP {e.status_code}: {e.detail}")
        return e
    check(label, False, "tidak melempar HTTPException")
    return None


def base():
    s = Server()
    db = s.db
    db.items.rows = [
        {"id": "itemA", "code": "A", "name": "Barang A", "is_active": True},
        {"id": "itemB", "code": "B", "name": "Barang B", "is_active": True},
    ]
    db.warehouses.rows = [
        {"id": "wh1", "name": "Gudang 1", "division_id": "div1", "is_active": True},
        {"id": "wh2", "name": "Gudang 2", "division_id": "div1", "is_active": True},
        {"id": "whX", "name": "Gudang Divisi Lain", "division_id": "div2", "is_active": True},
    ]
    db.projects.rows = [
        {"id": "pr1", "name": "Proyek 1", "division_id": "div1", "is_active": True},
        {"id": "pr2", "name": "Proyek 2", "division_id": "div1", "is_active": True},
    ]
    db.units.rows = [
        {"id": "u1", "name": "Unit 1", "project_id": "pr1", "is_active": True},
        {"id": "u2", "name": "Unit 2", "project_id": "pr2", "is_active": True},
    ]
    db.mro.rows = [{"id": "mro1", "no": "MRO/1", "division_id": "div1", "submitted": True, "cancelled": False,
                    "default_warehouse_id": "wh1", "default_project_id": "pr1", "default_unit_id": "u1"}]
    db.mro_lines.rows = [{"id": "ml1", "mro_id": "mro1", "item_id": "itemA", "qty": 10.0, "unit": "PCS",
                          "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1", "notes": ""}]
    db.ro.rows = [{"id": "ro1", "no": "RO/1", "division_id": "div1", "submitted": True, "cancelled": False,
                   "default_warehouse_id": "wh1", "default_project_id": "pr1", "default_unit_id": "u1"}]
    db.ro_lines.rows = [{"id": "rl1", "ro_id": "ro1", "item_id": "itemA", "qty": 10.0, "unit": "PCS",
                         "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"}]
    db.po.rows = [{"id": "po1", "no": "PO/1", "division_id": "div1", "supplier_id": "sup1",
                   "status": "Waiting Approval", "approval_status": "Waiting Approval",
                   "final_discount_type": None, "final_discount_value": 0.0, "tax_engine_version": 2,
                   "supplier_pkp": False, "tax_inclusive": False}]
    db.po_lines.rows = [{"id": "pl1", "po_id": "po1", "item_id": "itemA", "qty": 10.0, "unit": "PCS",
                         "price": 1000.0, "discount": 0.0, "tax": 0.0, "tax_mode": "NONE",
                         "tax_inclusive": False, "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1",
                         "dpp": 10000.0, "tax_amount": 0.0, "total": 10000.0}]
    db.allocations.rows = [
        {"id": "a1", "source_type": "mro", "source_line_id": "ml1", "source_doc_id": "mro1",
         "target_type": "ro", "target_line_id": "rl1", "target_doc_id": "ro1", "qty": 10.0, "item_id": "itemA"},
        {"id": "a2", "source_type": "ro", "source_line_id": "rl1", "source_doc_id": "ro1",
         "target_type": "po", "target_line_id": "pl1", "target_doc_id": "po1", "qty": 10.0, "item_id": "itemA"},
    ]
    db.po_approvals.rows = [{"id": "ap1", "po_id": "po1", "seq": 1, "status": "Pending"}]
    db.approval_tasks.rows = [{"id": "ap1", "module": "po", "document_id": "po1", "status": "Pending"}]
    return s


def body_attrs(**kw):
    line = {"id": "ml1", "item_id": "itemA", "qty": 10, "unit": "PCS",
            "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1", "notes": ""}
    line.update(kw)
    return {"lines": [line]}


def main():
    # 1) atribut
    s = base()
    res = run(M.correct_mro(s, "mro1", body_attrs(warehouse_id="wh2", project_id="pr2", unit_id="u2"), USER))
    ml, rl, pl = s.db.mro_lines.rows[0], s.db.ro_lines.rows[0], s.db.po_lines.rows[0]
    check("ATTR. MRO line ikut berubah", (ml["warehouse_id"], ml["project_id"], ml["unit_id"]) == ("wh2", "pr2", "u2"), ml)
    check("ATTR. RO line ikut berubah", (rl["warehouse_id"], rl["project_id"], rl["unit_id"]) == ("wh2", "pr2", "u2"), rl)
    check("ATTR. PO line ikut berubah", (pl["warehouse_id"], pl["project_id"], pl["unit_id"]) == ("wh2", "pr2", "u2"), pl)
    po = s.db.po.rows[0]
    check("ATTR. PO kembali Draft", po["status"] == "Draft" and po.get("approval_status") is None, po)
    check("ATTR. task approval & po_approvals dihapus", not s.db.approval_tasks.rows and not s.db.po_approvals.rows)
    check("ATTR. harga PO tidak berubah", pl["price"] == 1000.0 and pl["qty"] == 10.0, pl)
    check("ATTR. audit MRO/RO/PO tercatat", {a[0][2] for a in s.audits} >= {"mro", "ro", "po"},
          [a[0][2] for a in s.audits])
    check("ATTR. notifikasi terkirim", len(s.notes) == 1)
    check("ATTR. ringkasan RO/PO", len(res["ro"]) == 1 and len(res["po"]) == 1, res)

    # 2) qty
    s = base()
    run(M.correct_mro(s, "mro1", body_attrs(qty=6), USER))
    check("QTY. alokasi MRO->RO = 6", s.db.allocations.rows[0]["qty"] == 6.0, s.db.allocations.rows[0])
    check("QTY. alokasi RO->PO = 6", s.db.allocations.rows[1]["qty"] == 6.0, s.db.allocations.rows[1])
    check("QTY. RO line = 6", s.db.ro_lines.rows[0]["qty"] == 6.0 and s.db.ro_lines.rows[0]["display_qty"] == 6.0, s.db.ro_lines.rows[0])
    check("QTY. PO line = 6", s.db.po_lines.rows[0]["qty"] == 6.0 and s.db.po_lines.rows[0]["display_qty"] == 6.0, s.db.po_lines.rows[0])
    check("QTY. grand total dihitung ulang = 6000", s.db.po.rows[0]["grand_total"] == 6000.0, s.db.po.rows[0])

    # 3) barang berubah
    s = base()
    run(M.correct_mro(s, "mro1", body_attrs(item_id="itemB"), USER))
    check("ITEM. RO item ikut berubah", s.db.ro_lines.rows[0]["item_id"] == "itemB", s.db.ro_lines.rows[0])
    pl = s.db.po_lines.rows[0]
    check("ITEM. PO item ikut berubah", pl["item_id"] == "itemB", pl)
    check("ITEM. harga PO direset 0", pl["price"] == 0.0 and pl.get("needs_repricing") is True, pl)
    check("ITEM. pajak baris dikosongkan", pl.get("tax_id") is None and pl.get("tax_mode") == "NONE", pl)
    check("ITEM. grand total 0 (menunggu harga baru)", s.db.po.rows[0]["grand_total"] == 0.0, s.db.po.rows[0])
    check("ITEM. PO Draft", s.db.po.rows[0]["status"] == "Draft")

    # 4) PO sudah Approved -> wajib Tarik Approval
    s = base(); s.db.po.rows[0]["status"] = "Approved"
    expect_http("GUARD. PO Approved diblok", 409, lambda: run(M.correct_mro(s, "mro1", body_attrs(warehouse_id="wh2"), USER)))

    # 5) DO aktif -> diblok
    s = base()
    s.db.do.rows = [{"id": "do1", "no": "DO/1", "status": "Posted", "cancelled": False}]
    s.db.allocations.rows.append({"id": "a3", "source_type": "po", "source_line_id": "pl1", "source_doc_id": "po1",
                                  "target_type": "do", "target_line_id": "dl1", "target_doc_id": "do1", "qty": 1.0,
                                  "item_id": "itemA"})
    expect_http("GUARD. DO aktif diblok", 409, lambda: run(M.correct_mro(s, "mro1", body_attrs(warehouse_id="wh2"), USER)))

    # 6) divisi tidak boleh berubah
    s = base()
    expect_http("GUARD. divisi diblok", 400, lambda: run(M.correct_mro(s, "mro1", {"division_id": "div2", **body_attrs()}, USER)))

    # 7) baris RO gabungan multi-sumber + ganti barang -> diblok
    s = base()
    s.db.mro_lines.rows.append({"id": "ml2", "mro_id": "mro1", "item_id": "itemA", "qty": 2.0, "unit": "PCS",
                                "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.allocations.rows.append({"id": "a4", "source_type": "mro", "source_line_id": "ml2", "source_doc_id": "mro1",
                                  "target_type": "ro", "target_line_id": "rl1", "target_doc_id": "ro1", "qty": 2.0,
                                  "item_id": "itemA"})
    expect_http("GUARD. multi-sumber ganti barang diblok", 409,
                lambda: run(M.correct_mro(s, "mro1", body_attrs(item_id="itemB"), USER)))

    # 8) qty turun di bawah alokasi SPK -> diblok
    s = base()
    s.db.procurement_item_spk_allocations.rows = [
        {"id": "spk1", "source_type": "mro", "source_document_id": "mro1", "item_line_id": "ml1", "allocated_qty": 8.0}]
    expect_http("GUARD. qty < alokasi SPK diblok", 409, lambda: run(M.correct_mro(s, "mro1", body_attrs(qty=6), USER)))

    # 9) hapus semua baris -> PO kosong -> diblok
    s = base()
    expect_http("GUARD. PO tidak boleh kosong", 409, lambda: run(M.correct_mro(s, "mro1", {"lines": []}, USER)))

    # 10) baris baru tanpa turunan
    s = base()
    b = body_attrs()
    b["lines"].append({"item_id": "itemB", "qty": 3, "unit": "PCS", "warehouse_id": "wh1",
                       "project_id": "pr1", "unit_id": "u1"})
    res = run(M.correct_mro(s, "mro1", b, USER))
    check("INSERT. baris baru tersimpan", res["inserted_lines"] == 1 and len(s.db.mro_lines.rows) == 2, res)

    # 11) hapus baris MRO tanpa turunan (ml2 tidak punya RO)
    s = base()
    s.db.mro_lines.rows.append({"id": "ml2", "mro_id": "mro1", "item_id": "itemB", "qty": 2.0, "unit": "PCS",
                                "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    res = run(M.correct_mro(s, "mro1", body_attrs(), USER))
    check("DELETE. baris tanpa turunan terhapus", res["deleted_lines"] == 1 and len(s.db.mro_lines.rows) == 1, res)

    # 12) gudang divisi lain / unit beda proyek
    s = base()
    expect_http("GUARD. gudang divisi lain diblok", 400,
                lambda: run(M.correct_mro(s, "mro1", body_attrs(warehouse_id="whX"), USER)))
    s = base()
    expect_http("GUARD. unit bukan milik proyek diblok", 400,
                lambda: run(M.correct_mro(s, "mro1", body_attrs(project_id="pr1", unit_id="u2"), USER)))

    # 13) dua baris: ubah satu qty tidak mengganggu baris lain & total PO dihitung dari keduanya
    s = base()
    s.db.mro_lines.rows.append({"id": "ml2", "mro_id": "mro1", "item_id": "itemA", "qty": 5.0, "unit": "PCS",
                                "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.ro_lines.rows.append({"id": "rl2", "ro_id": "ro1", "item_id": "itemA", "qty": 5.0, "unit": "PCS",
                               "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.po_lines.rows.append({"id": "pl2", "po_id": "po1", "item_id": "itemA", "qty": 5.0, "unit": "PCS",
                               "price": 2000.0, "discount": 0.0, "tax": 0.0, "tax_mode": "NONE",
                               "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.allocations.rows += [
        {"id": "a4", "source_type": "mro", "source_line_id": "ml2", "source_doc_id": "mro1",
         "target_type": "ro", "target_line_id": "rl2", "target_doc_id": "ro1", "qty": 5.0, "item_id": "itemA"},
        {"id": "a5", "source_type": "ro", "source_line_id": "rl2", "source_doc_id": "ro1",
         "target_type": "po", "target_line_id": "pl2", "target_doc_id": "po1", "qty": 5.0, "item_id": "itemA"},
    ]
    run(M.correct_mro(s, "mro1", {"lines": [body_attrs(qty=6)["lines"][0],
                                            {"id": "ml2", "item_id": "itemA", "qty": 5, "unit": "PCS",
                                             "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"}]}, USER))
    lines = {x["id"]: x for x in s.db.po_lines.rows}
    check("MULTI. baris terdampak qty 6", lines["pl1"]["qty"] == 6.0, lines.get("pl1"))
    check("MULTI. baris lain tetap 5 & harga tetap", lines["pl2"]["qty"] == 5.0 and lines["pl2"]["price"] == 2000.0, lines.get("pl2"))
    check("MULTI. total PO = 6*1000 + 5*2000", s.db.po.rows[0]["grand_total"] == 16000.0, s.db.po.rows[0].get("grand_total"))

    # 14) hapus satu baris: PO tetap ada karena baris lain tersisa
    s = base()
    s.db.mro_lines.rows.append({"id": "ml2", "mro_id": "mro1", "item_id": "itemA", "qty": 5.0, "unit": "PCS",
                                "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.ro_lines.rows.append({"id": "rl2", "ro_id": "ro1", "item_id": "itemA", "qty": 5.0, "unit": "PCS",
                               "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.po_lines.rows.append({"id": "pl2", "po_id": "po1", "item_id": "itemA", "qty": 5.0, "unit": "PCS",
                               "price": 2000.0, "discount": 0.0, "tax": 0.0, "tax_mode": "NONE",
                               "warehouse_id": "wh1", "project_id": "pr1", "unit_id": "u1"})
    s.db.allocations.rows += [
        {"id": "a4", "source_type": "mro", "source_line_id": "ml2", "source_doc_id": "mro1",
         "target_type": "ro", "target_line_id": "rl2", "target_doc_id": "ro1", "qty": 5.0, "item_id": "itemA"},
        {"id": "a5", "source_type": "ro", "source_line_id": "rl2", "source_doc_id": "ro1",
         "target_type": "po", "target_line_id": "pl2", "target_doc_id": "po1", "qty": 5.0, "item_id": "itemA"},
    ]
    res = run(M.correct_mro(s, "mro1", body_attrs(), USER))
    check("DELETE. baris turunan ikut terhapus", res["deleted_lines"] == 1
          and not [x for x in s.db.ro_lines.rows if x["id"] == "rl2"]
          and not [x for x in s.db.po_lines.rows if x["id"] == "pl2"], res)
    check("DELETE. PO tersisa dengan baris lain", [x["id"] for x in s.db.po_lines.rows] == ["pl1"],
          [x["id"] for x in s.db.po_lines.rows])

    # 15) approval_status Approved saja (status masih Waiting) -> tetap diblok
    s = base(); s.db.po.rows[0]["approval_status"] = "Approved"
    expect_http("GUARD. approval_status Approved diblok", 409,
                lambda: run(M.correct_mro(s, "mro1", body_attrs(warehouse_id="wh2"), USER)))

    # 16) MI aktif -> diblok
    s = base()
    s.db.mi.rows = [{"id": "mi1", "no": "MI/1", "status": "Completed", "cancelled": False}]
    s.db.allocations.rows.append({"id": "a6", "source_type": "mro", "source_line_id": "ml1", "source_doc_id": "mro1",
                                  "target_type": "mi", "target_line_id": "mil1", "target_doc_id": "mi1", "qty": 1.0,
                                  "item_id": "itemA"})
    expect_http("GUARD. MI aktif diblok", 409, lambda: run(M.correct_mro(s, "mro1", body_attrs(warehouse_id="wh2"), USER)))

    # 17) SPK di level RO/PO juga dijaga
    s = base()
    s.db.procurement_item_spk_allocations.rows = [
        {"id": "spk-ro", "source_type": "ro", "item_line_id": "rl1", "allocated_qty": 8.0}]
    expect_http("GUARD. qty < SPK baris RO diblok", 409, lambda: run(M.correct_mro(s, "mro1", body_attrs(qty=6), USER)))
    s = base()
    s.db.procurement_item_spk_allocations.rows = [
        {"id": "spk-po", "source_type": "po", "item_line_id": "pl1", "allocated_qty": 1.0}]
    expect_http("GUARD. ganti barang dengan SPK baris PO diblok", 409,
                lambda: run(M.correct_mro(s, "mro1", body_attrs(item_id="itemB"), USER)))

    if FAILS:
        print(f"GAGAL: {len(FAILS)} -> {FAILS}")
        sys.exit(1)
    print("SEMUA LULUS")


if __name__ == "__main__":
    main()
