"""Uji konsep "mutasi dibatalkan disembunyikan" pada laporan berbasis ledger.

Satu dokumen yang diedit/dihapus meninggalkan DUA baris ledger: baris asli (`reversed: true`) dan
baris kompensasi (`Reversal X`, `is_reversal: true`). Laporan mutasi harus:
- default: hanya mutasi aktif -> total Masuk/Keluar tidak dobel, saldo berjalan tetap benar;
- filter "Mutasi Dibatalkan = Tampilkan": semua baris (audit) -> total kembali 7/5.

Contoh mengikuti kasus nyata: DO/00116 diposting (+3) -> reversal (-3) -> posting ulang (+3),
MI/00005 (-1) dibatalkan (+1) dan diganti MI/00022 (-1).
"""
import asyncio
import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import reporting.reports_inventory as RI  # noqa: E402
import reporting.registry as R  # noqa: E402

fail = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  [{info}]" if info not in ("", None) else ""))
    if not ok:
        fail.append(name)


ROWS = [
    # DO/00116: posting awal (dibatalkan), reversal, lalu posting ulang (aktif)
    {"id": "l1", "item_id": "i1", "warehouse_id": "w1", "doc_id": "d1", "doc_type": "DO", "doc_no": "DO/00116",
     "qty_in": 3, "txn_at": "2026-11-23", "reversed": True},
    {"id": "l2", "item_id": "i1", "warehouse_id": "w1", "doc_id": "d1", "doc_type": "Reversal DO", "doc_no": "DO/00116",
     "qty_out": 3, "txn_at": "2026-11-23", "is_reversal": True, "reversal_of": "l1"},
    {"id": "l3", "item_id": "i1", "warehouse_id": "w1", "doc_id": "d1", "doc_type": "DO", "doc_no": "DO/00116",
     "qty_in": 3, "txn_at": "2026-11-23"},
    # MI/00005 (-1) dibatalkan, diganti MI/00022 (-1)
    {"id": "l4", "item_id": "i1", "warehouse_id": "w1", "doc_id": "m1", "doc_type": "MI", "doc_no": "MI/2026/12/00005",
     "qty_out": 1, "txn_at": "2026-11-30", "reversed": True},
    {"id": "l5", "item_id": "i1", "warehouse_id": "w1", "doc_id": "m1", "doc_type": "Reversal MI", "doc_no": "MI/2026/12/00005",
     "qty_in": 1, "txn_at": "2026-12-01", "is_reversal": True, "reversal_of": "l4"},
    {"id": "l6", "item_id": "i1", "warehouse_id": "w1", "doc_id": "m2", "doc_type": "MI", "doc_no": "MI/2026/12/00022",
     "qty_out": 1, "txn_at": "2026-11-30"},
]
SC = {"items": {"i1": {"code": "SKU/0498", "name": "STANG LAS ARGON", "category_label": "Tools", "unit_label": "Set"}},
      "whs": {"w1": {"name": "BKP-WURMD", "division_id": "div1"}},
      "divs": {"div1": "EM Sparepart"}, "today": "2026-12-31"}


class _Coll:
    def __init__(self, rows):
        self._rows = rows

    def find(self, q, proj=None):
        return self

    async def to_list(self, n=None):
        return [dict(r) for r in self._rows]


class _DB:
    def __init__(self, rows):
        self.stock_ledger = _Coll(rows)
        self.valuation_ledger = _Coll([])


class _Srv:
    def __init__(self, rows):
        self.db = _DB(rows)


async def _fake_scope(server, user, p):
    return SC


async def _no_pools(server, sc):
    return {}


RI.scope = _fake_scope
RI.pools_now = _no_pools


def totals(rows):
    return round(sum(float(r.get("qty_in") or 0) for r in rows), 6), round(sum(float(r.get("qty_out") or 0) for r in rows), 6)


# --- 1. helper
check("baris asli yang dibatalkan dikenali", RI.is_cancelled(ROWS[0]) is True)
check("baris reversal dikenali", RI.is_cancelled(ROWS[1]) is True)
check("baris aktif tidak dikenali sebagai dibatalkan", RI.is_cancelled(ROWS[2]) is False)
check("default menyembunyikan 4 dari 6 baris", len(RI.exclude_cancelled(ROWS)) == 2, len(RI.exclude_cancelled(ROWS)))
check("filter tampilkan mengembalikan semua baris", len(RI.exclude_cancelled(ROWS, {"show_cancelled": "1"})) == 6)

# --- 2. Riwayat Pergerakan Stok (kasus screenshot)
_def = asyncio.run(RI.riwayat_pergerakan(_Srv(ROWS), {}, {"date_from": "", "date_to": ""}))
_all = asyncio.run(RI.riwayat_pergerakan(_Srv(ROWS), {}, {"date_from": "", "date_to": "", "show_cancelled": "1"}))
check("riwayat default: 2 baris mutasi aktif", len(_def) == 2, [(r["doc_type"], r["qty_in"], r["qty_out"]) for r in _def])
check("riwayat default: masuk 3, keluar 1", totals(_def) == (3.0, 1.0), totals(_def))
check("riwayat tampilkan: 6 baris (audit)", len(_all) == 6)
check("riwayat tampilkan: masuk 7, keluar 5", totals(_all) == (7.0, 5.0), totals(_all))

# --- 2b. pasangan TIDAK lengkap/seimbang (reversal ganda) -> jangan disembunyikan sepihak
ASYM = [
    {"id": "x1", "item_id": "i1", "warehouse_id": "w1", "doc_id": "mdoc", "doc_type": "MI",
     "doc_no": "MI/ASYM", "qty_out": 12, "txn_at": "2026-11-17", "reversed": True},
    {"id": "x2", "item_id": "i1", "warehouse_id": "w1", "doc_id": "mdoc", "doc_type": "Reversal MI",
     "doc_no": "MI/ASYM", "qty_in": 12, "txn_at": "2026-11-17", "is_reversal": True, "reversal_of": "v1"},
    {"id": "x3", "item_id": "i1", "warehouse_id": "w1", "doc_id": "mdoc", "doc_type": "Reversal MI",
     "doc_no": "MI/ASYM", "qty_in": 12, "txn_at": "2026-11-17", "is_reversal": True, "reversal_of": "v1"},
]
check("pasangan tidak seimbang: baris tidak disembunyikan", len(RI.exclude_cancelled(ASYM)) == 3,
      len(RI.exclude_cancelled(ASYM)))
_asym = asyncio.run(RI.kartu_qty(_Srv(ASYM), {}, {"date_from": "", "date_to": "2026-12-15"}))
_asym_rows = [r for r in _asym if not r.get("_kind")]
check("pasangan tidak seimbang: saldo = net penuh (tidak ada Selisih pool)",
      _asym[-1].get("note") in ("", None), _asym[-1].get("note"))
check("pasangan tidak seimbang: net saldo 12", _asym[-1].get("balance") == 12.0, _asym[-1].get("balance"))

# --- 3. Kartu Stok (Qty): saldo berjalan tetap benar tanpa baris dibatalkan
_kartu = asyncio.run(RI.kartu_qty(_Srv(ROWS), {}, {"date_from": "", "date_to": "2026-12-15"}))
_rows = [r for r in _kartu if not r.get("_kind")]
check("kartu qty default: hanya mutasi aktif", len(_rows) == 2, [(r["doc_type"], r["qty_in"], r["qty_out"]) for r in _rows])
check("kartu qty: saldo akhir 2 (3 masuk - 1 keluar)", _kartu[-1]["balance"] == 2.0, _kartu[-1])
check("kartu qty: tidak ada 'Selisih pool' palsu", _kartu[-1].get("note") in ("", None), _kartu[-1].get("note"))

# --- 4. filter tersedia di katalog report (bisa dipilih di UI)
for key in ("riwayat-pergerakan-stok", "kartu-stok-qty", "kartu-stok-nilai"):
    spec = R.REGISTRY[key]
    check(f"{key}: punya filter Mutasi Dibatalkan", any(f.key == "show_cancelled" for f in spec.filters))

# --- 5. laporan turunan MI juga memakai konsep yang sama
for fn in (RI.hpp_mi,):
    check(f"{fn.__name__} memakai exclude_cancelled", "exclude_cancelled" in inspect.getsource(fn))
_ops_src = (Path(__file__).resolve().parent.parent / "reporting" / "reports_procurement_ops.py").read_text(encoding="utf-8")
check("pemakaian memakai exclude_cancelled", "exclude_cancelled" in _ops_src)

print()
if fail:
    print(f"GAGAL: {len(fail)} -> {fail}")
    sys.exit(1)
print("SEMUA PASS")
