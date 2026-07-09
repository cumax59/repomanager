import os
import hashlib
import json
import time
import threading
import logging
import ctypes
import platform
import shutil
import unicodedata
import concurrent.futures
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

# --- Hardcoded Optimization Parameters ---
CHUNK_SIZE = 65536  # 64KB
HASH_SIZE = 32      # 256-bit

IS_MAC = platform.system() == "Darwin"
MONO_FONT = ("Menlo", 12) if IS_MAC else ("Consolas", 10)

# 掃描時略過的系統雜訊（macOS 的 .DS_Store/AppleDouble、Windows 的 Thumbs.db）
# 以及本工具自己的垃圾桶目錄
IGNORED_DIR_NAMES = {".trash_bin"}

def is_ignored_file(fname):
    return fname in (".DS_Store", "Thumbs.db") or fname.startswith("._")

def norm_rel_path(path_str):
    """Normalize a relative path read from a snapshot/plan/result JSON.

    Old Windows-era files store backslash separators, and macOS reports NFD
    Unicode filenames — unify both to '/' + NFC so JSONs created on either OS
    keep working and diff correctly against each other.
    """
    return unicodedata.normalize("NFC", path_str.replace("\\", "/"))

def button_opts(**kwargs):
    """macOS's Aqua theme ignores bg= on tk.Button while still applying fg=,
    which would leave white text on a native white button — drop colors there."""
    if IS_MAC:
        kwargs.pop("bg", None)
        kwargs.pop("fg", None)
    return kwargs

class TextRedirector:
    """Redirects print or logging statements dynamically into a specific Tkinter ScrolledText widget."""
    def __init__(self, text_widget):
        self.text_widget = text_widget

    def write(self, str_input):
        self.text_widget.config(state=tk.NORMAL)
        if '\r' in str_input:
            self.text_widget.delete("insert linestart", "insert lineend")
            self.text_widget.insert(tk.END, str_input.replace('\r', ''))
        else:
            self.text_widget.insert(tk.END, str_input)
        self.text_widget.see(tk.END)
        self.text_widget.config(state=tk.DISABLED)

    def flush(self):
        pass


class TkLoggingHandler(logging.Handler):
    """Custom logging handler to route backend executor log streams into our UI log console."""
    def __init__(self, text_widget):
        super().__init__()
        self.redirector = TextRedirector(text_widget)

    def emit(self, record):
        msg = self.format(record) + '\n'
        self.redirector.write(msg)


class GeminiRepoStudio:
    def __init__(self, root):
        self.root = root
        self.root.title("GeminiRepo Studio - 綜合整合管理端")
        self.root.geometry("850x750")
        self.root.minsize(750, 600)
        
        self.is_running = False

        # Centralized Notebook Tab Management Layout Control
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        self._init_snapshot_tab()
        self._init_analyzer_tab()
        self._init_executor_tab()
        self._init_dedupe_tab()

    # ==========================================
    # TAB 1: SNAPSHOT GENERATOR & INTEGRITY CHECKER
    # ==========================================
    def _init_snapshot_tab(self):
        self.snap_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.snap_tab, text=" 📂 快照生成與校驗 ")

        config_frame = ttk.LabelFrame(self.snap_tab, text=" 掃描與校驗設定 ", padding=10)
        config_frame.pack(fill=tk.X, padx=15, pady=10)

        self.snap_src_var = tk.StringVar()
        self.snap_out_var = tk.StringVar(value="repo_snapshot.json")
        self.snap_force_var = tk.BooleanVar(value=False)
        self.snap_workers_var = tk.IntVar(value=min(8, os.cpu_count() or 4))

        tk.Label(config_frame, text="目標目錄:").grid(row=0, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.snap_src_var, width=50).grid(row=0, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="瀏覽...", command=lambda: self._browse_dir(self.snap_src_var)).grid(row=0, column=2, padx=5)

        tk.Label(config_frame, text="快照檔案路徑:").grid(row=1, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.snap_out_var, width=50).grid(row=1, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="選擇/另存...", command=lambda: self._browse_save(self.snap_out_var)).grid(row=1, column=2, padx=5)

        tk.Label(config_frame, text="雜湊執行緒數:").grid(row=2, column=0, sticky=tk.W, pady=5)
        ttk.Spinbox(config_frame, from_=1, to=32, textvariable=self.snap_workers_var, width=5).grid(row=2, column=1, padx=5, sticky=tk.W)
        tk.Label(config_frame, text="💡 SSD/NVMe 可調高 (4-8 加速明顯)；傳統機械式硬碟 (HDD) 建議調低 (1-2)，過多執行緒會造成尋道效能下降。",
                 fg="#666666", font=("Arial", 8)).grid(row=3, column=0, columnspan=3, sticky=tk.W, pady=(0, 5))
        config_frame.columnconfigure(1, weight=1)

        action_frame = tk.Frame(self.snap_tab)
        action_frame.pack(fill=tk.X, padx=15, pady=5)
        tk.Checkbutton(action_frame, text="強制完整掃描 (忽略舊快照)", variable=self.snap_force_var).pack(side=tk.LEFT, pady=5)
        
        # 整合核心：在同一個橫列右側放置「快照生成」與「完整性校驗」兩個功能按鈕
        self.snap_btn = tk.Button(action_frame, text="🚀 開始執行掃描", font=("Arial", 10, "bold"), padx=12, command=self._start_snapshot_thread, **button_opts(bg="#107C41", fg="white"))
        self.snap_btn.pack(side=tk.RIGHT, padx=5, pady=5)

        self.check_btn = tk.Button(action_frame, text="🔍 檢查檔案完整性", font=("Arial", 10, "bold"), padx=12, command=self._start_integrity_thread, **button_opts(bg="#7B287D", fg="white"))
        self.check_btn.pack(side=tk.RIGHT, padx=5, pady=5)

        self.snap_progress = ttk.Progressbar(self.snap_tab, mode='indeterminate')
        self.snap_progress.pack(fill=tk.X, padx=15, pady=5)

        log_frame = ttk.LabelFrame(self.snap_tab, text=" 執行日誌輸出 ", padding=5)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=15, pady=10)
        self.snap_log = ScrolledText(log_frame, state=tk.DISABLED, wrap=tk.WORD, bg="#1E1E1E", fg="#F1F1F1", font=MONO_FONT)
        self.snap_log.pack(fill=tk.BOTH, expand=True)

    # ==========================================
    # TAB 2: SYNC ANALYZER COMPONENT
    # ==========================================
    def _init_analyzer_tab(self):
        self.analyze_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.analyze_tab, text=" 📊 差異比對分析器 ")

        tip_frame = ttk.LabelFrame(self.analyze_tab, text=" 💡 觀念提示 (以更新外接硬碟 Master 為例) ", padding=10)
        tip_frame.pack(fill=tk.X, padx=15, pady=5)
        tip_msg = ("來源端 (Source)：您的電腦本地資料夾 (新異動/新相片所在之處)\n"
                   "目標端 (Destination)：您的行動硬碟 (即將接收更新的 Master 庫)")
        tk.Label(tip_frame, text=tip_msg, justify=tk.LEFT, fg="#005A9E", font=("Arial", 9, "bold")).pack(anchor=tk.W)

        config_frame = ttk.LabelFrame(self.analyze_tab, text=" 比對設定 ", padding=10)
        config_frame.pack(fill=tk.X, padx=15, pady=5)

        self.ana_src_var = tk.StringVar()
        self.ana_dst_var = tk.StringVar()
        self.ana_out_var = tk.StringVar(value="sync_plan.json")

        tk.Label(config_frame, text="來源端快照 (Source JSON):").grid(row=0, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.ana_src_var, width=50).grid(row=0, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="選擇...", command=lambda: self._browse_open(self.ana_src_var)).grid(row=0, column=2, padx=5)

        tk.Label(config_frame, text="目標端快照 (Dest JSON):").grid(row=1, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.ana_dst_var, width=50).grid(row=1, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="選擇...", command=lambda: self._browse_open(self.ana_dst_var)).grid(row=1, column=2, padx=5)

        tk.Label(config_frame, text="輸出同步計畫 (Plan JSON):").grid(row=2, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.ana_out_var, width=50).grid(row=2, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="另存為...", command=lambda: self._browse_save(self.ana_out_var)).grid(row=2, column=2, padx=5)
        config_frame.columnconfigure(1, weight=1)

        action_frame = tk.Frame(self.analyze_tab)
        action_frame.pack(fill=tk.X, padx=15, pady=5)
        
        self.ana_btn = tk.Button(action_frame, text="🔍 進行差異比對分析", font=("Arial", 10, "bold"), padx=15, command=self._start_analyzer_thread, **button_opts(bg="#106EBE", fg="white"))
        self.ana_btn.pack(side=tk.RIGHT, pady=5)

        self.ana_progress = ttk.Progressbar(self.analyze_tab, mode='indeterminate')
        self.ana_progress.pack(fill=tk.X, padx=15, pady=5)

        report_frame = ttk.LabelFrame(self.analyze_tab, text=" 同步分析報告輸出 ", padding=5)
        report_frame.pack(fill=tk.BOTH, expand=True, padx=15, pady=10)
        self.ana_log = ScrolledText(report_frame, state=tk.DISABLED, wrap=tk.WORD, bg="#1E1E1E", fg="#F1F1F1", font=MONO_FONT)
        self.ana_log.pack(fill=tk.BOTH, expand=True)

    # ==========================================
    # TAB 3: PHYSICAL SYNC EXECUTOR COMPONENT
    # ==========================================
    def _init_executor_tab(self):
        self.exec_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.exec_tab, text=" 🚚 實體同步執行器 ")

        tip_frame = ttk.LabelFrame(self.exec_tab, text=" 💡 觀念提示 (以更新外接硬碟 Master 為例) ", padding=10)
        tip_frame.pack(fill=tk.X, padx=15, pady=5)
        tip_msg = ("來源端 (Source Root)：您的電腦本地資料夾 (新異動/新相片所在之處)\n"
                   "目標端 (Destination Root)：您的行動硬碟 (即將接收更新的 Master 庫，此處會被實體寫入與異動！)")
        tk.Label(tip_frame, text=tip_msg, justify=tk.LEFT, fg="#A73322", font=("Arial", 9, "bold")).pack(anchor=tk.W)

        config_frame = ttk.LabelFrame(self.exec_tab, text=" 執行環境佈局 ", padding=10)
        config_frame.pack(fill=tk.X, padx=15, pady=5)

        self.exe_plan_var = tk.StringVar(value="sync_plan.json")
        self.exe_src_root = tk.StringVar()
        self.exe_dst_root = tk.StringVar()
        self.exe_dry_run  = tk.BooleanVar(value=True)

        tk.Label(config_frame, text="同步計畫檔 (Plan JSON):").grid(row=0, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.exe_plan_var, width=50).grid(row=0, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="選擇...", command=lambda: self._browse_open(self.exe_plan_var)).grid(row=0, column=2, padx=5)

        tk.Label(config_frame, text="來源數據根目錄 (Source):").grid(row=1, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.exe_src_root, width=50).grid(row=1, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="瀏覽...", command=lambda: self._browse_dir(self.exe_src_root)).grid(row=1, column=2, padx=5)

        tk.Label(config_frame, text="目標數據根目錄 (Dest):").grid(row=2, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.exe_dst_root, width=50).grid(row=2, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="瀏覽...", command=lambda: self._browse_dir(self.exe_dst_root)).grid(row=2, column=2, padx=5)
        config_frame.columnconfigure(1, weight=1)

        action_frame = tk.Frame(self.exec_tab)
        action_frame.pack(fill=tk.X, padx=15, pady=5)
        
        tk.Checkbutton(action_frame, text="啟用預演模式 (Dry Run - 不寫入檔案)", variable=self.exe_dry_run, 
                       command=self._update_executor_btn_ui, font=("Arial", 9, "bold"), fg="#D83B01").pack(side=tk.LEFT, pady=5)
        
        self.exe_btn = tk.Button(action_frame, text="📢 執行同步預演", font=("Arial", 10, "bold"), padx=15, command=self._start_executor_thread, **button_opts(bg="#7A7A7A", fg="white"))
        self.exe_btn.pack(side=tk.RIGHT, pady=5)
        self._update_executor_btn_ui()

        self.exe_progress = ttk.Progressbar(self.exec_tab, mode='indeterminate')
        self.exe_progress.pack(fill=tk.X, padx=15, pady=5)

        output_frame = ttk.LabelFrame(self.exec_tab, text=" 實體執行防禦追蹤日誌 ", padding=5)
        output_frame.pack(fill=tk.BOTH, expand=True, padx=15, pady=10)
        self.exe_log = ScrolledText(output_frame, state=tk.DISABLED, wrap=tk.WORD, bg="#1E1E1E", fg="#F1F1F1", font=MONO_FONT)
        self.exe_log.pack(fill=tk.BOTH, expand=True)

    def _update_executor_btn_ui(self):
        if self.exe_dry_run.get():
            self.exe_btn.config(text="📢 執行同步預演 (Dry Run)", **button_opts(bg="#7A7A7A"))
        else:
            self.exe_btn.config(text="⚠️ 確定寫入！執行實體同步", **button_opts(bg="#D83B01"))

    # ==========================================
    # TAB 4: DUPLICATE FILE FINDER COMPONENT
    # ==========================================
    def _init_dedupe_tab(self):
        self.dedupe_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.dedupe_tab, text=" 🧬 搜尋重覆檔案 ")

        config_frame = ttk.LabelFrame(self.dedupe_tab, text=" 搜尋設定 ", padding=10)
        config_frame.pack(fill=tk.X, padx=15, pady=10)

        self.dup_snapshot_var = tk.StringVar()
        self.dup_src_var = tk.StringVar()
        self.dup_out_var = tk.StringVar(value="duplicate_result.json")

        tk.Label(config_frame, text="快照檔案路徑:").grid(row=0, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.dup_snapshot_var, width=50).grid(row=0, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="選擇...", command=lambda: self._browse_open(self.dup_snapshot_var)).grid(row=0, column=2, padx=5)

        tk.Label(config_frame, text="來源目錄:").grid(row=1, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.dup_src_var, width=50).grid(row=1, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="瀏覽...", command=lambda: self._browse_dir(self.dup_src_var)).grid(row=1, column=2, padx=5)

        tk.Label(config_frame, text="輸出搜尋結果:").grid(row=2, column=0, sticky=tk.W, pady=5)
        tk.Entry(config_frame, textvariable=self.dup_out_var, width=50).grid(row=2, column=1, padx=5, sticky=tk.EW)
        tk.Button(config_frame, text="另存為...", command=lambda: self._browse_save(self.dup_out_var)).grid(row=2, column=2, padx=5)
        config_frame.columnconfigure(1, weight=1)

        action_frame = tk.Frame(self.dedupe_tab)
        action_frame.pack(fill=tk.X, padx=15, pady=5)

        self.dup_btn = tk.Button(action_frame, text="🔁 開始尋找重覆檔案", font=("Arial", 10, "bold"), padx=12, command=self._start_dedupe_thread, **button_opts(bg="#CA5010", fg="white"))
        self.dup_btn.pack(side=tk.RIGHT, padx=5, pady=5)

        self.dup_delete_btn = tk.Button(action_frame, text="🗑️ 刪除重覆檔案", font=("Arial", 10, "bold"), padx=12, command=self._start_dedupe_delete_thread, **button_opts(bg="#A4262C", fg="white"))
        self.dup_delete_btn.pack(side=tk.RIGHT, padx=5, pady=5)

        self.dup_progress = ttk.Progressbar(self.dedupe_tab, mode='indeterminate')
        self.dup_progress.pack(fill=tk.X, padx=15, pady=5)

        log_frame = ttk.LabelFrame(self.dedupe_tab, text=" 執行日誌輸出 ", padding=5)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=15, pady=10)
        self.dup_log = ScrolledText(log_frame, state=tk.DISABLED, wrap=tk.WORD, bg="#1E1E1E", fg="#F1F1F1", font=MONO_FONT)
        self.dup_log.pack(fill=tk.BOTH, expand=True)

    # ==========================================
    # FILE BROWSING SHARED HELPER UTILITIES
    # ==========================================
    def _browse_dir(self, var_target):
        directory = filedialog.askdirectory()
        if directory: var_target.set(os.path.normpath(directory))

    def _browse_open(self, var_target):
        file_path = filedialog.askopenfilename(filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")])
        if file_path: var_target.set(os.path.normpath(file_path))

    def _browse_save(self, var_target):
        file_path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON Files", "*.json"), ("All Files", "*.*")])
        if file_path: var_target.set(os.path.normpath(file_path))

    # ==========================================
    # WORKER SUBTHREAD DISPATCH POOL MANAGEMENT
    # ==========================================
    def _start_snapshot_thread(self):
        src_path = self.snap_src_var.get().strip()
        output_json = self.snap_out_var.get().strip()
        if not src_path or not os.path.isdir(src_path):
            messagebox.showerror("錯誤", "請先選擇有效的目標掃描目錄！")
            return
        if self.is_running: return

        self.is_running = True
        self.snap_btn.config(state=tk.DISABLED, **button_opts(bg="#cccccc"))
        self.check_btn.config(state=tk.DISABLED)
        self.snap_progress.start(10)
        self.snap_log.config(state=tk.NORMAL); self.snap_log.delete(1.0, tk.END); self.snap_log.config(state=tk.DISABLED)

        logger = TextRedirector(self.snap_log)
        threading.Thread(target=self._run_snapshot_logic, args=(src_path, output_json, self.snap_force_var.get(), logger, self.snap_workers_var.get()), daemon=True).start()

    def _start_integrity_thread(self):
        """Validates variables and triggers the Integrity Checker background worker."""
        snapshot_json = self.snap_out_var.get().strip()
        if not os.path.exists(snapshot_json):
            messagebox.showerror("錯誤", "找不到快照檔案！完整性校驗需要讀取有效的快照 JSON 記錄。")
            return
        if self.is_running: return

        self.is_running = True
        self.snap_btn.config(state=tk.DISABLED)
        self.check_btn.config(state=tk.DISABLED, **button_opts(bg="#cccccc"))
        self.snap_progress.start(10)
        self.snap_log.config(state=tk.NORMAL); self.snap_log.delete(1.0, tk.END); self.snap_log.config(state=tk.DISABLED)

        logger = TextRedirector(self.snap_log)
        threading.Thread(target=self._run_integrity_logic, args=(snapshot_json, logger, self.snap_workers_var.get()), daemon=True).start()

    def _start_analyzer_thread(self):
        s_path = self.ana_src_var.get().strip()
        d_path = self.ana_dst_var.get().strip()
        out_plan = self.ana_out_var.get().strip()
        if not os.path.exists(s_path) or not os.path.exists(d_path):
            messagebox.showerror("錯誤", "請確認來源端與目標端的快照 JSON 檔案皆存在！")
            return
        if self.is_running: return

        self.is_running = True
        self.ana_btn.config(state=tk.DISABLED, **button_opts(bg="#cccccc"))
        self.ana_progress.start(10)
        self.ana_log.config(state=tk.NORMAL); self.ana_log.delete(1.0, tk.END); self.ana_log.config(state=tk.DISABLED)

        logger = TextRedirector(self.ana_log)
        threading.Thread(target=self._run_analyzer_logic, args=(s_path, d_path, out_plan, logger), daemon=True).start()

    def _start_executor_thread(self):
        plan_path = self.exe_plan_var.get().strip()
        src_root = self.exe_src_root.get().strip()
        dst_root = self.exe_dst_root.get().strip()

        if not os.path.exists(plan_path):
            messagebox.showerror("錯誤", "找不到指定的同步計畫 JSON 檔案！")
            return
        if not os.path.isdir(src_root) or not os.path.isdir(dst_root):
            messagebox.showerror("錯誤", "來源或目標端根目錄無效，請重新檢查！")
            return
        
        if not self.exe_dry_run.get():
            confirm = messagebox.askyesno("重大警告", "你已經關閉預演模式！此操作將實體變更目標硬碟、移動目錄並覆寫檔案。\n\n確定繼續執行嗎？")
            if not confirm: return

        if self.is_running: return
        self.is_running = True
        self.exe_btn.config(state=tk.DISABLED, **button_opts(bg="#cccccc"))
        self.exe_progress.start(10)
        self.exe_log.config(state=tk.NORMAL); self.exe_log.delete(1.0, tk.END); self.exe_log.config(state=tk.DISABLED)

        threading.Thread(target=self._run_executor_logic, args=(plan_path, src_root, dst_root, self.exe_dry_run.get()), daemon=True).start()

    def _start_dedupe_thread(self):
        snapshot_path = self.dup_snapshot_var.get().strip()
        src_dir = self.dup_src_var.get().strip()
        out_json = self.dup_out_var.get().strip()

        if not os.path.exists(snapshot_path):
            messagebox.showerror("錯誤", "請先選擇有效的快照檔案！")
            return
        if not os.path.isdir(src_dir):
            messagebox.showerror("錯誤", "請先選擇有效的來源目錄！")
            return
        if not out_json:
            messagebox.showerror("錯誤", "請先指定搜尋結果的輸出檔案！")
            return
        if self.is_running: return

        self.is_running = True
        self.dup_btn.config(state=tk.DISABLED, **button_opts(bg="#cccccc"))
        self.dup_progress.start(10)
        self.dup_log.config(state=tk.NORMAL); self.dup_log.delete(1.0, tk.END); self.dup_log.config(state=tk.DISABLED)

        logger = TextRedirector(self.dup_log)
        threading.Thread(target=self._run_dedupe_logic, args=(snapshot_path, src_dir, out_json, logger), daemon=True).start()

    def _start_dedupe_delete_thread(self):
        out_json = self.dup_out_var.get().strip()
        src_dir = self.dup_src_var.get().strip()

        if not out_json or not os.path.exists(out_json):
            messagebox.showerror("錯誤", "請先指定有效的搜尋結果 JSON 檔案！")
            return
        if not src_dir or not os.path.isdir(src_dir):
            messagebox.showerror("錯誤", "請先選擇有效的來源目錄！")
            return
        if self.is_running: return

        try:
            with open(out_json, "r", encoding="utf-8") as f:
                duplicates = json.load(f).get("duplicate", [])
        except Exception as e:
            messagebox.showerror("錯誤", f"無法讀取搜尋結果檔案: {e}")
            return

        if not duplicates:
            messagebox.showinfo("提示", "搜尋結果中沒有重覆檔案可刪除。")
            return

        confirm = messagebox.askyesno("重大警告", f"即將從來源目錄實體刪除 {len(duplicates)} 個重覆檔案，此操作無法復原！\n\n確定繼續執行嗎？")
        if not confirm: return

        self.is_running = True
        self.dup_btn.config(state=tk.DISABLED)
        self.dup_delete_btn.config(state=tk.DISABLED, **button_opts(bg="#cccccc"))
        self.dup_progress.start(10)
        self.dup_log.config(state=tk.NORMAL); self.dup_log.delete(1.0, tk.END); self.dup_log.config(state=tk.DISABLED)

        logger = TextRedirector(self.dup_log)
        threading.Thread(target=self._run_dedupe_delete_logic, args=(out_json, src_dir, logger), daemon=True).start()

    # ==========================================
    # LOGIC ENGINE CORE EXECUTION DEFENSE PIPES
    # ==========================================
    def _calculate_blake2b_for_file(self, file_path):
        h = hashlib.blake2b(digest_size=HASH_SIZE)
        try:
            with open(file_path, "rb") as f:
                while chunk := f.read(CHUNK_SIZE): h.update(chunk)
            return h.hexdigest(), None
        except Exception as e:
            return None, str(e)

    def _hash_paths_concurrently(self, path_pairs, max_workers):
        """path_pairs: iterable of (key, full_path). Yields (key, full_path, hash, error) as each file completes.

        Worker threads only do file I/O + hashing; the caller (running on the single
        background thread already used by each operation) is the only one that touches
        the logger/Tkinter widgets or shared accumulators, so no locking is needed.
        """
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(self._calculate_blake2b_for_file, p): (k, p) for k, p in path_pairs}
            for future in concurrent.futures.as_completed(futures):
                key, full_path = futures[future]
                f_hash, err = future.result()
                yield key, full_path, f_hash, err

    def _run_snapshot_logic(self, root_path, output_json, force_full, logger, max_workers):
        try:
            root = Path(root_path).resolve()
            old_files = {}

            if not force_full and os.path.exists(output_json):
                try:
                    with open(output_json, "r", encoding="utf-8") as f:
                        old_files = {norm_rel_path(k): v for k, v in json.load(f).get("files", {}).items()}
                    logger.write(f"📖 偵測到舊快照，已載入 {len(old_files)} 條記錄進行增量比對。\n")
                except Exception as e:
                    logger.write(f"⚠️ 無法讀取舊快照，將執行完整掃描。原因: {e}\n")

            snapshot = {
                "metadata": {
                    "root": str(root), "created_at": time.strftime("%Y-%m-%d %H:%M:%S"), "timestamp": time.time(),
                    "mode": "full" if force_full or not old_files else "fast", "hash_algo": f"blake2b_{HASH_SIZE*8}", "chunk_size": CHUNK_SIZE
                },
                "directories": {}, "files": {}
            }

            logger.write(f"🚀 掃描啟動 | 模式: [{snapshot['metadata']['mode'].upper()}]\n📂 目標目錄: {root}\n")
            start_time, file_count, skipped_count = time.time(), 0, 0
            pending_meta, to_hash = {}, []

            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_NAMES]
                current_dir = Path(dirpath)
                rel_dir = norm_rel_path(current_dir.relative_to(root).as_posix())
                if rel_dir != ".":
                    try: snapshot["directories"][rel_dir] = {"mtime": current_dir.stat().st_mtime}
                    except OSError: continue

                for fname in filenames:
                    if is_ignored_file(fname): continue
                    full_path = current_dir / fname
                    rel_path = norm_rel_path(full_path.relative_to(root).as_posix())
                    try:
                        stat = full_path.stat()
                        f_hash = None

                        if not force_full and rel_path in old_files:
                            old_entry = old_files[rel_path]
                            if int(stat.st_mtime) == int(old_entry["mtime"]) and stat.st_size == old_entry["size"]:
                                f_hash = old_entry["hash"]
                                skipped_count += 1

                        if f_hash is None and stat.st_size == 0:
                            f_hash = "empty_file"

                        if f_hash:
                            snapshot["files"][rel_path] = {
                                "filename": fname, "size": stat.st_size, "mtime": stat.st_mtime,
                                "hash": f_hash, "parent": rel_dir if rel_dir != "." else ""
                            }
                            file_count += 1
                        else:
                            pending_meta[rel_path] = (fname, stat, rel_dir)
                            to_hash.append((rel_path, full_path))
                    except Exception as e:
                        logger.write(f"\n[Skip] 讀取失敗 {rel_path}: {e}\n")

            if to_hash:
                logger.write(f"🧵 以 {max_workers} 條執行緒平行計算 {len(to_hash)} 個檔案的雜湊值...\n")
                for rel_path, full_path, f_hash, err in self._hash_paths_concurrently(to_hash, max_workers):
                    if f_hash:
                        fname, stat, rel_dir = pending_meta[rel_path]
                        snapshot["files"][rel_path] = {
                            "filename": fname, "size": stat.st_size, "mtime": stat.st_mtime,
                            "hash": f_hash, "parent": rel_dir if rel_dir != "." else ""
                        }
                        file_count += 1
                        if file_count % 1000 == 0: logger.write(f"⏳ 已掃描 {file_count} 個項目...\r")
                    else:
                        logger.write(f"\n[Skip] 讀取失敗 {rel_path}: {err}\n")

            with open(output_json, "w", encoding="utf-8") as f: json.dump(snapshot, f, indent=4, ensure_ascii=False)
            duration = time.time() - start_time
            logger.write("-" * 50 + "\n✅ 掃描任務完成！\n" + f"📊 總文件數: {file_count}\n⚡ 透過 mtime 跳過計算: {skipped_count}\n⏱️ 總共耗時: {duration:.2f} 秒\n" + "-" * 50 + "\n")
            messagebox.showinfo("成功", f"快照產出完成！\n總文件數: {file_count}")
        except Exception as err:
            messagebox.showerror("錯誤", f"快照生成中斷: {err}")
        finally:
            self.root.after(0, lambda: self._reset_snapshot_tab_ui())

    def _run_integrity_logic(self, snapshot_json, logger, max_workers):
        """Integrity checking logic engine wrapped with terminal pipeline streams."""
        try:
            with open(snapshot_json, 'r', encoding='utf-8') as f:
                data = json.load(f)
                metadata = data.get("metadata", {})
                files_dict = {norm_rel_path(k): v for k, v in data.get("files", {}).items()}
                
                # 如果快照中有原始根目錄，則直接使用；若環境已改變也可以從選單變數覆蓋
                root_path_str = self.snap_src_var.get().strip()
                if not root_path_str:
                    root_path_str = metadata.get("root", "")
                    self.snap_src_var.set(os.path.normpath(root_path_str))
                
                root_path = Path(root_path_str)

            if not files_dict:
                logger.write("⚠️ 快照中沒有找到任何文件記錄。\n")
                return

            logger.write(f"🚀 開始完整性校驗...\n📂 根目錄: {root_path}\n📝 條目總數: {len(files_dict)} 個檔案\n" + "-"*50 + "\n")
            
            corrupted_files, missing_files = [], []
            passed_count, checked_count = 0, 0
            to_check = []

            for relative_path_str, info in files_dict.items():
                full_path = root_path / relative_path_str
                if not full_path.exists():
                    missing_files.append(str(full_path))
                    checked_count += 1
                else:
                    to_check.append((relative_path_str, full_path))

            if to_check:
                logger.write(f"🧵 以 {max_workers} 條執行緒平行校驗 {len(to_check)} 個檔案...\n")
                for relative_path_str, full_path, current_hash, err in self._hash_paths_concurrently(to_check, max_workers):
                    if not current_hash:
                        logger.write(f"\n[Error] 無法讀取文件: {full_path} ({err})\n")
                        continue

                    expected_hash = files_dict[relative_path_str].get('hash')
                    if current_hash == expected_hash:
                        passed_count += 1
                    else:
                        corrupted_files.append({
                            "path": str(full_path), "expected": expected_hash, "actual": current_hash
                        })

                    checked_count += 1
                    if checked_count % 500 == 0 or checked_count == len(files_dict):
                        logger.write(f"⏳ 校验進度: 已比對 {checked_count} / {len(files_dict)} 個項目...\r")

            # Output Telemetry Analytics Reports
            logger.write("\n" + "="*50 + "\n📊 完整性校驗完成報告\n" + "="*50 + "\n")
            logger.write(f"✅ 通過校驗: {passed_count} 個檔案\n")
            
            if missing_files:
                logger.write(f"❓ 檔案缺失 ({len(missing_files)}):\n")
                for m in missing_files[:30]: logger.write(f"   - {m}\n")
                if len(missing_files) > 30: logger.write(f"   ...以及其餘 {len(missing_files)-30} 個缺失項目。\n")

            if corrupted_files:
                logger.write(f"\n🚨 發現損壞/不一致檔案 ({len(corrupted_files)}):\n")
                for c in corrupted_files[:20]:
                    logger.write(f"   - 檔案: {os.path.basename(c['path'])}\n     期望: {c['expected'][:16]}...\n     實際: {c['actual'][:16]}...\n")
                if len(corrupted_files) > 20: logger.write(f"   ...以及其餘 {len(corrupted_files)-20} 個損壞項目。\n")
            else:
                if not missing_files:
                    logger.write("\n✨ 恭喜！所有檔案哈希值完全匹配，數據 100% 健康。\n")
            
            logger.write("="*50 + "\n")
            
            if corrupted_files:
                messagebox.showwarning("校驗完畢", f"發現警告！有 {len(corrupted_files)} 個檔案內容損壞或不匹配！")
            elif missing_files:
                messagebox.showwarning("校驗完畢", f"發現缺失！有 {len(missing_files)} 個檔案不見了！")
            else:
                messagebox.showinfo("成功", "數據 100% 健康！所有檔案哈希驗證成功。")

        except Exception as err:
            messagebox.showerror("校驗中斷", f"無法執行校驗程序: {err}")
        finally:
            self.root.after(0, lambda: self._reset_snapshot_tab_ui())

    def _run_analyzer_logic(self, s_path, d_path, out_plan, logger):
        try:
            with open(s_path, 'r', encoding='utf-8') as f: src_snap = json.load(f)
            with open(d_path, 'r', encoding='utf-8') as f: dst_snap = json.load(f)

            src_files = {norm_rel_path(k): v for k, v in src_snap.get("files", {}).items()}
            dst_files = {norm_rel_path(k): v for k, v in dst_snap.get("files", {}).items()}
            plan = {"folder_move": [], "file_move": [], "add": [], "delete": [], "update": [], "unchanged_count": 0}

            common_paths = set(src_files.keys()) & set(dst_files.keys())
            for path in common_paths:
                if src_files[path]["hash"] == dst_files[path]["hash"]: plan["unchanged_count"] += 1
                else: plan["update"].append(path)

            src_only_paths = set(src_files.keys()) - set(dst_files.keys())
            dst_only_paths = set(dst_files.keys()) - set(src_files.keys())

            dst_deleted_hashes = {}
            for path in dst_only_paths: dst_deleted_hashes.setdefault(dst_files[path]["hash"], []).append(path)

            raw_file_moves = []
            for path in src_only_paths:
                h = src_files[path]["hash"]
                if h in dst_deleted_hashes and dst_deleted_hashes[h]:
                    old_path = dst_deleted_hashes[h].pop(0)
                    raw_file_moves.append({"from": old_path, "to": path})
                else: plan["add"].append(path)

            for remaining_paths in dst_deleted_hashes.values(): plan["delete"].extend(remaining_paths)

            if raw_file_moves:
                groups = {}
                for move in raw_file_moves: groups.setdefault(Path(move["from"]).parent.as_posix(), []).append(move)
                sorted_old_parents = sorted(groups.keys(), key=lambda p: len(Path(p).parts), reverse=True)

                for old_parent in sorted_old_parents:
                    moves_in_group = groups[old_parent]
                    new_parents = set(Path(m["to"]).parent.as_posix() for m in moves_in_group)
                    original_files_count = sum(1 for p in dst_files if Path(p).parent.as_posix() == old_parent)

                    if len(new_parents) == 1 and len(moves_in_group) == original_files_count:
                        new_parent = list(new_parents)[0]
                        if all(Path(m["from"]).name == Path(m["to"]).name for m in moves_in_group):
                            plan["folder_move"].append({"from": old_parent, "to": new_parent})
                            continue
                    plan["file_move"].extend(moves_in_group)

            logger.write("="*50 + "\n📊 GeminiRepo 同步分析報告 (保守聚合模式)\n" + "-"*50 + "\n")
            logger.write(f"✨ 保持不變: {plan['unchanged_count']} 個檔案\n🚚 目錄移動: {len(plan['folder_move'])} 處 (聚合優化)\n📦 檔案移動: {len(plan['file_move'])} 個 (散裝移動)\n")
            logger.write(f"🆕 新增項目: {len(plan['add'])} 個\n📝 更新項目: {len(plan['update'])} 個\n🗑️ 刪除項目: {len(plan['delete'])} 個\n" + "="*50 + "\n")

            if plan["folder_move"]:
                logger.write("\n[目錄級別操作]\n")
                for m in plan["folder_move"]: logger.write(f"  RENAME DIR: {m['from']} -> {m['to']}\n")

            with open(out_plan, "w", encoding="utf-8") as f: json.dump(plan, f, indent=4, ensure_ascii=False)
            logger.write(f"\n💾 同步計畫已存至 {out_plan}\n")
            messagebox.showinfo("成功", f"分析比對完成！\n優化目錄移動: {len(plan['folder_move'])} 處")
        except Exception as err:
            messagebox.showerror("錯誤", f"分析中斷遭拒: {err}")
        finally:
            self.root.after(0, lambda: self._reset_run_state(self.ana_btn, self.ana_progress, "#106EBE"))

    def _run_executor_logic(self, plan_path, src_root, dst_root, is_dry_run):
        root_logger = logging.getLogger()
        handler = TkLoggingHandler(self.exe_log)
        file_handler = logging.FileHandler("gemini_sync.log", encoding='utf-8')
        
        formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s')
        handler.setFormatter(formatter)
        file_handler.setFormatter(formatter)
        
        root_logger.setLevel(logging.INFO)
        root_logger.addHandler(handler)
        root_logger.addHandler(file_handler)

        try:
            src_root = Path(src_root).resolve()
            dst_root = Path(dst_root).resolve()
            trash_base = dst_root / ".trash_bin" / time.strftime("%Y%m%d_%H%M%S")

            with open(plan_path, 'r', encoding='utf-8') as f:
                plan = json.load(f)

            # 兼容舊版 Windows 產出的計畫檔（反斜線路徑分隔符）
            for key in ("add", "update", "delete"):
                plan[key] = [norm_rel_path(p) for p in plan.get(key, [])]
            for key in ("folder_move", "file_move"):
                plan[key] = [{"from": norm_rel_path(m["from"]), "to": norm_rel_path(m["to"])} for m in plan.get(key, [])]

            def check_volume(p): return os.path.exists(p) and os.access(p, os.W_OK)
            if not check_volume(src_root) or not check_volume(dst_root):
                logging.error("❌ 來源或目標目錄不可存取，請檢查網路磁碟連線狀態。")
                return

            total_bytes = 0
            for rel_p in plan.get("add", []) + plan.get("update", []):
                try: total_bytes += (src_root / rel_p).stat().st_size
                except OSError: continue

            free_bytes = 0
            norm_dst = str(dst_root.resolve())
            if platform.system() == "Windows":
                f_bytes = ctypes.c_ulonglong(0)
                ctypes.windll.kernel32.GetDiskFreeSpaceExW(norm_dst, None, None, ctypes.pointer(f_bytes))
                free_bytes = f_bytes.value
            else:
                st = os.statvfs(norm_dst)
                free_bytes = st.f_bavail * st.f_frsize

            logging.info(f"📊 磁碟檢查: 需要 {total_bytes/1024/1024:.2f} MB / 可用 {free_bytes/1024/1024:.2f} MB")

            if not is_dry_run and total_bytes > free_bytes:
                logging.error("❌ 磁碟空間不足，停止執行。")
                return

            if is_dry_run:
                logging.info("📢 [DRY RUN] 預演模式啟動，不會實際更動檔案內容。")

            for m in plan.get("folder_move", []):
                old_p, new_p = dst_root / m["from"], dst_root / m["to"]
                logging.info(f"🚚 [Folder Move] {m['from']} -> {m['to']}")
                if not is_dry_run and old_p.exists():
                    new_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(old_p), str(new_p))

            for m in plan.get("file_move", []):
                old_p, new_p = dst_root / m["from"], dst_root / m["to"]
                logging.info(f"📦 [File Move] {m['from']} -> {m['to']}")
                if not is_dry_run and old_p.exists():
                    new_p.parent.mkdir(parents=True, exist_ok=True)
                    os.rename(str(old_p), str(new_p))

            for rel_p in plan.get("update", []) + plan.get("add", []):
                s_file, d_file = src_root / rel_p, dst_root / rel_p
                action = "📝 [Update]" if rel_p in plan.get("update", []) else "🆕 [Add]"
                logging.info(f"{action} {rel_p}")
                
                if not is_dry_run:
                    if not check_volume(src_root): raise ConnectionError("來源端網路磁碟連線中斷！")
                    d_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(s_file), str(d_file))

            for rel_p in plan.get("delete", []):
                target = dst_root / rel_p
                target_trash = trash_base / rel_p
                logging.info(f"♻️  [Trash Bin Move] {rel_p}")
                if not is_dry_run and target.exists():
                    target_trash.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(target), str(target_trash))

            logging.info("✨ 同步作業程序處理完畢。")
            messagebox.showinfo("同步結果", "同步處理程序順利結束！詳情請見日誌看板。")

        except Exception as e:
            logging.error(f"💥 發生致命錯誤: {e}")
            messagebox.showerror("同步異常中斷", f"致命錯誤: {e}")
        finally:
            root_logger.removeHandler(handler)
            root_logger.removeHandler(file_handler)
            self.root.after(0, self._unlock_executor_ui)

    def _run_dedupe_logic(self, snapshot_path, src_root_path, out_json, logger):
        try:
            with open(snapshot_path, "r", encoding="utf-8") as f:
                snap_files = {norm_rel_path(k): v for k, v in json.load(f).get("files", {}).items()}

            hash_to_snapshot_paths = {}
            for rel_path, entry in snap_files.items():
                hash_to_snapshot_paths.setdefault(entry["hash"], []).append(rel_path)
            snapshot_sizes = {entry["size"] for entry in snap_files.values()}
            logger.write(f"📖 已載入快照，共 {len(snap_files)} 條記錄 ({len(hash_to_snapshot_paths)} 種雜湊值)。\n")

            root = Path(src_root_path).resolve()
            logger.write(f"🚀 開始掃描來源目錄: {root}\n")

            start_time = time.time()
            scanned_count, skipped_by_size, duplicates = 0, 0, []
            pending_paths, to_hash = {}, []

            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_NAMES]
                current_dir = Path(dirpath)
                for fname in filenames:
                    if is_ignored_file(fname): continue
                    full_path = current_dir / fname
                    rel_path = norm_rel_path(full_path.relative_to(root).as_posix())
                    try:
                        stat = full_path.stat()
                        if stat.st_size == 0:
                            scanned_count += 1
                            if "empty_file" in hash_to_snapshot_paths:
                                duplicates.append({"file": rel_path, "snapshot_paths": hash_to_snapshot_paths["empty_file"]})
                        elif stat.st_size not in snapshot_sizes:
                            scanned_count += 1
                            skipped_by_size += 1
                        else:
                            pending_paths[rel_path] = full_path
                            to_hash.append((rel_path, full_path))
                    except Exception as e:
                        logger.write(f"\n[Skip] 讀取失敗 {rel_path}: {e}\n")

            if to_hash:
                max_workers = min(8, os.cpu_count() or 4)
                logger.write(f"🧵 以 {max_workers} 條執行緒平行計算 {len(to_hash)} 個候選檔案的雜湊值 (已略過 {skipped_by_size} 個大小不符的檔案)...\n")
                for rel_path, full_path, f_hash, err in self._hash_paths_concurrently(to_hash, max_workers):
                    scanned_count += 1
                    if f_hash:
                        if f_hash in hash_to_snapshot_paths:
                            duplicates.append({"file": rel_path, "snapshot_paths": hash_to_snapshot_paths[f_hash]})
                        if scanned_count % 1000 == 0: logger.write(f"⏳ 已掃描 {scanned_count} 個項目...\r")
                    else:
                        logger.write(f"\n[Skip] 讀取失敗 {rel_path}: {err}\n")

            with open(out_json, "w", encoding="utf-8") as f:
                json.dump({"duplicate": duplicates}, f, indent=4, ensure_ascii=False)

            duration = time.time() - start_time
            logger.write("-" * 50 + "\n✅ 搜尋任務完成！\n" +
                          f"📊 總掃描檔案數: {scanned_count}\n⚡ 因大小不符而略過雜湊計算: {skipped_by_size}\n" +
                          f"🔁 發現重覆檔案: {len(duplicates)}\n⏱️ 總共耗時: {duration:.2f} 秒\n" + "-" * 50 + "\n")
            logger.write(f"💾 搜尋結果已存至 {out_json}\n")
            messagebox.showinfo("成功", f"搜尋完成！共發現 {len(duplicates)} 個重覆檔案。")
        except Exception as err:
            messagebox.showerror("錯誤", f"搜尋重覆檔案中斷: {err}")
        finally:
            self.root.after(0, self._reset_dedupe_tab_ui)

    def _run_dedupe_delete_logic(self, out_json, src_dir, logger):
        try:
            with open(out_json, "r", encoding="utf-8") as f:
                duplicates = json.load(f).get("duplicate", [])

            root = Path(src_dir).resolve()
            logger.write(f"🚀 開始刪除重覆檔案，共 {len(duplicates)} 個項目...\n📂 來源目錄: {root}\n" + "-"*50 + "\n")

            deleted_count, failed = 0, []
            for item in duplicates:
                rel_path = norm_rel_path(item.get("file", ""))
                full_path = root / rel_path
                try:
                    if full_path.exists():
                        full_path.unlink()
                        deleted_count += 1
                        logger.write(f"🗑️ 已刪除: {rel_path}\n")
                    else:
                        logger.write(f"⚠️ 找不到檔案 (可能已被刪除): {rel_path}\n")
                except Exception as e:
                    failed.append(rel_path)
                    logger.write(f"❌ 刪除失敗: {rel_path} ({e})\n")

            logger.write("-" * 50 + f"\n✅ 刪除任務完成！成功刪除 {deleted_count} 個檔案" +
                         (f"，失敗 {len(failed)} 個" if failed else "") + "。\n" + "-" * 50 + "\n")
            messagebox.showinfo("刪除完成", f"已刪除 {deleted_count} 個重覆檔案。" + (f"\n失敗 {len(failed)} 個。" if failed else ""))
        except Exception as err:
            messagebox.showerror("錯誤", f"刪除重覆檔案中斷: {err}")
        finally:
            self.root.after(0, self._reset_dedupe_tab_ui)

    # ==========================================
    # UI STATE RESET AND TOGGLE HANDLERS
    # ==========================================
    def _reset_snapshot_tab_ui(self):
        self.snap_progress.stop()
        self.snap_btn.config(state=tk.NORMAL, **button_opts(bg="#107C41"))
        self.check_btn.config(state=tk.NORMAL, **button_opts(bg="#7B287D"))
        self.is_running = False

    def _unlock_executor_ui(self):
        self.exe_progress.stop()
        self.is_running = False
        self._update_executor_btn_ui()
        self.exe_btn.config(state=tk.NORMAL)

    def _reset_run_state(self, button, progress, active_color):
        progress.stop()
        button.config(state=tk.NORMAL, **button_opts(bg=active_color))
        self.is_running = False

    def _reset_dedupe_tab_ui(self):
        self.dup_progress.stop()
        self.dup_btn.config(state=tk.NORMAL, **button_opts(bg="#CA5010"))
        self.dup_delete_btn.config(state=tk.NORMAL, **button_opts(bg="#A4262C"))
        self.is_running = False


if __name__ == "__main__":
    root_window = tk.Tk()
    app = GeminiRepoStudio(root_window)
    root_window.mainloop()