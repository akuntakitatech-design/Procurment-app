"""Penjaga reversal: klaim atomik baris asli agar dua proses tidak memposting reversal ganda.

Latar: `reverse_document_valuation` membaca baris asli lalu memposting kompensasi. Bila dua proses
(mis. dua request edit hampir bersamaan) membaca sebelum salah satunya menandai `reversed`, keduanya
memposting reversal -> stok/ledger dobel. Kasus nyata: MI/2026/11/00041 (2026-11-17 03:33:43, dua
reversal +12 terpaut 99 ms untuk baris asli yang sama).

Klaim dilakukan dengan SATU operasi atomik `find_one_and_update`: hanya satu proses yang berhasil
mengubah `reversing` menjadi True. Klaim basi (proses berhenti di tengah) boleh diambil alih setelah
STALE_SECONDS agar reversal yang gagal di tengah bisa diulang.
"""
from __future__ import annotations

STALE_SECONDS = 300


def claim_filter(entry_id, stale_iso) -> dict:
    """Filter klaim: baris asli, belum reversed, dan belum diklaim (atau klaimnya sudah basi)."""
    return {"id": entry_id, "is_reversal": {"$ne": True}, "reversed": {"$ne": True},
            "$or": [{"reversing": {"$ne": True}}, {"reversing_at": {"$lt": stale_iso}}]}


async def claim_original(coll, entry_id, now_iso: str, stale_iso: str):
    """Klaim atomik satu baris asli.

    Return dokumen (kondisi sebelum update) bila klaim berhasil, None bila sudah diklaim proses lain,
    sudah dibatalkan, atau bukan baris asli.
    """
    return await coll.find_one_and_update(claim_filter(entry_id, stale_iso),
                                          {"$set": {"reversing": True, "reversing_at": now_iso}},
                                          {"_id": 0})
