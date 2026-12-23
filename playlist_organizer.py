#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
歌单整理工具（零依赖，单文件）

按一份歌单清单，从一个音乐文件夹里挑出对应文件，复制或移动到指定目录。
不绑定任何音乐平台：清单可以是任何来源（浏览器插件导出、手工整理、Excel 导出等）。

功能
  1. 读取清单：本地 txt/csv（一行一首「歌名 - 歌手」），或可选地从网易云歌单链接拉取
  2. 在指定音乐目录中递归扫描音频文件，按「歌名 + 歌手」匹配
  3. 复制 / 移动命中文件到目标目录，同名文件可跳过或替换，并输出 CSV 报告 + 缺失清单

用法示例
  # 最基本：清单文件 + 音乐文件夹
  python playlist_organizer.py --list 我的歌单.txt --src "D:\\Music" --dest "D:\\歌单导出"

  # 同名文件直接覆盖
  python playlist_organizer.py --list 歌单.txt --src "D:\\Music" --dest out --on-exist replace

  # 只预览不落盘
  python playlist_organizer.py --list 歌单.txt --src "D:\\Music" --dest out --dry-run

  # 可选：直接从网易云歌单链接拉清单（桌面版界面不提供，用浏览器插件更稳）
  python playlist_organizer.py --playlist "https://music.163.com/#/playlist?id=123456789" --src "D:\\Music" --dest out

  # 先看看脚本是怎么解析你文件名/标签的
  python playlist_organizer.py --src "D:\\Music" --index lib_index.csv
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

# ---------------------------------------------------------------- 常量

AUDIO_EXTS = {
    ".mp3", ".flac", ".m4a", ".aac", ".ape", ".wav", ".ogg", ".opus",
    ".wma", ".wv", ".dsf", ".dff", ".aiff", ".aif", ".m4b", ".ncm",
}
ENCRYPTED_EXTS = {".ncm"}          # 网易云加密格式，只能在客户端内播放
LOSSY_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma"}
LOSSLESS_EXTS = {".flac", ".ape", ".wav", ".wv", ".dsf", ".dff", ".aiff", ".aif"}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

WIN_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# 现场/翻唱/伴奏等衍生版本，同一首歌有多个文件时排后面
VERSION_WORDS = re.compile(
    r"live|现场|演唱会|remix|混音|伴奏|instrumental|karaoke|ok版|翻唱|cover|demo|"
    r"acoustic|不插电|纯音乐|dj|铃声|片段", re.I)

# ---------------------------------------------------------------- 文本归一化

PUNCT_RE = re.compile(
    r"[\s\u3000·・•.,，。、!！?？:：;；'\"“”‘’`~\-–—－_+=*/\\|<>＜＞"
    r"【】\[\]{}()（）《》〈〉「」『』…&]+"
)
BRACKET_RE = re.compile(r"[\(\（\[\【\{《<][^\)\）\]\】\}》>]{0,60}[\)\）\]\】\}》>]")
NOISE_TAIL_RE = re.compile(
    r"[\s\-_]*[\(\（\[【]?\s*(无损|高音质|极高音质|标准音质|hq|sq|320k|128k|flac|mp3|wav)"
    r"\s*[\)\）\]】]?\s*$", re.I)
TRACKNO_RE = re.compile(r"^\s*(?:0\d{1,2}\s*[\.\-、_\)）]\s*|\d{1,3}\s*[\.\)、_]\s+)")


def norm(s: str) -> str:
    """全角→半角、小写、去掉所有空白与标点。用于宽松比对。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).lower()
    s = PUNCT_RE.sub("", s)
    return s


def core(s: str) -> str:
    """去掉括号内容（Live/Remix/伴奏/版本说明）后再归一化。"""
    if not s:
        return ""
    prev = None
    out = s
    while prev != out:                      # 处理嵌套括号
        prev = out
        out = BRACKET_RE.sub("", out)
    return norm(out)


def clean_stem(stem: str) -> str:
    s = TRACKNO_RE.sub("", stem)
    s = NOISE_TAIL_RE.sub("", s)
    return s.strip() or stem


DASH_SPLIT = re.compile(r"\s+[-–—－]\s+")
LOOSE_DASH = re.compile(r"[-–—－]")


def split_stem(stem: str) -> List[str]:
    """把 '周杰伦 - 稻香' 拆成 ['周杰伦', '稻香']（两种顺序都靠候选 key 覆盖）。"""
    s = clean_stem(stem)
    parts = [p.strip() for p in DASH_SPLIT.split(s) if p.strip()]
    if len(parts) >= 2:
        return parts
    if len(LOOSE_DASH.findall(s)) == 1:
        parts = [p.strip() for p in LOOSE_DASH.split(s) if p.strip()]
        if len(parts) == 2:
            return parts
    return [s]


def safe_name(name: str, fallback: str = "未命名", max_len: int = 150) -> str:
    s = WIN_BAD.sub("_", name).strip().rstrip(".")
    s = re.sub(r"\s{2,}", " ", s)
    if len(s) > max_len:
        s = s[:max_len].rstrip(". ")
    return s or fallback


# ---------------------------------------------------------------- 数据结构

@dataclass
class Song:
    title: str
    artists: List[str] = field(default_factory=list)
    album: str = ""
    sid: Optional[int] = None

    @property
    def artist_str(self) -> str:
        return " / ".join([a for a in self.artists if a]) or "未知歌手"

    @property
    def display(self) -> str:
        return f"{self.title} - {self.artist_str}"


@dataclass
class AudioFile:
    path: Path
    ext: str
    size: int
    stem: str
    title_tag: str = ""
    artist_tag: str = ""
    album_tag: str = ""
    exact_keys: set = field(default_factory=set)
    core_keys: set = field(default_factory=set)
    fuzzy_texts: List[str] = field(default_factory=list)

    @property
    def quality(self) -> int:
        if self.ext in LOSSLESS_EXTS:
            return 2
        if self.ext in LOSSY_EXTS:
            return 1
        return 0                                     # ncm 等

    @property
    def variant(self) -> int:
        """>0 表示是现场/翻唱/伴奏等衍生版本，排序时靠后。"""
        return 1 if VERSION_WORDS.search(self.stem + " " + self.title_tag) else 0

    def sort_key(self) -> Tuple[int, int, int, int]:
        return (self.variant, self.ext in ENCRYPTED_EXTS, -self.quality, -self.size)


# ---------------------------------------------------------------- 扫描音乐库

MP3_APIC_SKIP = True


def read_tags(path: Path) -> Tuple[str, str, str]:
    """可选增强：装了 mutagen 就读 ID3/FLAC 标签，返回 (标题, 歌手, 专辑)。"""
    try:
        import mutagen  # type: ignore
    except Exception:
        return "", "", ""
    try:
        audio = mutagen.File(str(path), easy=MP3_APIC_SKIP and True)
        if audio is None or audio.tags is None:
            return "", "", ""
        t = audio.tags

        def g(*keys: str) -> str:
            for k in keys:
                try:
                    v = t.get(k)
                except Exception:
                    v = None
                if not v:
                    continue
                if isinstance(v, list):
                    v = v[0] if v else ""
                v = str(v).strip()
                if v:
                    return v
            return ""

        return g("title", "TIT2", "\xa9nam"), g("artist", "TPE1", "\xa9ART"), \
               g("album", "TALB", "\xa9alb")
    except Exception:
        return "", "", ""


def build_keys(af: AudioFile) -> None:
    exact, cores, fuzzy = set(), set(), []

    def add(text: str) -> None:
        if not text:
            return
        exact.add(norm(text))
        c = core(text)
        if c:
            cores.add(c)
            fuzzy.append(c)

    add(af.stem)
    parts = split_stem(af.stem)
    for p in parts:
        add(p)
    clean = clean_stem(af.stem)
    cp = split_stem(clean)
    if len(cp) >= 2:
        add(cp[0] + cp[-1])
        add(cp[-1] + cp[0])

    if af.title_tag:
        add(af.title_tag)
        for a in [x for x in re.split(r"[/;,&、]", af.artist_tag) if x.strip()]:
            add(af.title_tag + a.strip())
            add(a.strip() + af.title_tag)
        c = core(af.title_tag)
        if c:
            cores.add(c)
            fuzzy.append(c)

    af.exact_keys = {k for k in exact if k}
    af.core_keys = {k for k in cores if k}
    # 去重但保序
    seen, ft = set(), []
    for f in fuzzy:
        if f and f not in seen:
            seen.add(f)
            ft.append(f)
    af.fuzzy_texts = ft


def scan_library(src: Path) -> List[AudioFile]:
    files: List[AudioFile] = []
    for root, _dirs, names in os.walk(src):
        for n in names:
            ext = os.path.splitext(n)[1].lower()
            if ext not in AUDIO_EXTS:
                continue
            p = Path(root) / n
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            af = AudioFile(path=p, ext=ext, size=size, stem=Path(n).stem)
            af.title_tag, af.artist_tag, af.album_tag = read_tags(p)
            build_keys(af)
            files.append(af)
    files.sort(key=lambda f: str(f.path))
    return files


# ---------------------------------------------------------------- 歌单输入

def read_list_file(path: Path) -> List[Song]:
    songs: List[Song] = []
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = [ln for ln in raw.splitlines()]
    if path.suffix.lower() == ".csv":
        rows = list(csv.reader(lines))
        if not rows:
            return songs
        head = [h.strip().lower() for h in rows[0]]
        has_header = any(h in ("歌名", "歌曲", "title", "name", "song") for h in head)
        start = 1 if has_header else 0
        for row in rows[start:]:
            if not any(x.strip() for x in row):
                continue
            title = row[0].strip()
            artist = row[1].strip() if len(row) > 1 else ""
            album = row[2].strip() if len(row) > 2 else ""
            if title:
                songs.append(Song(title=title,
                                  artists=[a.strip() for a in re.split(r"[/;,&、]", artist) if a.strip()],
                                  album=album))
        return songs

    return parse_song_lines(raw)


def parse_song_lines(text: str) -> List[Song]:
    """把『歌名 - 歌手』这类纯文本清单解析成 Song 列表（界面与命令行共用）。"""
    songs: List[Song] = []
    for ln in text.splitlines():
        s = ln.strip().lstrip("\ufeff")
        if not s or s.startswith("#"):
            continue
        if "\t" in s:                       # Tab 分隔最无歧义
            a, _, b = s.partition("\t")
            if a.strip():
                songs.append(Song(title=a.strip(),
                                  artists=[x.strip() for x in re.split(r"[/;,&、]", b) if x.strip()]))
            continue
        parts = split_stem(s)
        if len(parts) >= 2:
            # 约定「歌名 - 歌手」；歌名本身含 ' - ' 时，最后一段才是歌手
            title = " - ".join(parts[:-1]).strip()
            songs.append(Song(title=title or s,
                              artists=[x.strip() for x in re.split(r"[/;,&、]", parts[-1]) if x.strip()]))
        else:
            songs.append(Song(title=s))
    return songs


def http_json(url: str, retries: int = 3, timeout: int = 20) -> dict:
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Referer": "https://music.163.com/",
                "Cookie": "os=pc; appver=2.9.7; osver=Microsoft-Windows-10",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:            # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"请求失败：{url}\n{last}")


def parse_playlist_id(s: str) -> str:
    s = s.strip()
    m = re.search(r"[?&#]id=(\d+)", s) or re.search(r"(\d{5,})", s)
    if not m:
        raise SystemExit("无法从参数中解析歌单 ID：" + s)
    return m.group(1)


def fetch_playlist(target: str) -> Tuple[str, List[Song]]:
    pid = parse_playlist_id(target)
    d = http_json(f"https://music.163.com/api/v6/playlist/detail?id={pid}&n=1000&s=0")
    pl = d.get("playlist") or {}
    if not pl:
        raise SystemExit("接口未返回歌单数据（可能需要登录或歌单不公开）。请改用 --list 清单文件。")
    name = pl.get("name") or f"playlist_{pid}"
    track_ids = [t.get("id") for t in (pl.get("trackIds") or []) if t.get("id")]
    if not track_ids:
        track_ids = [t.get("id") for t in (pl.get("tracks") or []) if t.get("id")]

    by_id: Dict[int, Song] = {}
    for i in range(0, len(track_ids), 200):
        chunk = track_ids[i:i + 200]
        ids = urllib.parse.quote(json.dumps(chunk))
        r = http_json(f"https://music.163.com/api/song/detail?ids={ids}")
        for s in r.get("songs", []):
            ars = s.get("ar") or s.get("artists") or []
            al = s.get("al") or s.get("album") or {}
            by_id[s.get("id")] = Song(
                title=(s.get("name") or "").strip(),
                artists=[(a.get("name") or "").strip() for a in ars if a.get("name")],
                album=(al.get("name") or ""),
                sid=s.get("id"),
            )
        time.sleep(0.25)

    songs = [by_id[i] for i in track_ids if i in by_id]
    return name, songs


# ---------------------------------------------------------------- 匹配

def song_keys(song: Song) -> Tuple[set, set, set]:
    """返回 (强匹配 key, 中等 key, 仅歌名 key)。"""
    t = song.title
    artists = [a for a in song.artists if a]
    strong, mid = set(), set()
    for a in artists + [""]:
        if a:
            strong.add(norm(t + a))
            strong.add(norm(a + t))
            mid.add(core(t + a))
            mid.add(core(a + t))
    strong.add(norm(t))
    mid.add(core(t))
    title_only = {norm(t), core(t)}
    return {k for k in strong if k}, {k for k in mid if k}, {k for k in title_only if k}


def build_index(files: Sequence[AudioFile]) -> Tuple[dict, dict]:
    exact: Dict[str, List[int]] = defaultdict(list)
    cores: Dict[str, List[int]] = defaultdict(list)
    for i, f in enumerate(files):
        for k in f.exact_keys:
            exact[k].append(i)
        for k in f.core_keys:
            cores[k].append(i)
    return exact, cores


def match_one(song: Song, files: Sequence[AudioFile], exact: dict, cores: dict,
              threshold: float) -> Tuple[List[int], str, float]:
    """返回 (候选文件下标列表, 匹配方式, 置信度)。"""
    strong, mid, title_only = song_keys(song)

    for k in strong:
        if k in exact:
            return exact[k], "精确(歌名+歌手)", 1.0

    for k in mid:
        if k in cores:
            return cores[k], "精确(忽略括号版本信息)", 0.95

    # 只有歌名能对上：必须歌手名也出现在路径里，避免串到翻唱
    artist_norms = [norm(a) for a in song.artists if norm(a)]
    cand: List[int] = []
    for k in title_only:
        for idx in cores.get(k, []) + exact.get(k, []):
            rel = norm(str(files[idx].path))
            if not artist_norms or any(an in rel for an in artist_norms):
                if idx not in cand:
                    cand.append(idx)
    if cand:
        return cand, "歌名精确+歌手出现在路径中", 0.9

    # 模糊：仅对未命中的歌做，控制开销
    best: List[Tuple[float, int]] = []
    tgt = core(song.title) or norm(song.title)
    if len(tgt) >= 2:
        for i, f in enumerate(files):
            for cand_text in f.fuzzy_texts:
                if abs(len(cand_text) - len(tgt)) > 4:
                    continue
                if cand_text[:1] != tgt[:1]:
                    continue
                r = difflib.SequenceMatcher(None, tgt, cand_text).ratio()
                if r >= threshold:
                    best.append((r, i))
                    break
    if best:
        best.sort(key=lambda x: (-x[0], files[x[1]].sort_key()))
        top = best[0][0]
        idxs = [i for r, i in best if abs(r - top) < 0.02]
        return idxs, "模糊匹配", round(top, 3)

    return [], "未找到", 0.0


# ---------------------------------------------------------------- 落盘

def pick_best(idxs: Sequence[int], files: Sequence[AudioFile]) -> int:
    return sorted(idxs, key=lambda i: files[i].sort_key())[0]


def dest_path_for(dest_root: Path, song: Song, idx: int, af: AudioFile,
                  rename: bool, keep_structure: bool, src: Path) -> Path:
    ext = af.ext
    if rename:
        prefix = f"{idx:03d} " if idx else ""
        fname = safe_name(f"{prefix}{song.title} - {song.artist_str}") + ext
    else:
        fname = safe_name(af.stem) + ext
    if keep_structure:
        try:
            rel_parent = af.path.parent.relative_to(src)
        except ValueError:
            rel_parent = Path("_")
        return dest_root / rel_parent / fname
    return dest_root / fname


def unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    stem, ext = p.stem, p.suffix
    for n in range(2, 999):
        q = p.with_name(f"{stem} ({n}){ext}")
        if not q.exists():
            return q
    return p.with_name(f"{stem} ({int(time.time())}){ext}")


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n/1:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}GB"


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(
        description="按歌单清单把本地歌曲复制/移动出来（零依赖）",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--playlist", help="（可选，仅网易云）歌单链接或 ID，联网获取曲目清单")
    ap.add_argument("--list", dest="list_file", help="清单文件 .txt/.csv（歌名 - 歌手，一行一首）")
    ap.add_argument("--src", help="音乐文件夹（递归扫描），默认自动探测常见音乐目录")
    ap.add_argument("--dest", help="输出目录；默认 ./歌单整理/<歌单名>")
    ap.add_argument("--mode", choices=["copy", "move"], default="copy", help="复制或移动，默认 copy")
    ap.add_argument("--rename", action="store_true", help="按歌单顺序重命名为 '001 歌名 - 歌手.ext'")
    ap.add_argument("--keep-structure", action="store_true", help="保留源目录相对层级")
    ap.add_argument("--dry-run", action="store_true", help="只演示，不写任何文件")
    ap.add_argument("--threshold", type=float, default=0.86, help="模糊匹配相似度阈值，默认 0.86")
    ap.add_argument("--all-candidates", action="store_true", help="多候选时全部复制，而不是只取最佳")
    ap.add_argument("--on-exist", choices=["skip", "replace", "rename"], default="rename",
                    help="目标已有同名文件时：skip 跳过 / replace 覆盖 / rename 自动改名（默认）")
    ap.add_argument("--index", help="只输出音乐库解析结果 CSV（排查匹配问题用）")
    ap.add_argument("--no-tags", action="store_true", help="忽略音频标签，只按文件名匹配")
    ap.add_argument("--sample-list", help="生成一份清单模板文件后退出")
    args = ap.parse_args()

    if args.sample_list:
        p = Path(args.sample_list)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            "# 一行一首，格式：歌名 - 歌手   （也支持 Tab 分隔，或 csv：歌名,歌手）\n"
            "稻香 - 周杰伦\n"
            "倔强 - 五月天\n"
            "十年 - 陈奕迅\n", encoding="utf-8")
        print(f"已生成清单模板：{p}")
        return 0

    # 音乐库位置
    src = Path(args.src).expanduser() if args.src else None
    if src is None:
        for c in (Path(os.path.expandvars(r"%USERPROFILE%\Music\CloudMusic")),
                  Path(os.path.expandvars(r"%USERPROFILE%\Documents\CloudMusic")),
                  Path(r"D:\CloudMusic")):
            if c.exists():
                src = c
                break
    if src is None or not src.is_dir():
        raise SystemExit("请用 --src 指定音乐文件夹（例如网易云默认的 C:\\Users\\<你>\\Music\\CloudMusic）")

    t0 = time.time()
    print(f"[1/4] 扫描音乐库：{src}")
    files = scan_library(src)
    if not files:
        raise SystemExit("该目录下没找到音频文件，请检查 --src 是否指到了下载目录。")
    enc = sum(1 for f in files if f.ext in ENCRYPTED_EXTS)
    print(f"      共 {len(files)} 个音频文件"
          f"（其中 .ncm 加密文件 {enc} 个）")

    if args.index:
        outp = Path(args.index)
        outp.parent.mkdir(parents=True, exist_ok=True)
        with outp.open("w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["文件路径", "格式", "大小(B)", "文件名主干", "标签歌名", "标签歌手", "标签专辑"])
            for f in files:
                w.writerow([str(f.path), f.ext, f.size, f.stem, f.title_tag, f.artist_tag, f.album_tag])
        print(f"已输出音乐库索引：{outp}（{len(files)} 行）")
        return 0

    # 歌单
    if args.playlist:
        print("[2/4] 拉取歌单信息（联网）…")
        playlist_name, songs = fetch_playlist(args.playlist)
    elif args.list_file:
        print("[2/4] 读取本地清单…")
        lp = Path(args.list_file)
        if not lp.is_file():
            raise SystemExit(f"清单文件不存在：{lp}")
        songs = read_list_file(lp)
        playlist_name = lp.stem
    else:
        raise SystemExit("请提供 --playlist <歌单链接/ID> 或 --list <清单文件>")
    if not songs:
        raise SystemExit("歌单/清单里没有解析出任何歌曲。")
    print(f"      歌单「{playlist_name}」，共 {len(songs)} 首")

    # 索引 + 匹配 + 落盘（统一走 organize 引擎）
    print("[3/4] 匹配文件…")
    dest_root = Path(args.dest) if args.dest else Path("歌单整理") / safe_name(playlist_name)

    _last = [-1.0]

    def _on_match(cur: int, total: int, song: Song) -> None:
        if cur % 20 == 0 or cur == total:
            print(f"      匹配 {cur}/{total}  {song.display}")

    def _on_copy(done: int, total: int, name: str) -> None:
        pct = (done / total * 100) if total else 100.0
        if pct - _last[0] >= 5 or done >= total:
            _last[0] = pct
            print(f"      写入 {human(done)} / {human(total)}  ({pct:.0f}%)")

    print("[4/4] 写出文件与报告…")
    try:
        st = organize(songs, src, dest_root, playlist_name, files=files,
                      mode=args.mode, rename=args.rename,
                      keep_structure=args.keep_structure, dry_run=args.dry_run,
                      threshold=args.threshold, all_candidates=args.all_candidates,
                      on_exist=args.on_exist,
                      log=print, on_match=_on_match, on_copy=_on_copy)
    except KeyboardInterrupt:
        print("\n[中断] 已停止（Ctrl+C），残留的半个文件已清理。")
        return 130

    print("\n" + "=" * 56)
    print(f"歌单：{playlist_name}    共 {st['total']} 首    用时 {st['elapsed']:.1f}s")
    print(f"  精确命中 : {st['hit']}")
    print(f"  模糊命中 : {st['fuzzy']}")
    print(f"  多候选   : {st['multi']}（已在报告中列出其他候选）")
    print(f"  已存在跳过: {st['skip']}")
    if st["replace"]:
        print(f"  已替换   : {st['replace']}")
    print(f"  未找到   : {st['miss']}")
    if st["fail"]:
        print(f"  写入失败 : {st['fail']}（详见报告）")
    if st["stopped"]:
        print("  [注意] 本次被中途停止，只有已完成的歌曲落盘")
    print(f"  数据量   : {human(st['bytes_done'])} / {human(st['bytes_total'])}")
    print(f"  输出目录 : {dest_root}" + ("   [dry-run 未写入]" if args.dry_run else ""))
    print(f"  报告     : {st['report']}")
    if st["skip_file"]:
        print(f"  跳过清单 : {st['skip_file']}")
    if st["missing_file"]:
        print(f"  缺失清单 : {st['missing_file']}")
    if st["ncm"]:
        print(f"\n[提醒] 有 {len(st['ncm'])} 首命中的是 .ncm 加密文件，"
              f"只能在网易云客户端内播放，需另行转换为 mp3/flac。")
    if st["missing"]:
        print("\n缺失歌曲（可先看报告里的『其他候选』列，再决定是否手工确认）：")
        for s in st["missing"][:30]:
            print("  -", s.display)
        if len(st["missing"]) > 30:
            print(f"  … 其余 {len(st['missing'])-30} 首见缺失清单文件")
    print("=" * 56)
    return 0


# ---------------------------------------------------------------- 整理引擎

def _copy_chunked(src_path: Path, dst_path: Path, start_done: int, total_bytes: int,
                  on_copy, should_stop, chunk: int = 4 << 20) -> Optional[int]:
    """分块复制以便上报字节进度；被中断时删除半个文件。返回累计已写字节，中断返回 None。"""
    done = start_done
    out = open(dst_path, "wb")
    try:
        with out, open(src_path, "rb") as fi:
            while True:
                buf = fi.read(chunk)
                if not buf:                     # 文件已读完：完整保留
                    break
                if should_stop is not None and should_stop():
                    out.close()                 # 停止：删掉写了一半的残件
                    try:
                        os.remove(dst_path)
                    except OSError:
                        pass
                    return None
                out.write(buf)
                done += len(buf)
                on_copy(done, total_bytes, dst_path.name)
    except BaseException:
        try:
            out.close()
        except Exception:
            pass
        try:
            os.remove(dst_path)
        except OSError:
            pass
        raise
    try:
        shutil.copystat(src_path, dst_path)
    except OSError:
        pass
    return done


def organize(songs: Sequence[Song], src: Path, dest_root: Path, playlist_name: str = "歌单",
             files: Optional[Sequence[AudioFile]] = None, mode: str = "copy",
             rename: bool = False, keep_structure: bool = False, dry_run: bool = False,
             threshold: float = 0.86, all_candidates: bool = False,
             on_exist: str = "rename", should_stop=None,
             on_match=None, on_copy=None, log=None) -> dict:
    """整理主流程（CLI 与图形界面共用）。

    两阶段执行：先匹配出完整任务清单并算出总字节数，再逐文件写入，
    因此可以给出「已处理 / 总大小」的进度，也能在中途安全停止。

    mode      复制 copy / 移动 move
    on_exist  目标已有同名文件时：skip 跳过 / replace 覆盖 / rename 自动改名（默认）
    """
    if mode not in ("copy", "move"):
        raise ValueError("mode 只能是 copy 或 move")
    if on_exist not in ("skip", "replace", "rename"):
        raise ValueError("on_exist 只能是 skip / replace / rename")
    t_start = time.time()
    log = log or (lambda _m: None)
    on_match = on_match or (lambda _c, _t, _s: None)
    on_copy = on_copy or (lambda _d, _t, _n: None)
    src = Path(src)
    dest_root = Path(dest_root)

    def stopped() -> bool:
        return bool(should_stop and should_stop())

    if files is None:
        log(f"扫描音乐库：{src}")
        files = scan_library(src)
    if not files:
        raise RuntimeError(f"目录里没有找到音频文件：{src}")
    enc = sum(1 for f in files if f.ext in ENCRYPTED_EXTS)
    log(f"音乐库共 {len(files)} 个音频文件（.ncm 加密 {enc} 个）")

    exact, cores = build_index(files)
    dest_root.mkdir(parents=True, exist_ok=True)

    rows: List[list] = []
    plan: List[dict] = []
    missing: List[Song] = []
    skipped: List[Tuple[Song, Path]] = []
    ncm_hits: List[Song] = []
    n_hit = n_fuzzy = n_multi = n_miss = n_fail = n_skip = n_replace = 0
    total = len(songs)
    was_stopped = False

    # ---------- 阶段一：匹配 ----------
    for i, song in enumerate(songs, 1):
        if stopped():
            was_stopped = True
            break
        on_match(i, total, song)
        idxs, how, score = match_one(song, files, exact, cores, threshold)
        if not idxs:
            n_miss += 1
            missing.append(song)
            rows.append([i, song.title, song.artist_str, song.album, "缺失", how, score, "", "", ""])
            continue

        if len(idxs) > 1:
            n_multi += 1
        chosen = idxs if (all_candidates and how != "模糊匹配") else [pick_best(idxs, files)]
        if how == "模糊匹配":
            n_fuzzy += 1
        else:
            n_hit += 1

        for fi in chosen:
            af = files[fi]
            if how == "模糊匹配":
                tag = "模糊命中"
            elif len(chosen) > 1:
                tag = "多候选(全部)"
            elif len(idxs) > 1:
                tag = "多候选(取最佳)"
            else:
                tag = "命中"

            dst = dest_path_for(dest_root, song, i, af, rename, keep_structure, src)
            alt = "; ".join(str(files[k].path) for k in idxs if k != fi)[:1000]

            if on_exist == "skip" and dst.exists():
                n_skip += 1
                skipped.append((song, dst))
                rows.append([i, song.title, song.artist_str, song.album, "跳过(已存在)",
                             how, score, str(af.path), str(dst), alt])
                continue

            plan.append({"idx": i, "song": song, "af": af, "dst": dst,
                         "tag": tag, "how": how, "score": score, "alt": alt})
            if af.ext in ENCRYPTED_EXTS and song not in ncm_hits:
                ncm_hits.append(song)

    total_bytes = 0 if dry_run else sum(p["af"].size for p in plan)
    if dry_run:
        total_bytes = sum(p["af"].size for p in plan)
    log(f"待处理 {len(plan)} 个文件，共 {human(total_bytes)}"
        + ("（预览模式，不会写入）" if dry_run else ""))

    # ---------- 阶段二：写入 ----------
    done_bytes = 0
    handled: set = set()
    for p in plan:
        if stopped():
            was_stopped = True
            break
        song, af, dst, tag = p["song"], p["af"], p["dst"], p["tag"]
        final = dst
        replaced = False
        if not dry_run:
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                if on_exist == "replace":
                    final = dst
                    if dst.exists():
                        replaced = True
                        if mode == "move":          # Windows 下 rename 不能覆盖，先删
                            try:
                                os.remove(dst)
                            except OSError:
                                pass
                else:
                    final = unique_path(dst)        # skip 的已在阶段一过滤，这里只剩 rename 兜底
                if mode == "move":
                    shutil.move(str(af.path), str(final))
                    done_bytes += af.size
                    on_copy(done_bytes, total_bytes, final.name)
                else:
                    r = _copy_chunked(af.path, final, done_bytes, total_bytes, on_copy, should_stop)
                    if r is None:                       # 复制途中被停止
                        was_stopped = True
                        break
                    done_bytes = r
            except Exception as e:                       # noqa: BLE001
                n_fail += 1
                handled.add(id(p))
                rows.append([p["idx"], song.title, song.artist_str, song.album, "写入失败",
                             p["how"], p["score"], str(af.path), "", str(e)])
                continue
        else:
            done_bytes += af.size
            on_copy(done_bytes, total_bytes, final.name)

        if replaced:
            n_replace += 1
        handled.add(id(p))
        rows.append([p["idx"], song.title, song.artist_str, song.album,
                     tag + ("(替换)" if replaced else "") + ("(预览)" if dry_run else ""),
                     p["how"], p["score"], str(af.path), str(final), p["alt"]])

    # 被停止时，已匹配但没来得及处理的歌也要在报告里有交代
    for p in plan:
        if id(p) in handled:
            continue
        song, af = p["song"], p["af"]
        rows.append([p["idx"], song.title, song.artist_str, song.album,
                     p["tag"] + "(已停止未写入)", p["how"], p["score"],
                     str(af.path), "", ""])

    rows.sort(key=lambda r: r[0])

    csv_path = dest_root / f"报告_{safe_name(playlist_name)}.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["序号", "歌名", "歌手", "专辑", "状态", "匹配方式", "置信度",
                    "源文件", "目标文件", "其他候选"])
        w.writerows(rows)

    mp = None
    if missing:
        mp = dest_root / f"缺失_{safe_name(playlist_name)}.txt"
        mp.write_text("\n".join(s.display for s in missing) + "\n", encoding="utf-8")

    sp = None
    if skipped:
        sp = dest_root / f"跳过_{safe_name(playlist_name)}.txt"
        sp.write_text("\n".join(f"{s.display}\t{dst.name}" for s, dst in skipped) + "\n",
                      encoding="utf-8")

    log("完成" if not was_stopped else "已停止")
    return {
        "total": total, "hit": n_hit, "fuzzy": n_fuzzy, "multi": n_multi,
        "miss": n_miss, "fail": n_fail, "skip": n_skip, "replace": n_replace,
        "missing": missing, "skipped": skipped, "ncm": ncm_hits,
        "report": csv_path, "missing_file": mp, "skip_file": sp,
        "dest": dest_root, "bytes_total": total_bytes, "bytes_done": done_bytes,
        "stopped": was_stopped, "elapsed": time.time() - t_start,
    }


if __name__ == "__main__":
    sys.exit(main())
