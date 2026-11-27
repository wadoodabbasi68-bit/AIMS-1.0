from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import tkinter as tk
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_ROOT = Path(__file__).resolve().parents[1]
DUMP_DIR = APP_ROOT / "data" / "dumps"
STATE_DIR = APP_ROOT / "state"
REPORT_DIR = APP_ROOT / "reports"
DB_PATH = STATE_DIR / "orbit_index.sqlite3"
RESEARCH_FILE = APP_ROOT / "research" / "known_symbols.json"

RVA_RE = re.compile(r"^\s*(.+?)\s*=\s*(0x[0-9a-fA-F]+)\s*$")
HEX_RE = re.compile(r"^[0-9a-fA-F]{8,16}$")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def classify_symbol(symbol: str) -> str:
    s = symbol.casefold()
    if any(x in s for x in ("aim", "target", "rotation", "autoaim")):
        return "AIM"
    if any(x in s for x in ("skeleton", "bone", "hitbox", "animator", "rig")):
        return "RIG"
    if any(x in s for x in ("camera", "cinemachine", "viewport", "projection")):
        return "CAMERA"
    if any(x in s for x in ("battlecharacter", "player", "battleentities", "entity", "role", "nickname")):
        return "ENTITY"
    return "OTHER"


def parse_dump(path: Path, kind: str):
    """Yield (symbol, value, kind, source, line) from the supplied AIMS dump format."""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_no, line in enumerate(handle, 1):
            if kind == "RVA":
                m = RVA_RE.match(line)
                if m:
                    yield (m.group(1).strip(), "0x" + m.group(2)[2:].upper(), kind, path.name, line_no)
                continue
            parts = line.strip().split()
            if len(parts) >= 2 and HEX_RE.fullmatch(parts[-1]) and "TypeInfo" in parts[0]:
                yield (parts[0].strip(), "0x" + parts[-1].upper(), kind, path.name, line_no)


def open_database(db_path: Path | None = None) -> sqlite3.Connection:
    # Resolve DB_PATH at call time so tests and alternate workspaces can
    # safely redirect the index without using the import-time default.
    if db_path is None:
        db_path = DB_PATH
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("""
        CREATE TABLE IF NOT EXISTS records (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            symbol TEXT NOT NULL,
            value TEXT NOT NULL,
            source TEXT NOT NULL,
            line INTEGER NOT NULL,
            domain TEXT NOT NULL
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_records_symbol ON records(symbol COLLATE NOCASE)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_records_value ON records(value COLLATE NOCASE)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_records_kind_domain ON records(kind, domain)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS source_files (
            source TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            parsed_records INTEGER NOT NULL,
            lines INTEGER NOT NULL
        )
    """)
    return con


def index_dumps(db_path: Path = DB_PATH) -> dict:
    sources = [
        (DUMP_DIR / "AllDumpedRVA.txt", "RVA"),
        (DUMP_DIR / "TYPEINFO_DUMP.txt", "TYPEINFO"),
    ]
    for path, _ in sources:
        if not path.is_file():
            raise FileNotFoundError(f"Required dump is missing: {path}")

    con = open_database(db_path)
    try:
        with con:
            con.execute("DELETE FROM records")
            con.execute("DELETE FROM source_files")
            for path, kind in sources:
                line_count = 0
                record_count = 0
                batch = []
                with path.open("r", encoding="utf-8", errors="replace") as f:
                    line_count = sum(1 for _ in f)
                for row in parse_dump(path, kind):
                    symbol, value, rec_kind, source, line = row
                    batch.append((rec_kind, symbol, value, source, line, classify_symbol(symbol)))
                    record_count += 1
                    if len(batch) >= 4000:
                        con.executemany(
                            "INSERT INTO records(kind,symbol,value,source,line,domain) VALUES(?,?,?,?,?,?)",
                            batch,
                        )
                        batch.clear()
                if batch:
                    con.executemany(
                        "INSERT INTO records(kind,symbol,value,source,line,domain) VALUES(?,?,?,?,?,?)",
                        batch,
                    )
                con.execute(
                    "INSERT INTO source_files(source,path,bytes,sha256,parsed_records,lines) VALUES(?,?,?,?,?,?)",
                    (path.name, str(path.relative_to(APP_ROOT)), path.stat().st_size,
                     sha256_file(path), record_count, line_count),
                )
        stats = con.execute("SELECT kind, COUNT(*) FROM records GROUP BY kind").fetchall()
        total = con.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        domain_stats = con.execute("SELECT domain, COUNT(*) FROM records GROUP BY domain ORDER BY domain").fetchall()
        files = con.execute("SELECT source,path,bytes,sha256,parsed_records,lines FROM source_files ORDER BY source").fetchall()
        return {
            "indexed_at_utc": datetime.now(timezone.utc).isoformat(),
            "database": str(db_path.relative_to(APP_ROOT)) if db_path.is_relative_to(APP_ROOT) else db_path.name,
            "total_records": total,
            "kind_counts": {k: n for k, n in stats},
            "domain_counts": {k: n for k, n in domain_stats},
            "files": [
                {"source": a, "path": b, "bytes": c, "sha256": d, "parsed_records": e, "lines": f}
                for a, b, c, d, e, f in files
            ],
        }
    finally:
        con.close()


def ensure_index() -> dict:
    # Rebuild from the exact bundled source dumps at startup. The SQLite file is a cache,
    # never the source of truth.
    report = index_dumps()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / "dump_audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def query_records(query: str = "", kind: str = "All", domain: str = "All", limit: int = 1000):
    con = open_database()
    try:
        sql = "SELECT kind,symbol,value,source,line,domain FROM records WHERE 1=1"
        args: list[object] = []
        if kind != "All":
            sql += " AND kind=?"
            args.append(kind)
        if domain != "All":
            sql += " AND domain=?"
            args.append(domain)
        if query.strip():
            sql += " AND (symbol LIKE ? OR value LIKE ?)"
            needle = f"%{query.strip()}%"
            args.extend((needle, needle))
        sql += " ORDER BY symbol COLLATE NOCASE LIMIT ?"
        args.append(limit)
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def exact_symbol(symbol: str):
    con = open_database()
    try:
        return con.execute(
            "SELECT kind,symbol,value,source,line,domain FROM records WHERE symbol=? COLLATE NOCASE ORDER BY kind",
            (symbol,),
        ).fetchall()
    finally:
        con.close()


def run_self_test() -> int:
    report = index_dumps()
    expected = {"RVA": 147631, "TYPEINFO": 32811}
    actual = report["kind_counts"]
    for kind, count in expected.items():
        if actual.get(kind, 0) != count:
            print(f"FAIL: {kind} records expected {count}, got {actual.get(kind, 0)}")
            return 1
    checks = {
        "BattleCharacterModel.get_SkeletonModel": "0x926CA0",
        "BattleCharacterModel.get_HitBoxAccess": "0x926CD0",
        "BattleCameraModel.get_Position": "0x97E9F0",
        "PlayerRotationInputModel.SetRotation": "0xC51850",
        "BattleAimTargetUpdater.RaycastTarget": "0xB01920",
    }
    for symbol, wanted in checks.items():
        rows = exact_symbol(symbol)
        values = {r[2] for r in rows if r[0] == "RVA"}
        if wanted not in values:
            print(f"FAIL: {symbol}; wanted {wanted}; found {sorted(values)}")
            return 1
    typeinfo_checks = {
        "Game.Battle.Entities.Player.BattleAssistance.AimAssistModel_TypeInfo": "0x00000001882027C8",
        "Game.Battle.EntityModel.Player.PlayerRotationInputModel_TypeInfo": "0x00000001881747A8",
        "Models.Models.BattleCharacter.BattleCharacterModel_TypeInfo": "0x000000018823FFD0",
    }
    for symbol, wanted in typeinfo_checks.items():
        rows = exact_symbol(symbol)
        values = {r[2] for r in rows if r[0] == "TYPEINFO"}
        if wanted not in values:
            print(f"FAIL: {symbol}; wanted {wanted}; found {sorted(values)}")
            return 1
    print("PASS: exact dump counts, key RVA values and TypeInfo anchors validated.")
    print(json.dumps({"total_records": report["total_records"], "kind_counts": report["kind_counts"]}, indent=2))
    return 0


class OrbitApp:
    BG = "#10151d"
    PANEL = "#17212d"
    PANEL2 = "#202d3b"
    FG = "#e8eef6"
    MUTED = "#9baabc"
    ACCENT = "#62c5b4"
    BORDER = "#314253"

    def __init__(self, root: tk.Tk, report: dict):
        self.root = root
        self.report = report
        self.root.title("AIMS ORBIT | Next Architecture")
        self.root.geometry("1360x860")
        self.root.minsize(1120, 720)
        self.root.configure(bg=self.BG)
        self._style()
        self._build()
        self._refresh_symbols()
        self._refresh_research()
        self._refresh_integrity()

    def _style(self):
        s = ttk.Style()
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", background=self.BG, foreground=self.FG, font=("Segoe UI", 10))
        s.configure("TFrame", background=self.BG)
        s.configure("Panel.TFrame", background=self.PANEL)
        s.configure("TLabel", background=self.BG, foreground=self.FG)
        s.configure("Muted.TLabel", background=self.BG, foreground=self.MUTED)
        s.configure("Panel.TLabel", background=self.PANEL, foreground=self.FG)
        s.configure("PanelMuted.TLabel", background=self.PANEL, foreground=self.MUTED)
        s.configure("Title.TLabel", background=self.BG, foreground=self.ACCENT, font=("Segoe UI Semibold", 21))
        s.configure("TButton", background=self.PANEL2, foreground=self.FG, padding=(11, 7), bordercolor=self.BORDER)
        s.map("TButton", background=[("active", "#2b4053")])
        s.configure("Accent.TButton", background="#24574f", foreground="#effffb", padding=(12, 8))
        s.map("Accent.TButton", background=[("active", "#2e766a")])
        s.configure("TEntry", fieldbackground=self.PANEL2, foreground=self.FG, insertcolor=self.FG, bordercolor=self.BORDER)
        s.configure("TCombobox", fieldbackground=self.PANEL2, foreground=self.FG, background=self.PANEL2, arrowcolor=self.FG)
        s.map("TCombobox", fieldbackground=[("readonly", self.PANEL2)], foreground=[("readonly", self.FG)])
        s.configure("TNotebook", background=self.BG, borderwidth=0)
        s.configure("TNotebook.Tab", background=self.PANEL, foreground=self.MUTED, padding=(18, 10))
        s.map("TNotebook.Tab", background=[("selected", "#24574f")], foreground=[("selected", "#ffffff")])
        s.configure("Treeview", background=self.PANEL, fieldbackground=self.PANEL, foreground=self.FG, rowheight=27, borderwidth=0)
        s.configure("Treeview.Heading", background=self.PANEL2, foreground=self.MUTED, padding=7, relief="flat")
        s.map("Treeview", background=[("selected", "#28544d")], foreground=[("selected", "#ffffff")])

    def _build(self):
        header = tk.Frame(self.root, bg=self.BG, padx=24, pady=18)
        header.pack(fill="x")
        tk.Label(header, text="AIMS ORBIT", bg=self.BG, fg=self.ACCENT, font=("Segoe UI Semibold", 10)).pack(anchor="w")
        tk.Label(header, text="Next architecture  /  offline intelligence core", bg=self.BG, fg=self.FG,
                 font=("Segoe UI Semibold", 22)).pack(anchor="w", pady=(3, 0))
        tk.Label(header, text="Native bootstrap • isolated lab option • dump-driven symbol discovery",
                 bg=self.BG, fg=self.MUTED, font=("Segoe UI", 9)).pack(anchor="w", pady=(5, 0))

        self.tabs = ttk.Notebook(self.root)
        self.tabs.pack(fill="both", expand=True, padx=22, pady=(0, 14))
        self.overview = ttk.Frame(self.tabs, padding=16)
        self.symbols = ttk.Frame(self.tabs, padding=16)
        self.research = ttk.Frame(self.tabs, padding=16)
        self.integrity = ttk.Frame(self.tabs, padding=16)
        self.tabs.add(self.overview, text="Overview")
        self.tabs.add(self.symbols, text="Symbol Explorer")
        self.tabs.add(self.research, text="Game Systems")
        self.tabs.add(self.integrity, text="Dump Integrity")
        self._build_overview()
        self._build_symbol_tab()
        self._build_research_tab()
        self._build_integrity_tab()
        footer = tk.Frame(self.root, bg=self.BG, padx=24, pady=9)
        footer.pack(fill="x")
        tk.Label(footer, text="OFFLINE ANALYSIS  •  NO LIVE PROCESS ATTACHMENT", bg=self.BG, fg=self.MUTED,
                 font=("Segoe UI Semibold", 8)).pack(side="left")
        tk.Label(footer, text="AIMS ORBIT  /  BUILD 0.2 FOUNDATION", bg=self.BG, fg="#72859a",
                 font=("Segoe UI", 8)).pack(side="right")

    def _build_overview(self):
        ttk.Label(self.overview, text="Foundation status", style="Title.TLabel").pack(anchor="w")
        ttk.Label(self.overview, text="The new project is built around your supplied AIMS dumps, not RRTool's game offsets.",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 16))
        cards = tk.Frame(self.overview, bg=self.BG)
        cards.pack(fill="x")
        self.metric_vars = []
        metrics = [
            ("INDEXED RECORDS", str(self.report.get("total_records", 0))),
            ("RVA SYMBOLS", str(self.report.get("kind_counts", {}).get("RVA", 0))),
            ("TYPEINFO ENTRIES", str(self.report.get("kind_counts", {}).get("TYPEINFO", 0))),
            ("SOURCE DUMPS", str(len(self.report.get("files", [])))),
        ]
        for title, value in metrics:
            card = tk.Frame(cards, bg=self.PANEL, padx=18, pady=15, highlightbackground=self.BORDER, highlightthickness=1)
            card.pack(side="left", fill="x", expand=True, padx=(0, 10))
            tk.Label(card, text=title, bg=self.PANEL, fg=self.MUTED, font=("Segoe UI Semibold", 8)).pack(anchor="w")
            tk.Label(card, text=value, bg=self.PANEL, fg=self.FG, font=("Segoe UI Semibold", 23)).pack(anchor="w", pady=(6, 0))
        status = ttk.Frame(self.overview, style="Panel.TFrame", padding=18)
        status.pack(fill="x", pady=(18, 12))
        ttk.Label(status, text="Implementation boundary", style="Panel.TLabel", font=("Segoe UI Semibold", 12)).pack(anchor="w")
        ttk.Label(status, text=(
            "This first build has a native Windows bootstrapper source, a dump-driven SQLite index, and an optional "
            "private Hyper-V lab provisioner. It does not install a kernel driver, alter Windows security settings, "
            "attach to the game, or claim to outrank EAC. The VM is an isolation boundary for development files, "
            "not an anti-cheat compatibility guarantee."
        ), style="Panel.TLabel", wraplength=1120, justify="left").pack(anchor="w", pady=(8, 0))
        nextbox = ttk.Frame(self.overview, style="Panel.TFrame", padding=18)
        nextbox.pack(fill="both", expand=True)
        ttk.Label(nextbox, text="Research direction", style="Panel.TLabel", font=("Segoe UI Semibold", 12)).pack(anchor="w")
        steps = [
            "1. Build the dynamic symbol index from AllDumpedRVA.txt and TYPEINFO_DUMP.txt.",
            "2. Resolve the AIMS game’s own entity, camera, skeleton and hitbox model relationships.",
            "3. Define an AIMS-owned rig schema from verified game data; do not import RRTool's 94-slot rig indices.",
            "4. Prototype geometry and aim-assist mathematics against recorded/synthetic snapshots before any runtime integration.",
            "5. Keep any future game integration within a documented, owner-controlled interface and test EAC compatibility explicitly.",
        ]
        for line in steps:
            ttk.Label(nextbox, text=line, style="Panel.TLabel", wraplength=1120).pack(anchor="w", pady=5)

    def _build_symbol_tab(self):
        top = ttk.Frame(self.symbols)
        top.pack(fill="x", pady=(0, 10))
        self.q_var = tk.StringVar()
        self.kind_var = tk.StringVar(value="All")
        self.domain_var = tk.StringVar(value="All")
        ttk.Label(top, text="Search symbol or value:").pack(side="left")
        entry = ttk.Entry(top, textvariable=self.q_var, width=42)
        entry.pack(side="left", padx=(8, 14))
        entry.bind("<Return>", lambda _e: self._refresh_symbols())
        ttk.Label(top, text="Source:").pack(side="left")
        ttk.Combobox(top, textvariable=self.kind_var, values=["All", "RVA", "TYPEINFO"], state="readonly", width=11).pack(side="left", padx=(7, 12))
        ttk.Label(top, text="Domain:").pack(side="left")
        ttk.Combobox(top, textvariable=self.domain_var, values=["All", "AIM", "ENTITY", "RIG", "CAMERA", "OTHER"], state="readonly", width=12).pack(side="left", padx=(7, 12))
        ttk.Button(top, text="Search", style="Accent.TButton", command=self._refresh_symbols).pack(side="left")
        ttk.Button(top, text="Export CSV", command=self._export_current).pack(side="right")

        cols = ("kind", "symbol", "value", "source", "line", "domain")
        self.symbol_tree = ttk.Treeview(self.symbols, columns=cols, show="headings", height=22)
        widths = {"kind": 82, "symbol": 440, "value": 150, "source": 180, "line": 70, "domain": 90}
        for c in cols:
            self.symbol_tree.heading(c, text=c.upper())
            self.symbol_tree.column(c, width=widths[c], anchor="w")
        yscroll = ttk.Scrollbar(self.symbols, orient="vertical", command=self.symbol_tree.yview)
        self.symbol_tree.configure(yscrollcommand=yscroll.set)
        self.symbol_tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        self.symbol_tree.bind("<<TreeviewSelect>>", self._on_symbol_select)

        bottom = ttk.Frame(self.symbols, style="Panel.TFrame", padding=10)
        bottom.pack(fill="x", pady=(10, 0))
        self.selected_var = tk.StringVar(value="Select a row to inspect its source line.")
        ttk.Label(bottom, textvariable=self.selected_var, style="Panel.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Button(bottom, text="Copy value", command=self._copy_value).pack(side="right")
        self.current_rows = []

    def _build_research_tab(self):
        ttk.Label(self.research, text="AIMS game-system map", style="Title.TLabel").pack(anchor="w")
        ttk.Label(self.research, text="Every value below is resolved from the current bundled dump at index time.",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 12))
        cols = ("group", "symbol", "kind", "value", "status")
        self.research_tree = ttk.Treeview(self.research, columns=cols, show="headings", height=23)
        widths = {"group": 160, "symbol": 520, "kind": 95, "value": 180, "status": 200}
        for c in cols:
            self.research_tree.heading(c, text=c.upper())
            self.research_tree.column(c, width=widths[c], anchor="w")
        self.research_tree.pack(fill="both", expand=True)
        ttk.Label(self.research, text=(
            "RVA = method/address lead from the dump. TYPEINFO = dump-side type metadata address. "
            "Neither is treated as a validated live process address or a field offset."
        ), style="Muted.TLabel", wraplength=1120).pack(anchor="w", pady=(10, 0))

    def _build_integrity_tab(self):
        ttk.Label(self.integrity, text="Dump provenance", style="Title.TLabel").pack(anchor="w")
        ttk.Label(self.integrity, text="The original dump files are preserved byte-for-byte in this project.",
                  style="Muted.TLabel").pack(anchor="w", pady=(4, 14))
        cols = ("source", "bytes", "lines", "records", "sha256")
        self.integrity_tree = ttk.Treeview(self.integrity, columns=cols, show="headings", height=5)
        widths = {"source": 230, "bytes": 110, "lines": 110, "records": 110, "sha256": 700}
        for c in cols:
            self.integrity_tree.heading(c, text=c.upper())
            self.integrity_tree.column(c, width=widths[c], anchor="w")
        self.integrity_tree.pack(fill="x", pady=(0, 14))
        notes = ttk.Frame(self.integrity, style="Panel.TFrame", padding=16)
        notes.pack(fill="both", expand=True)
        ttk.Label(notes, text="Offset discipline", style="Panel.TLabel", font=("Segoe UI Semibold", 12)).pack(anchor="w")
        note_text = (
            "• The current dump is the sole offset source for this build.\n"
            "• PlayerRotationInputModel.SetRotation resolves to 0xC51850 in this dump. An older handoff note recorded 0xC4A800; that older value is not substituted here.\n"
            "• The dump contains RVAs, TypeInfo addresses and symbol names, not a complete verified runtime layout.\n"
            "• No symbol is considered safe to call until executable/module ownership, build identity, signature and runtime behavior are independently verified.\n"
            "• RRTool offsets and its rig indices are not imported into this database."
        )
        ttk.Label(notes, text=note_text, style="Panel.TLabel", justify="left", wraplength=1120).pack(anchor="w", pady=(8, 0))
        ttk.Button(notes, text="Rebuild index from original dumps", style="Accent.TButton", command=self._rebuild_index).pack(anchor="w", pady=(18, 0))

    def _refresh_symbols(self):
        for item in self.symbol_tree.get_children():
            self.symbol_tree.delete(item)
        self.current_rows = query_records(self.q_var.get(), self.kind_var.get(), self.domain_var.get(), limit=3000)
        for row in self.current_rows:
            self.symbol_tree.insert("", "end", values=row)
        self.selected_var.set(f"Showing {len(self.current_rows):,} matching records (limit 3,000). Select a row for details.")

    def _on_symbol_select(self, _event=None):
        selected = self.symbol_tree.selection()
        if not selected:
            return
        values = self.symbol_tree.item(selected[0], "values")
        self.selected_var.set(f"{values[1]}  |  {values[2]}  |  {values[3]} : line {values[4]}  |  {values[5]}")

    def _copy_value(self):
        selected = self.symbol_tree.selection()
        if not selected:
            return
        value = self.symbol_tree.item(selected[0], "values")[2]
        self.root.clipboard_clear()
        self.root.clipboard_append(value)
        self.selected_var.set(f"Copied {value}")

    def _export_current(self):
        if not self.current_rows:
            messagebox.showinfo("Export", "There are no search results to export.")
            return
        out = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")], initialfile="aims_symbols.csv")
        if not out:
            return
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(("kind", "symbol", "value", "source", "line", "domain"))
            w.writerows(self.current_rows)
        messagebox.showinfo("Export", f"Exported {len(self.current_rows)} records.")

    def _refresh_research(self):
        for item in self.research_tree.get_children():
            self.research_tree.delete(item)
        if not RESEARCH_FILE.exists():
            return
        data = json.loads(RESEARCH_FILE.read_text(encoding="utf-8"))
        for group in data.get("groups", []):
            for name in group.get("symbols", []):
                rows = exact_symbol(name)
                if rows:
                    for kind, symbol, value, source, line, domain in rows:
                        self.research_tree.insert("", "end", values=(group["name"], symbol, kind, value, f"Found at line {line}"))
                else:
                    self.research_tree.insert("", "end", values=(group["name"], name, "—", "—", "Not present in current dump"))

    def _refresh_integrity(self):
        for item in self.integrity_tree.get_children():
            self.integrity_tree.delete(item)
        for item in self.report.get("files", []):
            self.integrity_tree.insert("", "end", values=(item["source"], f'{item["bytes"]:,}', f'{item["lines"]:,}',
                                                             f'{item["parsed_records"]:,}', item["sha256"]))

    def _rebuild_index(self):
        try:
            self.report = ensure_index()
            self._refresh_symbols()
            self._refresh_research()
            self._refresh_integrity()
            messagebox.showinfo("Index rebuilt", f"Indexed {self.report['total_records']:,} entries from the two current dumps.")
        except Exception as exc:
            messagebox.showerror("Index error", str(exc))


def main() -> int:
    parser = argparse.ArgumentParser(description="AIMS ORBIT offline dump intelligence core")
    parser.add_argument("--self-test", action="store_true", help="validate dump parser counts and known symbol values")
    parser.add_argument("--index-only", action="store_true", help="build the local SQLite index and JSON audit report")
    args = parser.parse_args()
    if args.self_test:
        return run_self_test()
    report = ensure_index()
    if args.index_only:
        print(json.dumps(report, indent=2))
        return 0
    root = tk.Tk()
    OrbitApp(root, report)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
