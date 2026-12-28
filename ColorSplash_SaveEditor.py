"""
Paper Mario: Color Splash - Save Editor (EU v0, Title ID 000500001F600B00, main.rpx CRC 0xCA6B9A52)

Save format (confirmed from the game's own save code in main.rpx):
  * data00.bin is plain ASCII text, '\n' line endings, no compression.
  * Nested blocks:  "<Name" ... ">"   with  key=value  lines inside.
  * Numbers are 8-digit lowercase hex ("%08x").
  * The <Pouch block is written by Pouch::Serialize (0x022128E0 area):
        hp           <- pouch+0xF4        hp_max       <- pouch+0xF8
        coin         <- pouch+0xFC        use_coin     <- pouch+0x100 (lifetime stat)
        <ink R/Y/B   <- pouch+0x104/0x108/0x10C
        ink_base_max <- pouch+0x110       ink_max      <- pouch+0x114
        <binder      <- pouch+0x118: 99 slots "<0".."<98", each "id=<internal item name>"
                        (CardBag serializer 0x02210A80; an empty slot is item 0 = "IC_COIN")
  * Checksum: the very last 8 characters of the file are "%08x" of a standard CRC-32
    (zlib.crc32) over every byte before them (writer 0x021EDE0C, reader 0x021EE18C).

This editor only changes the lines it needs to, recomputes the CRC and always writes a
timestamped backup first.
"""

import os
import re
import sys
import glob
import shutil
import zlib
import datetime
import subprocess

APP_TITLE = "Paper Mario: Color Splash - Save Editor (EU v0)"
EMPTY_ID = "IC_COIN"          # item ID 0, what the game writes for an empty bag slot
BAG_SLOTS = 99
if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
BACKUP_DIR = os.path.join(HERE, "backups")
APPDATA = os.environ.get("APPDATA", "")
REFERENCE_PATH = os.path.join(HERE, "Card_IDs_Reference.txt")
if not os.path.isfile(REFERENCE_PATH):  # fall back to the copy in the Cemu graphic pack
    REFERENCE_PATH = os.path.join(APPDATA, "Cemu", "graphicPacks",
                                  "PaperMarioColorSplash_Cheats", "Card_IDs_Reference.txt")
SAVE_GLOB = os.path.join(APPDATA, "Cemu", "mlc01", "usr", "save",
                         "00050000", "1f600b00", "user", "*", "data*.bin")

CATEGORY_LABELS = {
    "BATTLE": "Battle",
    "ENEMY": "Enemy",
    "THING": "Thing",
    "THING_REPLICA": "Replica",
}


# --------------------------------------------------------------------------------------
# Card reference
# --------------------------------------------------------------------------------------
class CardInfo:
    __slots__ = ("item_id", "internal", "name", "category", "painted")

    def __init__(self, item_id, internal, name, category, painted):
        self.item_id = item_id
        self.internal = internal
        self.name = name
        self.category = category      # Battle / Enemy / Thing / Replica / Item
        self.painted = painted        # "100%" / "unpainted" / ""

    @property
    def display(self):
        tag = " (painted)" if self.painted == "100%" and self.category != "Thing" else ""
        return f"{self.name}{tag}"


_CARD_LINE = re.compile(
    r"^\s*(\d+)\s+0x[0-9a-fA-F]+\s+(.+?)\s+(100%|unpainted)\s+([A-Z0-9_]+)\s+\d+\s+\d+\s*$")
_OTHER_LINE = re.compile(r"^\s*(\d+)\s+0x[0-9a-fA-F]+\s+(.*?)\s*(ITEM/\S+)\s+([A-Z0-9_]+)\s*$")


def load_reference(path=REFERENCE_PATH):
    """Parse Card_IDs_Reference.txt -> {internal_name: CardInfo}."""
    cards = {}
    if not os.path.isfile(path):
        return cards
    section = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            up = line.strip().upper()
            if up.startswith("BATTLE CARDS"):
                section = "BATTLE"; continue
            if up.startswith("ENEMY CARDS"):
                section = "ENEMY"; continue
            if up.startswith("THING CARD REPLICAS"):
                section = "THING_REPLICA"; continue
            if up.startswith("THING CARDS"):
                section = "THING"; continue
            if up.startswith("OTHER ITEMS"):
                section = "OTHER"; continue
            if section in CATEGORY_LABELS:
                m = _CARD_LINE.match(line)
                if m:
                    cid, name, painted, internal = int(m.group(1)), m.group(2).strip(), m.group(3), m.group(4)
                    cards[internal] = CardInfo(cid, internal, name, CATEGORY_LABELS[section], painted)
            elif section == "OTHER":
                m = _OTHER_LINE.match(line)
                if m:
                    cid, name, internal = int(m.group(1)), m.group(2).strip(), m.group(4)
                    cards[internal] = CardInfo(cid, internal, name or internal, "Item", "")
    return cards


# --------------------------------------------------------------------------------------
# Save file model
# --------------------------------------------------------------------------------------
class SaveError(Exception):
    pass


class ColorSplashSave:
    POUCH_KEYS = ("hp", "hp_max", "coin", "ink_base_max", "ink_max")
    INK_KEYS = ("R", "Y", "B")

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f:
            raw = f.read()
        if len(raw) < 16 or not raw.startswith(b"<Header"):
            raise SaveError("This does not look like a Color Splash save (missing <Header).")
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            raise SaveError("Save contains non-text bytes - unexpected format.")
        stored = text[-8:]
        if not re.fullmatch(r"[0-9a-fA-F]{8}", stored):
            raise SaveError("No 8-digit checksum found at the end of the file.")
        self.body = text[:-8]
        self.stored_crc = stored.lower()
        self.calc_crc = "%08x" % (zlib.crc32(self.body.encode("ascii")) & 0xFFFFFFFF)
        self.checksum_ok = self.stored_crc == self.calc_crc
        self.lines = self.body.split("\n")
        self._index()

    # Locate every line we may edit
    def _index(self):
        L = self.lines
        try:
            start = L.index("<Pouch")
        except ValueError:
            raise SaveError("<Pouch block not found.")
        self.key_line = {}
        self.bag_line = {}
        path = []
        i = start
        while i < len(L):
            ln = L[i]
            if ln.startswith("<"):
                path.append(ln[1:])
            elif ln == ">":
                path.pop()
                if not path:
                    break
            elif "=" in ln:
                k, _ = ln.split("=", 1)
                if path == ["Pouch"] and k in self.POUCH_KEYS:
                    self.key_line[k] = i
                elif path == ["Pouch", "ink"] and k in self.INK_KEYS:
                    self.key_line[k] = i
                elif len(path) == 3 and path[:2] == ["Pouch", "binder"] and k == "id" and path[2].isdigit():
                    self.bag_line[int(path[2])] = i
            i += 1
        missing = [k for k in self.POUCH_KEYS + self.INK_KEYS if k not in self.key_line]
        if missing:
            raise SaveError("Missing Pouch keys: " + ", ".join(missing))
        if sorted(self.bag_line) != list(range(BAG_SLOTS)):
            raise SaveError(f"Card bag has {len(self.bag_line)} slots, expected {BAG_SLOTS}.")

    # Values ---------------------------------------------------------------------------
    def get(self, key):
        return int(self.lines[self.key_line[key]].split("=", 1)[1], 16)

    def set(self, key, value):
        value = int(value)
        if not 0 <= value <= 0x7FFFFFFF:
            raise SaveError(f"{key} out of range")
        self.lines[self.key_line[key]] = f"{key}={value:08x}"

    def get_bag(self):
        return [self.lines[self.bag_line[s]].split("=", 1)[1] for s in range(BAG_SLOTS)]

    def set_bag(self, ids):
        if len(ids) != BAG_SLOTS:
            raise SaveError("Bag must have 99 entries")
        for s, cid in enumerate(ids):
            if not re.fullmatch(r"[A-Z0-9_]+", cid):
                raise SaveError(f"Bad card id in slot {s + 1}: {cid!r}")
            self.lines[self.bag_line[s]] = f"id={cid}"

    # Output ---------------------------------------------------------------------------
    def build_bytes(self):
        body = "\n".join(self.lines).encode("ascii")
        crc = "%08x" % (zlib.crc32(body) & 0xFFFFFFFF)
        return body + crc.encode("ascii")

    def write(self, path=None):
        """Backup the current file, then write atomically. Returns the backup path."""
        path = path or self.path
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = os.path.join(BACKUP_DIR, f"{os.path.basename(path)}.{stamp}.bak")
        shutil.copy2(path, backup)
        data = self.build_bytes()
        tmp = path + ".tmp_editor"
        with open(tmp, "wb") as f:
            f.write(data)
        # verify what we are about to commit
        check = ColorSplashSave(tmp)
        if not check.checksum_ok:
            os.remove(tmp)
            raise SaveError("Internal error: rebuilt file failed its own checksum test.")
        os.replace(tmp, path)
        return backup


def find_saves():
    return sorted(glob.glob(SAVE_GLOB))


def cemu_running():
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Cemu.exe"],
                             capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return "cemu.exe" in out.lower()
    except Exception:
        return False


# --------------------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------------------
def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    cards = load_reference()
    card_list = sorted((c for c in cards.values() if c.category in ("Battle", "Enemy", "Thing", "Replica")),
                       key=lambda c: (("Battle", "Enemy", "Thing", "Replica").index(c.category), c.item_id))

    def describe(internal):
        if internal == EMPTY_ID:
            return ("(empty)", "", "")
        c = cards.get(internal)
        if c is None:
            return (internal, "?", "")
        return (c.display, c.category, f"0x{c.item_id:03X}")

    root = tk.Tk()
    root.title(APP_TITLE)
    root.geometry("1280x780")
    root.minsize(1050, 640)
    style = ttk.Style(root)
    try:
        style.theme_use("vista" if os.name == "nt" else "clam")
    except tk.TclError:
        pass
    style.configure("Treeview", rowheight=22)
    style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))

    state = {"save": None, "bag": [EMPTY_ID] * BAG_SLOTS, "dirty": False}
    status = tk.StringVar(value="Ready.")

    # --- top bar: file selection -----------------------------------------------------
    top = ttk.Frame(root, padding=(10, 8, 10, 4))
    top.pack(fill="x")
    ttk.Label(top, text="Save file:").pack(side="left")
    path_var = tk.StringVar()
    path_combo = ttk.Combobox(top, textvariable=path_var, values=find_saves(), width=110)
    path_combo.pack(side="left", padx=6, fill="x", expand=True)

    def browse():
        start = os.path.dirname(path_var.get()) if path_var.get() else os.path.join(APPDATA, "Cemu")
        p = filedialog.askopenfilename(title="Choose Color Splash save (data00.bin)",
                                       initialdir=start,
                                       filetypes=[("Color Splash save", "data*.bin"), ("All files", "*.*")])
        if p:
            path_var.set(os.path.normpath(p))
            load(path_var.get())

    ttk.Button(top, text="Browse Save File...", command=browse).pack(side="left", padx=2)
    ttk.Button(top, text="Reload", command=lambda: load(path_var.get())).pack(side="left", padx=2)
    path_combo.bind("<<ComboboxSelected>>", lambda e: load(path_var.get()))

    main = ttk.Frame(root, padding=(10, 4, 10, 4))
    main.pack(fill="both", expand=True)
    main.columnconfigure(1, weight=3)
    main.columnconfigure(2, weight=2)
    main.rowconfigure(0, weight=1)

    # --- left: stats -----------------------------------------------------------------
    stats = ttk.LabelFrame(main, text="Mario", padding=10)
    stats.grid(row=0, column=0, sticky="nsw", padx=(0, 8))
    fields = [
        ("coin", "Coins", 0, 9999),
        ("hp", "Current HP", 1, 990),
        ("hp_max", "Max HP", 50, 990),
        ("R", "Red Paint", 0, 9999),
        ("Y", "Yellow Paint", 0, 9999),
        ("B", "Blue Paint", 0, 9999),
        ("ink_max", "Paint Capacity", 1, 9999),
        ("ink_base_max", "Base Capacity", 1, 9999),
    ]
    vars_ = {}
    for r, (key, label, lo, hi) in enumerate(fields):
        ttk.Label(stats, text=label).grid(row=r, column=0, sticky="w", pady=3)
        v = tk.StringVar()
        sp = ttk.Spinbox(stats, from_=lo, to=hi, textvariable=v, width=9)
        sp.grid(row=r, column=1, sticky="e", padx=(8, 0), pady=3)
        ttk.Label(stats, text=f"{lo}-{hi}", foreground="#777").grid(row=r, column=2, sticky="w", padx=4)
        vars_[key] = v
        v.trace_add("write", lambda *a: mark_dirty())

    keep_cap = tk.BooleanVar(value=True)
    ttk.Checkbutton(stats, text="Keep capacity after load\n(adjust Base by the same amount)",
                    variable=keep_cap).grid(row=len(fields), column=0, columnspan=3, sticky="w", pady=(10, 2))
    ttk.Button(stats, text="Max everything", command=lambda: max_all()).grid(
        row=len(fields) + 1, column=0, columnspan=3, sticky="we", pady=(8, 2))
    ttk.Label(stats, foreground="#666", wraplength=230, justify="left",
              text="Paint above capacity is clamped by the game.\n"
                   "Capacity = Base + hammer bonus; the game recalculates it when the save loads.").grid(
        row=len(fields) + 2, column=0, columnspan=3, sticky="w", pady=(8, 0))
    info_var = tk.StringVar(value="")
    ttk.Label(stats, textvariable=info_var, foreground="#246", wraplength=230, justify="left").grid(
        row=len(fields) + 3, column=0, columnspan=3, sticky="w", pady=(12, 0))

    # --- middle: bag -----------------------------------------------------------------
    bagf = ttk.LabelFrame(main, text="Card Bag (99 slots)  -  Ctrl/Shift-click to select several", padding=6)
    bagf.grid(row=0, column=1, sticky="nsew", padx=(0, 8))
    bagf.rowconfigure(0, weight=1)
    bagf.columnconfigure(0, weight=1)
    bag_tree = ttk.Treeview(bagf, columns=("slot", "name", "cat", "hex"), show="headings", selectmode="extended")
    for col, txt, w, anc in (("slot", "Slot", 50, "center"), ("name", "Card", 230, "w"),
                             ("cat", "Category", 80, "w"), ("hex", "Hex ID", 70, "center")):
        bag_tree.heading(col, text=txt)
        bag_tree.column(col, width=w, anchor=anc, stretch=(col == "name"))
    bag_tree.grid(row=0, column=0, sticky="nsew")
    sb = ttk.Scrollbar(bagf, orient="vertical", command=bag_tree.yview)
    sb.grid(row=0, column=1, sticky="ns")
    bag_tree.configure(yscrollcommand=sb.set)
    bag_tree.tag_configure("empty", foreground="#999")
    bag_count = tk.StringVar(value="")
    ttk.Label(bagf, textvariable=bag_count).grid(row=1, column=0, sticky="w", pady=(4, 0))

    # --- right: picker ---------------------------------------------------------------
    pick = ttk.LabelFrame(main, text="Card Picker", padding=6)
    pick.grid(row=0, column=2, sticky="nsew")
    pick.rowconfigure(2, weight=1)
    pick.columnconfigure(0, weight=1)
    frow = ttk.Frame(pick)
    frow.grid(row=0, column=0, columnspan=2, sticky="we")
    ttk.Label(frow, text="Search:").pack(side="left")
    search_var = tk.StringVar()
    se = ttk.Entry(frow, textvariable=search_var)
    se.pack(side="left", fill="x", expand=True, padx=4)
    cat_var = tk.StringVar(value="All")
    crow = ttk.Frame(pick)
    crow.grid(row=1, column=0, columnspan=2, sticky="w", pady=4)
    for c in ("All", "Battle", "Enemy", "Thing", "Replica"):
        ttk.Radiobutton(crow, text=c, value=c, variable=cat_var, command=lambda: refresh_picker()).pack(side="left", padx=2)
    painted_only = tk.BooleanVar(value=False)
    ttk.Checkbutton(crow, text="Painted only", variable=painted_only,
                    command=lambda: refresh_picker()).pack(side="left", padx=8)

    pick_tree = ttk.Treeview(pick, columns=("name", "cat", "hex"), show="headings", selectmode="browse")
    for col, txt, w, anc in (("name", "Card", 220, "w"), ("cat", "Category", 75, "w"), ("hex", "Hex ID", 65, "center")):
        pick_tree.heading(col, text=txt)
        pick_tree.column(col, width=w, anchor=anc, stretch=(col == "name"))
    pick_tree.grid(row=2, column=0, sticky="nsew")
    sb2 = ttk.Scrollbar(pick, orient="vertical", command=pick_tree.yview)
    sb2.grid(row=2, column=1, sticky="ns")
    pick_tree.configure(yscrollcommand=sb2.set)

    btns = ttk.Frame(pick)
    btns.grid(row=3, column=0, columnspan=2, sticky="we", pady=(6, 0))
    for i in range(2):
        btns.columnconfigure(i, weight=1)

    # --- bottom bar ------------------------------------------------------------------
    bottom = ttk.Frame(root, padding=(10, 4, 10, 8))
    bottom.pack(fill="x")
    compact_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(bottom, text="Move cards to the front of the bag when saving (like the game does)",
                    variable=compact_var).pack(side="left")
    save_btn = ttk.Button(bottom, text="Save Changes", style="Accent.TButton", command=lambda: save())
    save_btn.pack(side="right")
    ttk.Label(root, textvariable=status, relief="sunken", anchor="w", padding=(8, 2)).pack(fill="x", side="bottom")

    # --- logic -----------------------------------------------------------------------
    loading = {"on": False}

    def mark_dirty():
        if not loading["on"] and state["save"] is not None:
            state["dirty"] = True
            root.title(APP_TITLE + "  *unsaved*")

    def refresh_bag(keep_sel=None):
        bag_tree.delete(*bag_tree.get_children())
        for s, cid in enumerate(state["bag"]):
            name, cat, hx = describe(cid)
            bag_tree.insert("", "end", iid=str(s), values=(s + 1, name, cat, hx),
                            tags=("empty",) if cid == EMPTY_ID else ())
        used = sum(1 for c in state["bag"] if c != EMPTY_ID)
        bag_count.set(f"{used} / {BAG_SLOTS} slots used")
        if keep_sel:
            bag_tree.selection_set([i for i in keep_sel if bag_tree.exists(i)])

    def refresh_picker(*_):
        q = search_var.get().strip().lower()
        cat = cat_var.get()
        pick_tree.delete(*pick_tree.get_children())
        for c in card_list:
            if cat != "All" and c.category != cat:
                continue
            if painted_only.get() and c.painted != "100%":
                continue
            if q and q not in c.display.lower() and q not in c.internal.lower() and q != str(c.item_id) \
                    and q not in f"0x{c.item_id:03x}":
                continue
            pick_tree.insert("", "end", iid=c.internal, values=(c.display, c.category, f"0x{c.item_id:03X}"))

    search_var.trace_add("write", refresh_picker)

    def chosen_card():
        sel = pick_tree.selection()
        if not sel:
            messagebox.showinfo(APP_TITLE, "Pick a card in the Card Picker first.")
            return None
        return sel[0]

    def selected_slots():
        return sorted(int(i) for i in bag_tree.selection())

    def set_selected():
        cid = chosen_card()
        slots = selected_slots()
        if cid is None:
            return
        if not slots:
            messagebox.showinfo(APP_TITLE, "Select one or more slots in the Card Bag first.")
            return
        for s in slots:
            state["bag"][s] = cid
        mark_dirty(); refresh_bag([str(s) for s in slots])
        status.set(f"Set {len(slots)} slot(s) to {describe(cid)[0]}.")

    def fill_empty():
        cid = chosen_card()
        if cid is None:
            return
        n = 0
        for s in range(BAG_SLOTS):
            if state["bag"][s] == EMPTY_ID:
                state["bag"][s] = cid; n += 1
        mark_dirty(); refresh_bag()
        status.set(f"Filled {n} empty slot(s) with {describe(cid)[0]}.")

    def clear_selected():
        slots = selected_slots()
        if not slots:
            messagebox.showinfo(APP_TITLE, "Select one or more slots in the Card Bag first.")
            return
        for s in slots:
            state["bag"][s] = EMPTY_ID
        mark_dirty(); refresh_bag([str(s) for s in slots])
        status.set(f"Cleared {len(slots)} slot(s).")

    def clear_bag():
        if messagebox.askyesno(APP_TITLE, "Remove ALL cards from the bag?\n(Nothing is written until you click Save Changes.)"):
            state["bag"] = [EMPTY_ID] * BAG_SLOTS
            mark_dirty(); refresh_bag()
            status.set("Bag cleared (not saved yet).")

    for i, (txt, fn) in enumerate((("Set Selected Slot(s)", set_selected), ("Fill All Empty Slots", fill_empty),
                                   ("Clear Selected Slot(s)", clear_selected), ("Clear Entire Bag", clear_bag))):
        ttk.Button(btns, text=txt, command=fn).grid(row=i // 2, column=i % 2, sticky="we", padx=2, pady=2)
    pick_tree.bind("<Double-1>", lambda e: set_selected())
    bag_tree.bind("<Delete>", lambda e: clear_selected())

    def max_all():
        cap = max(_int(vars_["ink_max"].get(), 0), 999)
        vars_["coin"].set("9999")
        vars_["hp_max"].set("990"); vars_["hp"].set("990")
        vars_["ink_max"].set(str(cap))
        for k in ("R", "Y", "B"):
            vars_[k].set(str(cap))

    def _int(s, default=None):
        try:
            return int(str(s).strip())
        except ValueError:
            return default

    def load(path):
        if state["dirty"] and state["save"] is not None:
            if not messagebox.askyesno(APP_TITLE, "Discard unsaved changes?"):
                return
        if not path or not os.path.isfile(path):
            status.set("Save file not found - use Browse Save File.")
            return
        try:
            sv = ColorSplashSave(path)
        except (OSError, SaveError) as e:
            messagebox.showerror(APP_TITLE, f"Could not read save:\n{e}")
            return
        loading["on"] = True
        state["save"] = sv
        state["bag"] = sv.get_bag()
        for k in vars_:
            vars_[k].set(str(sv.get(k)))
        loading["on"] = False
        state["dirty"] = False
        state["loaded_ink_max"] = sv.get("ink_max")
        root.title(APP_TITLE)
        refresh_bag()
        crc = "OK" if sv.checksum_ok else f"MISMATCH (stored {sv.stored_crc}, calc {sv.calc_crc})"
        hdr = {}
        for ln in sv.lines[:12]:
            if "=" in ln:
                k, v = ln.split("=", 1); hdr[k] = v
        try:
            playtime = f"{int(hdr.get('playHour', '0'), 16)}h {int(hdr.get('playMin', '0'), 16):02d}m"
        except ValueError:
            playtime = "?"
        info_var.set(f"Area: {hdr.get('courseName', '?')}\nPlay time: {playtime}\n"
                     f"Checksum: {crc}\nModified: {datetime.datetime.fromtimestamp(os.path.getmtime(path)):%Y-%m-%d %H:%M}")
        status.set(f"Loaded {path}")

    def save():
        sv = state["save"]
        if sv is None:
            messagebox.showinfo(APP_TITLE, "Load a save file first.")
            return
        vals = {}
        for key, label, lo, hi in fields:
            v = _int(vars_[key].get())
            if v is None or not lo <= v <= hi:
                messagebox.showerror(APP_TITLE, f"{label} must be a whole number between {lo} and {hi}.")
                return
            vals[key] = v
        if vals["hp"] > vals["hp_max"]:
            messagebox.showerror(APP_TITLE, "Current HP cannot be higher than Max HP.")
            return
        if keep_cap.get():
            delta = vals["ink_max"] - state.get("loaded_ink_max", vals["ink_max"])
            if delta and vars_["ink_base_max"].get() == str(sv.get("ink_base_max")):
                vals["ink_base_max"] = max(1, sv.get("ink_base_max") + delta)
        over = [k for k in ("R", "Y", "B") if vals[k] > vals["ink_max"]]
        if over and not messagebox.askyesno(APP_TITLE, "Some paint is above Paint Capacity; the game will cap it.\nSave anyway?"):
            return
        if cemu_running() and not messagebox.askyesno(
                APP_TITLE, "Cemu is running. If Color Splash is open it may overwrite this save "
                           "the next time it saves.\n\nBest: close the game first. Save anyway?"):
            return
        bag = list(state["bag"])
        if compact_var.get():
            cards_only = [c for c in bag if c != EMPTY_ID]
            bag = cards_only + [EMPTY_ID] * (BAG_SLOTS - len(cards_only))
        try:
            for k, v in vals.items():
                sv.set(k, v)
            sv.set_bag(bag)
            backup = sv.write()
        except (OSError, SaveError) as e:
            messagebox.showerror(APP_TITLE, f"Save failed - your file was not changed.\n\n{e}")
            return
        state["dirty"] = False
        load_path = sv.path
        state["save"] = None
        load(load_path)
        status.set(f"Saved with new checksum. Backup: {backup}")
        messagebox.showinfo(APP_TITLE, f"Saved!\n\nBackup of the previous file:\n{backup}")

    def on_close():
        if state["dirty"] and not messagebox.askyesno(APP_TITLE, "You have unsaved changes. Quit anyway?"):
            return
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    refresh_picker()
    if not cards:
        messagebox.showwarning(APP_TITLE, f"Card list not found:\n{REFERENCE_PATH}\n\nInternal names will be shown instead.")
    saves = find_saves()
    if saves:
        newest = max(saves, key=os.path.getmtime)
        path_var.set(os.path.normpath(newest))
        load(path_var.get())
    else:
        status.set("No Cemu save found automatically - use Browse Save File.")
    root.mainloop()


# --------------------------------------------------------------------------------------
# Read-only self test:  python ColorSplash_SaveEditor.py --selftest [save]
# --------------------------------------------------------------------------------------
def selftest(path=None):
    cards = load_reference()
    kinds = {}
    for c in cards.values():
        kinds[c.category] = kinds.get(c.category, 0) + 1
    print(f"Reference: {len(cards)} entries {kinds}")
    path = path or (find_saves() or [None])[0]
    print("Save:", path)
    sv = ColorSplashSave(path)
    print(f"Checksum stored={sv.stored_crc} calculated={sv.calc_crc} ok={sv.checksum_ok}")
    for k in ("coin", "hp", "hp_max", "R", "Y", "B", "ink_base_max", "ink_max"):
        print(f"  {k:13s} = {sv.get(k)}")
    bag = sv.get_bag()
    used = [(i + 1, b) for i, b in enumerate(bag) if b != EMPTY_ID]
    print(f"  bag: {len(used)}/{BAG_SLOTS} used")
    for slot, b in used:
        c = cards.get(b)
        print(f"    slot {slot:2d}: {b:28s} -> {c.display + ' [' + c.category + ', 0x%03X]' % c.item_id if c else 'UNKNOWN'}")
    original = open(path, "rb").read()
    rebuilt = sv.build_bytes()
    print("Unmodified rebuild is byte-identical:", rebuilt == original)
    # in-memory edit round trip (nothing is written)
    sv.set("coin", 9999)
    sv.set_bag(["PNL_JUMP_100"] + bag[1:])
    data = sv.build_bytes()
    body, crc = data[:-8], data[-8:].decode()
    print("Edited copy checksum valid:", "%08x" % (zlib.crc32(body) & 0xFFFFFFFF) == crc,
          "| size delta:", len(data) - len(original))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        run_gui()
