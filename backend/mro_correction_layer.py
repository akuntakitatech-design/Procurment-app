"""Koreksi MRO setelah submit dengan cascade ke RO & PO (Opsi D).

Aturan yang disepakati pemilik:
- MRO adalah sumber kebenaran untuk gudang / proyek / unit-aset (dan item/qty).
- Perubahan mengalir otomatis ke RO lalu PO yang memakai baris MRO tersebut.
- Perubahan divisi TIDAK termasuk (harus lewat jalur hapus/berantai biasa).
- PO yang sudah Approved harus "Tarik Approval" dulu; koreksi tidak menembus approval final.
- Item/qty yang salah ikut dikoreksi dengan "regenerate": qty turunan mengikuti proporsi lama,
  item berubah -> harga PO baris itu direset 0 dan PO kembali Draft sampai purchasing mengisi harga.
- Setiap PO terdampak direset ke Draft (task approval dihapus) dan approver diberi notifikasi.

Guard utama (semua divalidasi SEBELUM menulis):
- tidak ada MI aktif dari baris MRO dan tidak ada DO aktif dari baris PO (stok belum bergerak turunan);
- baris dengan alokasi SPK: item tidak boleh berubah dan qty tidak boleh turun di bawah alokasi SPK;
- baris RO/PO gabungan (beberapa sumber) tidak boleh berubah item/atribut secara konflik;
- unit/aset harus berada pada proyek yang dipilih;
- PO tidak boleh menjadi kosong karena koreksi.

Modul ini sengaja mempertahankan id baris (tidak menghapus/membuat ulang seperti edit biasa) supaya
allocations, lineage SPK, dan jejak dokumen tetap tersambung.
"""
from __future__ import annotations

from copy import deepcopy

from fastapi import Depends, HTTPException

import division_visibility_layer as Division
import po_tax
import ro_source_lock as RS
import uom_layer

PERM = "mro.correct_cascade"
ATTRS = ("warehouse_id", "project_id", "unit_id")
HEADER_FIELDS = ("date", "need_date", "requester", "department", "default_warehouse_id",
                 "default_project_id", "default_unit_id", "spk", "notes")
PO_PRICE_ZERO_MSG = "Harga Satuan wajib diisi ulang pada baris yang barangnya berubah"


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _r6(v) -> float:
    return round(_f(v), 6)


def _active(doc) -> bool:
    if not doc:
        return False
    if doc.get("cancelled") is True or doc.get("deleted") is True:
        return False
    return str(doc.get("status") or "").strip().lower() not in ("cancelled", "canceled", "rejected")


def _label(kind: str, doc: dict) -> str:
    return f"{kind} {doc.get('no') or doc.get('id')}"


async def _require_perm(server, user):
    if not server.has_perm(user, PERM):
        raise HTTPException(403, "Anda tidak memiliki izin Koreksi MRO setelah submit")


async def _validate_attrs(db, division_id, line, idx):
    wh_id, project_id, unit_id = line.get("warehouse_id"), line.get("project_id"), line.get("unit_id")
    if wh_id:
        wh = await db.warehouses.find_one({"id": wh_id}, {"_id": 0}) or {}
        if not wh:
            raise HTTPException(400, f"Baris {idx}: gudang tidak ditemukan")
        if wh.get("is_active") is False:
            raise HTTPException(400, f"Baris {idx}: gudang tidak aktif")
        if division_id and wh.get("division_id") and str(wh["division_id"]) != str(division_id):
            raise HTTPException(400, f"Baris {idx}: gudang berada di divisi lain")
    if project_id:
        pr = await db.projects.find_one({"id": project_id}, {"_id": 0}) or {}
        if not pr:
            raise HTTPException(400, f"Baris {idx}: proyek tidak ditemukan")
        if pr.get("is_active") is False:
            raise HTTPException(400, f"Baris {idx}: proyek tidak aktif")
        if division_id and pr.get("division_id") and str(pr["division_id"]) != str(division_id):
            raise HTTPException(400, f"Baris {idx}: proyek berada di divisi lain")
    if unit_id:
        unit = await db.units.find_one({"id": unit_id}, {"_id": 0}) or {}
        if not unit:
            raise HTTPException(400, f"Baris {idx}: unit/aset tidak ditemukan")
        if unit.get("is_active") is False:
            raise HTTPException(400, f"Baris {idx}: unit/aset tidak aktif")
        up = unit.get("project_id")
        if project_id and up and str(up) != str(project_id):
            raise HTTPException(400, f"Baris {idx}: unit/aset tidak berada pada proyek yang dipilih")
        if up:
            upr = await db.projects.find_one({"id": up}, {"_id": 0}) or {}
            if division_id and upr.get("division_id") and str(upr["division_id"]) != str(division_id):
                raise HTTPException(400, f"Baris {idx}: unit/aset berada di divisi lain")


async def _validate_item(db, item_id, idx):
    item = await db.items.find_one({"id": item_id}, {"_id": 0}) or {}
    if not item:
        raise HTTPException(400, f"Baris {idx}: barang tidak ditemukan")
    if item.get("is_active") is False:
        raise HTTPException(400, f"Baris {idx}: barang tidak aktif")
    return item


def _alloc_target_active(doc) -> bool:
    return _active(doc)


async def _chain(server, did, line_ids):
    """Ambil seluruh rantai turunan MRO (RO, PO) + alokasi & SPK. Read-only."""
    db = server.db
    mro_allocs = await db.allocations.find({"source_type": "mro", "source_doc_id": did}, {"_id": 0}).to_list(100000)
    mro_ro = [a for a in mro_allocs if a.get("target_type") == "ro"]
    mro_mi = [a for a in mro_allocs if a.get("target_type") == "mi"]

    ro_ids = {a.get("target_doc_id") for a in mro_ro if a.get("target_doc_id")}
    ro_docs = {d["id"]: d for d in await db.ro.find({"id": {"$in": list(ro_ids)}}, {"_id": 0}).to_list(len(ro_ids) + 10)} if ro_ids else {}
    ro_lines = {}
    if ro_ids:
        ro_lines = {x["id"]: x for x in await db.ro_lines.find({"ro_id": {"$in": list(ro_ids)}}, {"_id": 0}).to_list(100000)}

    ro_po = await db.allocations.find({"source_type": "ro", "target_type": "po", "source_doc_id": {"$in": list(ro_ids)}},
                                      {"_id": 0}).to_list(200000) if ro_ids else []
    po_ids = {a.get("target_doc_id") for a in ro_po if a.get("target_doc_id")}
    po_docs = {d["id"]: d for d in await db.po.find({"id": {"$in": list(po_ids)}}, {"_id": 0}).to_list(len(po_ids) + 10)} if po_ids else {}
    po_lines = {}
    if po_ids:
        po_lines = {x["id"]: x for x in await db.po_lines.find({"po_id": {"$in": list(po_ids)}}, {"_id": 0}).to_list(200000)}

    po_do = await db.allocations.find({"source_type": "po", "target_type": "do", "source_doc_id": {"$in": list(po_ids)}},
                                      {"_id": 0}).to_list(200000) if po_ids else []
    do_ids = {a.get("target_doc_id") for a in po_do if a.get("target_doc_id")}
    do_docs = {d["id"]: d for d in await db.do.find({"id": {"$in": list(do_ids)}}, {"_id": 0}).to_list(len(do_ids) + 10)} if do_ids else {}

    spk_rows = await db.procurement_item_spk_allocations.find(
        {"source_type": "mro", "source_document_id": did}, {"_id": 0}).to_list(100000)
    spk_by_line = {}
    for r in spk_rows:
        lid = r.get("item_line_id")
        spk_by_line[lid] = spk_by_line.get(lid, 0.0) + _f(r.get("allocated_qty"))

    def _spk_totals(rows):
        out = {}
        for r in rows:
            lid = r.get("item_line_id")
            out[lid] = out.get(lid, 0.0) + _f(r.get("allocated_qty"))
        return out

    ro_line_ids, po_line_ids = list(ro_lines), list(po_lines)
    spk_ro = await db.procurement_item_spk_allocations.find(
        {"source_type": "ro", "item_line_id": {"$in": ro_line_ids}}, {"_id": 0}).to_list(200000) if ro_line_ids else []
    spk_po = await db.procurement_item_spk_allocations.find(
        {"source_type": "po", "item_line_id": {"$in": po_line_ids}}, {"_id": 0}).to_list(200000) if po_line_ids else []

    return {
        "mro_ro": mro_ro, "mro_mi": mro_mi, "ro_docs": ro_docs, "ro_lines": ro_lines,
        "ro_po": ro_po, "po_docs": po_docs, "po_lines": po_lines,
        "po_do": po_do, "do_docs": do_docs, "spk_by_line": spk_by_line,
        "spk_ro_by_line": _spk_totals(spk_ro), "spk_po_by_line": _spk_totals(spk_po),
    }


def _group(allocs, key, value="source_line_id"):
    out = {}
    for a in allocs:
        out.setdefault(a.get(key), []).append(a)
    return out


def _new_attrs(line):
    return {k: line.get(k) for k in ATTRS}


def _attrs_equal(a, b):
    return all((a.get(k) or None) == (b.get(k) or None) for k in ATTRS)


async def correct_mro(server, did: str, body: dict, user: dict) -> dict:
    """Inti koreksi (dipanggil endpoint). Semua validasi sebelum penulisan pertama."""
    db = server.db
    import doc_procurement as DPM  # lazy: doc_procurement mengimpor server (hindari circular import saat startup)
    doc = await db.mro.find_one({"id": did}, {"_id": 0})
    if not doc:
        raise HTTPException(404, "MRO tidak ditemukan")
    if doc.get("cancelled"):
        raise HTTPException(409, "MRO sudah dibatalkan")
    if "lines" not in (body or {}):
        raise HTTPException(400, "Payload koreksi MRO wajib memuat lines")
    if body.get("division_id") and str(body["division_id"]) != str(doc.get("division_id")):
        raise HTTPException(400, "Divisi tidak dapat diubah lewat Koreksi MRO. Gunakan jalur hapus/berantai.")
    division_id = doc.get("division_id")

    old_lines = await db.mro_lines.find({"mro_id": did}, {"_id": 0}).to_list(10000)
    old_by_id = {x.get("id"): x for x in old_lines if x.get("id")}

    # Normalisasi satuan (display -> base) memakai modul yang sama dengan create/edit biasa.
    normalized, metas = await uom_layer._normalize_body(server, body)
    payload = [dict(x, _meta=(metas[i] if i < len(metas) else {})) for i, x in enumerate(normalized.get("lines") or [])]

    # Normalisasi header default dulu (dipakai fallback atribut baris).
    header_patch = {k: normalized.get(k) for k in HEADER_FIELDS if k in normalized}
    eff_defaults = {k: header_patch.get(k, doc.get(k)) for k in ("default_warehouse_id", "default_project_id", "default_unit_id")}
    if any(k in header_patch for k in ("default_warehouse_id", "default_project_id", "default_unit_id")):
        await _validate_attrs(db, division_id, {
            "warehouse_id": eff_defaults.get("default_warehouse_id"),
            "project_id": eff_defaults.get("default_project_id"),
            "unit_id": eff_defaults.get("default_unit_id"),
        }, "Header")

    # ---- kumpulkan perubahan baris MRO
    seen_ids = set()
    mro_patches, mro_new, deleted_ids = {}, [], []
    changed = []
    for i, line in enumerate(payload, start=1):
        lid = line.get("id")
        old = old_by_id.get(lid) if lid else None
        qty = _f(line.get("qty"))
        if qty < 0:
            raise HTTPException(400, f"Baris {i}: qty tidak boleh negatif")
        if old and qty <= 0:
            deleted_ids.append(lid)
            seen_ids.add(lid)
            continue
        if not old and qty <= 0:
            continue
        if old:
            seen_ids.add(lid)
        item_id = line.get("item_id")
        if not old or old.get("item_id") != item_id:
            await _validate_item(db, item_id, i)
        final = {k: (line.get(k) or eff_defaults.get(k)) for k in ATTRS}
        line.update(final)
        await _validate_attrs(db, division_id, line, i)
        rec = {"item_id": item_id, "qty": qty, "unit": line.get("unit"),
               "warehouse_id": line.get("warehouse_id"), "project_id": line.get("project_id"),
               "unit_id": line.get("unit_id"), "notes": line.get("notes")}
        rec.update(line.get("_meta") or {})
        if old:
            diff = {k: v for k, v in rec.items() if old.get(k) != v}
            item_changed = old.get("item_id") != item_id
            qty_changed = abs(_f(old.get("qty")) - qty) > 1e-9
            attrs_changed = any((old.get(k) or None) != (line.get(k) or None) for k in ATTRS)
            if diff:
                mro_patches[lid] = diff
            if item_changed or qty_changed or attrs_changed:
                changed.append({"old": old, "new": line, "qty": qty, "item_changed": item_changed,
                                "qty_changed": qty_changed, "attrs_changed": attrs_changed})
        else:
            mro_new.append(rec)
    for old in old_lines:
        if old.get("id") and old["id"] not in seen_ids:
            deleted_ids.append(old["id"])

    deleted_set = set(deleted_ids)

    # ---- guard rantai & alokasi SPK
    chain = await _chain(server, did, list(old_by_id))
    ro_by_id, po_by_id = chain["ro_lines"], chain["po_lines"]
    ro_alloc_by_line = _group(chain["mro_ro"], "target_line_id")
    mro_alloc_by_line = _group(chain["mro_ro"], "source_line_id")
    po_alloc_by_ro = _group(chain["ro_po"], "source_line_id")
    po_alloc_by_line = _group(chain["ro_po"], "target_line_id")

    for a in chain["mro_mi"]:
        mi = await db.mi.find_one({"id": a.get("target_doc_id")}, {"_id": 0})
        if _active(mi):
            raise HTTPException(409, f"MRO sudah dipakai {_label('MI', mi)}. Batalkan/hapus MI tersebut terlebih dahulu.")
    for a in chain["po_do"]:
        if a.get("target_doc_id") in chain["do_docs"] and _active(chain["do_docs"][a["target_doc_id"]]):
            raise HTTPException(409, f"PO sudah diterima lewat {_label('DO', chain['do_docs'][a['target_doc_id']])}. "
                                     "Batalkan/hapus DO tersebut terlebih dahulu.")

    for po in chain["po_docs"].values():
        if not _active(po):
            continue
        st = str(po.get("status") or "").strip().lower()
        ap = str(po.get("approval_status") or "").strip().lower()
        if st in ("partially received", "fully received"):
            raise HTTPException(409, f"{_label('PO', po)} sudah diterima (DO). Batalkan/hapus DO tersebut terlebih dahulu.")
        if st == "approved" or ap == "approved":
            raise HTTPException(409, f"{_label('PO', po)} sudah disetujui. Gunakan Tarik Approval terlebih dahulu, lalu ulangi koreksi.")

    for c in changed:
        old, new = c["old"], c["new"]
        spk_qty = _f(chain["spk_by_line"].get(old.get("id")))
        if spk_qty > 0:
            if c["item_changed"]:
                raise HTTPException(409, f"Baris {old.get('item_id')} sudah dialokasikan ke SPK; barang tidak dapat diubah. "
                                         "Lepaskan alokasi SPK terlebih dahulu.")
            if c["qty"] < spk_qty - 1e-6:
                raise HTTPException(409, f"Qty baris {old.get('item_id')} ({c['qty']:g}) lebih kecil dari alokasi SPK ({spk_qty:g}). "
                                         "Sesuaikan alokasi SPK terlebih dahulu.")
    for lid in deleted_set:
        if _f(chain["spk_by_line"].get(lid)) > 0:
            raise HTTPException(409, "Baris yang dihapus masih memiliki alokasi SPK. Lepaskan alokasi SPK terlebih dahulu.")

    # ---- rencana perubahan alokasi & baris turunan
    alloc_patch, alloc_delete = {}, set()
    ro_patch, ro_delete = {}, set()
    po_patch, po_delete = {}, set()
    affected_ro, affected_po = set(), set()
    po_touched = set()

    # sumber per baris RO (untuk deteksi gabungan)
    ro_sources = {ro_id: list(v) for ro_id, v in ro_alloc_by_line.items()}
    po_sources = {po_line_id: list(v) for po_line_id, v in po_alloc_by_line.items()}

    # qty baru per alokasi MRO->RO, dihitung sekali agar bisa dijumlahkan per baris RO.
    new_ro_alloc_qty = {}
    ro_old_qty = {}
    for c in changed + [{"old": old_by_id[lid], "new": None, "qty": 0.0, "item_changed": False,
                         "qty_changed": True, "attrs_changed": False} for lid in deleted_set if lid in old_by_id]:
        old, new = c["old"], c["new"]
        old_qty = _f(old.get("qty"))
        new_qty = _f(c.get("qty"))
        ratio = (new_qty / old_qty) if old_qty > 0 else 0.0
        for a in mro_alloc_by_line.get(old.get("id"), []):
            ro_line = ro_by_id.get(a.get("target_line_id"))
            ro_doc = chain["ro_docs"].get(a.get("target_doc_id"))
            if not ro_line or not _active(ro_doc):
                continue
            ro_old_qty.setdefault(ro_line["id"], _f(ro_line.get("qty")))
            new_ro_alloc_qty[a.get("id")] = _r6(_f(a.get("qty")) * ratio)
            if new_ro_alloc_qty[a.get("id")] <= 0:
                alloc_delete.add(a.get("id"))
            else:
                alloc_patch[a.get("id")] = {"qty": new_ro_alloc_qty[a.get("id")]}
            affected_ro.add(ro_line["id"])

            others = [x for x in ro_sources.get(ro_line["id"], []) if x.get("source_line_id") != old.get("id")]
            if others:
                if c.get("item_changed"):
                    raise HTTPException(409, f"Baris {_label('RO', ro_doc or {})} menggabungkan beberapa sumber MRO; "
                                             "perubahan barang tidak dapat otomatis. Koreksi manual RO tersebut.")
                for o in others:
                    other_mro = old_by_id.get(o.get("source_line_id")) or {}
                    other_new = next((x["new"] for x in changed if x["old"].get("id") == o.get("source_line_id")), None)
                    target_attrs = _new_attrs(other_new or other_mro)
                    if not _attrs_equal(target_attrs, _new_attrs(new or {"warehouse_id": None, "project_id": None, "unit_id": None})):
                        raise HTTPException(409, f"Baris {_label('RO', ro_doc or {})} menggabungkan sumber MRO dengan gudang/proyek/unit berbeda. "
                                                 "Koreksi manual RO tersebut.")
            if c.get("item_changed"):
                po_line_ids = {a.get("target_line_id") for a in po_alloc_by_ro.get(ro_line["id"], [])}
                for plid in po_line_ids:
                    if len(po_sources.get(plid, [])) > 1:
                        raise HTTPException(409, f"Baris PO dari {_label('RO', ro_doc or {})} menggabungkan beberapa sumber RO; "
                                                 "perubahan barang tidak dapat otomatis. Koreksi manual PO tersebut.")

    # qty/atribut baru per baris RO
    ro_item_target = {}
    ro_attr_target = {}
    for c in changed + [{"old": old_by_id[lid], "new": None, "qty": 0.0, "item_changed": False,
                         "qty_changed": True, "attrs_changed": False} for lid in deleted_set if lid in old_by_id]:
        old, new = c["old"], c["new"]
        for a in mro_alloc_by_line.get(old.get("id"), []):
            ro_line = ro_by_id.get(a.get("target_line_id"))
            ro_doc = chain["ro_docs"].get(a.get("target_doc_id"))
            if not ro_line or not _active(ro_doc):
                continue
            if c.get("item_changed"):
                ro_item_target[ro_line["id"]] = (new or {}).get("item_id")
            if new is not None:
                ro_attr_target[ro_line["id"]] = _new_attrs(new)

    for ro_id, ro_line in ro_by_id.items():
        if ro_id not in affected_ro:
            continue
        ro_doc = chain["ro_docs"].get(ro_line.get("ro_id"))
        if not _active(ro_doc):
            continue
        new_qty = _r6(sum(new_ro_alloc_qty.get(a.get("id"), _f(a.get("qty")))
                          for a in ro_sources.get(ro_id, [])))
        patch = {}
        if abs(new_qty - _f(ro_line.get("qty"))) > 1e-9:
            patch["qty"] = new_qty
            factor = _f(ro_line.get("conversion_factor")) or 1.0
            patch["display_qty"] = _r6(new_qty / factor)
        if ro_id in ro_item_target and ro_item_target[ro_id] and ro_item_target[ro_id] != ro_line.get("item_id"):
            patch["item_id"] = ro_item_target[ro_id]
            # UoM mengikuti baris MRO sumber (barang baru bisa punya satuan dasar berbeda).
            src_line = next((c["new"] for c in changed if c["old"].get("id") in
                             {a.get("source_line_id") for a in ro_sources.get(ro_id, [])}), None)
            if src_line:
                for k in ("unit", "uom_id", "conversion_factor", "display_unit", "base_uom_id", "base_unit"):
                    if src_line.get(k) is not None:
                        patch[k] = src_line.get(k)
                patch["display_qty"] = _r6(new_qty / (_f(src_line.get("conversion_factor")) or 1.0))
        if ro_id in ro_attr_target:
            patch.update(ro_attr_target[ro_id])
        if patch:
            spk_q = _f(chain["spk_ro_by_line"].get(ro_id))
            if spk_q > 0:
                if "item_id" in patch:
                    raise HTTPException(409, f"Baris {_label('RO', ro_doc or {})} sudah dialokasikan ke SPK; barang tidak dapat diubah. "
                                             "Lepaskan alokasi SPK terlebih dahulu.")
                if new_qty < spk_q - 1e-6:
                    raise HTTPException(409, f"Qty baris {_label('RO', ro_doc or {})} ({new_qty:g}) lebih kecil dari alokasi SPK ({spk_q:g}). "
                                             "Sesuaikan alokasi SPK terlebih dahulu.")
            ro_patch[ro_id] = patch
            affected_po |= {a.get("target_doc_id") for a in po_alloc_by_ro.get(ro_id, []) if a.get("target_doc_id")}
        if new_qty <= 0:
            # seluruh sumber baris RO hilang -> baris & turunannya ikut hilang
            ro_delete.add(ro_id)
            for a in ro_sources.get(ro_id, []):
                alloc_delete.add(a.get("id"))
            for a in po_alloc_by_ro.get(ro_id, []):
                alloc_delete.add(a.get("id"))

    # qty baru per alokasi RO->PO
    new_po_alloc_qty = {}
    po_old_qty = {}
    for ro_id, ro_line in ro_by_id.items():
        if ro_id not in affected_ro:
            continue
        ro_doc = chain["ro_docs"].get(ro_line.get("ro_id"))
        if not _active(ro_doc):
            continue
        new_qty = 0.0 if ro_id in ro_delete else _r6(sum(new_ro_alloc_qty.get(a.get("id"), _f(a.get("qty")))
                                                       for a in ro_sources.get(ro_id, [])))
        old_qty = ro_old_qty.get(ro_id, _f(ro_line.get("qty")))
        ratio = (new_qty / old_qty) if old_qty > 0 else 0.0
        for a in po_alloc_by_ro.get(ro_id, []):
            plid = a.get("target_line_id")
            po_line = po_by_id.get(plid)
            po_doc = chain["po_docs"].get(a.get("target_doc_id"))
            if not po_line or not _active(po_doc):
                continue
            po_old_qty.setdefault(plid, _f(po_line.get("qty")))
            new_po_alloc_qty[a.get("id")] = _r6(_f(a.get("qty")) * ratio)
            if new_po_alloc_qty[a.get("id")] <= 0:
                alloc_delete.add(a.get("id"))
            else:
                alloc_patch[a.get("id")] = {"qty": new_po_alloc_qty[a.get("id")]}
            affected_po.add(po_doc["id"])
            po_touched.add(plid)

    # patch baris PO
    po_item_target = {}
    po_attr_target = {}
    for ro_id, ro_line in ro_by_id.items():
        if ro_id not in affected_ro:
            continue
        ro_doc = chain["ro_docs"].get(ro_line.get("ro_id"))
        if not _active(ro_doc):
            continue
        new_qty = 0.0 if ro_id in ro_delete else _r6(sum(new_ro_alloc_qty.get(a.get("id"), _f(a.get("qty")))
                                                       for a in ro_sources.get(ro_id, [])))
        ro_patch_item = ro_patch.get(ro_id, {}).get("item_id", ro_line.get("item_id"))
        ro_attrs = {k: ro_patch.get(ro_id, {}).get(k, ro_line.get(k)) for k in ATTRS}
        for a in po_alloc_by_ro.get(ro_id, []):
            plid = a.get("target_line_id")
            po_line = po_by_id.get(plid)
            po_doc = chain["po_docs"].get(a.get("target_doc_id"))
            if not po_line or not _active(po_doc):
                continue
            if ro_patch_item and ro_patch_item != po_line.get("item_id"):
                if len(po_sources.get(plid, [])) > 1:
                    raise HTTPException(409, f"Baris PO dari {_label('RO', ro_doc or {})} menggabungkan beberapa sumber RO; "
                                             "perubahan barang tidak dapat otomatis. Koreksi manual PO tersebut.")
                po_item_target[plid] = {"item_id": ro_patch_item, "ro_id": ro_id}
            po_attr_target[plid] = ro_attrs

    for plid, po_line in po_by_id.items():
        po_doc = chain["po_docs"].get(po_line.get("po_id"))
        if not po_doc or not _active(po_doc):
            continue
        touched = plid in po_item_target or plid in po_attr_target or plid in po_touched
        if not touched:
            continue
        new_qty = _r6(sum(new_po_alloc_qty.get(a.get("id"), _f(a.get("qty")))
                          for a in po_sources.get(plid, [])))
        patch = {}
        if abs(new_qty - _f(po_line.get("qty"))) > 1e-9:
            patch["qty"] = new_qty
            factor = _f(po_line.get("conversion_factor")) or 1.0
            patch["display_qty"] = _r6(new_qty / factor)
        if plid in po_item_target and po_item_target[plid].get("item_id") != po_line.get("item_id"):
            patch["item_id"] = po_item_target[plid]["item_id"]
            ro0 = ro_by_id.get(po_item_target[plid].get("ro_id")) or {}
            ro_final = {**ro0, **ro_patch.get(po_item_target[plid].get("ro_id"), {})}
            for k in ("unit", "uom_id", "conversion_factor", "display_unit", "base_uom_id", "base_unit"):
                if ro_final.get(k) is not None:
                    patch[k] = ro_final[k]
            patch["display_qty"] = _r6(new_qty / (_f(ro_final.get("conversion_factor")) or 1.0))
            # Barang berubah: harga & pajak baris lama tidak berlaku -> purchasing wajib isi ulang.
            patch["display_price"] = 0.0
            patch.update({"price": 0.0, "discount": 0.0, "discount_type": None, "discount_value": 0.0,
                          "discount_amount": 0.0, "tax": 0.0, "tax_id": None, "tax_mode": "NONE",
                          "tax_name": None, "contract_price_snapshot": None, "contract_number_snapshot": None,
                          "price_variance": None, "price_variance_pct": None, "price_status": None,
                          "price_change_reason": None, "needs_repricing": True})
        if plid in po_attr_target:
            patch.update(po_attr_target[plid])
        if patch:
            spk_q = _f(chain["spk_po_by_line"].get(plid))
            if spk_q > 0:
                if "item_id" in patch:
                    raise HTTPException(409, f"Baris {_label('PO', po_doc)} sudah dialokasikan ke SPK; barang tidak dapat diubah. "
                                             "Lepaskan alokasi SPK terlebih dahulu.")
                if new_qty < spk_q - 1e-6:
                    raise HTTPException(409, f"Qty baris {_label('PO', po_doc)} ({new_qty:g}) lebih kecil dari alokasi SPK ({spk_q:g}). "
                                             "Sesuaikan alokasi SPK terlebih dahulu.")
            po_patch[plid] = patch
            affected_po.add(po_doc["id"])
        if new_qty <= 0:
            po_delete.add(plid)
            for a in po_sources.get(plid, []):
                alloc_delete.add(a.get("id"))

    # PO tidak boleh kosong
    po_plans = {}
    for po_id in affected_po:
        po = chain["po_docs"].get(po_id)
        if not po or not _active(po):
            continue
        cur = await db.po_lines.find({"po_id": po_id}, {"_id": 0}).to_list(20000)
        remaining = [x for x in cur if x.get("id") not in po_delete]
        if not remaining:
            raise HTTPException(409, f"Koreksi membuat {_label('PO', po)} kosong. Batalkan PO tersebut terlebih dahulu.")
        lines = []
        for x in remaining:
            merged = {**x, **po_patch.get(x.get("id"), {})}
            lines.append(merged)
        header = {k: po.get(k) for k in ("supplier_id", "date", "final_discount_type", "final_discount_value",
                                         "tax_engine_version", "supplier_pkp", "tax_inclusive")}
        header["lines"] = lines
        await po_tax.prepare_po(db, header, doc=po, old_lines=cur)
        computed, totals = DPM.compute_po_totals(header, lines)
        dp = DPM.compute_po_dp(DPM.po_dp_source(po, {}), totals["grand_total"])
        line_patches = {}
        for c in computed:
            patch = {k: deepcopy(v) for k, v in c.items() if k not in ("_id", "id", "po_id")}
            patch.update(po_patch.get(c.get("id"), {}))
            line_patches[c["id"]] = patch
        head_patch = {k: totals.get(k) for k in ("gross_total", "item_discount_total", "subtotal_after_item_discount",
                                                 "final_discount_type", "final_discount_value", "final_discount_amount",
                                                 "subtotal_after_discount", "tax_total", "grand_total")}
        head_patch.update(po_tax.header_outputs(totals))
        head_patch["tax_inclusive"] = header.get("tax_inclusive", po.get("tax_inclusive"))
        head_patch.update(dp)
        head_patch.update({"status": "Draft", "approval_status": None, "approval_mode": None,
                           "updated_by": user.get("email"), "updated_at": server.now_iso()})
        po_plans[po_id] = {"header": head_patch, "lines": line_patches, "deletes": [x["id"] for x in cur if x.get("id") in po_delete]}

    # ---- sinkronkan default header turunan bila masih sama dengan default MRO lama (aman: tidak menimpa pilihan manual)
    old_defaults = {k: doc.get(k) for k in
                    ("default_warehouse_id", "default_project_id", "default_unit_id")}
    new_defaults = {k: eff_defaults.get(k) for k in old_defaults}
    ro_head_patch, po_head_patch = {}, {}
    if any(old_defaults[k] and new_defaults.get(k) != old_defaults[k] for k in old_defaults):
        for rid in {x.get("ro_id") for x in ro_by_id.values() if x.get("id") in affected_ro}:
            ro = chain["ro_docs"].get(rid)
            if not ro or not _active(ro):
                continue
            patch = {k: new_defaults[k] for k in old_defaults
                     if old_defaults[k] and ro.get(k) == old_defaults[k] and new_defaults.get(k) != old_defaults[k]}
            if patch:
                ro_head_patch[rid] = {**patch, "updated_by": user.get("email"), "updated_at": server.now_iso()}
        for pid in affected_po:
            po = chain["po_docs"].get(pid)
            if not po or not _active(po):
                continue
            patch = {k: new_defaults[k] for k in old_defaults
                     if old_defaults[k] and po.get(k) == old_defaults[k] and new_defaults.get(k) != old_defaults[k]}
            if patch:
                po_head_patch[pid] = patch

    # ---- validasi selesai; mulai menulis
    stamp = server.now_iso()
    mro_header_patch = dict(header_patch)
    mro_header_patch.update({"corrected_at": stamp, "corrected_by": user.get("email"),
                             "updated_by": user.get("email"), "updated_at": stamp})
    if mro_header_patch:
        await db.mro.update_one({"id": did}, {"$set": mro_header_patch})
    for lid, patch in mro_patches.items():
        await db.mro_lines.update_one({"id": lid}, {"$set": patch})
    for rec in mro_new:
        await db.mro_lines.insert_one({"id": server.gid(), "mro_id": did, **rec})
    if deleted_ids:
        await db.mro_lines.delete_many({"id": {"$in": list(deleted_set)}})

    for aid, patch in alloc_patch.items():
        await db.allocations.update_one({"id": aid}, {"$set": patch})
    if alloc_delete:
        await db.allocations.delete_many({"id": {"$in": list(alloc_delete)}})

    for rid, patch in ro_patch.items():
        if rid not in ro_delete:
            await db.ro_lines.update_one({"id": rid}, {"$set": patch})
    if ro_delete:
        await db.ro_lines.delete_many({"id": {"$in": list(ro_delete)}})
        await db.procurement_item_spk_allocations.delete_many({"source_type": "ro", "item_line_id": {"$in": list(ro_delete)}})
    for rid, patch in ro_head_patch.items():
        await db.ro.update_one({"id": rid}, {"$set": patch})

    for pid, patch in po_patch.items():
        if pid not in po_delete:
            await db.po_lines.update_one({"id": pid}, {"$set": patch})
    if po_delete:
        await db.po_lines.delete_many({"id": {"$in": list(po_delete)}})
        await db.procurement_item_spk_allocations.delete_many({"source_type": "po", "item_line_id": {"$in": list(po_delete)}})

    for po_id, plan in po_plans.items():
        for lid, patch in plan["lines"].items():
            if lid not in plan["deletes"]:
                await db.po_lines.update_one({"id": lid}, {"$set": patch})
        await db.po.update_one({"id": po_id}, {"$set": {**plan["header"], **po_head_patch.get(po_id, {})}})
        await db.approval_tasks.delete_many({"module": "po", "document_id": po_id})
        await db.po_approvals.delete_many({"po_id": po_id})

    # ---- audit & notifikasi
    before = {"header": {k: doc.get(k) for k in HEADER_FIELDS}, "lines": old_lines}
    after = {"header": {**{k: doc.get(k) for k in HEADER_FIELDS}, **header_patch},
             "lines": [{**x, **mro_patches.get(x.get("id"), {})} for x in old_lines if x.get("id") not in deleted_set]}
    await server.audit(user, "correct", "mro", did, doc.get("no"), before=before, after=after,
                       reason="Koreksi MRO setelah submit (cascade RO/PO)")
    ro_summary, po_summary = [], []
    ro_doc_ids = {ro_by_id[rid].get("ro_id") for rid in (set(ro_patch) | ro_delete) if rid in ro_by_id}
    for ro_id in ro_doc_ids:
        ro = chain["ro_docs"].get(ro_id) or {}
        if not ro.get("id"):
            continue
        affected = [x for x in ro_by_id.values() if x.get("ro_id") == ro_id
                    and (x.get("id") in ro_patch or x.get("id") in ro_delete)]
        after_lines = [{**x, **ro_patch.get(x.get("id"), {})} for x in affected if x.get("id") not in ro_delete]
        await server.audit(user, "correct", "ro", ro.get("id"), ro.get("no"),
                           before={"lines": affected}, after={"lines": after_lines},
                           reason=f"Koreksi MRO {doc.get('no')}")
        ro_summary.append({"id": ro.get("id"), "no": ro.get("no")})
    for po_id, plan in po_plans.items():
        po = chain["po_docs"].get(po_id) or {}
        await server.audit(user, "correct", "po", po_id, po.get("no"),
                           before={"status": po.get("status"), "lines": [x for x in chain["po_lines"].values() if x.get("po_id") == po_id]},
                           after={"status": "Draft", "lines": len(plan["lines"])},
                           reason=f"Koreksi MRO {doc.get('no')} -> approval direset")
        po_summary.append({"id": po_id, "no": po.get("no"), "approvals_reset": True})
        await server.notify("Koreksi MRO", f"{doc.get('no')} dikoreksi. {_label('PO', po)} direset ke Draft dan perlu submit ulang.",
                            "approval", doc.get("division_id"))
    return {"ok": True, "mro": {"id": doc.get("id"), "no": doc.get("no")},
            "ro": ro_summary, "po": po_summary,
            "deleted_lines": len(deleted_set), "inserted_lines": len(mro_new),
            "changed_lines": len(changed)}


def install(server):
    app = server.app

    @app.post("/api/mro/{did}/correct-cascade", tags=["mro-correction"])
    async def mro_correct_cascade(did: str, body: dict, user=Depends(server.current_user)):
        await _require_perm(server, user)
        await Division._require_doc_mutation(server, "mro", did, user)
        async with RS.source_line_locks(server, [did], "pfmc:"):
            return await correct_mro(server, did, body or {}, user)
