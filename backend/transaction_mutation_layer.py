"""Global guarded edit/delete for operational transactions.

Rules:
- a transaction can be edited/deleted only when it has no active downstream document;
- deleting/editing a stock-posting document reverses its active ledger entries first;
- editing an approved procurement document resets approval so it must be submitted again;
- source allocations are rebuilt while preserving auditability;
- audit logs are retained even when the transaction header is physically removed.
"""
from copy import deepcopy
from fastapi import Depends, HTTPException

import uom_layer


META = {
    "mro": {"head": "mro", "lines": "mro_lines", "fk": "mro_id", "label": "MRO", "stock": False},
    "ro": {"head": "ro", "lines": "ro_lines", "fk": "ro_id", "label": "RO", "stock": False},
    "po": {"head": "po", "lines": "po_lines", "fk": "po_id", "label": "PO", "stock": False},
    "do": {"head": "do", "lines": "do_lines", "fk": "do_id", "label": "DO", "stock": True},
    "mi": {"head": "mi", "lines": "mi_lines", "fk": "mi_id", "label": "MI", "stock": True},
    "transfer": {"head": "transfers", "lines": "transfer_lines", "fk": "transfer_id", "label": "Transfer", "stock": True},
    "loan": {"head": "loans", "lines": "loan_lines", "fk": "loan_id", "label": "Loan", "stock": True},
    "adjustment": {"head": "adjustments", "lines": "adjustment_lines", "fk": "adjustment_id", "label": "Adjustment", "stock": True},
    "opname": {"head": "opname", "lines": "opname_lines", "fk": "opname_id", "label": "Opname", "stock": True},
}

TARGET_HEAD = {"ro": "ro", "po": "po", "do": "do", "mi": "mi"}
# source_type alokasi milik tiap modul (alokasi sumber transaksi). `allocations` juga menyimpan alokasi
# LINEAGE (mis. MI->DO dari modul SPK, source_type="do") yang BUKAN sumber transaksi dan tidak boleh
# divalidasi sebagai sumber.
SOURCE_TYPE = {"ro": "mro", "po": "ro", "do": "po", "mi": "mro"}


def _norm(v):
    return str(v or "").strip().lower()


async def _active_target(server, alloc):
    target_type = alloc.get("target_type")
    coll = TARGET_HEAD.get(target_type)
    if not coll:
        return True
    d = await getattr(server.db, coll).find_one({"id": alloc.get("target_doc_id")}, {"_id": 0})
    if not d:
        return False
    if d.get("cancelled") is True or d.get("deleted") is True:
        return False
    if _norm(d.get("status")) in ("cancelled", "canceled", "rejected"):
        return False
    if _norm(d.get("approval_status")) == "rejected":
        return False
    return True


async def _blockers(server, module, did):
    blockers = []
    allocs = await server.db.allocations.find({"source_doc_id": did}, {"_id": 0}).to_list(5000)
    seen = set()
    for a in allocs:
        if not await _active_target(server, a):
            continue
        key = (a.get("target_type"), a.get("target_doc_id"))
        if key in seen:
            continue
        seen.add(key)
        coll = TARGET_HEAD.get(a.get("target_type"))
        child = await getattr(server.db, coll).find_one({"id": a.get("target_doc_id")}, {"_id": 0}) if coll else None
        blockers.append({
            "type": str(a.get("target_type") or "").upper(),
            "id": a.get("target_doc_id"),
            "no": (child or {}).get("no") or a.get("target_doc_id"),
        })
    if module == "loan":
        returns = await server.db.loan_returns.find({"loan_id": did}, {"_id": 0}).to_list(1000)
        for r in returns:
            blockers.append({"type": "RETURN", "id": r.get("id"), "no": r.get("no") or r.get("id")})
    return blockers


async def _capability(server, module, did, user):
    if module not in META:
        raise HTTPException(404, "Modul transaksi tidak dikenal")
    meta = META[module]
    doc = await getattr(server.db, meta["head"]).find_one({"id": did}, {"_id": 0})
    if not doc:
        raise HTTPException(404, f"{meta['label']} tidak ditemukan")
    blockers = await _blockers(server, module, did)
    reason = None
    if blockers:
        names = ", ".join(f"{b['type']} {b['no']}" for b in blockers[:4])
        reason = f"Transaksi sudah digunakan oleh {names}. Hapus transaksi tersebut terlebih dahulu."
    return {
        "module": module,
        "id": did,
        "no": doc.get("no"),
        "can_edit": server.has_perm(user, "edit") and not blockers,
        "can_delete": server.has_perm(user, "delete") and not blockers,
        "blockers": blockers,
        "reason": reason,
    }


async def _reverse_ledgers(server, did, user, reason="edit"):
    """Delegate to the central valuation-safe reversal engine so that a document's stock AND
    its moving-average valuation are both reversed using the ORIGINAL cost snapshots (and a
    compensating valuation_ledger entry is written), instead of only fixing current_stock."""
    return await server.reverse_document_valuation(did, user=user, reason=reason, block_negative=True)


async def _incoming_for_old_line(server, line_id, source_type=None):
    q = {"target_line_id": line_id}
    if source_type:
        q["source_type"] = source_type
    return await server.db.allocations.find(q, {"_id": 0}).sort("at", 1).to_list(500)


async def _source_specs(server, module, raw_line, base_qty):
    explicit = raw_line.get("sources")
    if explicit:
        out = []
        for s in explicit:
            source_type = {"ro": "mro", "po": "ro", "do": "po", "mi": "mro"}.get(module)
            source_line_id = s.get("line_id") or s.get(f"{source_type}_line_id") or raw_line.get(f"{source_type}_line_id")
            source_doc_id = s.get(f"{source_type}_id") or raw_line.get(f"{source_type}_id")
            q = float(s.get("base_qty") if s.get("base_qty") is not None else s.get("qty") or 0)
            if source_line_id and source_doc_id and q > 0:
                out.append((source_type, source_line_id, source_doc_id, q))
        return out

    old_id = raw_line.get("id") or raw_line.get("_original_line_id")
    if not old_id:
        return []
    old = await _incoming_for_old_line(server, old_id, SOURCE_TYPE.get(module))
    if not old:
        return []
    remaining = float(base_qty or 0)
    total_old = sum(float(a.get("qty") or 0) for a in old)
    if remaining > total_old + 1e-6:
        raise HTTPException(400, "Qty hasil edit melebihi qty sumber lama. Tarik ulang sumber transaksi terlebih dahulu.")
    out = []
    for a in old:
        if remaining <= 1e-9:
            break
        q = min(float(a.get("qty") or 0), remaining)
        if q > 0:
            out.append((a.get("source_type"), a.get("source_line_id"), a.get("source_doc_id"), q))
            remaining -= q
    return out


async def _allocated_elsewhere(server, source_line_id, target_type, current_did):
    rows = await server.db.allocations.find({"source_line_id": source_line_id, "target_type": target_type}, {"_id": 0}).to_list(5000)
    total = 0.0
    for a in rows:
        if a.get("target_doc_id") == current_did:
            continue
        if await _active_target(server, a):
            total += float(a.get("qty") or 0)
    return total


async def _remap_lineage_allocations(server, did, own_source, line_id_map):
    """Alokasi lineage (mis. MI->DO yang dipakai modul SPK untuk menghitung konsumsi DO) terikat ke
    id baris. Saat edit, baris dibuat ulang dengan id baru: pindahkan alokasi lineage ke id baru dan
    buang yang barisnya tidak ada lagi (termasuk orphan dari edit sebelumnya) agar tidak ikut menghitung.
    Alokasi sumber milik modul ini tidak disentuh (sudah dibuat ulang dari payload)."""
    rows = await server.db.allocations.find({"target_doc_id": did}, {"_id": 0}).to_list(10000)
    for a in rows:
        if a.get("source_type") == own_source:
            continue
        old_id = a.get("target_line_id")
        new_id = line_id_map.get(old_id)
        if new_id and new_id != old_id:
            await server.db.allocations.update_one({"id": a.get("id")}, {"$set": {"target_line_id": new_id}})
        elif not new_id:
            await server.db.allocations.delete_many({"id": a.get("id")})


async def _validate_sources(server, module, did, specs, item_id):
    await _validate_sources_total(server, module, did, [(specs, item_id)])


async def _validate_sources_total(server, module, did, groups):
    """Validasi sumber SELURUH payload: qty diagregasi per baris sumber sebelum dibandingkan dengan
    sisa (allocation dokumen ini dikecualikan). Dua baris target dari sumber yang sama dengan total
    melebihi sisa ditolak walaupun masing-masing baris masih di bawah sisa."""
    if module not in ("ro", "po", "do", "mi"):
        return
    source_coll = {"ro": "mro_lines", "po": "ro_lines", "do": "po_lines", "mi": "mro_lines"}[module]
    target_type = module
    total, rows = {}, {}
    for specs, item_id in groups:
        for source_type, source_line_id, source_doc_id, qty in specs:
            row = rows.get(source_line_id) or await getattr(server.db, source_coll).find_one({"id": source_line_id}, {"_id": 0})
            if not row:
                raise HTTPException(400, "Sumber transaksi tidak ditemukan")
            if row.get("item_id") != item_id:
                raise HTTPException(400, "Barang berbeda dengan sumber transaksi")
            rows[source_line_id] = row
            total[source_line_id] = total.get(source_line_id, 0.0) + float(qty or 0)
    for source_line_id, qty in total.items():
        elsewhere = await _allocated_elsewhere(server, source_line_id, target_type, did)
        available = float(rows[source_line_id].get("qty") or 0) - elsewhere
        if qty > available + 1e-6:
            from receipt_control_layer import over_allowed
            if not (module == "do" and over_allowed(source_line_id)):
                raise HTTPException(400, "Qty hasil edit melebihi outstanding sumber transaksi")


async def _reset_approval(server, module, did):
    if module in ("mro", "ro"):
        await getattr(server.db, module).update_one({"id": did}, {"$set": {
            "submitted": False, "approval_status": None, "approval_mode": None,
        }})
    elif module == "po":
        await server.db.po.update_one({"id": did}, {"$set": {
            "status": "Draft", "approval_status": None, "approval_mode": None,
        }})
    await server.db.approval_tasks.delete_many({"module": module, "document_id": did})
    if module == "po":
        await server.db.po_approvals.delete_many({"po_id": did})


async def _refresh_po_status(server, po_id):
    if not po_id:
        return
    po = await server.db.po.find_one({"id": po_id}, {"_id": 0})
    if not po or po.get("cancelled"):
        return
    lines = await server.db.po_lines.find({"po_id": po_id}, {"_id": 0}).to_list(5000)
    total = sum(float(x.get("qty") or 0) for x in lines)
    received = 0.0
    for line in lines:
        rows = await server.db.allocations.find({"source_line_id": line.get("id"), "target_type": "do"}, {"_id": 0}).to_list(5000)
        for a in rows:
            if await _active_target(server, a):
                received += float(a.get("qty") or 0)
    if received <= 1e-9:
        status = "Approved" if po.get("approval_status") in ("Approved", "Not Required", "Legacy Approved") or po.get("status") != "Draft" else "Draft"
    elif total > 0 and received >= total - 1e-9:
        status = "Fully Received"
    else:
        status = "Partially Received"
    await server.db.po.update_one({"id": po_id}, {"$set": {"status": status}})


async def _normalize_qty_body(server, module, body):
    if module in ("mro", "ro", "po", "do", "mi", "transfer", "loan"):
        normalized, metas = await uom_layer._normalize_body(server, deepcopy(body or {}))
        return normalized, metas
    return deepcopy(body or {}), []


async def _replace(server, module, did, body, user):
    meta = META[module]
    head_col = getattr(server.db, meta["head"])
    line_col = getattr(server.db, meta["lines"])
    doc = await head_col.find_one({"id": did}, {"_id": 0})
    old_lines = await line_col.find({meta["fk"]: did}, {"_id": 0}).to_list(10000)
    old_line_by_id = {x.get("id"): x for x in old_lines}
    old_line_ids = {x.get("id") for x in old_lines if x.get("id")}
    normalized, uom_metas = await _normalize_qty_body(server, module, body)
    if module == "po":
        import po_tax  # versi dari dokumen TERSIMPAN; resolve aturan + snapshot (baris tak diubah = snapshot lama)
        await po_tax.prepare_po(server.db, normalized, doc=doc, old_lines=old_lines)
    raw_lines = normalized.get("lines") or []

    prepared = []
    for idx, line in enumerate(raw_lines):
        line = dict(line)
        if line.get("qty") is not None and float(line.get("qty") or 0) <= 0 and module not in ("adjustment", "opname"):
            continue
        # Barang wajib dipilih untuk baris yang akan disimpan (opname: baris mengikuti snapshot).
        if module != "opname" and not str(line.get("item_id") or "").strip():
            raise HTTPException(400, f"Baris {idx + 1}: barang belum dipilih.")
        specs = await _source_specs(server, module, line, line.get("qty"))
        prepared.append((line, specs, uom_metas[idx] if idx < len(uom_metas) else None))
    await _validate_sources_total(server, module, did, [(specs, line.get("item_id")) for line, specs, _ in prepared])

    if module == "po":
        # DP divalidasi terhadap Grand Total BARU sebelum ada perubahan apa pun (blok Save).
        import doc_procurement as _dp
        await _dp.assert_line_unit_prices([ln for ln, _s, _u in prepared])  # Harga Satuan wajib > 0
        _c, _t = _dp.compute_po_totals(normalized, [ln for ln, _s, _u in prepared])
        _dp.compute_po_dp(_dp.po_dp_source(doc, normalized), _t["grand_total"])

    # Validate outbound stock using the balance that will exist after reversing this document.
    reversal_by_key = {}
    if meta["stock"]:
        ledgers = await server.db.stock_ledger.find({"doc_id": did, "is_reversal": {"$ne": True}, "reversed": {"$ne": True}}, {"_id": 0}).to_list(10000)
        for lg in ledgers:
            key = (lg.get("item_id"), lg.get("warehouse_id"))
            reversal_by_key[key] = reversal_by_key.get(key, 0.0) + float(lg.get("qty_out") or 0) - float(lg.get("qty_in") or 0)

        required_out = {}
        if module == "mi":
            for line, _, _ in prepared:
                wh = line.get("warehouse_id") or normalized.get("default_warehouse_id")
                required_out[(line.get("item_id"), wh)] = required_out.get((line.get("item_id"), wh), 0.0) + float(line.get("qty") or 0)
        elif module == "transfer":
            # Multi gudang per item: stok divalidasi per (barang, gudang asal LINE) + kredit reversal dokumen ini.
            import transfer_lines as TL
            _tl = TL.resolve_lines({**normalized, "lines": [ln for ln, _s, _u in prepared]})
            for (line, _s, _u), resolved in zip(prepared, _tl):
                line["from_warehouse_id"], line["to_warehouse_id"] = resolved["from_warehouse_id"], resolved["to_warehouse_id"]
            _items = {i["id"]: i.get("name") for i in await server.db.items.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(20000)}
            await TL.validate_lines(server, _tl, user, reversal_credit=reversal_by_key, item_names=_items,
                                    txn_at=normalized.get("date"), doc_id=did)
        elif module == "loan":
            # Multi gudang per item (Pinjam Barang): gudang/project/unit per LINE; stok per (barang, Gudang Pemberi LINE)
            # + kredit reversal dokumen ini. Divalidasi SEBELUM reversal agar edit tidak valid tidak menulis apa pun.
            import loan_lines as LL
            _ll = LL.resolve_lines({**normalized, "lines": [ln for ln, _s, _u in prepared]})
            for (line, _s, _u), resolved in zip(prepared, _ll):
                for _k in ("from_warehouse_id", "to_warehouse_id", "project_id", "unit_id"):
                    line[_k] = resolved[_k]
            _items = {i["id"]: i.get("name") for i in await server.db.items.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(20000)}
            await LL.validate_lines(server, _ll, user, reversal_credit=reversal_by_key, item_names=_items,
                                    txn_at=normalized.get("date"), doc_id=did)
        elif module == "adjustment":
            # Multi gudang per item (Penyesuaian Stok): gudang/project/unit per LINE; stok per (barang, gudang LINE)
            # + kredit reversal dokumen ini; biaya masuk per gudang LINE. Divalidasi SEBELUM reversal.
            import adjustment_lines as AL
            _hdr_wh = normalized.get("warehouse_id") or doc.get("warehouse_id")
            _al = AL.resolve_lines({**normalized, "warehouse_id": _hdr_wh, "lines": [ln for ln, _s, _u in prepared]})
            for (line, _s, _u), resolved in zip(prepared, _al):
                for _k in ("warehouse_id", "project_id", "unit_id"):
                    line[_k] = resolved[_k]
            _items = {i["id"]: i.get("name") for i in await server.db.items.find({}, {"_id": 0, "id": 1, "name": 1}).to_list(20000)}
            await AL.validate_lines(server, _al, user, reversal_credit=reversal_by_key, item_names=_items,
                                    txn_at=normalized.get("date"), doc_id=did)
        for key, qty in required_out.items():
            # Ketersediaan pada tanggal dokumen: backdate boleh bila stok di rentang tanggal itu cukup.
            available = float(await server.stock_available_at(
                key[0], key[1], normalized.get("date"), doc_id=did,
                credit=reversal_by_key.get(key, 0.0)) or 0)
            if qty > available + 1e-6 and not server.has_perm(user, "override_qty"):
                raise HTTPException(400, f"Stok tidak cukup setelah koreksi (tersedia {available})")
        # Cek ketersediaan (termasuk tanggal backdate) sudah dilakukan di atas lewat
        # `stock_available_at` dengan porsi dokumen ini dikreditkan. Guard tanggal tidak lagi
        # memblokir backdate asal stok mencukupi, jadi tidak perlu pre-flight terpisah di sini.

    old_po_ids = set()
    if module == "do":
        old_po_ids = {x.get("po_id") for x in old_lines if x.get("po_id")}

    if meta["stock"]:
        await _reverse_ledgers(server, did, user, "edit")

    await server.db.allocations.delete_many({"target_doc_id": did, "source_type": SOURCE_TYPE[module]}) if module in SOURCE_TYPE else await server.db.allocations.delete_many({"target_doc_id": did})
    await line_col.delete_many({meta["fk"]: did})

    # Header fields intentionally explicit so id/no/audit metadata cannot be overwritten.
    header_fields = {
        "mro": ("date","need_date","division_id","requester","department","default_warehouse_id","default_project_id","default_unit_id","spk","notes"),
        "ro": ("date","need_date","division_id","requester","department","default_warehouse_id","default_project_id","default_unit_id","spk","notes"),
        "po": ("date","supplier_id","division_id","payment_term","currency","supplier_bank_id","default_tax_id","eta","default_warehouse_id","default_project_id","default_unit_id","spk","tax_inclusive","supplier_notes","internal_notes"),
        "do": ("date","supplier_id","supplier_dn","supplier_invoice","invoice_date","default_warehouse_id","default_project_id","default_unit_id","spk","receiver","notes"),
        "mi": ("date","division_id","default_warehouse_id","default_project_id","default_unit_id","spk","receiver","department","source_type","notes"),
        "transfer": ("date","from_warehouse_id","to_warehouse_id","division_id","project_id","notes"),
        "loan": ("date","from_warehouse_id","to_warehouse_id","division_id","due_date","project_id","requester","notes"),
        "adjustment": ("date","warehouse_id","division_id","project_id","adj_type","reason","notes"),
        "opname": ("date","warehouse_id","division_id","mode","scope","notes"),
    }[module]
    patch = {k: normalized.get(k) for k in header_fields if k in normalized}
    if module == "po":
        # Cetak PO memprioritaskan snapshot supplier_bank_*, jadi snapshot WAJIB mengikuti supplier &
        # rekening yang dipilih saat edit. Tanpa ini, PO yang suppliernya diganti tetap mencetak
        # rekening supplier sebelumnya (id rekening berubah, nama/nomor rekening tidak).
        import supplier_po_layer as SPL
        new_sup = patch.get("supplier_id", doc.get("supplier_id"))
        new_bank = patch.get("supplier_bank_id", doc.get("supplier_bank_id"))
        if SPL.needs_refresh(doc, new_sup, new_bank):
            supplier = await server.db.suppliers.find_one({"id": new_sup}, {"_id": 0}) or {}
            patch.update(SPL.snapshot_fields(supplier, new_bank))
    patch["updated_by"] = user.get("email")
    patch["updated_at"] = server.now_iso()
    await head_col.update_one({"id": did}, {"$set": patch})

    if module in ("mro", "ro", "po"):
        await _reset_approval(server, module, did)

    new_lines = []
    # Peta id baris lama -> id baris baru (dipakai untuk memindahkan alokasi SPK, yang disimpan per item_line_id).
    line_id_map = {}
    for line, specs, umeta in prepared:
        lid = server.gid()
        old_id = line.get("id") if line.get("id") in old_line_ids else None
        if old_id and old_id not in line_id_map:
            line_id_map[old_id] = lid
        if module == "mro":
            rec = {"id": lid, "mro_id": did, "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "unit": line.get("unit"), "warehouse_id": line.get("warehouse_id") or normalized.get("default_warehouse_id"), "project_id": line.get("project_id") or normalized.get("default_project_id"), "unit_id": line.get("unit_id") or normalized.get("default_unit_id"), "notes": line.get("notes")}
        elif module == "ro":
            rec = {"id": lid, "ro_id": did, "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "unit": line.get("unit"), "warehouse_id": line.get("warehouse_id") or normalized.get("default_warehouse_id"), "project_id": line.get("project_id") or normalized.get("default_project_id"), "unit_id": line.get("unit_id") or normalized.get("default_unit_id"), "notes": line.get("notes")}
        elif module == "po":
            rec = {"id": lid, "po_id": did, "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "unit": line.get("unit"), "warehouse_id": line.get("warehouse_id") or normalized.get("default_warehouse_id"), "project_id": line.get("project_id") or normalized.get("default_project_id"), "unit_id": line.get("unit_id") or normalized.get("default_unit_id"), "spk": normalized.get("spk"), "price": float(line.get("price") or 0), "discount": float(line.get("discount") or 0), "discount_type": (line.get("discount_type") or None), "discount_value": float(line.get("discount_value") or 0), "discount_amount": float(line.get("discount") or 0), "tax": float(line.get("tax") or 0), "tax_id": line.get("tax_id"), "tax_name": line.get("tax_name"), "notes": line.get("notes"), "price_change_reason": (line.get("price_change_reason") or None), "contract_price_snapshot": line.get("contract_price_snapshot"), "contract_number_snapshot": line.get("contract_number_snapshot"), "price_variance": line.get("price_variance"), "price_variance_pct": line.get("price_variance_pct"), "price_status": line.get("price_status")}
            import po_tax
            rec.update(po_tax.line_inputs(line))
        elif module == "do":
            rec = {"id": lid, "do_id": did, "po_id": (specs[0][2] if specs else line.get("po_id")), "po_line_id": (specs[0][1] if specs else line.get("po_line_id")), "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "unit": line.get("unit"), "warehouse_id": line.get("warehouse_id") or normalized.get("default_warehouse_id"), "project_id": line.get("project_id") or normalized.get("default_project_id"), "unit_id": line.get("unit_id") or normalized.get("default_unit_id"), "spk": normalized.get("spk"), "condition": line.get("condition", "Baik"), "notes": line.get("notes")}
        elif module == "mi":
            rec = {"id": lid, "mi_id": did, "mro_line_id": (specs[0][1] if specs else line.get("mro_line_id")), "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "unit": line.get("unit"), "warehouse_id": line.get("warehouse_id") or normalized.get("default_warehouse_id"), "project_id": line.get("project_id") or normalized.get("default_project_id"), "unit_id": line.get("unit_id") or normalized.get("default_unit_id"), "notes": line.get("notes")}
        elif module == "transfer":
            rec = {"id": lid, "transfer_id": did, "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "unit": line.get("unit"), "from_warehouse_id": line.get("from_warehouse_id"), "to_warehouse_id": line.get("to_warehouse_id"), "project_id": line.get("project_id"), "unit_id": line.get("unit_id"), "notes": line.get("notes")}
        elif module == "loan":
            rec = {"id": lid, "loan_id": did, "item_id": line.get("item_id"), "qty": float(line.get("qty") or 0), "returned": 0, "unit": line.get("unit"), "from_warehouse_id": line.get("from_warehouse_id"), "to_warehouse_id": line.get("to_warehouse_id"), "project_id": line.get("project_id"), "unit_id": line.get("unit_id"), "notes": line.get("notes")}
        elif module == "adjustment":
            wh = line.get("warehouse_id")  # gudang LINE (sudah di-resolve + divalidasi sebelum reversal)
            delta = float(line.get("adjustment") or 0)
            rec = {"id": lid, "adjustment_id": did, "item_id": line.get("item_id"), "warehouse_id": wh, "project_id": line.get("project_id"), "unit_id": line.get("unit_id"), "before": None, "adjustment": delta, "after": None, "reason": line.get("reason"), "approved_unit_cost": line.get("approved_unit_cost")}
        else:  # opname
            old = old_line_by_id.get(line.get("id")) or {}
            snapshot = float(line.get("snapshot") if line.get("snapshot") is not None else old.get("snapshot") or 0)
            rec = {"id": lid, "opname_id": did, "item_id": line.get("item_id") or old.get("item_id"), "snapshot": snapshot, "counted": line.get("counted"), "approved_unit_cost": line.get("approved_unit_cost") if line.get("approved_unit_cost") is not None else old.get("approved_unit_cost"), "reason": line.get("reason") or old.get("reason")}
        if umeta:
            rec.update(umeta)
        await line_col.insert_one(rec)
        new_lines.append(rec)
        for source_type, source_line_id, source_doc_id, qty in specs:
            await server.create_alloc(source_type, source_line_id, source_doc_id, module, lid, did, qty, rec.get("item_id"))

    no = doc.get("no")
    # Alokasi SPK (procurement_item_spk_allocations) terikat ke item_line_id. Baris dokumen dibuat ulang
    # dengan id baru saat edit, jadi alokasi dipindahkan ke id baru; alokasi baris yang dihapus dibersihkan
    # agar tidak menjadi orphan yang ikut menghitung pemakaian SPK.
    if line_id_map or old_line_ids:
        spk_alloc = server.db.procurement_item_spk_allocations
        for old_id, new_id in line_id_map.items():
            await spk_alloc.update_many(
                {"source_type": module, "source_document_id": did, "item_line_id": old_id},
                {"$set": {"item_line_id": new_id}},
            )
        stale_line_ids = [x for x in old_line_ids if x not in line_id_map]
        if stale_line_ids:
            await spk_alloc.delete_many(
                {"source_type": module, "source_document_id": did, "item_line_id": {"$in": stale_line_ids}},
            )
    if module in SOURCE_TYPE:
        # Lineage MI->DO (source_type "do") ikut terikat ke id baris; jangan sampai terhapus saat edit.
        await _remap_lineage_allocations(server, did, SOURCE_TYPE[module], line_id_map)
    if module == "po":
        import doc_procurement as _dp
        import po_tax
        computed, totals = _dp.compute_po_totals(normalized, new_lines)
        for rec, c in zip(new_lines, computed):
            await line_col.update_one({"id": rec["id"]}, {"$set": {"gross": c["gross"], "dpp": c["dpp"], "tax_amount": c["tax_amount"], "total": c["total"], "tax_inclusive": c["tax_inclusive"], **po_tax.line_outputs(c)}})
        await head_col.update_one({"id": did}, {"$set": {
            "grand_total": totals["grand_total"], "gross_total": totals["gross_total"],
            "item_discount_total": totals["item_discount_total"],
            "subtotal_after_item_discount": totals["subtotal_after_item_discount"],
            "final_discount_type": totals["final_discount_type"], "final_discount_value": totals["final_discount_value"],
            "final_discount_amount": totals["final_discount_amount"],
            "subtotal_after_discount": totals["subtotal_after_discount"], "tax_total": totals["tax_total"],
            "tax_inclusive": bool(normalized.get("tax_inclusive", False)), "status": "Draft", **po_tax.header_outputs(totals),
            **_dp.compute_po_dp(_dp.po_dp_source(doc, normalized), totals["grand_total"])}})
    elif module == "do":
        import doc_procurement as _dp
        await head_col.update_one({"id": did}, {"$set": {"status": "Posted"}})
        for rec in new_lines:
            # Hard-block (no estimated fallback): resolve from PO line, else a prior verified
            # non-estimated snapshot for this DO+item, else reject with a clear PO message.
            acq = await _dp.resolve_do_acq_cost(rec.get("po_line_id"), item_id=rec["item_id"], doc_id=did)
            await server.post_ledger("DO", no, did, rec["item_id"], rec["warehouse_id"], rec["qty"], 0,
                                     project_id=rec.get("project_id"), unit_id=rec.get("unit_id"), user=user,
                                     unit_cost_in=acq, line_id=rec.get("id"), source_key=f"DO::{rec.get('id')}",
                                     txn_at=normalized.get("date"), require_cost=True)
    elif module == "mi":
        await head_col.update_one({"id": did}, {"$set": {"status": "Posted"}})
        for rec in new_lines:
            await server.post_ledger("MI", no, did, rec["item_id"], rec["warehouse_id"], 0, rec["qty"], project_id=rec.get("project_id"), unit_id=rec.get("unit_id"), division_id=normalized.get("division_id"), user=user, line_id=rec.get("id"), source_key=f"MI::{rec.get('id')}", txn_at=normalized.get("date"))
    elif module == "transfer":
        # Posting membaca gudang LINE (header hanya default/metadata); engine stok/MWA existing tidak berubah.
        import transfer_lines as TL
        await head_col.update_one({"id": did}, {"$set": {"status": "Posted", "warehouse_source": TL.WAREHOUSE_SOURCE_LINE,
                                                         "line_warehouse_ids": TL.line_warehouse_ids(new_lines)}})
        for rec in new_lines:
            out = await TL.post_line(server, no, did, rec, user, normalized.get("date"))
            await line_col.update_one({"id": rec.get("id")}, {"$set": {"cost_snapshot": out.get("unit_cost"), "transfer_value": float(out.get("value_out") or 0)}})
    elif module == "loan":
        # Posting ulang membaca gudang LINE baru (reversal lama sudah memakai ledger asli per line); engine MWA tidak berubah.
        import loan_lines as LL
        await head_col.update_one({"id": did}, {"$set": {"warehouse_source": LL.WAREHOUSE_SOURCE_LINE,
                                                         "line_warehouse_ids": LL.line_warehouse_ids(new_lines)}})
        for rec in new_lines:
            out = await LL.post_line(server, no, did, rec, user, normalized.get("date"))
            await line_col.update_one({"id": rec.get("id")}, {"$set": {"cost_snapshot": out.get("unit_cost"), "loan_value": float(out.get("value_out") or 0)}})
    elif module == "adjustment":
        # Posting ulang membaca gudang/project/unit LINE baru (reversal lama memakai ledger asli per line);
        # before/after per line dihitung berurutan saat posting; engine MWA/_resolve_in_cost tidak berubah.
        import doc_warehouse as _dw
        import adjustment_lines as AL
        await head_col.update_one({"id": did}, {"$set": {"warehouse_source": AL.WAREHOUSE_SOURCE_LINE,
                                                         "line_warehouse_ids": AL.line_warehouse_ids(new_lines)}})
        for rec in new_lines:
            before = float(await server.stock_balance(rec["item_id"], rec["warehouse_id"]) or 0)
            uc, ov = await AL.post_line(server, _dw._resolve_in_cost, no, did, rec, user, normalized.get("date"), normalized.get("division_id"))
            await line_col.update_one({"id": rec["id"]}, {"$set": {"before": before, "after": before + float(rec.get("adjustment") or 0),
                                                                   "approved_unit_cost": uc, "cost_overridden": ov}})
    elif module == "opname":
        old_status = doc.get("status")
        if old_status == "Posted":
            wh = normalized.get("warehouse_id")
            import doc_warehouse as _dw
            for rec in new_lines:
                if rec.get("counted") is None:
                    continue
                variance = float(rec.get("counted") or 0) - float(rec.get("snapshot") or 0)
                if abs(variance) < 1e-9:
                    continue
                if variance > 0:
                    uc, _ov = await _dw._resolve_in_cost(rec["item_id"], wh, rec.get("approved_unit_cost"), rec.get("reason"))
                    await server.post_movement("Stock Opname Adjustment", no, did, rec["item_id"], wh, variance, 0, user=user, line_id=rec.get("id"), unit_cost_in=uc, require_cost=True, source_key=f"OPN::{did}::{rec.get('id')}", txn_at=normalized.get("date"))
                else:
                    await server.post_movement("Stock Opname Adjustment", no, did, rec["item_id"], wh, 0, -variance, user=user, line_id=rec.get("id"), source_key=f"OPN::{did}::{rec.get('id')}", txn_at=normalized.get("date"))
            await head_col.update_one({"id": did}, {"$set": {"status": "Posted", "posted_at": server.now_iso()}})

    if module == "do":
        new_po_ids = {rec.get("po_id") for rec in new_lines if rec.get("po_id")}
        for pid in old_po_ids | new_po_ids:
            await _refresh_po_status(server, pid)

    await server.audit(user, "edit", module, did, no, before={"header": doc, "lines": old_lines}, after={"header": normalized, "line_count": len(new_lines)})
    return {"ok": True, "id": did, "no": no, "approval_reset": module in ("mro", "ro", "po")}


async def _delete(server, module, did, user):
    meta = META[module]
    head_col = getattr(server.db, meta["head"])
    line_col = getattr(server.db, meta["lines"])
    doc = await head_col.find_one({"id": did}, {"_id": 0})
    lines = await line_col.find({meta["fk"]: did}, {"_id": 0}).to_list(10000)
    old_po_ids = {x.get("po_id") for x in lines if x.get("po_id")} if module == "do" else set()
    if meta["stock"]:
        await _reverse_ledgers(server, did, user, "delete")
    await server.db.allocations.delete_many({"$or": [{"target_doc_id": did}, {"source_doc_id": did}]})
    await server.db.procurement_item_spk_allocations.delete_many({"source_type": module, "source_document_id": did})
    await line_col.delete_many({meta["fk"]: did})
    await server.db.approval_tasks.delete_many({"module": module, "document_id": did})
    if module == "po":
        await server.db.po_approvals.delete_many({"po_id": did})
    await server.db.attachments.update_many({"entity": module, "entity_id": did}, {"$set": {"is_deleted": True}})
    await head_col.delete_one({"id": did})
    for pid in old_po_ids:
        await _refresh_po_status(server, pid)
    await server.audit(user, "delete", module, did, doc.get("no"), before={"header": doc, "lines": lines})
    return {"ok": True, "id": did, "no": doc.get("no")}


def install(server):
    app = server.app

    @app.get("/api/transactions/{module}/{did}/capability", tags=["transaction-mutation"])
    async def transaction_capability(module: str, did: str, user=Depends(server.current_user)):
        return await _capability(server, module, did, user)

    @app.put("/api/transactions/{module}/{did}", tags=["transaction-mutation"])
    async def transaction_edit(module: str, did: str, body: dict, user=Depends(server.current_user)):
        server.require(user, "edit")
        cap = await _capability(server, module, did, user)
        if cap["blockers"]:
            raise HTTPException(409, cap["reason"])
        return await _replace(server, module, did, body, user)

    @app.delete("/api/transactions/{module}/{did}", tags=["transaction-mutation"])
    async def transaction_delete(module: str, did: str, user=Depends(server.current_user)):
        server.require(user, "delete")
        cap = await _capability(server, module, did, user)
        if cap["blockers"]:
            raise HTTPException(409, cap["reason"])
        return await _delete(server, module, did, user)
