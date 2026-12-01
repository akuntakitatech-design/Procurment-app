// Regresi bug tanggal cetak: DatePicker menyimpan ISO UTC (00:00 WIB = 17:00Z hari sebelumnya),
// sehingga pemotongan string mentah menampilkan tanggal sehari lebih awal di cetak/export.
import { wibDateOnly, wibLongDate } from "./format";

describe("tanggal bisnis WIB", () => {
  it("nilai tengah malam WIB (17:00Z hari sebelumnya) tampil sebagai tanggal WIB", () => {
    expect(wibDateOnly("2026-11-30T17:00:00.000Z")).toBe("2026-12-01");
    expect(wibLongDate("2026-11-30T17:00:00.000Z")).toBe("1 Desember 2026");
  });

  it("nilai tanggal tanpa waktu tidak bergeser", () => {
    expect(wibDateOnly("2026-12-01")).toBe("2026-12-01");
    expect(wibLongDate("2026-12-01")).toBe("1 Desember 2026");
  });

  it("nilai bertimezone WIB apa adanya", () => {
    expect(wibDateOnly("2026-11-30T10:30:00+07:00")).toBe("2026-11-30");
  });

  it("nilai kosong / tidak valid aman", () => {
    expect(wibDateOnly(null)).toBe("");
    expect(wibLongDate("")).toBe("");
    expect(wibDateOnly("bukan-tanggal")).toBe("bukan-tang");
  });
});
