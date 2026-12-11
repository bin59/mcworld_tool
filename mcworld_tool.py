#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
网易我的世界（NetEase Minecraft Bedrock）存档解密 / 转 mcworld 工具

功能：
  1. 仅解密：把 db/ 下带 80 1D 30 01 魔数的文件解密，保留完整目录结构。
  2. 解密并转 mcworld：解密后剔除网易专用文件，按标准根目录结构打包为 .mcworld。

源存档永远只读，所有写入都在输出目录中进行。
"""

from __future__ import annotations

import ctypes
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

APP_NAME = "网易 MC 存档解密 / 转 mcworld"
APP_VERSION = "1.0.0"

MAGIC = b"\x80\x1d\x30\x01"
DEFAULT_KEY = b"88329851"
ROCKS_MAGIC = bytes.fromhex("57fb808b247547db")

NETEASE_TOP_FILES = {
    "netease_world_behavior_packs.json",
    "netease_world_resource_packs.json",
    "temp_level.dat",
}
NETEASE_TOP_DIRS = {"netease_config"}
DB_EXTRA_FILES = {"presets.json"}
STANDARD_TOP_FILES = {"level.dat", "level.dat_old", "levelname.txt", "world_icon.jpeg", "world_icon.png"}
STANDARD_TOP_DIRS = {"db", "behavior_packs", "resource_packs"}


# ---------------------------------------------------------------- 核心逻辑


class ToolError(Exception):
    pass


def xor_repeating(data: bytes, key: bytes) -> bytes:
    """用 8 字节循环密钥做 XOR；大整数实现，速度足够。"""
    if not data:
        return b""
    n = len(data)
    pattern = (key * ((n + len(key) - 1) // len(key)))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(pattern, "little")).to_bytes(n, "little")


def clean_input_path(text: str) -> Path:
    text = str(text).strip().strip('"').strip("'")
    text = os.path.expandvars(os.path.expanduser(text))
    return Path(text)


def is_world_root(p: Path) -> bool:
    if not p.is_dir():
        return False
    db = p / "db"
    return (p / "level.dat").is_file() and db.is_dir() and (db / "CURRENT").is_file()


def find_world_root(path: Path) -> Path:
    """支持：世界根目录、db 目录、包含唯一世界的父目录（最多向下两层）。"""
    if is_world_root(path):
        return path
    if path.is_file():
        raise ToolError("请选择文件夹，而不是文件。")
    if not path.is_dir():
        raise ToolError("路径不存在或不是文件夹：\n" + str(path))
    if path.name.lower() == "db" and is_world_root(path.parent):
        return path.parent

    candidates: list[Path] = []
    for depth in (1, 2):
        for child in path.rglob("*"):
            try:
                rel = child.relative_to(path)
            except ValueError:
                continue
            if len(rel.parts) != depth:
                continue
            if child.is_dir() and is_world_root(child):
                candidates.append(child)
        if candidates:
            break
    candidates = sorted(set(candidates))
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ToolError(
            "这个文件夹里没有找到有效的世界。\n\n"
            "有效世界需要同时包含：\n"
            "  level.dat\n  db/CURRENT\n  db/MANIFEST-*"
        )
    listing = "\n".join("  • " + str(c) for c in candidates[:10])
    raise ToolError("找到多个世界，请直接选择其中一个：\n\n" + listing)


def read_plain_current(db: Path) -> bytes:
    return (db / "CURRENT").read_bytes()


def manifest_candidates(db: Path) -> list[Path]:
    return sorted(p for p in db.glob("MANIFEST-*") if p.is_file())


def detect_key(db: Path) -> tuple[Optional[bytes], str]:
    """
    返回 (key, 说明)。key 为 None 表示 CURRENT 本来就是明文。
    先用默认密钥校验；不匹配时用 CURRENT 的已知明文反推密钥。
    """
    raw = read_plain_current(db)
    if not raw.startswith(MAGIC):
        return None, "CURRENT 未加密，按明文处理"

    body = raw[4:]
    default_plain = xor_repeating(body, DEFAULT_KEY).strip()
    try:
        name = default_plain.decode("ascii")
    except UnicodeDecodeError:
        name = ""
    if name and (db / name).is_file() and default_plain.strip() == name.encode():
        return DEFAULT_KEY, "使用网易默认密钥 88329851"

    # 用 MANIFEST 文件名做已知明文反推
    manifests = manifest_candidates(db)
    if not manifests:
        raise ToolError("db 目录缺少 MANIFEST-* 文件，存档可能不完整。")
    for m in manifests:
        known = m.name.encode("ascii", "ignore")
        if len(known) < 8 or len(body) < 8:
            continue
        candidate = bytes(body[i] ^ known[i] for i in range(8))
        plain = xor_repeating(body, candidate).strip()
        if plain == known:
            return candidate, "由 CURRENT 反推出自定义密钥：" + candidate.decode("ascii", "replace")
    raise ToolError("无法推导出密钥：CURRENT 解密结果与 MANIFEST 文件名不匹配。\n存档可能损坏，或不是网易加密格式。")


def decrypt_blob(data: bytes, key: bytes) -> bytes:
    return xor_repeating(data[4:], key)


def decrypt_file(src: Path, dst: Path, key: bytes) -> bool:
    data = src.read_bytes()
    if data.startswith(MAGIC):
        dst.write_bytes(decrypt_blob(data, key))
        return True
    dst.write_bytes(data)
    return False


def validate_manifest(data: bytes) -> bool:
    return b"leveldb.BytewiseComparator" in data or b"leveldb.BytewiseComparator" in data.replace(b"\x00", b"")


def collect_files(root: Path, mode: str) -> tuple[list[Path], list[Path]]:
    """返回 (文件相对路径列表, 需要保留的空目录列表)。"""
    files: list[Path] = []
    dirs: list[Path] = []
    if mode == "decrypt":
        for p in root.rglob("*"):
            rel = p.relative_to(root)
            if p.is_file():
                files.append(rel)
            elif p.is_dir() and not any(p.iterdir()):
                dirs.append(rel)
        return files, dirs

    # 转 mcworld：只保留国际版需要的标准内容
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        top = rel.parts[0]
        if rel.parts[0] in NETEASE_TOP_DIRS:
            continue
        if len(rel.parts) == 1 and p.is_file() and rel.name in NETEASE_TOP_FILES:
            continue
        if p.is_file():
            if top in STANDARD_TOP_DIRS or rel.as_posix() in STANDARD_TOP_FILES:
                if top == "db" and rel.name in DB_EXTRA_FILES:
                    continue
                files.append(rel)
        elif p.is_dir() and top in STANDARD_TOP_DIRS and not any(p.iterdir()):
            dirs.append(rel)
    return files, dirs


def safe_world_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().strip(".")
    if not name:
        name = "world"
    return name[:80]


def backup_existing(path: Path) -> Optional[Path]:
    if not path.exists():
        return None
    bak = path.with_name(path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
    n = 1
    while bak.exists():
        bak = path.with_name(path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S") + f"-{n}")
        n += 1
    path.rename(bak)
    return bak


@dataclass
class Report:
    source: Path
    output: Path
    key: Optional[bytes]
    key_note: str
    copied: int = 0
    decrypted: int = 0
    unchanged: int = 0
    warnings: int = 0


def process(
    input_path: Path,
    output_parent: Path,
    mode: str,
    progress: Callable[[float, str], None],
    log: Callable[[str], None],
) -> Report:
    root = find_world_root(input_path)
    db = root / "db"
    log(f"存档目录：{root}")

    key, key_note = detect_key(db)
    log("密钥：" + key_note)

    output_parent = output_parent.resolve()
    if output_parent == root or root in output_parent.parents:
        raise ToolError("输出目录不能位于源存档内部，请换一个位置。")
    output_parent.mkdir(parents=True, exist_ok=True)

    world_name = safe_world_name(root.name)
    files, empty_dirs = collect_files(root, mode)
    if not files:
        raise ToolError("没有找到可处理的文件。")

    total = len(files)
    report = Report(source=root, output=output_parent, key=key, key_note=key_note)
    log(f"待处理文件：{total} 个（模式：{'仅解密' if mode == 'decrypt' else '解密并转 mcworld'}）")

    stage: Optional[Path] = None
    try:
        if mode == "decrypt":
            target = output_parent / f"{world_name}_decrypted"
            if target.exists():
                bak = backup_existing(target)
                if bak:
                    log(f"已存在同名目录，已重命名为：{bak.name}")
            target.mkdir(parents=True)
            report.output = target
        else:
            stage = output_parent / f".mcnx_tmp_{os.getpid()}_{int(time.time())}"
            if stage.exists():
                shutil.rmtree(stage)
            stage.mkdir(parents=True)
            report.output = output_parent / f"{world_name}.mcworld"

        work_root = target if mode == "decrypt" else stage
        assert work_root is not None

        # 复制阶段（0-55%）
        for i, rel in enumerate(files, 1):
            src = root / rel
            dst = work_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            report.copied += 1
            if i % 4 == 0 or i == total:
                progress(i / total * 0.55, f"复制文件 {i}/{total}")
        for rel in empty_dirs:
            (work_root / rel).mkdir(parents=True, exist_ok=True)

        # 解密阶段（55-90%）
        db_out = work_root / "db"
        db_files = sorted(p for p in db_out.rglob("*") if p.is_file())
        dtotal = max(1, len(db_files))
        for i, p in enumerate(db_files, 1):
            data = p.read_bytes()
            if data.startswith(MAGIC):
                if key is None:
                    raise ToolError("检测到加密文件，但没有可用密钥。")
                p.write_bytes(decrypt_blob(data, key))
                report.decrypted += 1
            else:
                report.unchanged += 1
            if p.suffix == ".ldb":
                tail = p.read_bytes()[-8:]
                if tail != ROCKS_MAGIC:
                    report.warnings += 1
                    log(f"警告：{p.name} 尾部不是预期的 RocksDB 标记")
            progress(0.55 + i / dtotal * 0.35, f"解密数据库 {i}/{dtotal}")

        if mode == "decrypt":
            progress(1.0, "解密完成")
            log(f"完成：解密 {report.decrypted} 个，原本明文 {report.unchanged} 个")
            if report.warnings:
                log(f"有 {report.warnings} 个文件尾部校验异常，建议进游戏确认。")
            return report

        # 打包阶段（90-100%）
        assert stage is not None
        out_zip = report.output
        if out_zip.exists():
            bak = backup_existing(out_zip)
            if bak:
                log(f"已存在同名文件，已重命名为：{bak.name}")
        progress(0.9, "打包 mcworld …")
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
            for p in sorted(stage.rglob("*")):
                rel = p.relative_to(stage)
                if p.is_dir():
                    z.writestr(rel.as_posix() + "/", b"")
            for p in sorted(stage.rglob("*")):
                if p.is_file():
                    z.write(p, p.relative_to(stage).as_posix())
        with zipfile.ZipFile(out_zip) as z:
            names = set(z.namelist())
            if "level.dat" not in names:
                raise ToolError("打包校验失败：mcworld 根目录缺少 level.dat")
            if "db/CURRENT" not in names:
                raise ToolError("打包校验失败：mcworld 缺少 db/CURRENT")
        progress(1.0, "打包完成")
        log(f"完成：解密 {report.decrypted} 个，原本明文 {report.unchanged} 个")
        log(f"输出：{out_zip}")
        return report
    finally:
        if stage is not None and stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


# ---------------------------------------------------------------- 图形界面


def enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


BG = "#f4f7f6"
CARD = "#ffffff"
TEXT = "#1f2d2a"
MUTED = "#6b7c78"
ACCENT = "#3f7f6e"
ACCENT_DARK = "#326658"
ACCENT_LIGHT = "#e6f2ee"
BORDER = "#dbe6e2"


class App:
    def __init__(self, root) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.worker: Optional[threading.Thread] = None
        self.last_output: Optional[Path] = None

        root.title(APP_NAME)
        root.geometry("880x800")
        root.minsize(780, 700)
        root.configure(bg=BG)
        try:
            root.tk.call("tk", "scaling", max(1.0, root.winfo_fpixels("1i") / 72.0))
        except Exception:
            pass

        self.style = ttk.Style(root)
        try:
            self.style.theme_use("clam")
        except Exception:
            pass
        self._setup_style()

        self.path_var = tk.StringVar()
        self.out_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="mcworld")
        self.status_var = tk.StringVar(value="等待选择存档")
        self.preview_var = tk.StringVar(value="")

        self._build_ui()
        self.path_var.trace_add("write", lambda *_: self._refresh_preview())
        self.out_var.trace_add("write", lambda *_: self._refresh_preview())
        self.mode_var.trace_add("write", lambda *_: self._refresh_preview())
        self.root.after(100, self._poll_queue)

    # ---------- 样式

    def _setup_style(self) -> None:
        s = self.style
        s.configure(".", font=("Microsoft YaHei UI", 10), background=BG, foreground=TEXT)
        s.configure("Card.TFrame", background=CARD)
        s.configure("Bg.TFrame", background=BG)
        s.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Microsoft YaHei UI", 19, "bold"))
        s.configure("Sub.TLabel", background=BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        s.configure("Card.TLabel", background=CARD, foreground=TEXT)
        s.configure("Hint.TLabel", background=CARD, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        s.configure("Accent.TButton", background=ACCENT, foreground="#ffffff", borderwidth=0,
                    focusthickness=0, padding=(18, 9), font=("Microsoft YaHei UI", 10, "bold"))
        s.map("Accent.TButton", background=[("active", ACCENT_DARK), ("disabled", "#a9c4bc")])
        s.configure("Soft.TButton", background=ACCENT_LIGHT, foreground=ACCENT_DARK, borderwidth=0,
                    padding=(12, 7), font=("Microsoft YaHei UI", 9))
        s.map("Soft.TButton", background=[("active", "#d8e9e4")])
        s.configure("TEntry", fieldbackground="#ffffff", bordercolor=BORDER, lightcolor=BORDER,
                    darkcolor=BORDER, padding=6)
        s.configure("TRadiobutton", background=CARD, foreground=TEXT, font=("Microsoft YaHei UI", 10))
        s.map("TRadiobutton", background=[("active", CARD)])
        s.configure("TProgressbar", background=ACCENT, troughcolor="#e8efec", borderwidth=0, thickness=8)

    # ---------- 布局

    def _card(self, parent) -> "tk.Frame":
        tk = self.tk
        outer = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        inner = tk.Frame(outer, bg=CARD)
        inner.pack(fill="both", expand=True, padx=16, pady=12)
        return outer, inner

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk
        outer = tk.Frame(self.root, bg=BG)
        outer.pack(fill="both", expand=True, padx=22, pady=18)

        tk.Label(outer, text="网易 MC 存档解密工具", bg=BG, fg=TEXT,
                 font=("Microsoft YaHei UI", 19, "bold")).pack(anchor="w")
        tk.Label(outer, text="选择或粘贴存档文件夹，解密后可一键打包为可导入的 .mcworld。源存档只读。",
                 bg=BG, fg=MUTED, font=("Microsoft YaHei UI", 9)).pack(anchor="w", pady=(2, 14))

        # 路径卡片
        c1, b1 = self._card(outer)
        c1.pack(fill="x", pady=(0, 10))
        ttk.Label(b1, text="存档路径", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(b1, text="支持世界根目录、db 文件夹，或包含唯一世界的父文件夹",
                  style="Hint.TLabel").grid(row=1, column=0, columnspan=4, sticky="w", pady=(2, 8))
        self.path_entry = ttk.Entry(b1, textvariable=self.path_var)
        self.path_entry.grid(row=2, column=0, columnspan=2, sticky="ew", padx=(0, 8))
        ttk.Button(b1, text="浏览…", style="Soft.TButton", command=self.pick_folder).grid(row=2, column=2, padx=4)
        ttk.Button(b1, text="粘贴", style="Soft.TButton", command=self.paste_path).grid(row=2, column=3, padx=(4, 0))
        b1.columnconfigure(0, weight=1)
        b1.columnconfigure(1, weight=0)

        # 模式卡片
        c2, b2 = self._card(outer)
        c2.pack(fill="x", pady=(0, 10))
        ttk.Label(b2, text="处理方式", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(b2, text="1  仅解密（输出文件夹，保留全部原始内容）",
                        value="decrypt", variable=self.mode_var).grid(row=1, column=0, sticky="w", pady=(8, 2))
        ttk.Label(b2, text="适合自己检查、二次处理；网易专用文件会原样保留。",
                  style="Hint.TLabel").grid(row=2, column=0, sticky="w", padx=(24, 0))
        ttk.Radiobutton(b2, text="2  解密并转为 .mcworld（可直接导入国际版）",
                        value="mcworld", variable=self.mode_var).grid(row=3, column=0, sticky="w", pady=(10, 2))
        ttk.Label(b2, text="自动剔除 netease_config 等网易专用文件，按标准根目录结构打包。",
                  style="Hint.TLabel").grid(row=4, column=0, sticky="w", padx=(24, 0))

        # 输出卡片
        c3, b3 = self._card(outer)
        c3.pack(fill="x", pady=(0, 12))
        ttk.Label(b3, text="输出位置", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 10, "bold")).grid(row=0, column=0, sticky="w")
        self.out_entry = ttk.Entry(b3, textvariable=self.out_var)
        self.out_entry.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 2), padx=(0, 8))
        ttk.Button(b3, text="浏览…", style="Soft.TButton", command=self.pick_output).grid(row=1, column=2)
        b3.columnconfigure(0, weight=1)
        tk.Label(b3, textvariable=self.preview_var, bg=CARD, fg=MUTED,
                 font=("Microsoft YaHei UI", 9), anchor="w").grid(row=2, column=0, columnspan=3, sticky="w")

        # 操作栏
        row = tk.Frame(outer, bg=BG)
        row.pack(fill="x", pady=(0, 10))
        self.start_btn = ttk.Button(row, text="开始处理", style="Accent.TButton", command=self.start)
        self.start_btn.pack(side="left")
        self.open_btn = ttk.Button(row, text="打开输出文件夹", style="Soft.TButton",
                                   command=self.open_output, state="disabled")
        self.open_btn.pack(side="left", padx=(10, 0))
        self.status_label = tk.Label(row, textvariable=self.status_var, bg=BG, fg=MUTED,
                                     font=("Microsoft YaHei UI", 9))
        self.status_label.pack(side="right")

        self.progress = ttk.Progressbar(outer, maximum=100, mode="determinate")
        self.progress.pack(fill="x", pady=(0, 12))

        # 日志
        log_card, lb = self._card(outer)
        log_card.pack(fill="both", expand=True)
        ttk.Label(lb, text="处理日志", style="Card.TLabel",
                  font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        text_wrap = tk.Frame(lb, bg=CARD)
        text_wrap.pack(fill="both", expand=True, pady=(8, 0))
        self.log_text = tk.Text(text_wrap, wrap="word", bg="#fbfdfc", fg="#33443f",
                                relief="flat", borderwidth=0, padx=10, pady=8,
                                font=("Cascadia Mono", 9), state="disabled")
        scroll = ttk.Scrollbar(text_wrap, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.log("提示：把存档文件夹拖进输入框即可粘贴路径；路径带引号也能识别。")

    # ---------- 交互

    def pick_folder(self) -> None:
        from tkinter import filedialog
        p = filedialog.askdirectory(title="选择网易存档文件夹")
        if p:
            self.path_var.set(p)
            self._default_output()

    def pick_output(self) -> None:
        from tkinter import filedialog
        p = filedialog.askdirectory(title="选择输出位置")
        if p:
            self.out_var.set(p)
            self._refresh_preview()

    def paste_path(self) -> None:
        try:
            text = self.root.clipboard_get()
        except Exception:
            text = ""
        if text.strip():
            self.path_var.set(text.strip())
            self._default_output()

    def _default_output(self) -> None:
        try:
            p = clean_input_path(self.path_var.get())
            if p.is_file():
                p = p.parent
            if p.name.lower() == "db":
                p = p.parent
            self.out_var.set(str(p.parent if p.name else p))
        except Exception:
            pass
        self._refresh_preview()

    def _refresh_preview(self) -> None:
        try:
            src = clean_input_path(self.path_var.get())
            if not str(self.path_var.get()).strip():
                self.preview_var.set("")
                return
            root = find_world_root(src) if src.exists() else None
            name = safe_world_name(root.name if root else (src.name or "world"))
            parent = clean_input_path(self.out_var.get()) if self.out_var.get().strip() else (
                root.parent if root else src.parent)
            if self.mode_var.get() == "decrypt":
                self.preview_var.set(f"将输出文件夹：{parent / (name + '_decrypted')}")
            else:
                self.preview_var.set(f"将输出文件：{parent / (name + '.mcworld')}")
        except Exception as e:
            self.preview_var.set(str(e).split("\n")[0])

    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {msg}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        try:
            src = clean_input_path(self.path_var.get())
            if not str(self.path_var.get()).strip():
                raise ToolError("请先选择或粘贴存档路径。")
            root = find_world_root(src)
        except Exception as e:
            self._show_error(str(e))
            return
        if not self.out_var.get().strip():
            self.out_var.set(str(root.parent))
        try:
            out_parent = clean_input_path(self.out_var.get())
        except Exception as e:
            self._show_error(str(e))
            return

        try:
            if out_parent.resolve() == root or root in out_parent.resolve().parents:
                raise ToolError("输出目录不能位于源存档内部，请换一个位置。")
            name = safe_world_name(root.name)
            predicted = out_parent / (name + ("_decrypted" if self.mode_var.get() == "decrypt" else ".mcworld"))
            if predicted.exists():
                from tkinter import messagebox
                ok = messagebox.askyesno(
                    "目标已存在",
                    f"目标已存在：\n{predicted}\n\n继续会把旧目标重命名为 .bak-时间戳，不会删除。是否继续？")
                if not ok:
                    return
        except ToolError as e:
            self._show_error(str(e))
            return
        except Exception as e:
            self._show_error(str(e))
            return

        self.start_btn.configure(state="disabled")
        self.open_btn.configure(state="disabled")
        self.progress["value"] = 0
        self.status_var.set("处理中…")
        mode = self.mode_var.get()
        self.q.put(("log", f"开始处理：{root}"))
        self.worker = threading.Thread(
            target=self._run_worker, args=(root, out_parent, mode), daemon=True)
        self.worker.start()

    def _run_worker(self, root: Path, out_parent: Path, mode: str) -> None:
        try:
            report = process(
                root, out_parent, mode,
                progress=lambda v, s: self.q.put(("progress", (v, s))),
                log=lambda m: self.q.put(("log", m)),
            )
            self.q.put(("done", report))
        except Exception as e:
            self.q.put(("log", "错误：" + str(e)))
            if not isinstance(e, ToolError):
                self.q.put(("log", traceback.format_exc()))
            self.q.put(("failed", e))

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "progress":
                    v, s = payload
                    self.progress["value"] = max(0, min(100, v * 100))
                    self.status_var.set(s)
                elif kind == "done":
                    self._on_done(payload)
                elif kind == "failed":
                    self._on_failed(payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _on_done(self, report: Report) -> None:
        self.start_btn.configure(state="normal")
        self.open_btn.configure(state="normal")
        self.last_output = report.output
        self.progress["value"] = 100
        self.status_var.set("完成")
        from tkinter import messagebox
        messagebox.showinfo("处理完成", f"输出已生成：\n\n{report.output}\n\n"
                                        f"解密 {report.decrypted} 个文件，原本明文 {report.unchanged} 个。")

    def _on_failed(self, e: Exception) -> None:
        self.start_btn.configure(state="normal")
        self.status_var.set("失败")
        self._show_error(str(e))

    def _show_error(self, msg: str) -> None:
        from tkinter import messagebox
        messagebox.showerror("出错了", msg)

    def open_output(self) -> None:
        if not self.last_output:
            return
        p = self.last_output
        if p.is_file():
            p = p.parent
        try:
            os.startfile(str(p))
        except Exception as e:
            self._show_error(str(e))


def main() -> int:
    enable_dpi_awareness()
    import tkinter as tk
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
