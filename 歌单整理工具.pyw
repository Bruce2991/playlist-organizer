#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
歌单整理工具 · 图形界面版

按一份歌单清单，从一个音乐文件夹里挑出对应歌曲，复制或移动到指定目录。
不绑定任何音乐平台：清单可以是浏览器插件导出的 txt、表格导出的 csv，或手工粘贴。

双击本文件即可运行（.pyw 不弹黑框）。
需要与本文件同目录的 playlist_organizer.py（核心逻辑）。
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Optional

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

APP_TITLE = "歌单整理工具"
FONT = ("Microsoft YaHei UI", 10)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_T = ("Microsoft YaHei UI", 15, "bold")
FONT_S = ("Microsoft YaHei UI", 9)

HELP_TEXT = """【1】歌单清单
清单就是这个工具要留下哪些歌的名单，一行一首「歌名 - 歌手」。
三个来源都行：
· 浏览器插件导出的 txt（在网页版歌单页一键导出，最省事）
· Excel / 表格导出的 csv（列：歌名,歌手）
· 手工整理，或从别处复制后点「从剪贴板粘贴」

【2】文件夹
· 音乐文件夹：你放歌的地方，会连同所有子文件夹一起扫描
· 输出到：实际写到「输出目录\\清单名\\」下

【3】处理方式
· 复制：原文件留在原处（默认，安全）
· 移动：原文件夹会少掉这些歌，不可撤销
· 同名文件：跳过（不覆盖，并记录跳过明细）或 替换（用新的覆盖旧的）

【4】格式转换（页签 2，依赖 ffmpeg）
· 把音频批量转成统一格式：MP3 / FLAC / M4A / WAV / OGG / OPUS
· 质量档位随格式变化（码率或压缩级别）；可改采样率、声道
· 「同时转换」= 多少个文件并行跑，文件多、体积小时调大更快
· 「仅换封装」不解码，秒级完成，但要求编码与容器兼容（如 m4a↔mp4）
· 没装 ffmpeg 时这一页会被禁用，不会静默失败；点「如何安装」看三种装法

【5】先「预览」看命中数，确认无误再「开始处理」
处理中可以随时点「■ 停止」：已完成的文件保留，正在写的那半个自动删除。

结果会在输出目录生成：报告_xxx.csv（每首的命中/跳过/替换/缺失）、
缺失_xxx.txt（本地没有的歌）、跳过_xxx.txt（因已存在而跳过的歌）。"""


def _fail(msg: str) -> None:
    r = tk.Tk()
    r.withdraw()
    messagebox.showerror(APP_TITLE, msg)
    r.destroy()
    sys.exit(1)


try:
    import playlist_organizer as core
except Exception as _e:                                    # noqa: BLE001
    _fail("缺少核心文件 playlist_organizer.py，\n"
          "请把它和本程序放在同一个文件夹里。\n\n" + str(_e))

# 格式转换是可选能力：模块缺失或没有 ffmpeg 时只是禁用该页，不影响整理功能
try:
    import audio_convert as conv
except Exception:                                          # noqa: BLE001
    conv = None


def _enable_dpi_awareness() -> None:
    """让程序自己声明 DPI 感知。

    不声明时 Windows 会把整个窗口当位图拉伸（用户开了"放大文字"更明显），
    结果 Tk 按 96dpi 算的布局和实际画出来的字对不上：右侧按钮被推出窗口、
    底部日志被裁掉。声明之后 Tk 自己按真实 DPI 缩放，布局就自洽了。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)      # 每显示器 DPI 感知
        except Exception:                                        # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:                                            # noqa: BLE001
        pass


def default_out_dir() -> Path:
    home = Path.home()
    for c in (home / "Desktop", home / "桌面", home / "OneDrive" / "Desktop"):
        if c.is_dir():
            return c / "歌单整理"
    return home / "歌单整理"


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        # 取真实 DPI：既用来设 Tk 缩放，也用来把"逻辑尺寸"换算成屏幕可用区
        dpi = 96
        try:
            import ctypes
            dpi = ctypes.windll.user32.GetDpiForWindow(self.winfo_id()) or 96
        except Exception:                                     # noqa: BLE001
            dpi = 96
        try:
            self.tk.call("tk", "scaling", dpi / 72.0)
        except Exception:                                     # noqa: BLE001
            pass

        scale = dpi / 96.0
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        avail_w, avail_h = int(sw / scale), int(sh / scale)    # 屏幕的 Tk 逻辑尺寸
        w = max(860, min(1020, avail_w - 60))
        h = max(600, min(880, avail_h - 120))                  # 留出任务栏与标题栏
        self.geometry(f"{w}x{h}+{max(0, (avail_w - w) // 2)}+{max(0, (avail_h - h) // 5)}")
        self.minsize(820, 560)

        self.q: "queue.Queue[tuple]" = queue.Queue()
        self.busy = False
        self.last_dest: Optional[Path] = None
        self.last_cv_dest: Optional[Path] = None
        self.list_name = "歌单"
        self.stop_evt = threading.Event()
        self.ffmpeg_path: Optional[Path] = None
        self.ffmpeg_ok = False

        self._init_style()
        self._build()
        self._poll()
        self.after(150, self.check_ffmpeg)

    # ------------------------------------------------------------ 样式
    def _init_style(self) -> None:
        st = ttk.Style(self)
        try:
            st.theme_use("vista")
        except tk.TclError:
            pass
        st.configure(".", font=FONT)
        st.configure("Title.TLabel", font=FONT_T)
        st.configure("Hint.TLabel", foreground="#7a7a7a", font=FONT_S)
        st.configure("Count.TLabel", foreground="#1a4fa0", font=FONT_B)
        st.configure("Go.TButton", font=FONT_B, padding=(18, 8))
        st.configure("Stop.TButton", font=FONT_B, padding=(12, 8))
        st.configure("TLabelframe.Label", font=FONT_B)
        st.configure("Small.TLabel", foreground="#555555", font=FONT_S)

    # ------------------------------------------------------------ 布局
    def _build(self) -> None:
        root = ttk.Frame(self, padding=(14, 12, 14, 10))
        root.pack(fill="both", expand=True)

        # 上半部分表单和日志分成两个页签：
        # 日志单独占一整页，屏幕再小也不会被挤成几行；处理时切到「整理」看进度。
        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True)
        tab1 = ttk.Frame(self.nb, padding=(0, 8, 0, 0))
        tabc = ttk.Frame(self.nb, padding=(0, 8, 0, 0))
        tab2 = ttk.Frame(self.nb, padding=(6, 8, 6, 6))
        self.nb.add(tab1, text="  整理  ")
        self.nb.add(tabc, text="  格式转换  ")
        self.nb.add(tab2, text="  日志  ")
        self.tab_log = tab2
        self.tab_conv = tabc

        head = ttk.Frame(tab1)
        head.pack(fill="x", pady=(0, 10))
        ttk.Label(head, text=APP_TITLE, style="Title.TLabel").pack(side="left")
        ttk.Label(head, text="  按歌单清单，把本地歌曲挑出来复制或移动到独立文件夹",
                  style="Hint.TLabel").pack(side="left", pady=(6, 0))
        ttk.Button(head, text="使用说明", width=10,
                   command=lambda: messagebox.showinfo("使用说明", HELP_TEXT)).pack(side="right")

        # ---- 1 清单
        f1 = ttk.Labelframe(tab1, text=" 1. 歌单清单 ", padding=10)
        f1.pack(fill="both", expand=True)

        row0 = ttk.Frame(f1)
        row0.pack(fill="x")
        self.btn_import = ttk.Button(row0, text="导入清单文件…", width=15, command=self.on_import)
        self.btn_import.pack(side="left")
        self.btn_paste = ttk.Button(row0, text="从剪贴板粘贴", width=14, command=self.on_paste)
        self.btn_paste.pack(side="left", padx=(8, 0))
        self.btn_clear = ttk.Button(row0, text="清空", width=8, command=self.on_clear)
        self.btn_clear.pack(side="left", padx=(8, 0))
        ttk.Label(row0, text="  支持 .txt / .csv，一行一首「歌名 - 歌手」",
                  style="Hint.TLabel").pack(side="left")

        box = ttk.Frame(f1)
        box.pack(fill="both", expand=True, pady=(8, 0))
        self.txt_songs = tk.Text(box, height=4, font=FONT, wrap="none", undo=True,
                                 relief="solid", borderwidth=1, padx=6, pady=4)
        sb = ttk.Scrollbar(box, command=self.txt_songs.yview)
        self.txt_songs.configure(yscrollcommand=sb.set)
        self.txt_songs.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for ev in ("<KeyRelease>", "<<Paste>>", "<<Cut>>", "<<Undo>>"):
            self.txt_songs.bind(ev, lambda _e=None: self.update_counts())
        self.txt_songs.bind("<<Modified>>", self._on_modified)

        crow = ttk.Frame(f1)
        crow.pack(fill="x", pady=(6, 0))
        self.lbl_count = ttk.Label(crow, text="还没有清单：可以导入文件、粘贴，或直接在上面输入",
                                   style="Hint.TLabel")
        self.lbl_count.pack(side="left")
        ttk.Button(crow, text="重新计数", width=9,
                   command=self.update_counts).pack(side="right")



        # ---- 2 目录
        f2 = ttk.Labelframe(tab1, text=" 2. 文件夹 ", padding=10)
        f2.pack(fill="x", pady=(10, 0))
        f2.columnconfigure(1, weight=1)

        ttk.Label(f2, text="音乐文件夹：").grid(row=0, column=0, sticky="w")
        self.var_src = tk.StringVar()
        ttk.Entry(f2, textvariable=self.var_src, font=FONT).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(f2, text="浏览…", width=8,
                   command=lambda: self.pick_dir(self.var_src)).grid(row=0, column=2)

        ttk.Label(f2, text="输出到：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_dst = tk.StringVar(value=str(default_out_dir()))
        ttk.Entry(f2, textvariable=self.var_dst, font=FONT).grid(
            row=1, column=1, sticky="ew", padx=6, pady=(8, 0))
        ttk.Button(f2, text="浏览…", width=8,
                   command=lambda: self.pick_dir(self.var_dst)).grid(row=1, column=2, pady=(8, 0))

        ttk.Label(f2, text="音乐文件夹里的子文件夹会被一起扫描；实际输出到「输出目录\\清单名\\」。",
                  style="Hint.TLabel").grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))

        # ---- 3 处理方式
        f3 = ttk.Labelframe(tab1, text=" 3. 处理方式 ", padding=10)
        f3.pack(fill="x", pady=(10, 0))

        line = ttk.Frame(f3)
        line.pack(fill="x")
        ttk.Label(line, text="处理：", width=10).pack(side="left")
        self.var_mode = tk.StringVar(value="copy")
        ttk.Radiobutton(line, text="复制（保留原文件）", value="copy",
                        variable=self.var_mode).pack(side="left")
        ttk.Radiobutton(line, text="移动（原文件夹不再保留）", value="move",
                        variable=self.var_mode).pack(side="left", padx=(18, 0))

        line2 = ttk.Frame(f3)
        line2.pack(fill="x", pady=(8, 0))
        ttk.Label(line2, text="同名文件：", width=10).pack(side="left")
        self.var_exist = tk.StringVar(value="skip")
        ttk.Radiobutton(line2, text="跳过（不覆盖，记录明细）", value="skip",
                        variable=self.var_exist).pack(side="left")
        ttk.Radiobutton(line2, text="替换（用新的覆盖旧的）", value="replace",
                        variable=self.var_exist).pack(side="left", padx=(18, 0))

        # ---- 4 执行
        f4 = ttk.Frame(tab1)
        f4.pack(fill="x", pady=(12, 0))
        self.btn_preview = ttk.Button(f4, text="预览（不写入）", width=16,
                                      command=lambda: self.run_job(True))
        self.btn_preview.pack(side="left")
        self.btn_go = ttk.Button(f4, text="开始处理", style="Go.TButton",
                                 command=lambda: self.run_job(False))
        self.btn_go.pack(side="left", padx=(10, 0))
        self.btn_stop = ttk.Button(f4, text="■ 停止", style="Stop.TButton", width=9,
                                   state="disabled", command=self.on_stop)
        self.btn_stop.pack(side="left", padx=(10, 0))
        self.btn_open = ttk.Button(f4, text="打开输出文件夹", width=16, state="disabled",
                                   command=self.open_dest)
        self.btn_open.pack(side="right")

        # 双进度：文件数 + 数据量
        pf = ttk.Frame(tab1)
        pf.pack(fill="x", pady=(10, 0))
        pf.columnconfigure(1, weight=1)

        ttk.Label(pf, text="文件", style="Small.TLabel").grid(row=0, column=0, sticky="w")
        self.pb_file = ttk.Progressbar(pf, mode="determinate", maximum=100)
        self.pb_file.grid(row=0, column=1, sticky="ew", padx=8)
        self.lbl_file = ttk.Label(pf, text="0 / 0", width=14, style="Small.TLabel")
        self.lbl_file.grid(row=0, column=2, sticky="e")

        ttk.Label(pf, text="数据", style="Small.TLabel").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.pb_byte = ttk.Progressbar(pf, mode="determinate", maximum=100)
        self.pb_byte.grid(row=1, column=1, sticky="ew", padx=8, pady=(6, 0))
        self.lbl_byte = ttk.Label(pf, text="0 B / 0 B", width=22, style="Small.TLabel")
        self.lbl_byte.grid(row=1, column=2, sticky="e", pady=(6, 0))

        self.var_status = tk.StringVar(value="就绪")
        ttk.Label(root, textvariable=self.var_status, style="Hint.TLabel").pack(anchor="w", pady=(6, 0))

        # ---- 日志（页签 2）
        f5 = tab2

        logbar = ttk.Frame(f5)
        logbar.pack(fill="x", pady=(0, 6))
        ttk.Button(logbar, text="复制日志", width=9,
                   command=self.copy_log).pack(side="right")
        ttk.Button(logbar, text="清空", width=6,
                   command=self.clear_log).pack(side="right", padx=(0, 6))
        ttk.Label(logbar, text="处理过程、命中明细、跳过与缺失都写在这里；可全选复制发给别人。",
                  style="Hint.TLabel").pack(side="left")

        self.txt_log = tk.Text(f5, height=20, font=("Consolas", 9), wrap="word",
                               relief="solid", borderwidth=1, padx=6, pady=4,
                               state="disabled", background="#fbfbfb")
        sb2 = ttk.Scrollbar(f5, command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=sb2.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        sb2.pack(side="right", fill="y")

        self._build_conv(tabc)

    # ------------------------------------------------------------ 格式转换页
    def _build_conv(self, tab: ttk.Frame) -> None:
        head = ttk.Frame(tab)
        head.pack(fill="x", pady=(0, 8))
        ttk.Label(head, text="格式转换", style="Title.TLabel").pack(side="left")
        ttk.Label(head, text="  把音频批量转成统一格式，多文件并行跑；依赖本机 ffmpeg",
                  style="Hint.TLabel").pack(side="left", pady=(6, 0))

        ffbar = ttk.Labelframe(tab, text=" ffmpeg 状态 ", padding=(10, 6))
        ffbar.pack(fill="x")
        # 先排右边的按钮，保证状态文字再长也挤不掉它们
        ttk.Button(ffbar, text="如何安装", width=9,
                   command=self.show_ff_help).pack(side="right")
        ttk.Button(ffbar, text="重新检测", width=9,
                   command=self.check_ffmpeg).pack(side="right", padx=(0, 6))
        self.lbl_ff = ttk.Label(ffbar, text="检测中…", style="Small.TLabel", anchor="w")
        self.lbl_ff.pack(side="left", fill="x", expand=True)

        # ---- 范围
        f1 = ttk.Labelframe(tab, text=" 1. 转换哪些文件 ", padding=10)
        f1.pack(fill="x", pady=(8, 0))
        f1.columnconfigure(1, weight=1)

        ttk.Label(f1, text="源文件夹：").grid(row=0, column=0, sticky="w")
        self.var_cv_src = tk.StringVar()
        ttk.Entry(f1, textvariable=self.var_cv_src, font=FONT).grid(
            row=0, column=1, sticky="ew", padx=6)
        ttk.Button(f1, text="浏览…", width=8,
                   command=lambda: self.pick_dir(self.var_cv_src)).grid(row=0, column=2)

        ttk.Label(f1, text="输出到：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_cv_dst = tk.StringVar()
        ttk.Entry(f1, textvariable=self.var_cv_dst, font=FONT).grid(
            row=1, column=1, sticky="ew", padx=6, pady=(8, 0))
        ttk.Button(f1, text="浏览…", width=8,
                   command=lambda: self.pick_dir(self.var_cv_dst)).grid(row=1, column=2, pady=(8, 0))

        row = ttk.Frame(f1)
        row.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.var_cv_rec = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="包含子文件夹", variable=self.var_cv_rec).pack(side="left")
        ttk.Button(row, text="扫描一下", width=10,
                   command=self.scan_conv).pack(side="left", padx=(12, 0))
        self.lbl_cv_scan = ttk.Label(row, text="输出目录留空 = 源文件夹\\_转换后",
                                     style="Hint.TLabel")
        self.lbl_cv_scan.pack(side="left", padx=(10, 0))

        # ---- 参数
        f2 = ttk.Labelframe(tab, text=" 2. 转成什么 ", padding=10)
        f2.pack(fill="x", pady=(8, 0))
        f2.columnconfigure(1, weight=1)
        f2.columnconfigure(3, weight=1)

        ttk.Label(f2, text="目标格式：").grid(row=0, column=0, sticky="w")
        self.var_fmt = tk.StringVar()
        self.cb_fmt = ttk.Combobox(f2, textvariable=self.var_fmt, state="readonly")
        self.cb_fmt.grid(row=0, column=1, sticky="ew", padx=(4, 14))
        self.cb_fmt.bind("<<ComboboxSelected>>", lambda _e: self.on_fmt_change())

        ttk.Label(f2, text="质量：").grid(row=0, column=2, sticky="w")
        self.var_qual = tk.StringVar()
        self.cb_qual = ttk.Combobox(f2, textvariable=self.var_qual, state="readonly")
        self.cb_qual.grid(row=0, column=3, sticky="ew", padx=(4, 0))

        ttk.Label(f2, text="采样率：").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.var_sr = tk.StringVar(value="自动")
        ttk.Combobox(f2, textvariable=self.var_sr, state="readonly", width=12,
                     values=conv.SAMPLE_RATES if conv else ["自动"]).grid(
            row=1, column=1, sticky="w", padx=(4, 14), pady=(8, 0))

        ttk.Label(f2, text="声道：").grid(row=1, column=2, sticky="w", pady=(8, 0))
        self.var_ch = tk.StringVar(value="自动")
        ttk.Combobox(f2, textvariable=self.var_ch, state="readonly", width=10,
                     values=conv.CHANNELS if conv else ["自动"]).grid(
            row=1, column=3, sticky="w", padx=(4, 0), pady=(8, 0))

        ttk.Label(f2, text="同时转换：").grid(row=2, column=0, sticky="w", pady=(8, 0))
        prow = ttk.Frame(f2)
        prow.grid(row=2, column=1, columnspan=3, sticky="w", padx=(4, 0), pady=(8, 0))
        self.var_workers = tk.StringVar(value=str(conv.default_workers() if conv else 4))
        ttk.Spinbox(prow, from_=1, to=16, width=5, textvariable=self.var_workers).pack(side="left")
        ttk.Label(prow, text=" 个文件并行（单文件内部 ffmpeg 也会用满多核；"
                             "文件多、体积小时调大更快）",
                  style="Hint.TLabel").pack(side="left")

        orow = ttk.Frame(f2)
        orow.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.var_meta = tk.BooleanVar(value=True)
        ttk.Checkbutton(orow, text="保留标签与封面", variable=self.var_meta).pack(side="left")
        self.var_copy = tk.BooleanVar(value=False)
        ttk.Checkbutton(orow, text="仅换封装（不解码，秒级，但要求编码与容器兼容）",
                        variable=self.var_copy).pack(side="left", padx=(16, 0))

        erow = ttk.Frame(f2)
        erow.grid(row=4, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(erow, text="同名文件：", width=10).pack(side="left")
        self.var_cv_exist = tk.StringVar(value="skip")
        ttk.Radiobutton(erow, text="跳过（不覆盖）", value="skip",
                        variable=self.var_cv_exist).pack(side="left")
        ttk.Radiobutton(erow, text="替换（覆盖旧的）", value="replace",
                        variable=self.var_cv_exist).pack(side="left", padx=(14, 0))

        # ---- 执行
        f3 = ttk.Frame(tab)
        f3.pack(fill="x", pady=(12, 0))
        self.btn_cv_go = ttk.Button(f3, text="开始转换", style="Go.TButton",
                                    state="disabled", command=self.start_convert)
        self.btn_cv_go.pack(side="left")
        self.btn_cv_stop = ttk.Button(f3, text="■ 停止", style="Stop.TButton", width=9,
                                      state="disabled", command=self.on_stop)
        self.btn_cv_stop.pack(side="left", padx=(10, 0))
        self.btn_cv_open = ttk.Button(f3, text="打开输出文件夹", width=16, state="disabled",
                                      command=self.open_cv_dest)
        self.btn_cv_open.pack(side="right")

        pf = ttk.Frame(tab)
        pf.pack(fill="x", pady=(10, 0))
        pf.columnconfigure(1, weight=1)
        ttk.Label(pf, text="文件", style="Small.TLabel").grid(row=0, column=0, sticky="w")
        self.pb_cv_file = ttk.Progressbar(pf, mode="determinate", maximum=100)
        self.pb_cv_file.grid(row=0, column=1, sticky="ew", padx=8)
        self.lbl_cv_file = ttk.Label(pf, text="0 / 0", width=14, style="Small.TLabel")
        self.lbl_cv_file.grid(row=0, column=2, sticky="e")

        ttk.Label(pf, text="数据", style="Small.TLabel").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.pb_cv_byte = ttk.Progressbar(pf, mode="determinate", maximum=100)
        self.pb_cv_byte.grid(row=1, column=1, sticky="ew", padx=8, pady=(6, 0))
        self.lbl_cv_byte = ttk.Label(pf, text="0 B / 0 B", width=22, style="Small.TLabel")
        self.lbl_cv_byte.grid(row=1, column=2, sticky="e", pady=(6, 0))

        self.lbl_cv_cur = ttk.Label(tab, text="", style="Hint.TLabel")
        self.lbl_cv_cur.pack(anchor="w", pady=(6, 0))

        if conv is None:
            self.lbl_ff.configure(text="缺少 audio_convert.py，格式转换不可用", foreground="#b00020")
        else:
            self.on_fmt_change()

    # ------------------------------------------------------------ ffmpeg
    def show_ff_help(self) -> None:
        messagebox.showinfo(
            "安装 ffmpeg",
            "格式转换需要一个 ffmpeg.exe，三种装法任选：\n\n"
            "① 最省事：下载 Windows 静态包（gyan.dev 或 github.com/BtbN/FFmpeg-Builds），\n"
            "   解压后把 bin 里的 ffmpeg.exe、ffprobe.exe 复制到本程序所在文件夹；\n"
            "② 命令行：winget install ffmpeg（或 scoop install ffmpeg）装完自动识别；\n"
            "③ 已有安装：设环境变量 FFMPEG_PATH 指向 ffmpeg.exe。\n\n"
            "放好后在本页点「重新检测」即可，不用重启程序。\n"
            "注：没装 ffmpeg 只影响这一页，整理和日志照常能用。")

    def check_ffmpeg(self) -> None:
        if conv is None:
            self.ffmpeg_ok = False
            self.btn_cv_go.configure(state="disabled")
            return
        self.lbl_ff.configure(text="检测中…", foreground="#555555")

        def work() -> None:
            try:
                path = conv.find_ffmpeg()
                ver = conv.ffmpeg_version(path)
                self.q.put(("ff", (path, ver)))
            except Exception as e:                            # noqa: BLE001
                self.q.put(("ff", (None, f"检测出错：{e}")))

        threading.Thread(target=work, daemon=True).start()

    def apply_ff_state(self, payload) -> None:
        path, ver = payload
        self.ffmpeg_path = path
        self.ffmpeg_ok = bool(path and ver)
        if self.ffmpeg_ok:
            p = str(path)
            if len(p) > 46:                                   # 太长的路径只留尾部，别把按钮挤走
                p = "…" + p[-45:]
            self.lbl_ff.configure(text=f"已就绪 · ffmpeg {ver} · {p}", foreground="#1a7f37")
        else:
            self.lbl_ff.configure(
                text="未找到可用的 ffmpeg，格式转换已禁用（点右边「如何安装」）",
                foreground="#b00020")
        if not self.busy:
            self.btn_cv_go.configure(state="normal" if self.ffmpeg_ok else "disabled")

    def on_fmt_change(self) -> None:
        if conv is None:
            self.cb_fmt.configure(values=[])
            return
        labels = {v["label"]: k for k, v in conv.FORMATS.items()}
        self.cb_fmt.configure(values=list(labels))
        cur = self.var_fmt.get()
        if cur not in labels:
            self.var_fmt.set(conv.FORMATS["mp3"]["label"])
            cur = self.var_fmt.get()
        key = labels[cur]
        qs = list(conv.FORMATS[key]["qualities"])
        self.cb_qual.configure(values=qs)
        self.var_qual.set(qs[0])

    def scan_conv(self) -> None:
        if conv is None:
            return
        src = Path(self.var_cv_src.get().strip() or ".")
        if not src.is_dir():
            messagebox.showwarning(APP_TITLE, "请先选一个存在的源文件夹。")
            return
        files = conv.scan_audio(src, self.var_cv_rec.get())
        total = sum(f.stat().st_size for f in files if f.exists())
        exts: dict[str, int] = {}
        for f in files:
            exts[f.suffix.lower()] = exts.get(f.suffix.lower(), 0) + 1
        detail = "，".join(f"{k} {v}" for k, v in sorted(exts.items(), key=lambda x: -x[1]))
        self.lbl_cv_scan.configure(
            text=f"扫到 {len(files)} 个音频，共 {core.human(total)}（{detail or '无'}）",
            style="Count.TLabel")
        self.log(f"扫描 {src}：{len(files)} 个音频，共 {core.human(total)}；{detail}")

    # ------------------------------------------------------------ 转换执行
    def start_convert(self) -> None:
        if self.busy:
            return
        if conv is None or not self.ffmpeg_ok:
            messagebox.showwarning(APP_TITLE, "本机没有可用的 ffmpeg，格式转换已禁用。\n"
                                              "点「如何安装」按提示放一个 ffmpeg.exe 再重新检测。")
            return
        src = Path(self.var_cv_src.get().strip() or ".")
        if not src.is_dir():
            messagebox.showwarning(APP_TITLE, "请先选好「源文件夹」。")
            return
        files = conv.scan_audio(src, self.var_cv_rec.get())
        if not files:
            messagebox.showwarning(APP_TITLE, "这个文件夹里没扫到音频文件。")
            return
        labels = {v["label"]: k for k, v in conv.FORMATS.items()}
        fmt = labels.get(self.var_fmt.get(), "mp3")
        dst_txt = self.var_cv_dst.get().strip()
        dest = Path(dst_txt) if dst_txt else src / "_转换后"
        try:
            workers = max(1, min(16, int(self.var_workers.get())))
        except ValueError:
            workers = conv.default_workers()

        opt = conv.ConvertOptions(
            fmt=fmt, quality=self.var_qual.get(),
            sample_rate=self.var_sr.get(), channels=self.var_ch.get(),
            keep_meta=self.var_meta.get(), copy_only=self.var_copy.get())

        lossy = [f for f in files if f.suffix.lower() in conv.LOSSLESS_SRC]
        if lossy and fmt not in conv.LOSSLESS_DST:
            if not messagebox.askyesno(
                    APP_TITLE,
                    f"这批里有 {len(lossy)} 个无损文件（flac/wav 等），"
                    f"转成 {fmt.upper()} 会降质且不可逆。\n"
                    f"（原文件不会被删，只是输出的是有损版）\n\n继续吗？"):
                return

        self.stop_evt.clear()
        self.set_busy(True)
        self.pb_cv_file.configure(value=0, maximum=100)
        self.pb_cv_byte.configure(value=0, maximum=100)
        self.lbl_cv_file.configure(text=f"0 / {len(files)}")
        self.lbl_cv_byte.configure(text="0 B / 0 B")
        self.lbl_cv_cur.configure(text="准备中…")
        self.set_status("准备转换…")
        self.log("—" * 46)
        self.log(f"开始转换：{len(files)} 个文件 → {conv.FORMATS[fmt]['label']}"
                 f"（质量 {opt.quality or '默认'}，并行 {workers}，"
                 f"同名{'跳过' if self.var_cv_exist.get() == 'skip' else '替换'}）")
        self.log(f"输出：{dest}")
        if opt.copy_only:
            self.log("[提示] 已勾选「仅换封装」：只对编码与容器兼容的组合有效，不兼容会明确报错。")

        on_exist = self.var_cv_exist.get()

        def work() -> None:
            try:
                st = conv.convert_many(
                    files, dest, opt, workers=workers, on_exist=on_exist,
                    ffmpeg=self.ffmpeg_path,
                    on_log=lambda m: self.q.put(("log", m)),
                    on_file_start=lambda i, t, n, sz: self.q.put(("cfile", (i, t, n))),
                    on_file_done=lambda i, t, ok, err: self.q.put(("cfdone", (i, t))),
                    on_bytes=lambda d, t: self.q.put(("cbytes", (d, t))),
                    should_stop=self.stop_evt.is_set)
                self.q.put(("cdone", st))
            except Exception:                                 # noqa: BLE001
                self.q.put(("error", "转换失败：\n" + traceback.format_exc()))

        threading.Thread(target=work, daemon=True).start()

    def report_conv_done(self, st: dict) -> None:
        total = max(st["total"], 1)
        self.pb_cv_file.configure(maximum=total, value=st["ok"] + st["skip"] + st["fail"])
        self.lbl_cv_file.configure(text=f"{st['ok'] + st['skip'] + st['fail']} / {st['total']}")
        self.pb_cv_byte.configure(maximum=max(st["bytes_total"], 1),
                                  value=min(st["bytes_done"], st["bytes_total"] or 1))
        pct = (st["bytes_done"] / st["bytes_total"] * 100) if st["bytes_total"] else 100
        self.lbl_cv_byte.configure(
            text=f"{core.human(st['bytes_done'])} / {core.human(st['bytes_total'])}  {pct:.0f}%")
        self.lbl_cv_cur.configure(text="")

        self.last_cv_dest = Path(st["out_dir"]) if st["out_dir"] else None
        self.log(f"转换结果：成功 {st['ok']} ｜ 跳过 {st['skip']} ｜ 失败 {st['fail']}"
                 f" ｜ 用时 {st['elapsed']:.1f}s")
        if st["errors"]:
            for name, err in st["errors"][:10]:
                self.log(f"  失败：{name} —— {err[:200]}")
            if len(st["errors"]) > 10:
                self.log(f"  … 其余 {len(st['errors']) - 10} 个失败见报告")
        if st["report"]:
            self.log(f"报告：{st['report']}")
        self.btn_cv_open.configure(state="normal")

        if st["stopped"]:
            self.set_status(f"已停止：成功 {st['ok']}，失败 {st['fail']}，跳过 {st['skip']}")
            return
        self.set_status(f"转换完成：成功 {st['ok']}/{st['total']}"
                        + (f"，跳过 {st['skip']}" if st["skip"] else "")
                        + (f"，失败 {st['fail']}" if st["fail"] else "")
                        + f"，用时 {st['elapsed']:.1f}s")
        if st["ok"] and messagebox.askyesno(
                APP_TITLE, f"转换完成：成功 {st['ok']}，跳过 {st['skip']}，失败 {st['fail']}。\n"
                           f"用时 {st['elapsed']:.1f}s。\n\n要打开输出文件夹吗？"):
            self.open_cv_dest()

    def open_cv_dest(self) -> None:
        p = self.last_cv_dest
        if not p or not p.exists():
            messagebox.showinfo(APP_TITLE, "输出文件夹还没生成。")
            return
        try:
            if os.name == "nt":
                os.startfile(str(p))                        # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p)])
        except Exception as e:                              # noqa: BLE001
            messagebox.showinfo(APP_TITLE, f"打不开文件夹：{e}\n路径：{p}")

    # ------------------------------------------------------------ 小工具
    def pick_dir(self, var: tk.StringVar) -> None:
        cur = var.get().strip()
        init = cur if cur and Path(cur).is_dir() else str(Path.home())
        d = filedialog.askdirectory(title="选择文件夹", initialdir=init)
        if d:
            var.set(os.path.normpath(d))

    def log(self, msg: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", str(msg).rstrip() + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def copy_log(self) -> None:
        text = self.txt_log.get("1.0", "end").strip()
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.set_status("日志已复制到剪贴板")

    def clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def set_status(self, msg: str) -> None:
        self.var_status.set(msg)

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        st = "disabled" if busy else "normal"
        for b in (self.btn_import, self.btn_paste, self.btn_clear,
                  self.btn_preview, self.btn_go, self.cb_fmt, self.cb_qual):
            b.configure(state=st)
        # 格式转换的开始键还要看 ffmpeg 在不在
        if busy:
            self.btn_cv_go.configure(state="disabled")
        else:
            self.btn_cv_go.configure(state="normal" if self.ffmpeg_ok else "disabled")
        self.btn_cv_stop.configure(state="normal" if busy else "disabled")
        self.btn_stop.configure(state="normal" if busy else "disabled")

    # ------------------------------------------------------------ 清单
    def _on_modified(self, _evt=None) -> None:
        try:
            if self.txt_songs.edit_modified():
                self.txt_songs.edit_modified(False)
                self.update_counts()
        except tk.TclError:
            pass

    def parse_songs(self) -> list:
        return core.parse_song_lines(self.txt_songs.get("1.0", "end"))

    def update_counts(self) -> None:
        try:
            n = len(self.parse_songs())
        except Exception:                                    # noqa: BLE001
            n = 0
        if n == 0:
            self.lbl_count.configure(text="还没有清单：可以导入文件、粘贴，或直接在上面输入",
                                     style="Hint.TLabel")
        else:
            self.lbl_count.configure(text=f"清单「{self.list_name}」共 {n} 首",
                                     style="Count.TLabel")

    def fill_songs(self, name: str, songs: list) -> None:
        self.list_name = name or "歌单"
        self.txt_songs.delete("1.0", "end")
        self.txt_songs.insert("1.0", "\n".join(s.display for s in songs))
        self.update_counts()

    def on_import(self) -> None:
        p = filedialog.askopenfilename(title="选择清单文件",
                                       filetypes=[("清单/CSV", "*.txt *.csv"), ("所有文件", "*.*")])
        if not p:
            return
        try:
            songs = core.read_list_file(Path(p))
        except Exception as e:                              # noqa: BLE001
            messagebox.showerror(APP_TITLE, f"读取失败：{e}")
            return
        if not songs:
            messagebox.showwarning(APP_TITLE, "这个文件里没解析出歌曲。\n"
                                              "清单格式应为一行一首「歌名 - 歌手」。")
            return
        self.fill_songs(Path(p).stem, songs)
        self.log(f"已导入清单：{Path(p).name}（{len(songs)} 首）")

    def on_paste(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            messagebox.showinfo(APP_TITLE, "剪贴板里没有文本内容。")
            return
        songs = core.parse_song_lines(text)
        if not songs:
            messagebox.showinfo(APP_TITLE, "剪贴板里的文本没解析出歌曲。\n"
                                           "需要一行一首「歌名 - 歌手」。")
            return
        self.list_name = "剪贴板清单"
        self.txt_songs.delete("1.0", "end")
        self.txt_songs.insert("1.0", "\n".join(s.display for s in songs))
        self.update_counts()
        self.log(f"已从剪贴板导入 {len(songs)} 首")

    def on_clear(self) -> None:
        self.txt_songs.delete("1.0", "end")
        self.list_name = "歌单"
        self.update_counts()

    # ------------------------------------------------------------ 线程通信
    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "status":
                    self.set_status(payload)
                elif kind == "match":
                    cur, total = payload
                    self.pb_file.configure(maximum=max(total, 1), value=cur)
                    self.lbl_file.configure(text=f"{cur} / {total}")
                    self.set_status(f"匹配中 {cur}/{total}")
                elif kind == "bytes":
                    done, total = payload
                    self.pb_byte.configure(maximum=max(total, 1), value=min(done, total))
                    pct = (done / total * 100) if total else 100
                    self.lbl_byte.configure(
                        text=f"{core.human(done)} / {core.human(total)}  {pct:.0f}%")
                    self.set_status(f"写入中 {core.human(done)} / {core.human(total)}（{pct:.0f}%）")
                elif kind == "done":
                    self.set_busy(False)
                    self.nb.select(self.tab_log)      # 跑完自动切到日志看明细
                    self.report_done(payload)
                elif kind == "ff":
                    self.apply_ff_state(payload)
                elif kind == "cfile":
                    idx, total, name = payload
                    self.lbl_cv_file.configure(text=f"{idx} / {total}（转换中）")
                    self.lbl_cv_cur.configure(text=f"正在转换：{name}")
                    self.set_status(f"转换中 {idx + 1}/{total}：{name}")
                elif kind == "cbytes":
                    done, total = payload
                    self.pb_cv_byte.configure(maximum=max(total, 1), value=min(done, total))
                    pct = (done / total * 100) if total else 100
                    self.lbl_cv_byte.configure(
                        text=f"{core.human(done)} / {core.human(total)}  {pct:.0f}%")
                elif kind == "cfdone":
                    idx, total = payload
                    self.pb_cv_file.configure(maximum=max(total, 1), value=idx + 1)
                    self.lbl_cv_file.configure(text=f"{idx + 1} / {total}")
                elif kind == "cdone":
                    self.set_busy(False)
                    self.nb.select(self.tab_log)
                    self.report_conv_done(payload)
                elif kind == "error":
                    self.set_busy(False)
                    self.nb.select(self.tab_log)
                    self.set_status("出错")
                    self.log("[错误] " + payload)
                    messagebox.showerror(APP_TITLE, payload[:800])
        except queue.Empty:
            pass
        self.after(120, self._poll)

    # ------------------------------------------------------------ 停止
    def on_stop(self) -> None:
        if not self.busy:
            return
        self.stop_evt.set()
        self.btn_stop.configure(state="disabled")
        self.btn_cv_stop.configure(state="disabled")
        self.set_status("正在停止…（当前文件收尾后结束）")
        self.log("已发出停止指令，正在收尾…")

    # ------------------------------------------------------------ 执行
    def run_job(self, dry: bool) -> None:
        if self.busy:
            return
        src_txt = self.var_src.get().strip()
        src = Path(src_txt)
        if not src_txt or not src.is_dir():
            messagebox.showwarning(APP_TITLE, "请先选好「音乐文件夹」。")
            return
        dst_raw = self.var_dst.get().strip()
        if not dst_raw:
            messagebox.showwarning(APP_TITLE, "请先选好输出文件夹。")
            return
        songs = self.parse_songs()
        if not songs:
            messagebox.showwarning(APP_TITLE,
                                   "清单是空的：先导入清单文件、粘贴，或直接输入「歌名 - 歌手」。")
            return

        dest = Path(dst_raw) / core.safe_name(self.list_name)
        mode = self.var_mode.get()
        on_exist = self.var_exist.get()
        if mode == "move" and not dry:
            if not messagebox.askyesno(APP_TITLE,
                                       f"移动模式会把这些歌从原文件夹搬到：\n{dest}\n\n"
                                       f"原文件不会保留，确定继续吗？"):
                return

        self.stop_evt.clear()
        self.set_busy(True)
        self.pb_file.configure(value=0, maximum=100)
        self.pb_byte.configure(value=0, maximum=100)
        self.lbl_file.configure(text=f"0 / {len(songs)}")
        self.lbl_byte.configure(text="0 B / 0 B")
        self.set_status("准备中…")
        self.log("—" * 46)
        self.log(f"{'预览' if dry else '开始处理'}：{len(songs)} 首 → {dest}"
                 f"（{'复制' if mode == 'copy' else '移动'}，"
                 f"同名{'跳过' if on_exist == 'skip' else '替换'}）")

        def work() -> None:
            try:
                st = core.organize(
                    songs, src, dest, self.list_name,
                    mode=mode, on_exist=on_exist, dry_run=dry,
                    should_stop=self.stop_evt.is_set,
                    on_match=lambda c, t, s: self.q.put(("match", (c, t))),
                    on_copy=lambda d, t, n: self.q.put(("bytes", (d, t))),
                    log=lambda m: self.q.put(("log", m)))
                self.q.put(("done", (st, dry)))
            except Exception:                                # noqa: BLE001
                self.q.put(("error", "处理失败：\n" + traceback.format_exc()))

        threading.Thread(target=work, daemon=True).start()

    def report_done(self, payload) -> None:
        st, dry = payload
        self.pb_file.configure(maximum=max(st["total"], 1), value=st["total"])
        self.pb_byte.configure(maximum=max(st["bytes_total"], 1), value=st["bytes_done"])
        self.lbl_byte.configure(
            text=f"{core.human(st['bytes_done'])} / {core.human(st['bytes_total'])}")
        self.lbl_file.configure(text=f"{st['total']} / {st['total']}")

        self.last_dest = Path(st["dest"])
        self.log(f"精确命中 {st['hit']} ｜ 模糊 {st['fuzzy']} ｜ 多候选 {st['multi']} ｜ "
                 f"同名跳过 {st['skip']} ｜ 已替换 {st.get('replace', 0)} ｜ 未找到 {st['miss']}"
                 + (f" ｜ 写入失败 {st['fail']}" if st["fail"] else ""))
        self.log(f"数据量 {core.human(st['bytes_done'])} / {core.human(st['bytes_total'])}，"
                 f"用时 {st['elapsed']:.1f}s")
        if st["skipped"]:
            self.log(f"因目标已存在而跳过 {len(st['skipped'])} 首"
                     f"（明细见跳过清单）：")
            for s, dstp in st["skipped"][:15]:
                self.log(f"  跳过：{s.display} → {dstp.name}")
            if len(st["skipped"]) > 15:
                self.log(f"  … 其余 {len(st['skipped']) - 15} 首见跳过清单")
        if st["missing"]:
            for s in st["missing"][:15]:
                self.log("  缺失：" + s.display)
            if len(st["missing"]) > 15:
                self.log(f"  … 其余 {len(st['missing']) - 15} 首见缺失清单")
        if st["ncm"]:
            self.log(f"[提醒] {len(st['ncm'])} 首命中的是 .ncm 加密文件，"
                     f"只能在对应客户端内播放。")
        self.log(f"报告：{st['report']}")
        self.btn_open.configure(state="normal")

        if st["stopped"]:
            self.set_status(f"已停止：命中 {st['hit'] + st['fuzzy']}/{st['total']}，"
                            f"已写入 {core.human(st['bytes_done'])}")
            messagebox.showinfo(APP_TITLE,
                                "已停止。\n\n已完成的文件保留在原处，正在写的那个半成品已删除。\n"
                                "报告已按实际结果生成。")
            return

        self.set_status(("预览完成（没有写入任何文件）" if dry else "处理完成") +
                        f"：命中 {st['hit'] + st['fuzzy']}/{st['total']}"
                        + (f"，跳过 {st['skip']}" if st["skip"] else "")
                        + (f"，替换 {st['replace']}" if st.get("replace") else ""))
        if not dry and (st["hit"] + st["fuzzy"]):
            if messagebox.askyesno(APP_TITLE,
                                   f"完成：命中 {st['hit'] + st['fuzzy']}/{st['total']}，"
                                   f"跳过 {st['skip']}，替换 {st.get('replace', 0)}，"
                                   f"未找到 {st['miss']}。\n"
                                   f"数据量 {core.human(st['bytes_done'])}。\n\n"
                                   f"要打开输出文件夹吗？"):
                self.open_dest()

    def open_dest(self) -> None:
        p = self.last_dest or Path(self.var_dst.get().strip())
        if not p or not p.exists():
            messagebox.showinfo(APP_TITLE, "输出文件夹还没生成。")
            return
        try:
            if os.name == "nt":
                os.startfile(str(p))                        # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p)])
        except Exception as e:                              # noqa: BLE001
            messagebox.showinfo(APP_TITLE, f"打不开文件夹：{e}\n路径：{p}")


def main() -> None:
    _enable_dpi_awareness()
    app = App()
    app.mainloop()


if __name__ == "__main__":
    # 打包产物自检：不入主循环，只验证窗口能建、解析逻辑可用
    if "--selftest" in sys.argv:
        try:
            _enable_dpi_awareness()
            _app = App()
            _app.update()
            _app.txt_songs.insert("1.0", "99 - TizzyT\n周杰伦 - 稻香\n")
            _s = _app.parse_songs()
            _ok = (len(_s) == 2 and _s[0].title == "99" and _s[0].artists == ["TizzyT"]
                   and _s[1].title == "周杰伦" and _s[1].artists == ["稻香"]
                   and _app.var_exist.get() == "skip")
            _app.destroy()
            print("selftest:", "ok" if _ok else f"bad({[_x.display for _x in _s]})")
            if not _ok:
                sys.exit(1)

            # 顺带自检格式转换链路（没装 ffmpeg 时只报告跳过，不算失败）
            if conv is None:
                print("conv: 缺少 audio_convert.py")
            else:
                _ff = conv.find_ffmpeg()
                _ver = conv.ffmpeg_version(_ff)
                print("conv: ffmpeg =", _ff, "| 版本", _ver)
                if _ff and _ver:
                    import tempfile
                    import time as _t
                    with tempfile.TemporaryDirectory() as _td:
                        _src = Path(_td) / "a.wav"
                        subprocess.run(
                            [str(_ff), "-hide_banner", "-loglevel", "error", "-y",
                             "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                             str(_src)], check=True, timeout=60,
                            creationflags=conv._no_window())
                        _st = conv.convert_many([_src], Path(_td) / "out",
                                                conv.ConvertOptions(fmt="mp3"),
                                                workers=1, ffmpeg=_ff,
                                                on_log=lambda _m: None)
                        _dst = Path(_td) / "out" / "a.mp3"
                        print(f"conv: 转换自检 {'ok' if _st['ok'] == 1 and _dst.exists() else 'bad'}"
                              f"（{_dst.stat().st_size if _dst.exists() else 0} 字节，"
                              f"{_st['elapsed']:.1f}s）")
                        if not (_st["ok"] == 1 and _dst.exists()):
                            sys.exit(1)
                else:
                    print("conv: 本机没有 ffmpeg，格式转换页会显示为禁用（符合预期）")
            sys.exit(0)
        except Exception:
            traceback.print_exc()
            sys.exit(2)
    try:
        main()
    except Exception:                                       # noqa: BLE001
        _fail("启动失败：\n\n" + traceback.format_exc()[:1200])
