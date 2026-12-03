"""Uji edit MI tidak lagi gagal karena alokasi LINEAGE MI->DO (modul SPK).

Kasus nyata: user diberi izin edit MI, tetapi saat menyimpan perubahan muncul
"Sumber transaksi tidak ditemukan". Penyebab: `allocations` dipakai dua hal——
(a) sumber transaksi (MI<-MRO: source_type "mro") dan (b) lineage MI->DO untuk SPK
(source_type "do"). Saat edit, pembaca alokasi mengambil SEMUA baris untuk line tersebut,
lalu memvalidasi id baris DO itu sebagai baris MRO -> tidak ditemukan -> 400.

Yang dijaga di sini:
- `_source_specs` hanya memakai alokasi dengan source_type milik modul (MI -> "mro");
- MI Direct (hanya punya lineage "do") menghasilkan specs kosong -> tidak error;
- `_remap_lineage_allocations` memindahkan lineage ke id baris baru dan membuang orphan,
  tanpa menyentuh alokasi sumber milik modul.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import transaction_mutation_layer as T  # noqa: E402

fail = []


def check(name, ok, info=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  [{info}]" if info not in ("", None) else ""))
    if not ok:
        fail.append(name)


def _match(row, q):
    for k, v in (q or {}).items():
        if isinstance(v, dict):
            if "$ne" in v and row.get(k) == v["$ne"]:
                return False
            if "$in" in v and row.get(k) not in v["$in"]:
                return False
            if "$nin" in v and row.get(k) in v["$nin"]:
                return False
        elif row.get(k) != v:
            return False
    return True


class Coll:
    def __init__(self, rows=None):
        self.rows = [dict(r) for r in (rows or [])]
        self._q = {}

    def find(self, q=None, proj=None):
        self._q = q or {}
        return self

    def sort(self, *a, **k):
        return self

    async def to_list(self, n=None):
        out = [dict(r) for r in self.rows if _match(r, self._q)]
        return out[:n] if n else out

    async def find_one(self, q, proj=None):
        for r in self.rows:
            if _match(r, q):
                return dict(r)
        return None

    async def update_one(self, q, u):
        for r in self.rows:
            if _match(r, q):
                r.update(u.get("$set") or {})
                return

    async def delete_many(self, q):
        self.rows = [r for r in self.rows if not _match(r, q)]

    async def insert_one(self, doc):
        self.rows.append(dict(doc))


class DB:
    def __init__(self, allocs, mro_lines=None):
        self.allocations = Coll(allocs)
        self.mro_lines = Coll(mro_lines or [])
        for name in ("mi", "ro", "po", "do", "mi_lines", "mro"):
            setattr(self, name, Coll([]))


class Srv:
    def __init__(self, allocs, mro_lines=None):
        self.db = DB(allocs, mro_lines)


LINEAGE = {"id": "a-do", "source_type": "do", "source_line_id": "doL1", "source_doc_id": "do1",
           "target_type": "mi", "target_line_id": "ml1", "target_doc_id": "mi1", "qty": 2, "at": "2026-12-01"}
MRO_ALLOC = {"id": "a-mro", "source_type": "mro", "source_line_id": "mroL1", "source_doc_id": "mro1",
             "target_type": "mi", "target_line_id": "ml1", "target_doc_id": "mi1", "qty": 2, "at": "2026-12-01"}
MRO_LINE = {"id": "mroL1", "mro_id": "mro1", "item_id": "i1", "qty": 10}

# --- 1. MI Direct: hanya ada lineage MI->DO
srv = Srv([LINEAGE])
specs = asyncio.run(T._source_specs(srv, "mi", {"id": "ml1", "qty": 2}, 2))
check("MI Direct: lineage DO tidak dianggap sumber transaksi", specs == [], specs)
try:
    asyncio.run(T._validate_sources_total(srv, "mi", "mi1", [(specs, "i1")]))
    ok, err = True, ""
except Exception as exc:  # noqa: BLE001
    ok, err = False, exc
check("MI Direct: edit tidak lagi gagal 'Sumber transaksi tidak ditemukan'", ok, err)

# --- 2. MI dari MRO: alokasi mro dipakai, lineage tetap diabaikan
srv = Srv([MRO_ALLOC, LINEAGE], [MRO_LINE])
specs = asyncio.run(T._source_specs(srv, "mi", {"id": "ml1", "qty": 2}, 2))
check("MI dari MRO: hanya alokasi mro yang dipakai", specs == [("mro", "mroL1", "mro1", 2.0)], specs)
try:
    asyncio.run(T._validate_sources_total(srv, "mi", "mi1", [(specs, "i1")]))
    ok, err = True, ""
except Exception as exc:  # noqa: BLE001
    ok, err = False, exc
check("MI dari MRO: validasi sumber lulus", ok, err)

# --- 3. Edit: lineage dipindah ke id baris baru, orphan dibuang, alokasi sumber tidak disentuh
allocs = [
    dict(LINEAGE, id="lg1", target_line_id="old1"),
    dict(LINEAGE, id="lg2", target_line_id="old-deleted"),
    dict(MRO_ALLOC, id="own1", target_line_id="old1"),
]
srv = Srv(allocs)
asyncio.run(T._remap_lineage_allocations(srv, "mi1", "mro", {"old1": "new1"}))
by_id = {a["id"]: a for a in srv.db.allocations.rows}
check("lineage baris yang dipertahankan pindah ke id baru", by_id.get("lg1", {}).get("target_line_id") == "new1",
      by_id.get("lg1"))
check("lineage baris yang dihapus ikut dibuang", "lg2" not in by_id)
check("alokasi sumber milik modul tidak diubah", by_id.get("own1", {}).get("target_line_id") == "old1")

# --- 4. modul lain tetap memakai aturan lama
srv = Srv([{"id": "a1", "source_type": "ro", "source_line_id": "roL1", "source_doc_id": "ro1",
            "target_type": "po", "target_line_id": "pl1", "target_doc_id": "po1", "qty": 3, "at": "x"}],
          [{"id": "roL1", "ro_id": "ro1", "item_id": "i1", "qty": 10}])
specs = asyncio.run(T._source_specs(srv, "po", {"id": "pl1", "qty": 3}, 3))
check("PO edit tetap membaca sumber RO", specs == [("ro", "roL1", "ro1", 3.0)], specs)

print()
if fail:
    print(f"GAGAL: {len(fail)} -> {fail}")
    sys.exit(1)
print("SEMUA PASS")
