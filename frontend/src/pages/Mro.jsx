import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import api, { apiError } from "@/lib/api";
import { useServerList } from "@/lib/serverList";
import { useReportParams } from "@/components/dashboard/ReportFilterChip";
import { useMasters, STOCK_REFS } from "@/hooks/useMasters";
import { MasterQuickCreate } from "@/pages/MasterData";
import { useAuth } from "@/context/AuthContext";
import { ItemLines } from "@/components/ItemLines";
import { DocMetaTabs } from "@/components/DocMetaTabs";
import { DocumentMessageEditor, saveDocumentMessage } from "@/components/DocumentMessageEditor";
import { TransactionMutationActions } from "@/components/TransactionMutationActions";
import { TransactionPageHeader } from "@/components/TransactionPageHeader";
import { TransactionProgress } from "@/components/TransactionProgress";
import { DatePicker, Field } from "@/components/DatePicker";
import { Combobox } from "@/components/Combobox";
import { MasterProjectCombobox, MasterUnitCombobox } from "@/components/MasterRefCombobox";
import { inlinePrefill, projectOption, unitOption } from "@/lib/masterInline";
import { DivisionField } from "@/components/DivisionField";
import { divisionError, lineQtyError } from "@/lib/txnValidation";
import { StatusBadge } from "@/components/StatusBadge";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { BusyButton } from "@/components/ui/busy-button";
import { Input } from "@/components/ui/input";
import { num, toNum, fmtDate, todayISO } from "@/lib/format";
import { Save, Send, Printer, Ban, ArrowLeft, Plus, X, Wrench } from "lucide-react";
import { toast } from "sonner";
import { printDoc } from "@/lib/print";
import { SpkAllocationModal, formatAllocText } from "@/components/SpkAllocationModal";
import { uploadPendingAttachments } from "@/components/DocMeta";
import { useCompletenessWarning } from "@/components/CompletenessWarningDialog";
import { buildTxnWarnings, HEADER_FIELDS, ITEM_FIELDS } from "@/lib/validation";
import { TxnList } from "@/components/TxnList";
import { StatusTabs } from "@/components/StatusTabs";
import { DateRangeFilter } from "@/components/DateRangeFilter";
import { traceCol, noCol, dateCol } from "@/lib/txnList";

const FLOW = ["MRO", "RO", "PO", "DO", "MI"];
function FlowMini({ stage }) {
  const current = stage === "Completed" ? 4 : Math.max(0, FLOW.indexOf(stage));
  return <div className="flex sm:min-w-[280px] items-center gap-1 sm:gap-1.5">{FLOW.map((x, i) => { const done = stage === "Completed" || i < current, active = stage !== "Completed" && i === current; return <div key={x} className="flex items-center gap-1 sm:gap-1.5"><div className={`flex h-7 min-w-9 items-center justify-center rounded-full px-2 text-[10px] font-semibold ${done ? "bg-emerald-100 text-emerald-700" : active ? "bg-blue-100 text-blue-700 ring-1 ring-blue-200" : "bg-muted text-muted-foreground"}`}>{x}</div>{i < FLOW.length - 1 && <div className={`h-px w-2 sm:w-3 ${done ? "bg-emerald-300" : "bg-border"}`} />}</div>; })}</div>;
}

export function MroList() {
  const nav = useNavigate(); const [stageFilter, setStageFilter] = useState("all");
  // Server-side: lifecycle (Request/RO/PO/DO/MI) & tahap dihitung backend dalam batch; tanpa /reports/mro-traceability.
  const rp = useReportParams();
  const [statusGroup, setStatusGroup] = useState("all");
  const [range, setRange] = useState({ from: rp.params.date_from || "", to: rp.params.date_to || "" });
  const list = useServerList("/mro", { f_lifecycle_stage: stageFilter === "all" ? "" : stageFilter, ...rp.params,
    status_group: statusGroup === "all" ? "" : statusGroup, date_from: range.from, date_to: range.to },
    { counts: "status_group" });
  // P7: hitungan tahap (seluruh MRO, tanpa batas) dimuat terpisah agar daftar tampil cepat; kartu menampilkan "…" saat memuat.
  const [stageCounts, setStageCounts] = useState(null);
  const rpKey = JSON.stringify(rp.params);
  const countsSeq = useRef(0);
  const loadCounts = useCallback(() => {
    const seq = ++countsSeq.current; // respons lama (filter periode berganti cepat) diabaikan
    setStageCounts(null);
    api.get("/mro", { params: { page: 1, page_size: 25, counts: "lifecycle_stage", ...JSON.parse(rpKey) } })
      .then((r) => { if (seq === countsSeq.current) setStageCounts(r.data?.facets?.["count:lifecycle_stage"] || {}); })
      .catch(() => { if (seq === countsSeq.current) setStageCounts({}); });
  }, [rpKey]);
  useEffect(() => { loadCounts(); }, [loadCounts]);
  const listReload = list.reload;
  const reload = useCallback(() => { listReload(); loadCounts(); }, [listReload, loadCounts]);
  const counts = useMemo(() => { if (!stageCounts) return null; const c = stageCounts; return { all: Object.values(c).reduce((a, b) => a + b, 0), ...c }; }, [stageCounts]);
  const cards = [{ key:"all",label:"Total MRO",desc:"Seluruh transaksi"},{key:"MRO",label:"Belum ke RO",desc:"Masih di tahap MRO"},{key:"RO",label:"Sampai RO",desc:"Belum menjadi PO"},{key:"PO",label:"Sampai PO",desc:"Belum ada penerimaan"},{key:"DO",label:"Sampai DO",desc:"Barang sudah diterima"},{key:"MI",label:"Sampai MI",desc:"Pengeluaran masih partial"},{key:"Completed",label:"Selesai",desc:"MI memenuhi request"}];
  const columns = useMemo(() => [noCol("No. MRO"), dateCol(fmtDate), { key: "requester", label: "Pemohon" }, { key: "division_name", label: "Divisi" }, traceCol("project"), traceCol("spk"), traceCol("warehouse"), { key: "line_count", label: "Item", num: true }, { key: "lifecycle_stage", label: "Tracking", mobileFull: true, render: (r) => <FlowMini stage={r.lifecycle_stage} /> }, { key: "req", serverSort: "lifecycle.request", label: "Request", num: true, value: (r) => r.lifecycle?.request, render: (r) => num(r.lifecycle?.request) }, { key: "mi", serverSort: "lifecycle.qty_mi", label: "MI", num: true, value: (r) => r.lifecycle?.qty_mi, render: (r) => num(r.lifecycle?.qty_mi) }, { key: "outs", serverSort: "lifecycle.outstanding", label: "Outstanding", num: true, value: (r) => r.lifecycle?.outstanding, render: (r) => <span className="font-semibold">{num(r.lifecycle?.outstanding)}</span> }, { key: "status", label: "Status", status: true }], []);
  return <div><TransactionPageHeader type="mro" mode="list"><Button onClick={() => nav("/mro/new")}><Plus className="h-4 w-4 mr-2" />Buat Baru</Button></TransactionPageHeader>
    <div className="grid grid-cols-2 gap-2 sm:gap-3 min-[400px]:grid-cols-3 md:grid-cols-4 xl:grid-cols-7 mb-4 sm:mb-5">{cards.map((c) => <button key={c.key} onClick={() => setStageFilter(c.key)} aria-pressed={stageFilter === c.key} className={`rounded-xl border bg-card p-3 sm:p-4 text-left shadow-sm transition-[transform,box-shadow] hover:-translate-y-0.5 hover:shadow-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${stageFilter === c.key ? "border-primary ring-1 ring-primary/20" : ""}`}><div className="text-xl sm:text-2xl font-bold tabular-nums" data-testid={`mro-stage-count-${c.key}`}>{counts ? (counts[c.key] || 0) : "…"}</div><div className="mt-1 text-[13px] sm:text-sm font-semibold leading-tight">{c.label}</div><div className="mt-0.5 hidden sm:block text-[11px] text-muted-foreground">{c.desc}</div></button>)}</div>
    {list.error && !list.loading && <div className="rounded-xl border bg-card p-10 text-center shadow-sm" data-testid="mro-error"><p className="mb-3 text-muted-foreground">Daftar MRO belum dapat dimuat.</p><Button variant="outline" onClick={reload} data-testid="mro-retry">Coba Lagi</Button></div>}
    {!(list.error && !list.loading) && <TxnList module="mro" columns={columns} server={list} testidPrefix="mro" onReload={reload} resetKey={stageFilter} minWidth={1600} emptyText="Belum ada transaksi pada filter ini"
      filters={<>{rp.chip}<StatusTabs module="mro" value={statusGroup} onChange={setStatusGroup} counts={list.facets["count:status_group"] || {}} testid="mro" /><DateRangeFilter value={range} onChange={setRange} testid="mro-date" />{stageFilter !== "all" && <Button variant="outline" onClick={()=>setStageFilter("all")}>Tampilkan Semua</Button>}</>}
      onOpen={(r)=>nav(`/mro/${r.id}`)} onEdit={(r)=>nav(`/mro/${r.id}?edit=1`)} onPrint={async (r)=>{const d=await api.get(`/mro/${r.id}`);printDoc("MRO",d.data);}}/>}
  </div>;
}

export function MroForm() {
  const { id } = useParams(); const nav = useNavigate(); const { can, user } = useAuth(); const masters = useMasters(STOCK_REFS); const [quickItem, setQuickItem] = useState(null);
  const [h, setH] = useState({ no: "", date: todayISO(), requester: "", department: "", division_id: "", default_warehouse_id: "", default_project_id: "", default_unit_id: "", spk: "", need_date: todayISO(), notes: "", document_message: null });
  const [lines, setLines] = useState([]); const [doc, setDoc] = useState(null); const [editing,setEditing]=useState(false); const [correcting,setCorrecting]=useState(false); const isNew = !id;
  const [allocs, setAllocs] = useState({}); const [allocLine, setAllocLine] = useState(null); const [spkMap, setSpkMap] = useState({});
  const [pending, setPending] = useState([]); // in-memory attachments chosen before first save
  const [busy, setBusy] = useState(""); // "" | "draft" | "submit" — status proses simpan (spinner di tombol)
  const [noError, setNoError] = useState(false); const noRef = useRef(null);
  const { confirm, dialog } = useCompletenessWarning();
  const lineKey = (l) => l.id || l._key;
  useEffect(() => { api.get("/lookup/spk").then((r)=>{ const m={}; (r.data||[]).forEach((s)=>{m[s.id]=s.spk_number;}); setSpkMap(m); }).catch(()=>{}); }, []);
  // Default Pemohon to the logged-in user on a brand-new MRO (still editable).
  useEffect(() => { if (isNew && user?.name) setH((prev) => (prev.requester ? prev : { ...prev, requester: user.name })); }, [isNew, user]);
  const load = useCallback(() => api.get(`/mro/${id}`).then(async (r) => {
    setDoc(r.data); setH(r.data); setLines(r.data.lines.map((l) => ({ ...l }))); setEditing(false); setCorrecting(false);
    try { const ar = await api.get(`/spk-allocations/mro/doc/${id}`); const m={}; (ar.data.lines||[]).forEach((ln)=>{ if((ln.allocations||[]).length) m[ln.item_line_id]=ln.allocations.map((a)=>({spk_id:a.spk_id,allocated_qty:a.allocated_qty})); }); setAllocs(m); } catch { /* ignore */ }
  }), [id]);
  useEffect(() => { if (id) load(); }, [id, load]); const submitted = doc?.submitted; const waitingApproval = doc?.approval_status === "Waiting Approval"; const readOnly = !isNew && !editing && (submitted || waitingApproval);
  const allocSummary = (l) => { const list=(allocs[lineKey(l)]||[]); const qty=toNum(l.qty); const total=list.reduce((s,a)=>s+toNum(a.allocated_qty),0); return { item_qty: qty, non_spk_qty: Math.max(0,qty-total), allocations: list.map((a)=>({spk_number:spkMap[a.spk_id]||a.spk_id, allocated_qty:toNum(a.allocated_qty)})), over: total-qty>1e-6 }; };
  const persistAllocations = async (mroId) => {
    if (!Object.keys(allocs).length) return;
    let serverLines=[]; try { const r=await api.get(`/mro/${mroId}`); serverLines=r.data.lines||[]; } catch { return; }
    const persistLines = isNew ? lines : lines.filter((l)=>toNum(l.qty)>0);
    const pairs = serverLines.length===persistLines.length
      ? persistLines.map((l,j)=>[lineKey(l), serverLines[j]?.id])
      : (()=>{ const pool=[...serverLines]; return persistLines.map((l)=>{ const idx=pool.findIndex((s)=>s.item_id===l.item_id); const s=idx>=0?pool.splice(idx,1)[0]:null; return [lineKey(l), s?.id]; }); })();
    for (const [key, sid] of pairs) { if (!sid || !(key in allocs)) continue; const list=(allocs[key]||[]).filter((a)=>a.spk_id&&toNum(a.allocated_qty)>0).map((a)=>({spk_id:a.spk_id,allocated_qty:toNum(a.allocated_qty)})); try { await api.put(`/spk-allocations/mro/line/${sid}`,{allocations:list}); } catch(e){ toast.error(apiError(e.response?.data?.detail)); } }
  };
  // HARD validation (blocking): SPK allocation may never exceed item Qty.
  const spkOverQty = () => {
    for (const l of lines) { const tot=(allocs[lineKey(l)]||[]).reduce((s,a)=>s+toNum(a.allocated_qty),0); if (tot-toNum(l.qty)>1e-6) { toast.error(`Alokasi SPK (${num(tot)}) melebihi Qty item ${l.item_code||""} (${num(l.qty)}). Sesuaikan sebelum menyimpan.`); return true; } }
    return false;
  };
  const doSave = async (submit) => {
    if (busy) return; // cegah klik ganda saat proses simpan berjalan
    setBusy(submit ? "submit" : "draft");
    try {
      const no=(h.no||"").trim();
      const payload={...h,no,submitted:false,lines}; let mroId;
      if(isNew){ const res=await api.post("/mro",payload); mroId=res.data.id; } else { await api.put(`/transactions/mro/${id}`,payload); mroId=id; }
      await saveDocumentMessage("mro",mroId,h.document_message);
      await persistAllocations(mroId);
      // Upload pending attachments against the freshly-created MRO ID.
      let failed=[];
      if (pending.length) {
        const res = await uploadPendingAttachments("mro", mroId, pending);
        failed = res.failed;
        setPending(failed); // keep only the failed ones for retry
      }
      if (submit && failed.length) {
        toast.error(`MRO berhasil disimpan sebagai Draft, tetapi lampiran "${failed.map((f)=>f.name).join(", ")}" gagal diunggah. Silakan coba kembali sebelum Submit.`);
        nav(`/mro/${mroId}`); if(!isNew) load(); return;
      }
      if (failed.length) toast.error(`MRO tersimpan, tetapi lampiran "${failed.map((f)=>f.name).join(", ")}" gagal diunggah. Silakan unggah ulang.`);
      if(submit) await api.post(`/mro/${mroId}/submit`);
      toast.success(submit?"MRO disubmit":"MRO tersimpan"); nav(`/mro/${mroId}`); if(!isNew) load();
    } catch(e){ const msg=apiError(e.response?.data?.detail); if(/nomor mro/i.test(String(msg))){ setNoError(true); noRef.current?.focus?.(); noRef.current?.scrollIntoView?.({behavior:"smooth",block:"center"}); } toast.error(msg); }
    finally { setBusy(""); }
  };
  const doCorrect = async () => {
    if (busy) return;
    setBusy("draft");
    try {
      const res = await api.post(`/mro/${id}/correct-cascade`, { ...h, lines });
      const poNos = (res.data.po || []).map((x) => x.no).filter(Boolean);
      toast.success(poNos.length ? `Koreksi tersimpan. PO direset ke Draft: ${poNos.join(", ")}` : "Koreksi tersimpan");
      setCorrecting(false); setEditing(false); load();
    } catch (e) { toast.error(apiError(e.response?.data?.detail)); }
    finally { setBusy(""); }
  };
  const correct = () => {
    const no = (h.no || "").trim();
    if (!no) { setNoError(true); toast.error("Nomor MRO wajib diisi."); return; }
    const de = divisionError(h.division_id); if (de) { setDivErr(de); toast.error(de); return; } setDivErr(null);
    const qe = lineQtyError(lines); if (qe) { toast.error(qe); return; }
    if (spkOverQty()) return;
    if (!window.confirm("Koreksi ini akan memperbarui RO & PO terkait. PO yang terdampak direset ke Draft dan harus disubmit ulang. Lanjutkan?")) return;
    doCorrect();
  };
  const [divErr,setDivErr]=useState(null);
  const save = (submit=false) => {
    // 1) HARD: Nomor MRO wajib (bukan bagian warning non-blocking)
    const no=(h.no||"").trim();
    if (isNew && !no) { setNoError(true); toast.error("Nomor MRO wajib diisi sebelum transaksi disimpan."); noRef.current?.focus?.(); noRef.current?.scrollIntoView?.({behavior:"smooth",block:"center"}); return; }
    setNoError(false);
    const de=divisionError(h.division_id);if(de){setDivErr(de);toast.error(de);return;}setDivErr(null);const qe=lineQtyError(lines);if(qe){toast.error(qe);return;}
    // 2) HARD: SPK allocation tidak boleh melebihi Qty item
    if (spkOverQty()) return;
    // 3) Non-blocking completeness warning, lalu lanjut simpan
    const warnings = buildTxnWarnings({ h, lines, headerFields: HEADER_FIELDS.mro, itemFields: ITEM_FIELDS.mro });
    confirm(warnings, () => doSave(submit));
  };
  const doSubmit=async()=>{try{await api.post(`/mro/${id}/submit`);toast.success("MRO disubmit");load();}catch(e){toast.error(apiError(e.response?.data?.detail));}}; const doCancel=async()=>{await api.post(`/mro/${id}/cancel`,{reason:"Dibatalkan user"});toast.success("MRO dibatalkan");load();};
  const factor=(l)=>Number(l.conversion_factor)||1, q=(l,v)=>num((Number(v)||0)/factor(l)), unitText=(l)=>l.display_unit||l.unit||"";
  const defaults={warehouse_id:h.default_warehouse_id,project_id:h.default_project_id,unit_id:h.default_unit_id};
  const projectOpts = (masters.data.projects||[]).map(projectOption); const unitOpts = (masters.data.units||[]).map(unitOption);
  return <div><TransactionPageHeader type="mro" mode={isNew?"new":!doc?null:(editing||!readOnly)?"edit":"view"} number={doc?.no} subtitle={doc&&<StatusBadge status={doc.status}/>} numberInput={isNew?<Input ref={noRef} value={h.no||""} onChange={(e)=>{setH({...h,no:e.target.value});if(noError)setNoError(false);}} placeholder="mis. MRO-OMSS-001" data-testid="mro-no-input" className={`h-8 w-56 font-mono ${noError?"border-destructive ring-1 ring-destructive":""}`}/>:undefined}><Button variant="outline" onClick={()=>nav("/mro")}><ArrowLeft className="h-4 w-4 mr-2"/>Kembali</Button>{!isNew&&!editing&&doc&&!doc.cancelled&&can("mro.correct_cascade")&&<Button variant="outline" onClick={()=>{setCorrecting(true);setEditing(true);}} data-testid="mro-correct-btn"><Wrench className="h-4 w-4 mr-2"/>Koreksi</Button>}{!isNew&&!editing&&<TransactionMutationActions module="mro" id={id} ready={!!doc} onEdit={()=>setEditing(true)} onDeleted={()=>nav("/mro")}/>} {editing&&<Button variant="outline" onClick={load}><X className="h-4 w-4 mr-2"/>Batal Edit</Button>}{(!readOnly||editing)&&can("edit")&&!isNew&&!correcting&&<BusyButton variant="outline" disabled={!!busy} busy={busy==="draft"} busyLabel="Menyimpan..." onClick={()=>save(false)}><Save className="h-4 w-4 mr-2"/>Simpan Perubahan</BusyButton>}{correcting&&can("mro.correct_cascade")&&<BusyButton variant="outline" disabled={!!busy} busy={busy==="draft"} busyLabel="Menyimpan koreksi..." onClick={correct} data-testid="mro-correct-save"><Save className="h-4 w-4 mr-2"/>Simpan Koreksi</BusyButton>}{isNew&&can("create")&&<BusyButton variant="outline" disabled={!!busy} busy={busy==="draft"} busyLabel="Menyimpan..." onClick={()=>save(false)}><Save className="h-4 w-4 mr-2"/>Simpan Draft</BusyButton>}{isNew&&can("submit")&&<BusyButton disabled={!!busy} busy={busy==="submit"} busyLabel="Menyimpan & submit..." onClick={()=>save(true)}><Send className="h-4 w-4 mr-2"/>Simpan & Submit</BusyButton>}{!isNew&&!submitted&&!waitingApproval&&!editing&&can("submit")&&<Button onClick={doSubmit}><Send className="h-4 w-4 mr-2"/>Submit</Button>}{!isNew&&doc&&!doc.cancelled&&!editing&&can("cancel")&&<Button variant="outline" onClick={doCancel}><Ban className="h-4 w-4 mr-2"/>Batalkan</Button>}{!isNew&&!editing&&<Button variant="outline" onClick={()=>printDoc("MRO",doc)}><Printer className="h-4 w-4 mr-2"/>Print</Button>}</TransactionPageHeader>
    <TransactionProgress className="mb-4" stages={["Draft","Waiting Approval","Open","Partial","Completed"]} status={isNew?"Draft":editing?"Edit":doc?.status}/>{correcting&&<div className="mb-4 rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900" data-testid="mro-correct-banner">Mode koreksi: gudang/proyek/unit (dan item/qty) akan diteruskan ke RO &amp; PO. PO yang terdampak direset ke Draft dan harus disubmit ulang.</div>}<DocMetaTabs entity="mro" entityId={id} attachmentPending={pending} onAttachmentPendingChange={setPending}><div className="space-y-4"><Card><CardContent className="pt-6 space-y-4">
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4"><Field label="Pemohon"><Input value={h.requester||""} onChange={(e)=>setH({...h,requester:e.target.value})} disabled={readOnly}/></Field><DivisionField testid="mro-division-field" options={masters.opts("divisions",d=>d.name)} value={h.division_id} onChange={(v)=>{setH({...h,division_id:v});setDivErr(null);}} disabled={readOnly} error={divErr}/><Field label="Tanggal MRO"><DatePicker value={h.date} onChange={(v)=>setH({...h,date:v})} disabled={readOnly}/></Field><Field label="Tanggal Kebutuhan"><DatePicker value={h.need_date} onChange={(v)=>setH({...h,need_date:v})} disabled={readOnly}/></Field></div>
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-4"><Field label="Proyek Default"><MasterProjectCombobox masters={masters} options={projectOpts} value={h.default_project_id||""} onChange={(v)=>setH(s=>({...s,default_project_id:v}))} disabled={readOnly} testid="mro-hdr-project"/></Field><Field label="Gudang Default"><Combobox options={masters.opts("warehouses",d=>d.name)} value={h.default_warehouse_id} onChange={(v)=>setH({...h,default_warehouse_id:v})} disabled={readOnly}/></Field><Field label="Unit/Aset Default"><MasterUnitCombobox masters={masters} options={unitOpts} value={h.default_unit_id||""} onChange={(v)=>setH(s=>({...s,default_unit_id:v}))} disabled={readOnly} prefill={()=>inlinePrefill("units",{division_id:h.division_id})} testid="mro-hdr-unit"/></Field><Field label="Keterangan"><Input value={h.notes||""} onChange={(e)=>setH({...h,notes:e.target.value})} disabled={readOnly}/></Field></div>
      {readOnly?<div className="border rounded-md overflow-x-auto"><table className="m-stack w-full text-sm zebra"><thead className="bg-muted"><tr className="text-left text-xs uppercase text-muted-foreground"><th className="p-2">Barang</th><th className="p-2">Keterangan</th><th className="p-2">Satuan</th><th className="p-2 text-right">Request</th><th className="p-2 text-right">RO</th><th className="p-2 text-right">PO</th><th className="p-2 text-right">Diterima</th><th className="p-2 text-right">MI</th><th className="p-2 text-right">Outstanding</th><th className="p-2">Alokasi SPK</th></tr></thead><tbody>{lines.map((l,i)=><tr key={i} className="border-t"><td data-label="Barang" className="p-2 m-full">{l.item_code} — {l.item_name}</td><td data-label="Keterangan" className="p-2">{l.notes||"-"}</td><td data-label="Satuan" className="p-2">{unitText(l)}</td><td data-label="Request" className="p-2 text-right">{q(l,l.monitor?.qty_request)}</td><td data-label="RO" className="p-2 text-right">{q(l,l.monitor?.qty_ro)}</td><td data-label="PO" className="p-2 text-right">{q(l,l.monitor?.qty_po)}</td><td data-label="Diterima" className="p-2 text-right">{q(l,l.monitor?.qty_received)}</td><td data-label="MI" className="p-2 text-right">{q(l,l.monitor?.qty_mi)}</td><td data-label="Outstanding" className="p-2 text-right font-semibold">{q(l,l.monitor?.outstanding)}</td><td data-label="Alokasi SPK" className="p-2 text-xs" data-testid={`mro-alloc-view-${i}`}>{formatAllocText(allocSummary(l))}</td></tr>)}</tbody></table></div>:<ItemLines lines={lines} onChange={setLines} masters={masters} fields={{warehouse:true,project:true,unit:true,notes:true}} defaults={defaults} division={h.division_id} testidPrefix="mro" itemCreate={can("create","items")?(cb)=>setQuickItem(()=>cb):null} allocationColumn={correcting?null:{header:"Alokasi SPK", render:(l,i)=>{ const s=allocSummary(l); return <button type="button" disabled={!l.item_id} onClick={()=>setAllocLine(lineKey(l))} data-testid={`mro-alloc-cell-${i}`} className={`w-full text-left text-xs rounded-md border px-2 py-1.5 transition-colors hover:bg-accent/50 disabled:opacity-40 disabled:cursor-not-allowed ${s.over?"border-destructive text-destructive":"border-border"}`}>{formatAllocText(s)}{s.over&&" ⚠"}</button>; }}}/>}</CardContent></Card><DocumentMessageEditor module="mro" value={h.document_message} onChange={(v)=>setH({...h,document_message:v})} useDefault={isNew} readOnly={!isNew&&(!editing||correcting)}/></div>{quickItem&&<MasterQuickCreate name="items" open onClose={()=>setQuickItem(null)} onCreated={(doc)=>{masters.upsert("items",doc);quickItem(doc.id,doc);masters.reload("items");}}/>}</DocMetaTabs>
    {allocLine&&!correcting&&(()=>{ const l=lines.find((x)=>lineKey(x)===allocLine); if(!l) return null; return <SpkAllocationModal open onClose={()=>setAllocLine(null)} sourceType="mro" localMode itemQty={toNum(l.qty)} unit={l.unit||l.display_unit} initialAllocations={allocs[allocLine]||[]} canManage={can("spk_allocation:manage")} docStatus="Draft" onLocalSave={(list)=>setAllocs((prev)=>({...prev,[allocLine]:list}))}/>; })()}
    {dialog}
  </div>;
}
