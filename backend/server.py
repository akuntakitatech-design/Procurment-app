from fastapi import FastAPI, APIRouter, Request, Response, HTTPException, Depends, UploadFile, File, Form, BackgroundTasks, Query
from dotenv import load_dotenv
from pathlib import Path
load_dotenv(Path(__file__).parent / '.env')

from starlette.middleware.cors import CORSMiddleware
import os, uuid, logging, asyncio, re
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from pydantic import BaseModel

import auth as A
import storage as S
from posting_date import is_backdated, wib_date
from reversal_guard import STALE_SECONDS, claim_original

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("procureflow")

# ---------------------------------------------------------------------------
# Database: MariaDB melalui lapisan kompatibel-Motor (lihat mariadb_motor.py).
# Env DATABASE_URL=mysql://user:pass@host:3306/db . Untuk kompatibilitas mundur,
# jika DATABASE_URL kosong dan MONGO_URL terisi, MongoDB tetap bisa dipakai
# (berguna untuk pembandingan/validasi migrasi).
# ---------------------------------------------------------------------------
if os.environ.get("DATABASE_URL", "").strip():
    import mariadb_motor
    client = mariadb_motor.MariaClient(os.environ["DATABASE_URL"],
                                       auto_schema=os.environ.get("DB_AUTO_SCHEMA", "true").lower() not in ("0", "false", "no"),
                                       pool_size=int(os.environ.get("DATABASE_POOL_SIZE", "10")))
    db = client[os.environ.get("DB_NAME", "default")]
    DB_BACKEND = "mariadb"
else:
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    DB_BACKEND = "mongodb"

app = FastAPI(title="ProcureFlow API")
api = APIRouter(prefix="/api")

# ---------------- helpers ----------------
def now_iso():
    return datetime.now(timezone.utc).isoformat()

def gid():
    return str(uuid.uuid4())

def clean(doc):
    if doc:
        doc.pop("_id", None)
    return doc

ACCESS_HOOK = None  # set by access_control_layer: effective permission + division scope + route check
PERM_CHECK = None

async def current_user(request: Request):
    user = await A.get_current_user(request, db)
    if ACCESS_HOOK:
        await ACCESS_HOOK(request, user)
    return user

def is_global(user):
    if "_div_all" in user:
        return bool(user["_div_all"])
    return user.get("role") in ("admin", "director", "purchasing") or user.get("scope") == "global" or "view_all_division" in user.get("permissions", [])

def has_perm(user, perm):
    if user.get("role") == "admin":
        return True
    if PERM_CHECK and "effective_permissions" in user:
        return PERM_CHECK(user, perm)
    return perm in user.get("permissions", [])

PERM_LABELS_ID = {"view": "melihat data", "create": "menambah data", "edit": "mengubah data", "delete": "menghapus data",
                  "submit": "mengajukan dokumen", "approve": "menyetujui dokumen", "reject": "menolak dokumen",
                  "cancel": "membatalkan dokumen", "close": "menutup dokumen", "print": "mencetak dokumen", "export": "mengekspor data"}

def require(user, perm):
    if not has_perm(user, perm):
        raise HTTPException(status_code=403, detail=f"Anda tidak memiliki izin untuk {PERM_LABELS_ID.get(perm, perm)}")

async def audit(user, action, entity, entity_id, doc_no=None, before=None, after=None, reason=None):
    await db.audit_logs.insert_one({
        "id": gid(), "user": user.get("email"), "user_name": user.get("name"),
        "action": action, "entity": entity, "entity_id": entity_id, "doc_no": doc_no,
        "before": before, "after": after, "reason": reason, "at": now_iso(),
    })

async def notify(title, message, category, scope_division=None):
    await db.notifications.insert_one({
        "id": gid(), "title": title, "message": message, "category": category,
        "division": scope_division, "read": False, "at": now_iso(),
    })

async def next_number(doc_type, project_id=None):
    ym = datetime.now(timezone.utc)
    key = f"{doc_type}-{ym.year}-{ym.month:02d}"
    cfg = await db.settings.find_one({"id": "numbering"}) or {}
    fmt = (cfg.get("formats", {}) or {}).get(doc_type, f"{doc_type}/{{year}}/{{month}}/{{seq}}")
    res = await db.counters.find_one_and_update(
        {"id": key}, {"$inc": {"seq": 1}}, upsert=True, return_document=True)
    seq = res["seq"] if res else 1
    code = ""
    if "{project}" in fmt and project_id:  # kode project hanya diambil bila format memintanya
        code = project_number_code(await db.projects.find_one({"id": project_id}, {"_id": 0, "code": 1, "name": 1}))
    return fill_number_format(fmt, doc_type=doc_type, ym=ym, seq=seq, project_code=code)


ROMAN_MONTHS = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII")

NUMBERING_VERSION = 2
PO_FORMAT_V2 = "PO/{project}/{seq:3}/{roman_month}/{year}"


def numbering_upgrade(num):
    """Field `$set` untuk migrasi format penomoran ke versi terbaru (None bila sudah versi terbaru).

    v2: nomor PO memuat kode project + bulan Romawi. Format PO yang sudah dikustom pengguna tidak ditimpa.
    """
    num = num or {}
    try:
        version = int(num.get("numbering_version") or 1)
    except (TypeError, ValueError):
        version = 1
    if version >= NUMBERING_VERSION:
        return None
    formats = dict(num.get("formats") or {})
    if formats.get("PO") in (None, "", "PO/{year}/{month}/{seq}"):
        formats["PO"] = PO_FORMAT_V2
    return {"formats": formats, "numbering_version": NUMBERING_VERSION}


def project_number_code(project):
    """Kode project untuk nomor dokumen: pakai `code` (fallback `name`), huruf besar, selain A-Z/0-9 -> '-'.

    Contoh: 'WUR MD' atau 'wur-md' -> 'WUR-MD'. Kosong bila project tidak punya kode/nama.
    """
    raw = str((project or {}).get("code") or (project or {}).get("name") or "").strip().upper()
    return re.sub(r"[^A-Z0-9]+", "-", raw).strip("-")[:24]


def fill_number_format(fmt, *, doc_type, ym, seq, project_code=""):
    """Isi placeholder nomor dokumen: {year} {month} {roman_month} {seq} {seq:N} {project} {type}.

    `{seq}` tetap 5 digit (perilaku lama); `{seq:N}` = minimal N digit (mis. `{seq:3}` -> 193/007).
    Bila dokumen tidak punya project, segmen `{project}` dihapus tanpa menyisakan '//'.
    """
    out = fmt
    if project_code:
        out = out.replace("{project}", project_code)
    else:
        out = out.replace("/{project}", "").replace("{project}/", "").replace("{project}", "")
    out = out.replace("{roman_month}", ROMAN_MONTHS[ym.month - 1])
    out = re.sub(r"\{seq(?::(\d+))?\}", lambda m: f"{seq:0{int(m.group(1) or 5)}d}", out)
    return (out.replace("{year}", str(ym.year)).replace("{month}", f"{ym.month:02d}")
            .replace("{type}", doc_type))

# ---- allocation helpers ----
async def alloc_out(source_line_id, target_type):
    cur = db.allocations.aggregate([
        {"$match": {"source_line_id": source_line_id, "target_type": target_type}},
        {"$group": {"_id": None, "q": {"$sum": "$qty"}}}])
    r = await cur.to_list(1)
    return r[0]["q"] if r else 0

async def alloc_in(target_line_id, source_type):
    cur = db.allocations.aggregate([
        {"$match": {"target_line_id": target_line_id, "source_type": source_type}},
        {"$group": {"_id": None, "q": {"$sum": "$qty"}}}])
    r = await cur.to_list(1)
    return r[0]["q"] if r else 0

async def create_alloc(source_type, source_line_id, source_doc_id, target_type, target_line_id, target_doc_id, qty, item_id):
    await db.allocations.insert_one({
        "id": gid(), "source_type": source_type, "source_line_id": source_line_id,
        "source_doc_id": source_doc_id, "target_type": target_type,
        "target_line_id": target_line_id, "target_doc_id": target_doc_id,
        "qty": qty, "item_id": item_id, "at": now_iso()})

# ---- stock ledger ----
async def stock_balance(item_id, warehouse_id):
    iw = await db.item_warehouse.find_one({"item_id": item_id, "warehouse_id": warehouse_id})
    return (iw or {}).get("current_stock", 0)

from decimal import Decimal as _Dec, ROUND_HALF_UP as _RHU
_VQ4 = _Dec("0.0001"); _VQ6 = _Dec("0.000001")
def _vd(x):
    try: return _Dec(str(x if x is not None else 0))
    except Exception: return _Dec(0)


class StockError(HTTPException):
    """400-level stock/valuation validation error (negative stock, missing cost, backdate...)."""
    def __init__(self, detail): super().__init__(status_code=400, detail=detail)


def _is_dup_key(exc) -> bool:
    """True if the exception is a MySQL/MariaDB duplicate-key error (errno 1062)."""
    args = getattr(exc, "args", ())
    if args and args[0] == 1062:
        return True
    return "1062" in str(exc) or "Duplicate entry" in str(exc)


def _is_retryable_db(exc) -> bool:
    """Transient DB errors that warrant a pool-posting retry: duplicate key (1062),
    deadlock (1213), lock-wait timeout (1205). These can arise from concurrent first-create
    gap locks or row-lock contention on the same inventory pool."""
    args = getattr(exc, "args", ())
    if args and args[0] in (1062, 1213, 1205):
        return True
    s = str(exc)
    return any(code in s for code in ("1062", "1213", "1205", "Deadlock", "Lock wait timeout", "Duplicate entry"))


async def _latest_active_movement(item_id, warehouse_id, doc_id=None):
    """Pergerakan stok aktif terakhir (bukan reversal, belum dibalik) pada satu pool, atau None.

    - Entri reversal tidak dihitung: entri kompensasi bertanggal "sekarang" dan akan
      memblokir posting ulang dokumen yang sedang diedit.
    - Entri yang SUDAH dibalik (`reversal_of`) juga tidak dihitung: dokumennya bisa sudah dihapus
      atau diedit, sehingga pergerakannya tidak lagi berlaku. Tanpa ini, pergerakan "hantu"
      bertanggal terbaru tetap memblokir posting mundur (mis. DO yang sudah dihapus).
    - Entri milik dokumen itu sendiri tidak dihitung, sehingga edit/posting ulang dokumen
      bertanggal lampau tidak memblokir dirinya sendiri.
    """
    query = {"item_id": item_id, "warehouse_id": warehouse_id, "is_reversal": {"$ne": True}}
    if doc_id:
        query["doc_id"] = {"$ne": doc_id}
    page = 200
    skip = 0
    while True:
        rows = await db.valuation_ledger.find(query, {"_id": 0}).sort("txn_at", -1).skip(skip).limit(page).to_list(page)
        if not rows:
            return None
        ids = [r.get("id") for r in rows if r.get("id")]
        reversed_ids = set()
        if ids:
            marks = await db.valuation_ledger.find(
                {"is_reversal": True, "reversal_of": {"$in": ids}},
                {"_id": 0, "reversal_of": 1}).to_list(len(ids))
            reversed_ids = {m.get("reversal_of") for m in marks if m.get("reversal_of")}
        active = [r for r in rows if r.get("id") not in reversed_ids]
        if active:
            return active[0]
        if len(rows) < page:  # sudah habis dan seluruhnya telah dibalik
            return None
        skip += len(rows)


async def stock_available_at(item_id, warehouse_id, txn_at=None, doc_id=None, credit=0.0, anchor=None):
    """Qty maksimum yang boleh KELUAR dari pool bila diposting pada tanggal bisnis `txn_at`.

    Posting mundur mengurangi saldo di SELURUH rentang sesudah tanggalnya, bukan hanya di tanggal
    itu. Karena itu yang dibandingkan adalah saldo TERENDAH sejak tanggal tersebut sampai sekarang:
    contoh 01/11 IN 100, 05/11 OUT 100, 10/11 IN 50 -> pada 02/11 saldo 100 tetapi backdate 40
    tetap membuat 05/11 menjadi -40, sehingga qty 40 ditolak.

    - Tanggal hari ini / setelah pergerakan terakhir -> saldo pool sekarang (+ `credit`).
    - `credit` = qty yang akan kembali bila dokumen ini dibalik (edit dokumen).
    - `anchor` = saldo acuan bila pemanggil sudah membaca pool (dipakai engine agar sejalan
      dengan versi `_ver` yang sedang di-CAS).
    - Kurva qty dibaca dari `stock_ledger` (satu-satunya ledger yang memuat SEMUA mutasi,
      termasuk Import Saldo Awal), sehingga jumlahnya konsisten dengan `current_stock`.
    """
    base = float(anchor if anchor is not None else await stock_balance(item_id, warehouse_id) or 0) \
        + float(credit or 0.0)
    latest = await _latest_active_movement(item_id, warehouse_id, doc_id=doc_id)
    if latest is None:
        return base
    if not is_backdated(txn_at, latest.get("txn_at") or latest.get("at")):
        return base
    d0 = wib_date(txn_at)
    query = {"item_id": item_id, "warehouse_id": warehouse_id,
             "is_reversal": {"$ne": True}, "reversed": {"$ne": True}}
    if doc_id:
        query["doc_id"] = {"$ne": doc_id}
    rows = await db.stock_ledger.find(
        query, {"_id": 0, "qty_in": 1, "qty_out": 1, "txn_at": 1, "at": 1}).to_list(500000)
    future = []
    for r in rows:
        day = wib_date(r.get("txn_at") or r.get("at"))
        if day > d0:
            future.append((day, str(r.get("at") or ""),
                           float(r.get("qty_in") or 0) - float(r.get("qty_out") or 0)))
    future.sort(key=lambda x: (x[0], x[1]))
    available = base - sum(delta for _d, _a, delta in future)
    lowest = available
    for _d, _a, delta in future:
        available += delta
        if available < lowest:
            lowest = available
    return lowest


def _backdate_msg(txn_at, available, qty_out):
    return (f"Stok per {wib_date(txn_at)} tidak cukup untuk posting mundur: tersedia "
            f"{round(float(available), 6):g} setelah memperhitungkan mutasi sesudah tanggal itu "
            f"(diminta {round(float(qty_out), 6):g}).")


async def assert_posting_window(item_id, warehouse_id, txn_at=None, doc_id=None, qty_out=0):
    """Guard posting mundur (backdate): DIIZINKAN selama stok mencukupi.

    Sebelumnya setiap posting bertanggal lebih awal dari pergerakan terakhir selalu ditolak.
    Sekarang yang diperiksa adalah ketersediaan stok pada rentang tanggal tersebut
    (lihat `stock_available_at`), karena itu satu-satunya batas fisik yang nyata.

    - Transaksi MASUK (`qty_out` = 0) tidak pernah membuat saldo historis negatif -> selalu lolos,
      tetapi tetap tercatat sebagai `backdated` pada ledger untuk jejak audit.
    - Perbandingan memakai tanggal kalender WIB (lihat posting_date).
    - Entri reversal / entri yang sudah dibalik / entri dokumen itu sendiri tidak dihitung.
    """
    latest = await _latest_active_movement(item_id, warehouse_id, doc_id=doc_id)
    if latest is None:
        return
    if not is_backdated(txn_at, latest.get("txn_at") or latest.get("at")):
        return
    qty_out = float(qty_out or 0)
    if qty_out <= 0:
        return
    available = await stock_available_at(item_id, warehouse_id, txn_at, doc_id=doc_id)
    if qty_out > available + 1e-6:
        raise StockError(_backdate_msg(txn_at, available, qty_out))


async def post_movement(doc_type, doc_no, doc_id, item_id, warehouse_id, qty_in, qty_out,
                        project_id=None, unit_id=None, division_id=None, user=None,
                        unit_cost_in=None, value_in=None, line_id=None, uom=None, conversion_factor=1,
                        cost_snapshot=None, txn_at=None, source_key=None, reversal_value=None,
                        is_reversal=False, reversal_of=None, allow_negative=False,
                        require_cost=False, backdate_guard=True, base_uom=None):
    """Single central stock + MOVING WEIGHTED AVERAGE valuation engine. Returns a result dict.

    Pool key: tenant(auto) + item + warehouse + base UOM. Qty here is ALWAYS base UOM.
    Guarantees (accounting-safe):
      - Atomic per-pool update via optimistic version (`_ver`) compare-and-set over
        find_one_and_update (SELECT ... FOR UPDATE row lock) with bounded retry.
      - No negative physical stock (OUT blocked when insufficient unless allow_negative).
      - Idempotent per `source_key` (duplicate retry/double-click posts once).
      - Immutable zero-balance policy (empty pool => 0 value, no residual).
      - IN cost resolution priority: reversal_value > cost_snapshot > value_in > unit_cost_in.
        When require_cost and no cost source is given, posting is HARD-BLOCKED (no silent estimate).
      - OUT valued at the average cost snapshot immediately before posting
        (reversal_value overrides to reverse an IN at its original carrying value).
      - Backdate (posting mundur) DIIZINKAN selama stok pada rentang tanggal itu mencukupi
        (dibandingkan per tanggal kalender WIB; entri ditandai `backdated` untuk audit).
    """
    qty_in = float(qty_in or 0); qty_out = float(qty_out or 0)
    txn_at = txn_at or now_iso()
    uemail = (user or {}).get("email") if user else None

    # ---------- idempotency ----------
    if source_key:
        prev = await db.valuation_ledger.find_one({"source_key": source_key}, {"_id": 0})
        if prev:
            return {"idempotent": True, "running": None,
                    "value_in": prev.get("value_in"), "value_out": prev.get("value_out"),
                    "unit_cost": prev.get("unit_cost"), "qty_after": prev.get("qty_after"),
                    "value_after": prev.get("value_after"), "avg_after": prev.get("avg_after"),
                    "source_key": source_key, "estimated": prev.get("valuation_estimated")}

    # ---------- backdate guard ----------
    # Posting mundur boleh selama stok pada rentang tanggal itu mencukupi (bukan diblokir begitu saja).
    # Pemeriksaan qty-nya dilakukan di dalam retry-loop memakai saldo pool yang terbaru.
    backdated = False
    if backdate_guard and not is_reversal:
        latest = await _latest_active_movement(item_id, warehouse_id, doc_id=doc_id)
        backdated = bool(latest) and is_backdated(txn_at, latest.get("txn_at") or latest.get("at"))

    # ---------- atomic pool update (optimistic version CAS) ----------
    new_qty = new_val_r = new_avg_r = None; v_in = _Dec(0); v_out = _Dec(0)
    unit_cost = None; estimated = False; running = None
    old_qty_f = old_val_f = old_avg_f = 0.0
    for _attempt in range(16):
        iw = await db.item_warehouse.find_one({"item_id": item_id, "warehouse_id": warehouse_id}) or {}
        ver = int(iw.get("_ver") or 0)
        bal = _vd(iw.get("current_stock", 0))
        old_val = _vd(iw.get("total_value", 0)); old_avg = _vd(iw.get("avg_cost", 0))
        if bal <= 0:
            old_val = _Dec(0)  # zero-balance policy: no residual value when empty
        old_qty_f = float(bal); old_val_f = float(old_val.quantize(_VQ4, rounding=_RHU))
        old_avg_f = float(old_avg.quantize(_VQ6, rounding=_RHU))
        estimated = False; v_in = _Dec(0); v_out = _Dec(0); unit_cost = None
        if qty_in and qty_in > 0:
            qin = _vd(qty_in)
            if reversal_value is not None:
                v_in = _vd(reversal_value); unit_cost = (v_in / qin) if qin > 0 else _Dec(0)
            elif cost_snapshot is not None:
                unit_cost = _vd(cost_snapshot); v_in = qin * unit_cost
            elif value_in is not None:
                v_in = _vd(value_in); unit_cost = (v_in / qin) if qin > 0 else _Dec(0)
            elif unit_cost_in is not None:
                unit_cost = _vd(unit_cost_in); v_in = qin * unit_cost
            else:
                if require_cost:
                    raise StockError(
                        f"Nilai perolehan (cost) wajib untuk transaksi masuk ({doc_type}). "
                        f"Posting tanpa dasar biaya tidak diizinkan.")
                unit_cost = old_avg; v_in = qin * old_avg; estimated = True
            new_qty = bal + qin; new_val = old_val + v_in
        else:
            qout = _vd(qty_out)
            if backdated:
                # Diulang dengan saldo pool yang baru dibaca: posting bersamaan bisa mengubah
                # saldo terendah pada rentang tanggal backdate tanpa mengubah saldo hari ini.
                avail_at = await stock_available_at(item_id, warehouse_id, txn_at, doc_id=doc_id,
                                                    anchor=float(bal))
                if float(qout) > avail_at + 1e-6:
                    raise StockError(_backdate_msg(txn_at, avail_at, qout))
            if not allow_negative and qout > bal + _vd("0.000001"):
                raise StockError(
                    f"Stok tidak cukup untuk {doc_type} (tersedia {float(bal)}, diminta {float(qout)}).")
            if reversal_value is not None:
                v_out = _vd(reversal_value); unit_cost = (v_out / qout) if qout > 0 else _Dec(0)
            else:
                avg_before = old_avg if bal > 0 else _Dec(0)
                unit_cost = avg_before; v_out = qout * avg_before
            new_qty = bal - qout; new_val = old_val - v_out
            if new_qty <= 0:
                new_qty = _Dec(0); new_val = _Dec(0)  # clean zero balance, no residual
        new_avg = (new_val / new_qty) if new_qty > 0 else _Dec(0)
        new_val_r = new_val.quantize(_VQ4, rounding=_RHU)
        new_avg_r = new_avg.quantize(_VQ6, rounding=_RHU)
        running = float(bal + _vd(qty_in) - _vd(qty_out))
        set_fields = {"item_id": item_id, "warehouse_id": warehouse_id,
                      "current_stock": running, "avg_cost": float(new_avg_r),
                      "total_value": float(new_val_r), "_ver": ver + 1}
        if base_uom is not None and not iw.get("base_uom"):
            set_fields["base_uom"] = base_uom
        try:
            if iw:
                cas = {"item_id": item_id, "warehouse_id": warehouse_id}
                if ver == 0:
                    cas["$or"] = [{"_ver": 0}, {"_ver": {"$exists": False}}, {"_ver": None}]
                else:
                    cas["_ver"] = ver
                updated = await db.item_warehouse.find_one_and_update(cas, {"$set": set_fields}, return_document=True)
                if updated is None:
                    continue  # version contention -> re-read and retry
                break
            else:
                # First-ever creation of this pool. Deterministic id => deterministic primary key
                # ({tenant}:iw::item::wh) AND a DB UNIQUE index guarantee exactly one logical pool.
                # A concurrent creator collides on the key; we catch the transient error and retry
                # as CAS (re-read the now-canonical pool) rather than creating a second logical row.
                created = await db.item_warehouse.find_one_and_update(
                    {"item_id": item_id, "warehouse_id": warehouse_id},
                    {"$setOnInsert": {"id": f"iw::{item_id}::{warehouse_id}", **set_fields}},
                    upsert=True, return_document=True)
                if created and int(created.get("_ver") or 0) == ver + 1 and abs(float(created.get("current_stock") or 0) - running) < 1e-6:
                    break  # we created the pool
                continue  # pool already existed (created concurrently) -> retry as CAS
        except Exception as exc:  # noqa: BLE001
            if _is_retryable_db(exc):
                await asyncio.sleep(0.01 * (_attempt + 1))  # brief backoff, then re-read + retry
                continue
            raise
    else:
        raise HTTPException(409, "Konflik pembaruan stok (terlalu banyak transaksi bersamaan pada item/gudang yang sama). Silakan coba lagi.")

    # ---------- append-only ledgers (post-commit of pool state) ----------
    sl_id = gid(); vl_id = gid()
    await db.stock_ledger.insert_one({
        "id": sl_id, "doc_type": doc_type, "doc_no": doc_no, "doc_id": doc_id,
        "item_id": item_id, "warehouse_id": warehouse_id, "qty_in": qty_in, "qty_out": qty_out,
        "running_balance": running, "project_id": project_id, "unit_id": unit_id,
        "division_id": division_id, "user": uemail, "line_id": line_id,
        "is_reversal": is_reversal, "reversal_of_ledger_id": reversal_of,
        "backdated": backdated,
        "source_key": source_key, "txn_at": txn_at, "at": now_iso()})
    await db.valuation_ledger.insert_one({
        "id": vl_id, "doc_type": doc_type, "doc_no": doc_no, "doc_id": doc_id, "line_id": line_id,
        "item_id": item_id, "warehouse_id": warehouse_id, "base_uom": base_uom,
        "uom": uom, "conversion_factor": conversion_factor,
        "qty_in": qty_in, "qty_out": qty_out,
        "unit_cost": float(unit_cost) if unit_cost is not None else None,
        "value_in": float(v_in.quantize(_VQ4, rounding=_RHU)),
        "value_out": float(v_out.quantize(_VQ4, rounding=_RHU)),
        "qty_before": old_qty_f, "value_before": old_val_f, "avg_before": old_avg_f,
        "qty_after": float(new_qty), "value_after": float(new_val_r), "avg_after": float(new_avg_r),
        "valuation_method": "moving_weighted_average", "valuation_estimated": estimated,
        "is_reversal": is_reversal, "reversal_of": reversal_of, "backdated": backdated,
        "source_key": source_key,
        "project_id": project_id, "unit_id": unit_id,
        "user": uemail, "txn_at": txn_at, "at": now_iso()})
    return {"idempotent": False, "running": running,
            "value_in": float(v_in.quantize(_VQ4, rounding=_RHU)),
            "value_out": float(v_out.quantize(_VQ4, rounding=_RHU)),
            "unit_cost": float(unit_cost) if unit_cost is not None else None,
            "qty_after": float(new_qty), "value_after": float(new_val_r), "avg_after": float(new_avg_r),
            "estimated": estimated, "source_key": source_key,
            "valuation_ledger_id": vl_id, "stock_ledger_id": sl_id}


async def post_ledger(doc_type, doc_no, doc_id, item_id, warehouse_id, qty_in, qty_out,
                      project_id=None, unit_id=None, division_id=None, user=None,
                      unit_cost_in=None, value_in=None, line_id=None, uom=None, conversion_factor=1,
                      cost_snapshot=None, **kwargs):
    """Backward-compatible wrapper over post_movement; returns the running balance."""
    res = await post_movement(doc_type, doc_no, doc_id, item_id, warehouse_id, qty_in, qty_out,
                              project_id=project_id, unit_id=unit_id, division_id=division_id, user=user,
                              unit_cost_in=unit_cost_in, value_in=value_in, line_id=line_id, uom=uom,
                              conversion_factor=conversion_factor, cost_snapshot=cost_snapshot, **kwargs)
    return res.get("running")


async def reverse_document_valuation(doc_id, user=None, reason="reversal", block_negative=True,
                                     doc_types=None):
    """Central, idempotent reversal: for every original (non-reversal, un-reversed) valuation
    ledger entry of `doc_id`, post a COMPENSATING movement through post_movement using the
    ORIGINAL cost snapshot (value_in/value_out), then mark the original reversed.

    - Reversing an IN  -> OUT at original value_in (reversal_value).
    - Reversing an OUT -> IN  at original value_out (reversal_value).
    - block_negative: if reversing an IN would drive stock negative (goods already consumed),
      the whole reversal is rejected (no forced negative inventory).
    Returns {"reversed": n, "already": bool, "entries": [...]}.
    """
    q = {"doc_id": doc_id, "is_reversal": {"$ne": True}, "reversed": {"$ne": True}}
    if doc_types:
        q["doc_type"] = {"$in": list(doc_types)}
    originals = await db.valuation_ledger.find(q, {"_id": 0}).sort("at", 1).to_list(10000)
    if not originals:
        return {"reversed": 0, "already": True, "entries": []}
    # Pre-flight: block if any IN-reversal would create negative stock. Disimulasikan dalam urutan
    # eksekusi yang sama (LIFO) agar OUT turunan dokumen ini (mis. DO Damaged Hold) dikembalikan dulu.
    if block_negative:
        proj = {}
        for e in reversed(originals):
            key = (e.get("item_id"), e.get("warehouse_id"))
            if key not in proj:
                proj[key] = float(await stock_balance(*key) or 0)
            proj[key] += float(e.get("qty_out") or 0) - float(e.get("qty_in") or 0)
            if proj[key] < -1e-6:
                raise StockError(
                    "Pembatalan tidak dapat dilakukan karena akan membuat stok negatif "
                    "(sebagian barang sudah terpakai/keluar). Batalkan dulu transaksi turunannya.")
    done = []
    skipped = 0
    stamp = now_iso()
    stale = (datetime.now(timezone.utc) - timedelta(seconds=STALE_SECONDS)).isoformat()
    for e in reversed(originals):  # LIFO to keep moving-average math sane
        # Klaim atomik baris asli SEBELUM posting. Dua proses yang membaca `originals` bersamaan
        # hanya boleh memposting reversal untuk baris yang sama satu kali (kasus MI 00041: reversal
        # ganda terpaut 99 ms). Klaim basi (proses berhenti di tengah) boleh diambil alih.
        if not await claim_original(db.valuation_ledger, e.get("id"), stamp, stale):
            skipped += 1
            continue
        qin = float(e.get("qty_in") or 0); qout = float(e.get("qty_out") or 0)
        skey = f"rev::{e.get('id')}"
        try:
            if qin > 0:  # original IN -> compensate with OUT at original carrying value
                res = await post_movement(
                    f"Reversal {e.get('doc_type') or ''}".strip(), e.get("doc_no"), doc_id,
                    e.get("item_id"), e.get("warehouse_id"), 0, qin, user=user,
                    reversal_value=float(e.get("value_in") or 0), line_id=e.get("line_id"),
                    is_reversal=True, reversal_of=e.get("id"), source_key=skey,
                    allow_negative=not block_negative, backdate_guard=False)
            else:  # original OUT -> compensate with IN at original snapshot value
                res = await post_movement(
                    f"Reversal {e.get('doc_type') or ''}".strip(), e.get("doc_no"), doc_id,
                    e.get("item_id"), e.get("warehouse_id"), qout, 0, user=user,
                    reversal_value=float(e.get("value_out") or 0), line_id=e.get("line_id"),
                    is_reversal=True, reversal_of=e.get("id"), source_key=skey, backdate_guard=False)
        except Exception:  # noqa: BLE001
            # Lepaskan klaim agar percobaan berikutnya tidak menunggu STALE_SECONDS.
            try:
                await db.valuation_ledger.update_one({"id": e.get("id")}, {"$set": {"reversing": False}})
            except Exception:  # noqa: BLE001
                pass
            raise
        await db.valuation_ledger.update_one({"id": e.get("id")},
            {"$set": {"reversed": True, "reversed_at": now_iso(), "reversal_reason": reason,
                      "reversing": False}})
        await db.stock_ledger.update_many({"doc_id": doc_id, "item_id": e.get("item_id"),
            "warehouse_id": e.get("warehouse_id"), "is_reversal": {"$ne": True}, "reversed": {"$ne": True}},
            {"$set": {"reversed": True, "reversed_at": now_iso()}})
        done.append({"original": e.get("id"), "result": res})
    return {"reversed": len(done), "already": not done, "skipped": skipped, "entries": done}

# =================================================================
# AUTH
# =================================================================
class RegisterIn(BaseModel):
    email: str
    password: str
    name: str

class LoginIn(BaseModel):
    email: str
    password: str

@api.post("/auth/register")
async def register(body: RegisterIn, request: Request, response: Response):
    email = body.email.lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Email sudah terdaftar")
    uid = gid()
    doc = {"id": uid, "email": email, "password_hash": A.hash_password(body.password),
           "name": body.name, "role": "warehouse", "divisions": [], "warehouses": [],
           "permissions": ["view", "create"], "scope": "limited", "is_active": True,
           "token_version": 0, "signature_url": None, "created_at": now_iso()}
    await db.users.insert_one(doc)
    A.set_auth_cookies(response, A.create_access_token(uid, email, 0), A.create_refresh_token(uid, 0), request)
    clean(doc); doc.pop("password_hash", None)
    doc["token"] = A.create_access_token(uid, email, 0)
    return doc

@api.post("/auth/login")
async def login(body: LoginIn, request: Request, response: Response):
    email = body.email.lower().strip()
    ip = request.client.host if request.client else "?"
    ident = f"{ip}:{email}"
    la = await db.login_attempts.find_one({"identifier": ident})
    if la and la.get("count", 0) >= 5:
        last = datetime.fromisoformat(la["last"])
        if (datetime.now(timezone.utc) - last).total_seconds() < 900:
            raise HTTPException(status_code=429, detail="Terlalu banyak percobaan. Coba lagi 15 menit.")
    user = await db.users.find_one({"email": email})
    if not user or not A.verify_password(body.password, user.get("password_hash", "")):
        await db.login_attempts.update_one({"identifier": ident},
            {"$set": {"identifier": ident, "email": email, "last": now_iso()}, "$inc": {"count": 1}}, upsert=True)
        raise HTTPException(status_code=401, detail="Email atau password salah")
    if not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Akun nonaktif")
    await db.login_attempts.delete_many({"identifier": ident})
    # Satu sesi aktif per user: setiap login baru menaikkan token_version (atomik) sehingga token sesi
    # sebelumnya (perangkat lain) otomatis ditolak pada request berikutnya. User lama tanpa field -> default 0.
    import tenant_isolation_layer as _TI  # login belum punya konteks tenant -> pakai tenant milik user
    _tk = _TI._current_tenant.set(user.get("tenant_id") or _TI.T.DEFAULT_TENANT_ID)
    _ck = _TI._current_company.set(user.get("company_id") or _TI.T.DEFAULT_COMPANY_ID)
    try:
        upd = await db.users.find_one_and_update({"id": user["id"]}, {"$inc": {"token_version": 1}}, return_document=True)
    finally:
        _TI._current_company.reset(_ck)
        _TI._current_tenant.reset(_tk)
    tv = int(upd.get("token_version") or 0) if upd else int(user.get("token_version", 0) or 0)
    user["token_version"] = tv
    A.set_auth_cookies(response, A.create_access_token(user["id"], email, tv), A.create_refresh_token(user["id"], tv), request)
    clean(user); user.pop("password_hash", None)
    user["token"] = A.create_access_token(user["id"], email, tv)
    return user

@api.post("/auth/logout")
async def logout(request: Request, response: Response):
    # Logout meng-invalidasi sesi aktif (token_version +1) HANYA bila token yang dipakai adalah sesi aktif;
    # token sesi lama (sudah digantikan login lain) tidak boleh mematikan sesi perangkat yang baru.
    try:
        cur = await A.get_current_user(request, db)
        await db.users.update_one({"id": cur["id"], "token_version": cur.get("token_version", 0)}, {"$inc": {"token_version": 1}})
    except HTTPException:
        pass
    A.clear_auth_cookies(response, request)
    return {"ok": True}

@api.get("/auth/me")
async def me(user=Depends(current_user)):
    return user

@api.post("/auth/refresh")
async def refresh(request: Request, response: Response):
    import jwt as _jwt
    token = request.cookies.get("refresh_token")
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token")
    try:
        payload = _jwt.decode(token, A.get_jwt_secret(), algorithms=[A.JWT_ALGORITHM])
        if payload.get("type") != "refresh":
            raise HTTPException(status_code=401, detail="Invalid token")
        u = await db.users.find_one({"id": payload["sub"]})
        if not u:
            raise HTTPException(status_code=401, detail="Session expired")
        if payload.get("ver", 0) != u.get("token_version", 0):
            raise HTTPException(status_code=401, detail=A.SESSION_REPLACED_MSG)
        A.set_auth_cookies(response, A.create_access_token(u["id"], u["email"], u.get("token_version", 0)),
                           A.create_refresh_token(u["id"], u.get("token_version", 0)), request)
        return {"ok": True, "token": A.create_access_token(u["id"], u["email"], u.get("token_version", 0))}
    except _jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")

# =================================================================
# USERS & ACCESS
# =================================================================
ALL_PERMISSIONS = ["view","create","edit","delete","submit","approve","reject","cancel","close",
                   "print","export","upload_attachment","view_all_division","view_all_warehouse",
                   "view_purchase_price","edit_purchase_price","override_qty","direct_mi",
                   "stock_adjustment","post_stock_opname"]

ROLE_DEFAULTS = {
    "admin": ALL_PERMISSIONS,
    "director": ALL_PERMISSIONS,
    "manager": ["view","create","edit","submit","approve","reject","cancel","close","print","export","view_all_division","view_all_warehouse","view_purchase_price"],
    "purchasing": ["view","create","edit","submit","cancel","print","export","upload_attachment","view_all_division","view_all_warehouse","view_purchase_price","edit_purchase_price"],
    # Finance: granular default ditetapkan di access_control_layer.FINANCE_DEFAULT (DP Supplier + Invoice Vendor + read-only pendukung)
    "finance": ["view","print","export","upload_attachment","view_all_division","view_all_warehouse","view_purchase_price"],
    # Koreksi MRO setelah submit: default hanya lihat (izin koreksi diatur di Hak Akses Role).
    "corrector": ["view"],
    "warehouse": ["view","create","edit","submit","print","upload_attachment","direct_mi"],
}

@api.get("/users")
async def list_users(user=Depends(current_user)):
    require(user, "view")
    return await db.users.find({}, {"password_hash": 0, "_id": 0}).to_list(1000)

@api.post("/users")
async def create_user(body: dict, user=Depends(current_user)):
    require(user, "create")
    email = body["email"].lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Email sudah terdaftar")
    # CP0: enforce tenant user limit (active users may not exceed the tenant/plan limit).
    tid = user.get("tenant_id")
    if tid:
        tenant = await db.tenants.find_one({"id": tid}, {"_id": 0}) or {}
        limits = tenant.get("limits") or {}
        max_users = limits.get("max_users")
        if max_users is None and tenant.get("plan_id"):
            plan = await db.plans.find_one({"id": tenant.get("plan_id")}, {"_id": 0}) or {}
            max_users = (plan.get("limits") or {}).get("max_users")
        if max_users is not None:
            current = await db.users.count_documents({"tenant_id": tid, "is_platform_admin": {"$ne": True}, "is_active": {"$ne": False}})
            if current >= int(max_users):
                raise HTTPException(status_code=409, detail=f"Batas pengguna tenant sudah tercapai ({current}/{max_users}). Nonaktifkan user atau tingkatkan limit.")
    uid = gid(); role = body.get("role", "warehouse")
    doc = {"id": uid, "email": email, "password_hash": A.hash_password(body.get("password", "changeme123")),
           "name": body.get("name", email), "role": role,
           "divisions": body.get("divisions", []), "warehouses": body.get("warehouses", []),
           "permissions": body.get("permissions", ROLE_DEFAULTS.get(role, [])),
           "scope": body.get("scope", "limited"), "is_active": body.get("is_active", True),
           "token_version": 0, "signature_url": body.get("signature_url"), "created_at": now_iso()}
    await db.users.insert_one(doc)
    await audit(user, "create", "user", uid, email)
    clean(doc); doc.pop("password_hash", None)
    return doc

@api.put("/users/{uid}")
async def update_user(uid: str, body: dict, user=Depends(current_user)):
    require(user, "edit")
    if not await db.users.find_one({"id": uid}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan")
    upd = {k: v for k, v in body.items() if k in ("name","role","divisions","warehouses","permissions","scope","is_active","signature_url")}
    if body.get("password"):
        upd["password_hash"] = A.hash_password(body["password"])
    await db.users.update_one({"id": uid}, {"$set": upd})
    await audit(user, "edit", "user", uid)
    return await db.users.find_one({"id": uid}, {"password_hash": 0, "_id": 0})

@api.delete("/users/{uid}")
async def delete_user(uid: str, user=Depends(current_user)):
    require(user, "delete")
    if not await db.users.find_one({"id": uid}, {"_id": 0, "id": 1}):
        raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan")
    await db.users.update_one({"id": uid}, {"$set": {"is_active": False}})
    await audit(user, "delete", "user", uid)
    return {"ok": True}

@api.get("/permissions/catalog")
async def perm_catalog(user=Depends(current_user)):
    return {"permissions": ALL_PERMISSIONS, "role_defaults": ROLE_DEFAULTS}

# =================================================================
# MASTER DATA (generic CRUD)
# =================================================================
MASTER_COLLECTIONS = {
    "divisions": db.divisions, "warehouses": db.warehouses, "projects": db.projects,
    "units": db.units, "suppliers": db.suppliers, "items": db.items,
}

def _mc(name):
    if name not in MASTER_COLLECTIONS:
        raise HTTPException(status_code=404, detail="Master tidak ditemukan")
    return MASTER_COLLECTIONS[name]

@api.get("/master/{name}")
async def master_list(name: str, user=Depends(current_user), q: Optional[str] = None, active_only: bool = False):
    col = _mc(name)
    query = {"is_active": True} if active_only else {}
    docs = await col.find(query, {"_id": 0}).sort("created_at", -1).to_list(50000)
    if name == "items" and not is_global(user) and user.get("divisions"):
        docs = [d for d in docs if d.get("division_id") in user["divisions"]]
    if q:
        ql = q.lower()
        docs = [d for d in docs if ql in str(d.get("code","")).lower() or ql in str(d.get("name","")).lower()
                or ql in str(d.get("part_number","")).lower() or ql in str(d.get("alias","")).lower()]
    return docs

@api.post("/master/{name}")
async def master_create(name: str, body: dict, user=Depends(current_user)):
    require(user, "create")
    col = _mc(name)
    if body.get("code") and await col.find_one({"code": body["code"]}):
        raise HTTPException(status_code=400, detail="Kode sudah dipakai")
    doc = {**body, "id": gid(), "is_active": body.get("is_active", True), "created_at": now_iso()}
    doc.pop("_id", None)
    await col.insert_one(doc)
    await audit(user, "create", name, doc["id"], doc.get("code"))
    return clean(doc)

@api.put("/master/{name}/{rid}")
async def master_update(name: str, rid: str, body: dict, user=Depends(current_user)):
    require(user, "edit")
    col = _mc(name)
    body.pop("id", None); body.pop("_id", None)
    await col.update_one({"id": rid}, {"$set": body})
    await audit(user, "edit", name, rid)
    return clean(await col.find_one({"id": rid}))

@api.delete("/master/{name}/{rid}")
async def master_delete(name: str, rid: str, user=Depends(current_user)):
    require(user, "delete")
    await _mc(name).update_one({"id": rid}, {"$set": {"is_active": False}})
    await audit(user, "delete", name, rid)
    return {"ok": True}

@api.get("/item-warehouse")
async def item_warehouse_list(user=Depends(current_user), warehouse_id: Optional[str] = None, item_id: Optional[str] = None):
    query = {}
    if warehouse_id: query["warehouse_id"] = warehouse_id
    if item_id: query["item_id"] = item_id
    rows = await db.item_warehouse.find(query, {"_id": 0}).to_list(5000)
    items = {i["id"]: i for i in await db.items.find({}, {"_id": 0}).to_list(5000)}
    whs = {w["id"]: w for w in await db.warehouses.find({}, {"_id": 0}).to_list(2000)}
    for r in rows:
        it = items.get(r["item_id"], {})
        r["item_code"] = it.get("code"); r["item_name"] = it.get("name")
        r["unit"] = it.get("unit"); r["division_id"] = it.get("division_id")
        r["warehouse_name"] = whs.get(r["warehouse_id"], {}).get("name")
        cur = r.get("current_stock", 0); mn = r.get("min_stock", 0); mx = r.get("max_stock", 0)
        r["status"] = ("Out of Stock" if cur <= 0 else "Low Stock" if cur <= mn else
                       "Overstock" if mx and cur > mx else "Normal")
        r["suggested_order"] = max(0, (mx or 0) - cur)
    return rows

@api.post("/item-warehouse")
async def item_warehouse_set(body: dict, user=Depends(current_user)):
    require(user, "edit")
    existing = await db.item_warehouse.find_one({"item_id": body["item_id"], "warehouse_id": body["warehouse_id"]})
    await db.item_warehouse.update_one(
        {"item_id": body["item_id"], "warehouse_id": body["warehouse_id"]},
        {"$set": {"item_id": body["item_id"], "warehouse_id": body["warehouse_id"],
                  "min_stock": body.get("min_stock", 0), "max_stock": body.get("max_stock", 0),
                  "current_stock": body.get("current_stock", (existing or {}).get("current_stock", 0))}},
        upsert=True)
    return {"ok": True}

import doc_procurement  # noqa: E402,F401
import doc_warehouse    # noqa: E402,F401
import doc_reports      # noqa: E402,F401

@api.get("/_healthcheck")
async def _healthcheck():
    return {"message": "Success", "db": DB_BACKEND}

@api.get("/_system")
async def _system(request: Request):
    return {"ok": True, "db": DB_BACKEND, "storage": S.STORAGE_DRIVER,
            "cookieSecure": A.is_secure_request(request), "cookieSecureSetting": A.COOKIE_SECURE_SETTING,
            "requestProto": request.headers.get("x-forwarded-proto") or request.url.scheme}

app.include_router(api)
_cors_origins = [o.strip().rstrip("/") for o in (os.environ.get("CORS_ORIGINS") or os.environ.get("FRONTEND_URL", "http://localhost:3000")).split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_credentials=True,
                   allow_origins=_cors_origins,
                   allow_methods=["*"], allow_headers=["*"],
                   expose_headers=["Content-Disposition", "X-Report-Rows"])  # nama file & jumlah baris export terbaca lintas origin

@app.on_event("startup")
async def startup():
    if DB_BACKEND == "mariadb":
        await db.ping()
        logger.info("Database: MariaDB (%s)", os.environ.get("DATABASE_URL", "").split("@")[-1])
    await A.seed_admin(db)
    try:
        await db.users.create_index("email", unique=True)
        await db.login_attempts.create_index("identifier")
        await db.stock_ledger.create_index([("item_id",1),("warehouse_id",1)])
        await db.allocations.create_index("source_line_id")
        await db.allocations.create_index("target_line_id")
    except Exception as e:
        logger.warning(f"index: {e}")
    if DB_BACKEND == "mariadb":
        # BLOCKER 1: DB-enforced uniqueness of the inventory/valuation pool identity.
        # One logical pool per tenant_id+item_id+warehouse_id (base_uom is functionally
        # determined by item). Guarded: skipped (reported) if legacy duplicates exist.
        try:
            raw = client[os.environ.get("DB_NAME", "default")]
            res = await raw.ensure_pool_unique_index(
                "item_warehouse", ["tenant_id", "item_id", "warehouse_id"], "uq_item_warehouse_pool")
            if res.get("duplicates"):
                logger.error("UNIQUE index item_warehouse NOT created: duplicate pool keys exist -> %s",
                             res["duplicates"])
            else:
                logger.info("item_warehouse pool unique index: %s", res)
        except Exception as e:
            logger.warning(f"pool unique index: {e}")
    try:
        S.init_storage()
    except Exception as e:
        logger.warning(f"storage init: {e}")
    await seed_defaults()
    await write_test_credentials()

async def seed_defaults():
    if await db.divisions.count_documents({}) == 0:
        for c, n in [("SPR","Sparepart"),("CON","Consumable"),("AST","Asset"),("ATK","ATK"),("GEN","General")]:
            await db.divisions.insert_one({"id": gid(), "code": c, "name": n, "is_active": True, "created_at": now_iso()})
    if await db.settings.find_one({"id": "numbering"}) is None:
        await db.settings.insert_one({"id": "numbering", "numbering_version": 2, "formats": {
            "MRO":"MRO/{year}/{month}/{seq}","RO":"RO/{year}/{month}/{seq}","PO":"PO/{project}/{seq:3}/{roman_month}/{year}",
            "DO":"DO/{year}/{month}/{seq}","MI":"MI/{year}/{month}/{seq}","TRF":"TRF/{year}/{month}/{seq}",
            "LOAN":"LOAN/{year}/{month}/{seq}","RET":"RET/{year}/{month}/{seq}","ADJ":"ADJ/{year}/{month}/{seq}",
            "OPN":"OPN/{year}/{month}/{seq}"}})
    if await db.settings.find_one({"id": "approval_rules"}) is None:
        await db.settings.insert_one({"id": "approval_rules", "rules": [
            {"max": 10000000, "approvers": ["manager"]},
            {"max": 50000000, "approvers": ["manager","director"]},
            {"max": None, "approvers": ["manager","director"]}]})
    if await db.settings.find_one({"id": "company"}) is None:
        await db.settings.insert_one({"id": "company", "name": "PT. Perusahaan Anda",
                                      "address": "Alamat perusahaan", "logo_url": None, "damaged_method": "method1"})
    await seed_demo()

async def seed_demo():
    if await db.items.count_documents({}) > 0:
        return
    divs = {d["name"]: d["id"] for d in await db.divisions.find({}, {"_id": 0}).to_list(50)}
    whs = []
    for c, n, loc in [("GDA", "Gudang A - Pusat", "Jakarta"), ("GDB", "Gudang B - Proyek", "Bandung")]:
        wid = gid(); whs.append(wid)
        await db.warehouses.insert_one({"id": wid, "code": c, "name": n, "location": loc, "pic": "PIC " + c, "is_active": True, "created_at": now_iso()})
    for c, n, pic in [("SUP01", "PT Sumber Makmur", "Budi"), ("SUP02", "CV Teknik Jaya", "Andi")]:
        await db.suppliers.insert_one({"id": gid(), "code": c, "name": n, "contact": pic, "phone": "021-000", "is_active": True, "created_at": now_iso()})
    for c, n in [("PRJ01", "Proyek Tol Trans"), ("PRJ02", "Maintenance 2026")]:
        await db.projects.insert_one({"id": gid(), "code": c, "name": n, "status": "Aktif", "is_active": True, "created_at": now_iso()})
    for c, n, plate, typ in [("UNT01", "Truck Hino 500", "BM 1234 XX", "Truck"), ("UNT02", "Excavator CAT", "EX-002", "Excavator")]:
        await db.units.insert_one({"id": gid(), "code": c, "name": n, "plate_no": plate, "type": typ, "division_id": divs.get("Asset"), "is_active": True, "created_at": now_iso()})
    items = [("SP001", "Oli Mesin 15W-40", "liter", "Sparepart"), ("SP002", "Filter Oli", "pcs", "Sparepart"),
             ("SP003", "Kampas Rem", "set", "Sparepart"), ("CN001", "Majun", "kg", "Consumable"),
             ("CN002", "Sarung Tangan", "pasang", "Consumable"), ("AT001", "Kertas A4", "rim", "ATK")]
    for c, n, u, dv in items:
        iid = gid()
        await db.items.insert_one({"id": iid, "code": c, "name": n, "unit": u, "category": dv,
                                   "division_id": divs.get(dv), "is_active": True, "created_at": now_iso()})
        for wid in whs:
            init = 50 if c.startswith("SP") else 100
            await db.item_warehouse.insert_one({"item_id": iid, "warehouse_id": wid, "min_stock": 20, "max_stock": 200, "current_stock": init})
            await db.stock_ledger.insert_one({"id": gid(), "doc_type": "Opening Balance", "doc_no": "OB", "doc_id": "ob",
                "item_id": iid, "warehouse_id": wid, "qty_in": init, "qty_out": 0, "running_balance": init,
                "project_id": None, "unit_id": None, "division_id": divs.get(dv), "user": "system", "at": now_iso()})

async def write_test_credentials():
    Path("/app/memory/test_credentials.md").write_text(f"""# Test Credentials

## Admin (owner)
- Email: {os.environ.get('ADMIN_EMAIL')}
- Password: {os.environ.get('ADMIN_PASSWORD')}
- Role: admin (all permissions, global scope)

## Auth endpoints
- POST /api/auth/login
- POST /api/auth/register
- GET  /api/auth/me
- POST /api/auth/logout
- POST /api/auth/refresh

Cookies httpOnly; frontend uses withCredentials. Bearer header also supported.
""")


# ---------------------------------------------------------------------------
# Entry point tunggal: `uvicorn server:app` otomatis memasang seluruh layer
# (sama seperti `python production_bootstrap.py`). production_bootstrap mengeset
# PROCUREFLOW_ENTRY=bootstrap sebelum mengimpor modul ini untuk mencegah impor ganda.
# ---------------------------------------------------------------------------
if os.environ.get("PROCUREFLOW_ENTRY") != "bootstrap":
    import production_bootstrap  # noqa: E402,F401
