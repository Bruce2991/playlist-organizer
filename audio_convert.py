#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""audio_convert.py —— 音频格式转换核心（依赖外部 ffmpeg）

设计取舍：
· 不内置任何解码器，全部交给 ffmpeg 子进程 —— 格式覆盖最全、编码速度最快
· 单文件由 ffmpeg 自身多线程；本模块再并发跑多个文件，小文件多的库提升明显
· 找不到 ffmpeg 时一律返回明确的"不可用"，绝不静默降级或偷偷换编码器

对外主要接口：
    find_ffmpeg()                  -> Path | None
    ffmpeg_version(path)           -> str | None
    scan_audio(folder, recursive)  -> list[Path]
    convert_many(files, dest, ...) -> dict   统计 + 生成 CSV 报告

也可直接当命令行用：
    py audio_convert.py --src "D:\\Music" --fmt mp3 --quality 320k --workers 6
"""
from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

# ---------------------------------------------------------------- 常量

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".aac", ".ape", ".wav", ".ogg", ".opus",
              ".wma", ".wv", ".dsf", ".dff", ".aiff", ".aif", ".m4b")

#: 目标格式定义。qualities 里是「显示名 -> 附加参数」，第一个为默认值。
FORMATS: dict[str, dict] = {
    "mp3": {
        "label": "MP3（通用，车机/U 盘首选）",
        "ext": ".mp3",
        "muxer": "mp3",
        "cover": True,
        "base": ["-c:a", "libmp3lame"],
        "qualities": {
            "320k 最高": ["-b:a", "320k"],
            "256k": ["-b:a", "256k"],
            "192k 均衡": ["-b:a", "192k"],
            "128k 省空间": ["-b:a", "128k"],
            "VBR 高品质 -q:a 0": ["-q:a", "0"],
            "VBR 标准 -q:a 2": ["-q:a", "2"],
        },
    },
    "flac": {
        "label": "FLAC（无损）",
        "ext": ".flac",
        "muxer": "flac",
        "cover": True,
        "base": ["-c:a", "flac"],
        "qualities": {
            "压缩 5（平衡）": ["-compression_level", "5"],
            "压缩 8（更小更慢）": ["-compression_level", "8"],
            "压缩 0（最快）": ["-compression_level", "0"],
        },
    },
    "m4a": {
        "label": "M4A / AAC（苹果设备）",
        "ext": ".m4a",
        "muxer": "ipod",
        "cover": True,
        "base": ["-c:a", "aac"],
        "qualities": {
            "256k": ["-b:a", "256k"],
            "320k": ["-b:a", "320k"],
            "192k": ["-b:a", "192k"],
            "128k": ["-b:a", "128k"],
        },
    },
    "wav": {
        "label": "WAV（未压缩 PCM）",
        "ext": ".wav",
        "muxer": "wav",
        "cover": False,
        "base": [],
        "qualities": {
            "16 bit": ["-c:a", "pcm_s16le"],
            "24 bit": ["-c:a", "pcm_s24le"],
            "32 bit 浮点": ["-c:a", "pcm_f32le"],
        },
    },
    "ogg": {
        "label": "OGG / Vorbis",
        "ext": ".ogg",
        "muxer": "ogg",
        "cover": False,
        "base": ["-c:a", "libvorbis"],
        "qualities": {
            "q6 约 192k": ["-q:a", "6"],
            "q8 约 256k": ["-q:a", "8"],
            "q4 约 128k": ["-q:a", "4"],
        },
    },
    "opus": {
        "label": "OPUS（同码率音质最好）",
        "ext": ".opus",
        "muxer": "opus",
        "cover": False,
        "base": ["-c:a", "libopus"],
        "qualities": {
            "160k": ["-b:a", "160k"],
            "128k": ["-b:a", "128k"],
            "96k": ["-b:a", "96k"],
            "192k": ["-b:a", "192k"],
        },
    },
}

SAMPLE_RATES = ["自动", "44100", "48000", "96000", "22050"]
CHANNELS = ["自动", "单声道", "立体声"]

#: 各格式"无损/未压缩"的集合，用于提示降质
LOSSLESS_SRC = {".flac", ".wav", ".ape", ".wv", ".aiff", ".aif", ".dsf", ".dff"}
LOSSLESS_DST = {"flac", "wav"}


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} GB"


# ---------------------------------------------------------------- ffmpeg 探测

def _app_dirs() -> list[Path]:
    """程序可能被放到的位置：exe/脚本所在目录及其 bin、tools 子目录。"""
    cands: list[Path] = []
    try:
        if getattr(sys, "frozen", False):
            base = Path(sys.executable).resolve().parent
        else:
            base = Path(__file__).resolve().parent
        cands += [base, base / "bin", base / "tools",
                  base / "ffmpeg", base / "ffmpeg" / "bin"]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cands += [Path(meipass), Path(meipass) / "ffmpeg" / "bin"]
    except Exception:                                        # noqa: BLE001
        pass
    return cands


def _common_paths() -> list[Path]:
    out: list[Path] = []
    for root in (r"C:\ffmpeg", r"C:\ffmpeg\bin", r"D:\ffmpeg", r"D:\ffmpeg\bin",
                 r"C:\Program Files\ffmpeg\bin",
                 r"C:\ProgramData\chocolatey\bin"):
        out.append(Path(root))
    home = Path.home()
    out += [
        home / "scoop" / "shims",
        home / "scoop" / "apps" / "ffmpeg" / "current" / "bin",
        home / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links",
    ]
    return out


def find_ffmpeg() -> Optional[Path]:
    """按 环境变量 → 程序目录 → PATH → 常见安装位置 的顺序找 ffmpeg.exe。"""
    env = os.environ.get("FFMPEG_PATH", "").strip()
    if env:
        p = Path(env)
        if p.is_file():
            return p
        if (p / "ffmpeg.exe").is_file():
            return p / "ffmpeg.exe"

    names = ["ffmpeg.exe", "ffmpeg"] if os.name == "nt" else ["ffmpeg"]
    for d in _app_dirs() + _common_paths():
        try:
            for nm in names:
                p = d / nm
                if p.is_file():
                    return p
        except OSError:
            continue

    w = shutil.which("ffmpeg")
    return Path(w) if w else None


def find_ffprobe(ffmpeg: Optional[Path]) -> Optional[Path]:
    if not ffmpeg:
        return shutil.which("ffprobe") and Path(shutil.which("ffprobe"))  # type: ignore[arg-type]
    for nm in ("ffprobe.exe", "ffprobe"):
        p = ffmpeg.parent / nm
        if p.is_file():
            return p
    w = shutil.which("ffprobe")
    return Path(w) if w else None


def ffmpeg_version(ffmpeg: Optional[Path], timeout: float = 6.0) -> Optional[str]:
    """返回 "6.1.1-full_build" 这类版本号；跑不起来返回 None。"""
    if not ffmpeg:
        return None
    try:
        cp = subprocess.run([str(ffmpeg), "-hide_banner", "-version"],
                            capture_output=True, text=True, timeout=timeout,
                            creationflags=_no_window())
        line = (cp.stdout or cp.stderr or "").splitlines()[0] if (cp.stdout or cp.stderr) else ""
        if cp.returncode != 0 or not line:
            return None
        parts = line.split()
        # ffmpeg version 6.1.1-full_build-www.gyan.dev Copyright ...
        return parts[2] if len(parts) > 2 else line
    except Exception:                                        # noqa: BLE001
        return None


def _no_window() -> int:
    return 0x08000000 if os.name == "nt" else 0        # CREATE_NO_WINDOW


def probe_duration(ffprobe: Optional[Path], src: Path) -> Optional[float]:
    if not ffprobe:
        return None
    try:
        cp = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(src)],
            capture_output=True, text=True, timeout=15, creationflags=_no_window())
        v = (cp.stdout or "").strip().splitlines()
        return float(v[0]) if v and v[0] else None
    except Exception:                                        # noqa: BLE001
        return None


# ---------------------------------------------------------------- 扫描

def scan_audio(folder: Path, recursive: bool = True) -> list[Path]:
    """列出文件夹里的音频文件（按路径排序，同一批跑两次顺序一致）。"""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    out: list[Path] = []
    if recursive:
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if Path(f).suffix.lower() in AUDIO_EXTS and not f.startswith("."):
                    out.append(Path(root) / f)
    else:
        for f in folder.iterdir():
            if f.is_file() and f.suffix.lower() in AUDIO_EXTS and not f.name.startswith("."):
                out.append(f)
    out.sort(key=lambda p: (str(p.parent).lower(), p.name.lower()))
    return out


# ---------------------------------------------------------------- 参数

@dataclass
class ConvertOptions:
    fmt: str = "mp3"
    quality: str = ""                 # 空 = 用该格式默认（第一个）
    sample_rate: str = "自动"
    channels: str = "自动"
    keep_meta: bool = True            # 保留标签与封面
    copy_only: bool = False           # 只换封装，不解码（最快，但要求编码兼容）

    def quality_args(self) -> list[str]:
        q = FORMATS[self.fmt]["qualities"]
        name = self.quality if self.quality in q else next(iter(q))
        return list(q[name])


def build_cmd(ffmpeg: Path, src: Path, out: Path, opt: ConvertOptions) -> list[str]:
    spec = FORMATS[opt.fmt]
    cmd = [str(ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
           "-i", str(src)]

    cover = bool(spec["cover"]) and opt.keep_meta
    cmd += ["-map", "0:a:0"]
    if cover:
        cmd += ["-map", "0:v:0?", "-c:v", "copy", "-disposition:v", "attached_pic"]

    if opt.copy_only:
        cmd += ["-c:a", "copy"]
    else:
        cmd += list(spec["base"])
        cmd += opt.quality_args()
        if opt.sample_rate and opt.sample_rate != "自动":
            cmd += ["-ar", opt.sample_rate]
        if opt.channels == "单声道":
            cmd += ["-ac", "1"]
        elif opt.channels == "立体声":
            cmd += ["-ac", "2"]

    cmd += ["-map_metadata", "0" if opt.keep_meta else "-1"]
    if opt.fmt == "mp3" and cover:
        cmd += ["-id3v2_version", "3"]
    cmd += ["-f", spec["muxer"]]
    cmd += ["-progress", "pipe:1", "-nostats", str(out)]
    return cmd


# ---------------------------------------------------------------- 单文件

def _tmp_path(dst: Path) -> Path:
    return dst.with_name(dst.name + ".part")


def convert_one(ffmpeg: Path, src: Path, dst: Path, opt: ConvertOptions,
                ffprobe: Optional[Path] = None,
                on_frac: Optional[Callable[[float], None]] = None,
                should_stop: Optional[Callable[[], bool]] = None,
                registry: Optional[set] = None,
                reg_lock: Optional[threading.Lock] = None) -> tuple[bool, str]:
    """转一个文件。返回 (成功?, 说明)。失败时会清掉半成品。"""
    tmp = _tmp_path(dst)
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if tmp.exists():
            tmp.unlink()
    except OSError as e:
        return False, f"无法写入目标目录：{e}"

    dur = probe_duration(ffprobe, src) if on_frac else None
    cmd = build_cmd(ffmpeg, src, tmp, opt)
    last = 0.0
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, bufsize=1, creationflags=_no_window(),
                                encoding="utf-8", errors="replace")
    except Exception as e:                                   # noqa: BLE001
        return False, f"启动 ffmpeg 失败：{e}"

    if registry is not None:
        if reg_lock:
            with reg_lock:
                registry.add(proc)
        else:
            registry.add(proc)

    err_buf: list[str] = []

    def _drain() -> None:
        try:
            for line in proc.stderr:                          # type: ignore[union-attr]
                if line.strip():
                    err_buf.append(line.rstrip())
                    if len(err_buf) > 40:
                        del err_buf[0]
        except Exception:                                     # noqa: BLE001
            pass

    th = threading.Thread(target=_drain, daemon=True)
    th.start()

    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                if should_stop and should_stop():
                    try:
                        proc.terminate()
                    except Exception:                         # noqa: BLE001
                        pass
                    break
                if not line:
                    continue
                line = line.strip()
                if line.startswith("out_time_us=") and on_frac and dur:
                    try:
                        sec = int(line.split("=", 1)[1]) / 1_000_000.0
                    except ValueError:
                        continue
                    frac = 0.0 if dur <= 0 else max(0.0, min(1.0, sec / dur))
                    if frac - last >= 0.02:
                        last = frac
                        on_frac(frac)
        rc = proc.wait(timeout=60 * 60)
    except Exception as e:                                    # noqa: BLE001
        try:
            proc.kill()
        except Exception:                                     # noqa: BLE001
            pass
        _cleanup(tmp)
        return False, f"转换异常：{e}"
    finally:
        th.join(timeout=2)
        if registry is not None:
            if reg_lock:
                with reg_lock:
                    registry.discard(proc)
            else:
                registry.discard(proc)

    if proc.returncode != 0:
        _cleanup(tmp)
        msg = " / ".join(err_buf[-3:]) if err_buf else f"ffmpeg 退出码 {proc.returncode}"
        return False, msg[:400]

    # 成功：把 .part 改名成正式文件（同盘 rename 原子完成，不会留半成品）
    try:
        if dst.exists():
            dst.unlink()
        os.replace(tmp, dst)
    except OSError as e:
        _cleanup(tmp)
        return False, f"落盘失败：{e}"
    if on_frac:
        on_frac(1.0)
    return True, ""


def _cleanup(p: Path) -> None:
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------- 批量

@dataclass
class ConvertStats:
    total: int = 0
    ok: int = 0
    fail: int = 0
    skip: int = 0
    stopped: bool = False
    bytes_total: int = 0
    bytes_done: int = 0
    elapsed: float = 0.0
    out_dir: str = ""
    report: str = ""
    errors: list[tuple[str, str]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "total": self.total, "ok": self.ok, "fail": self.fail, "skip": self.skip,
            "stopped": self.stopped, "bytes_total": self.bytes_total,
            "bytes_done": self.bytes_done, "elapsed": self.elapsed,
            "out_dir": self.out_dir, "report": self.report,
            "errors": self.errors, "skipped": self.skipped,
        }


def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    stem, suffix, i = p.stem, p.suffix, 1
    while True:
        cand = p.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
        i += 1


def default_workers() -> int:
    cpu = os.cpu_count() or 4
    # ffmpeg 自己已经吃满单文件的多核，这里并行的是"多个文件"，不用开太满
    return max(2, min(8, cpu // 2))


def convert_many(files: Iterable[Path], dest: Path, opt: ConvertOptions,
                 workers: int = 0, on_exist: str = "skip",
                 ffmpeg: Optional[Path] = None,
                 on_log: Optional[Callable[[str], None]] = None,
                 on_file_start: Optional[Callable[[int, int, str, int], None]] = None,
                 on_file_done: Optional[Callable[[int, int, bool, str], None]] = None,
                 on_bytes: Optional[Callable[[int, int], None]] = None,
                 should_stop: Optional[Callable[[], bool]] = None) -> dict:
    """并发转换一批文件。

    on_exist: skip（目标已存在就跳过）/ replace（覆盖）/ rename（自动加序号）
    """
    log = on_log or (lambda _m: None)
    stop = should_stop or (lambda: False)
    files = [Path(f) for f in files]
    st = ConvertStats(total=len(files), out_dir=str(dest))
    ffmpeg = ffmpeg or find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("找不到 ffmpeg，无法转换")
    ffprobe = find_ffprobe(ffmpeg)
    spec = FORMATS[opt.fmt]
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    st.bytes_total = sum(f.stat().st_size for f in files if f.exists())

    lock = threading.Lock()
    registry: set = set()
    frac: dict[int, float] = {}
    finished_bytes = [0]
    rows: list[list[str]] = []
    t0 = time.time()

    def emit_bytes() -> None:
        if not on_bytes:
            return
        with lock:
            done = finished_bytes[0] + int(sum(
                frac.get(i, 0.0) * sizes.get(i, 0) for i in frac))
        on_bytes(min(done, st.bytes_total), st.bytes_total)

    sizes = {i: (f.stat().st_size if f.exists() else 0) for i, f in enumerate(files)}

    def one(i: int, src: Path) -> None:
        nonlocal st
        if stop():
            return
        dst = dest / (src.stem + spec["ext"])
        if dst.resolve() == src.resolve():          # 原地同格式，加后缀避免自毁
            dst = dest / (src.stem + "_转换" + spec["ext"])
        if on_exist == "skip" and dst.exists():
            with lock:
                st.skip += 1
                st.skipped.append((src.name, dst.name))
                finished_bytes[0] += sizes.get(i, 0)
                rows.append([str(src), str(dst), opt.fmt, "跳过(已存在)", "0.0", ""])
            log(f"跳过（已存在）：{src.name}")
            if on_file_done:
                on_file_done(i, st.total, True, "skip")
            emit_bytes()
            return
        if on_exist == "rename":
            dst = unique_path(dst)

        if on_file_start:
            on_file_start(i, st.total, src.name, sizes.get(i, 0))
        t = time.time()
        ok, err = convert_one(
            ffmpeg, src, dst, opt, ffprobe=ffprobe,
            on_frac=lambda fr, _i=i: (frac.__setitem__(_i, fr), emit_bytes())[1],
            should_stop=stop, registry=registry, reg_lock=lock)
        dt = time.time() - t
        with lock:
            frac.pop(i, None)
            rows.append([str(src), str(dst), opt.fmt, "成功" if ok else "失败",
                         f"{dt:.1f}", err])
            if ok:
                st.ok += 1
                finished_bytes[0] += sizes.get(i, 0)
            else:
                st.fail += 1
                st.errors.append((src.name, err))
        if ok:
            speed = (sizes.get(i, 0) / 1024 / 1024 / dt) if dt > 0 else 0
            log(f"完成：{src.name} → {dst.name}（{dt:.1f}s，{speed:.1f} MB/s）")
        else:
            log(f"失败：{src.name} —— {err}")
        if on_file_done:
            on_file_done(i, st.total, ok, err)
        emit_bytes()

    n = workers if workers and workers > 0 else default_workers()
    log(f"开始转换 {len(files)} 个文件 → {spec['label']}，"
        f"并行 {n} 个（ffmpeg: {ffmpeg}）")
    try:
        with ThreadPoolExecutor(max_workers=n) as ex:
            futs = [ex.submit(one, i, f) for i, f in enumerate(files)]
            for fu in futs:
                try:
                    fu.result()
                except Exception as e:                        # noqa: BLE001
                    log(f"线程异常：{e}")
    finally:
        st.bytes_done = min(finished_bytes[0], st.bytes_total)
        st.elapsed = time.time() - t0
        if stop():
            st.stopped = True
            # 停下来的话把还在跑的 ffmpeg 一起收掉，别留后台进程
            with lock:
                for p in list(registry):
                    try:
                        p.terminate()
                    except Exception:                         # noqa: BLE001
                        pass

    # 报告
    try:
        rp = dest / f"转换报告_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        with open(rp, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["源文件", "输出文件", "目标格式", "状态", "用时(秒)", "说明"])
            w.writerows(rows)
        st.report = str(rp)
    except OSError:
        st.report = ""

    with lock:
        st.bytes_done = min(finished_bytes[0], st.bytes_total) if st.bytes_total else finished_bytes[0]
    log(f"结束：成功 {st.ok}，失败 {st.fail}，跳过 {st.skip}，用时 {st.elapsed:.1f}s")
    return st.as_dict()


# ---------------------------------------------------------------- 命令行

def _cli(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="音频批量转换（依赖 ffmpeg）")
    ap.add_argument("--src", default="", help="源文件夹")
    ap.add_argument("--dest", default="", help="输出文件夹（默认 源\\_转换后）")
    ap.add_argument("--fmt", default="mp3", choices=list(FORMATS))
    ap.add_argument("--quality", default="", help="质量档位名（见 --list）")
    ap.add_argument("--sample-rate", default="自动", dest="sr")
    ap.add_argument("--channels", default="自动")
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--on-exist", default="skip", choices=["skip", "replace", "rename"])
    ap.add_argument("--copy-only", action="store_true", help="只换封装不解码")
    ap.add_argument("--no-recursive", action="store_true")
    ap.add_argument("--list", action="store_true", help="列出各格式的质量档位")
    a = ap.parse_args(argv)

    if a.list:
        for k, v in FORMATS.items():
            print(f"{k:6s} {v['label']}  可选：{list(v['qualities'])}")
        return 0
    if not a.src:
        ap.error("需要 --src（或用 --list 只看格式列表）")

    ff = find_ffmpeg()
    ver = ffmpeg_version(ff)
    if not ff or not ver:
        print("找不到可用的 ffmpeg，请先安装（详见说明）。", file=sys.stderr)
        return 2
    print(f"ffmpeg: {ff}  版本 {ver}")

    src = Path(a.src)
    files = scan_audio(src, not a.no_recursive)
    if not files:
        print("源文件夹里没有音频文件。", file=sys.stderr)
        return 1
    dest = Path(a.dest) if a.dest else src / "_转换后"
    opt = ConvertOptions(fmt=a.fmt, quality=a.quality, sample_rate=a.sr,
                         channels=a.channels, copy_only=a.copy_only)
    st = convert_many(files, dest, opt, workers=a.workers, on_exist=a.on_exist,
                      ffmpeg=ff, on_log=print)
    print(f"成功 {st['ok']} / 失败 {st['fail']} / 跳过 {st['skip']}，用时 {st['elapsed']:.1f}s")
    print("报告：", st["report"])
    return 0 if st["fail"] == 0 else 3


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
