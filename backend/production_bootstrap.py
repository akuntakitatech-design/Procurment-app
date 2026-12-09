"""Production bootstrap for self-hosted deployment.

The original Emergent-generated app seeds demo warehouses/items/opening stock and writes
admin test credentials to disk on startup. Production disables both behaviours by default.
"""
import importlib
import os

os.environ.setdefault("PROCUREFLOW_ENTRY", "bootstrap")

import uvicorn

import server
import tenant_foundation_layer
import tenant_isolation_layer
import tenant_security_hardening_layer
import attachment_query_token_compat_layer
import attachment_integrity_guard_layer
import saas_platform_layer
import tenant_invite_layer
import tenant_invite_platform_layer
import subscription_lifecycle_layer
import subscription_admin_layer
import platform_admin_cp0_layer
import subscription_access_gate_layer
import master_auto
import contact_master_layer
import master_code_settings_layer
import master_delete_guard_layer
import uom_layer
import tax_layer
import supplier_po_layer
import document_defaults_layer
import document_message_layer
import print_layout_layer
import email_outbound_layer
import po_email_signature_layer
import source_inheritance_layer
import approval_email_layer
import transaction_integrity_layer
import pull_source_eligibility_layer
import transaction_mutation_layer
import transaction_mutation_safety_layer
import item_warehouse_guard_layer
import stock_opname_guard_layer
import stock_opname_workflow_layer
import po_buyer_contact_layer
import loan_return_mutation_layer
import loan_return_integrity_guard_layer
import premium_dashboard_layer
import activity_log_layer
import report_trace_detail
import report_financial_fix
import report_control_scope_layer
import lifecycle_tracker
import company_branding
import platform_branding
import division_visibility_layer
import procurement_action_guard_layer
import approval_state_guard_layer
import do_receipt_guard_layer
import do_receipt_condition_layer
import excel_import_layer
import import_jobs_layer
import opening_inventory_layer
import spk_layer
import vendor_contract_layer
import spk_allocation_layer


async def production_seed_defaults():
    """Seed only safe system defaults required by transactions."""
    if await server.db.settings.find_one({"id": "numbering"}) is None:
        await server.db.settings.insert_one({
            "id": "numbering",
            "numbering_version": 2,
            "formats": {
                "MRO": "MRO/{year}/{month}/{seq}",
                "RO": "RO/{year}/{month}/{seq}",
                "PO": "PO/{project}/{seq:3}/{roman_month}/{year}",
                "DO": "DO/{year}/{month}/{seq}",
                "MI": "MI/{year}/{month}/{seq}",
                "TRF": "TRF/{year}/{month}/{seq}",
                "LOAN": "LOAN/{year}/{month}/{seq}",
                "RET": "RET/{year}/{month}/{seq}",
                "ADJ": "ADJ/{year}/{month}/{seq}",
                "OPN": "OPN/{year}/{month}/{seq}",
            },
        })

    # Migrasi format penomoran v2: kode project + bulan Romawi pada PO (tidak menimpa format yang sudah dikustom).
    _num = await server.db.settings.find_one({"id": "numbering"}, {"_id": 0}) or {}
    _patch = server.numbering_upgrade(_num)
    if _patch:
        await server.db.settings.update_one({"id": "numbering"}, {"$set": _patch})

    if await server.db.settings.find_one({"id": "approval_rules"}) is None:
        await server.db.settings.insert_one({"id": "approval_rules", "rules": []})

    if await server.db.settings.find_one({"id": "approval_levels"}) is None:
        await server.db.settings.insert_one({"id": "approval_levels", "levels": []})

    if await server.db.settings.find_one({"id": "approval_modules"}) is None:
        legacy = await server.db.settings.find_one({"id": "approval_levels"}, {"_id": 0}) or {}
        legacy_levels = legacy.get("levels") or []
        await server.db.settings.insert_one({
            "id": "approval_modules",
            "modules": {
                "mro": {"enabled": False, "levels": []},
                "ro": {"enabled": False, "levels": []},
                "po": {"enabled": bool(legacy_levels), "levels": legacy_levels},
            },
        })

    if await server.db.settings.find_one({"id": "company"}) is None:
        await server.db.settings.insert_one({
            "id": "company",
            "name": "PT. Perusahaan Anda",
            "address": "Alamat perusahaan",
            "app_subtitle": "Procurement & Inventory",
            "damaged_method": "method1",
        })


async def no_test_credentials_file():
    return None


if os.environ.get("ALLOW_DEMO_SEED", "false").lower() not in ("1", "true", "yes"):
    server.seed_defaults = production_seed_defaults

if os.environ.get("WRITE_TEST_CREDENTIALS", "false").lower() not in ("1", "true", "yes"):
    server.write_test_credentials = no_test_credentials_file

# Install tenant foundation before feature layers. Its startup migration is additive only:
# the existing installation becomes the first tenant while business data remains intact.
tenant_foundation_layer.install(server)
master_auto.install(server)
contact_master_layer.install(server)
master_code_settings_layer.install(server)
master_delete_guard_layer.install(server)
uom_layer.install(server)
tax_layer.install(server)
supplier_po_layer.install(server)
document_defaults_layer.install(server)
document_message_layer.install(server)
print_layout_layer.install(server)
email_outbound_layer.install(server)
po_email_signature_layer.install(server)
# Transaction attachments must point to an existing tenant-owned document and obey size/type limits.
attachment_integrity_guard_layer.install(server)
source_inheritance_layer.install(server)
approval_email_layer.install(server)
transaction_integrity_layer.install(server)
pull_source_eligibility_layer.install(server)
transaction_mutation_layer.install(server)
transaction_mutation_safety_layer.install(server)
# Item/warehouse settings may tune min/max only; physical stock stays ledger-controlled.
item_warehouse_guard_layer.install(server)
# Stock Opname needs line ownership, complete-count, non-negative, and posted-correction guards.
stock_opname_guard_layer.install(server)
# Stock Opname hardening: workflow/approval server-side, Freeze/Live, posting atomik, valuasi & redaksi harga,
# import/export ke dokumen yang sama, cetak. Dipasang sebelum access-control/tenant layer agar ikut dibungkus.
stock_opname_workflow_layer.install(server)
po_buyer_contact_layer.install(server)
loan_return_mutation_layer.install(server)
# Validate return ownership/quantity/borrower stock before legacy return handlers write anything.
loan_return_integrity_guard_layer.install(server)
premium_dashboard_layer.install(server)
activity_log_layer.install(server)
report_trace_detail.install(server)
report_financial_fix.install(server)
lifecycle_tracker.install(server)
company_branding.install(server)
platform_branding.install(server)
# Enforce division visibility after procurement routes have received all approval, integrity,
# source-pull, mutation, and PO-contact wrappers. Excel import is installed afterwards so its
# transaction calls also hit the final division-aware routes.
division_visibility_layer.install(server)
# Koreksi MRO setelah submit (Opsi D): cascade atribut + item/qty ke RO/PO, approval PO direset.
# Route didaftarkan sebelum isolasi tenant agar ikut tenant-scoped.
import mro_correction_layer  # noqa: E402
mro_correction_layer.install(server)
# Reports/control surfaces must follow the same division and warehouse visibility as transactions.
report_control_scope_layer.install(server)
# Direct submit/cancel/approve/reject actions need the same division boundary, and source
# documents may not be cancelled/re-submitted while active downstream transactions exist.
procurement_action_guard_layer.install(server)
# Approval lifecycle state is the final procurement action guard: stale approval tasks cannot
# process cancelled documents, rejected docs must be revised, and resubmission cannot reset an
# approval that is already waiting or completed.
approval_state_guard_layer.install(server)
# Minta Revisi (approver level 1/2) & Tarik Approval (admin/director) untuk PO: status `Revision`,
# catatan revisi, penutupan task terbuka, dan pembukaan ulang rantai approval. Dipasang setelah guard
# approval dan sebelum layer tenant/isolasi agar route ikut tenant-scoped.
import po_revision_layer  # noqa: E402
po_revision_layer.install(server)
# DO is a stock-posting transaction, so validate its complete PO source/supplier/division/
# warehouse/quantity context before any receipt is written, and keep edit/delete equally scoped.
do_receipt_guard_layer.install(server)
# Receipt quality/discrepancy sits outside the PO quantity guard. Damaged quantities are removed
# from usable stock via an offset ledger while shortage/excess remain documented exceptions.
do_receipt_condition_layer.install(server)
# DO/PO receipt control (over receipt, closed PO, source lock) + list traceability — outermost DO wrapper.
import receipt_control_layer  # noqa: E402
receipt_control_layer.install(server)
# DO saldo awal: dokumen DO historis dengan nilai manual (tanpa baris item / tanpa pergerakan stok),
# tetap muncul sebagai pilihan DO pada Invoice Vendor.
import opening_do_layer  # noqa: E402
opening_do_layer.install(server)
# Register opening inventory before the generic Excel routes are installed.
opening_inventory_layer.install(server, excel_import_layer)
# Install last so transaction imports call the final wrapped transaction endpoints.
excel_import_layer.install(server)
# Import Excel di background: progres %, log per baris, log Excel yang bisa diunduh (memakai fungsi impor yang sama).
import_jobs_layer.install(server)

# CP1 — SPK Foundation: Master SPK, budget policy (tenant default + per-SPK), documents,
# effective-policy service and audit. Registered with the business layers (before isolation)
# so its non-global collections (spk, spk_documents, spk_budget_allocations,
# budget_policy_audit_logs) are automatically tenant-scoped by the isolation proxy.
spk_layer.install(server)

# CP3 — Vendor Contract Price: Master Kontrak Harga Vendor (header + item prices + documents +
# price history + effective price resolver). Registered right after SPK so its non-global
# collections (vendor_contracts, vendor_contract_items, vendor_contract_documents,
# vendor_contract_price_history) are automatically tenant-scoped by the isolation proxy.
# NOTE: CP3 does NOT wire the resolver to PO (that is CP4).
vendor_contract_layer.install(server)
# Master Data standard actions: delete protection, bulk preflight, SPK/Kontrak/Stok Min-Max delete.
import master_action_layer  # noqa: E402
master_action_layer.install(server)

# CP4 — SPK Allocation Flow (MRO->RO->PO) + Budget Commitment. Installed AFTER the
# procurement guard/mutation layers (so it wraps their final PO route behavior) and BEFORE
# the tenant/subscription/isolation layers (so those wrap CP4's routes too). Collections
# (procurement_item_spk_allocations, spk_commitment_ledger) are tenant-scoped by the proxy.
spk_allocation_layer.install(server)

# SaaS registration/platform routes are registered before isolation activation. Their startup
# bootstrap runs after the default PT REAL tenant backfill and creates only platform metadata.
saas_platform_layer.install(server)
# Tenant invitation routes are also registered before isolation activation. Authenticated
# creation/list/cancel remain tenant-scoped, while public acceptance resolves its tenant through
# a deliberately narrow raw-database path before the invited user has a session.
tenant_invite_layer.install(server)
# Platform Super Admin gets read-only invitation visibility through a separate endpoint.
tenant_invite_platform_layer.install(server)
# Subscription lifecycle reconciles trial/active/limited/locked dates, creates tenant-scoped
# reminder notifications, and exposes lifecycle status to tenant owners and Platform Admin.
subscription_lifecycle_layer.install(server)
# Platform Admin can adjust trial, paid subscription dates, and limited-access duration.
subscription_admin_layer.install(server)
# CP0 — Platform Admin completion: create tenant + first admin (pending activation), token
# activation flow, resend, suspend/reactivate with history, renewal, profile/limit edits,
# storage usage and platform dashboard KPIs. Installed before isolation so its platform routes
# operate on the global database via saas_platform_layer._global_db.
platform_admin_cp0_layer.install(server)
# Hapus Tenant dua tahap (soft delete -> pulihkan / hapus permanen) untuk Platform Super Admin. Rute platform
# memakai database global (P._global_db), dipasang bersama layer platform lain sebelum isolasi tenant.
import tenant_delete_layer  # noqa: E402
tenant_delete_layer.install(server)

# Harden proxy ownership, cross-source references and attachment storage/download rules before
# isolation middleware/startup activation. Isolation is still installed after all business
# routes so it can patch any cached raw database references.
tenant_security_hardening_layer.install(server)

# Tenant isolation is installed after all business/feature modules are registered. Its startup
# handler runs after the original server startup and additive foundation backfill, then replaces
# raw database references with tenant-aware proxies.
# Tahap 2 — Hak Akses per Modul/Aksi + Cakupan Divisi. Wraps final business routes; must stay before tenant isolation.
# RO Consolidation (multi MRO / multi SPK): validasi sumber & breakdown, sebelum access control
# sehingga tenant -> izin -> divisi tetap dievaluasi lebih dulu.
import ro_consolidation_layer  # noqa: E402
ro_consolidation_layer.install(server)
# PO dari RO terkonsolidasi: 1 PO = 1 Divisi + 1 Supplier, split supplier/PO parsial, atribusi
# sumber RO (MRO/SPK) pada allocation RO->PO + named lock per baris RO. Sebelum access control.
import po_ro_split_layer  # noqa: E402
po_ro_split_layer.install(server)
# Informasi Harga & Supplier saat Tarik RO (read-only, on-demand). Sebelum access control.
import po_price_insight_layer  # noqa: E402
po_price_insight_layer.install(server)
# Source picker: agregasi sumber MI + named lock DO/MI (di dalam access control).
import source_reservation_layer  # noqa: E402
source_reservation_layer.install_guards(server)
import access_control_layer  # noqa: E402
access_control_layer.install(server)
# Pull sumber + current_doc_id (Edit: allocation dokumen ini tidak dihitung dua kali). Setelah access control.
source_reservation_layer.install_pulls(server)
import vendor_invoice_layer  # noqa: E402
vendor_invoice_layer.install(server)

import invoice_transmittal_layer  # noqa: E402
# Transmittal Invoice: serah terima dokumen invoice (aditif; tidak menyentuh nilai/DP/pembayaran/stok).
invoice_transmittal_layer.install(server)
# DP Supplier: setelah Invoice Vendor (membungkus ulang lampiran/audit/PO cancel-edit) dan sebelum isolasi tenant.
import supplier_dp_layer  # noqa: E402
import po_approval2_layer  # noqa: E402
supplier_dp_layer.install(server)
po_approval2_layer.install(server)  # PO Approval Level 2 via Pengajuan Batch
# Reject / Batalkan PO = PO batal final, lalu RO sumber ditutup otomatis (dan MRO bila seluruh RO-nya
# sudah batal) tanpa mengorbankan RO yang masih dipakai PO aktif lain. Dipasang paling luar agar
# berjalan setelah guard divisi/dokumen turunan, penutupan task approval, dan pelepasan komitmen SPK.
import po_cancel_cascade_layer  # noqa: E402
po_cancel_cascade_layer.install(server)
import transaction_input_guard_layer  # noqa: E402
transaction_input_guard_layer.install(server)  # Divisi wajib + Qty transaksi > 0 (create/edit/submit/post)
import supplier_document_layer  # noqa: E402
supplier_document_layer.install(server)  # Dokumen Supplier via attachment engine existing
import supplier_approval_layer  # noqa: E402
supplier_approval_layer.install(server)  # Supplier baru wajib approval atasan sebelum dipakai di PO
import user_profile_layer  # noqa: E402
user_profile_layer.install(server)  # Profil Saya + Ganti Password (rotasi sesi)
import control_center_layer  # noqa: E402
control_center_layer.install(server)  # Dashboard Procurement & Finance v1 (reporting/ reusable)
importlib.import_module("opening_correction_layer").install(server)  # Tetapkan Massal + Revaluasi Saldo Awal / Valuation Replay
tenant_isolation_layer.install(server)

# The subscription gate runs after isolation so it can enforce lifecycle access on every tenant
# API request. Attachment auth compatibility remains outermost so legacy ?auth= links are first
# normalized into Bearer auth before this gate evaluates the tenant.
subscription_access_gate_layer.install(server)

# Compatibility normalization is middleware-only and intentionally installed after isolation and
# the subscription gate so it runs outermost: legacy ?auth= attachment links are converted into
# normal Bearer auth before tenant isolation/security/access middleware resolve identity.
attachment_query_token_compat_layer.install(server)

# Server-side pagination/search/filter/sort untuk list transaksi (setelah semua scope & enrichment).
import txn_list_paging_layer  # noqa: E402
txn_list_paging_layer.install(server)

# Kelompok status daftar transaksi (tab): definisi tunggal untuk filter & hitungan.
import status_groups_layer  # noqa: E402
status_groups_layer.install(server)

# Server-side pagination/search/filter/sort untuk 14 Master Data (setelah tenant, permission & divisi).
import master_list_paging_layer  # noqa: E402
master_list_paging_layer.install(server)

# Master Barang: daftar barang + stok per gudang (server-side, batch query, setelah tenant/izin/divisi).
import master_item_stock_layer  # noqa: E402
master_item_stock_layer.install(server)

# Laporan nilai persediaan (valuation-summary/ledger) dibatasi cakupan divisi/gudang server-side (bentuk respon tetap).
import valuation_report_scope_layer  # noqa: E402
valuation_report_scope_layer.install(server)

# Pusat Laporan (registry + builder bersama + export Excel/PDF server-side; MRO Traceability ber-scope divisi).
import reporting.report_center as report_center  # noqa: E402
report_center.install(server)

# F2 PPN: GET /api/po/tax-options + POST /api/po/tax-preview (engine resmi yang sama dengan simpan; tanpa tulis).
import po_tax_layer  # noqa: E402
po_tax_layer.install(server)

# Redaksi harga server-side pada keluaran audit/feed dashboard (tanpa view_purchase_price). Paling luar route.
import price_redaction_layer  # noqa: E402
price_redaction_layer.install(server)

# Route generik /api/settings/{key} harus selalu berada di urutan terakhir. Layer yang dipasang
# setelah print_layout_layer (mis. email_outbound) menambahkan route spesifik; tanpa pass ini
# route generik akan menelannya dan mengembalikan dokumen mentah (termasuk password lama).
_generic_settings = []
for _route in list(server.app.router.routes):
    if getattr(_route, "path", None) != "/api/settings/{key}":
        continue
    _methods = getattr(_route, "methods", set()) or set()
    if "GET" in _methods or "PUT" in _methods:
        server.app.router.routes.remove(_route)
        _generic_settings.append(_route)
server.app.router.routes.extend(_generic_settings)


# Paling luar: header Server-Timing (jumlah/durasi query DB) untuk audit performa.
if server.DB_BACKEND == "mariadb":
    import mariadb_motor  # noqa: E402
    server.app.add_middleware(mariadb_motor.DbStatsMiddleware)


if __name__ == "__main__":
    uvicorn.run(
        server.app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
