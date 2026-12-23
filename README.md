# 歌单整理工具（Playlist Organizer）

按一份**歌单清单**，把本地音乐文件夹里对应的歌曲挑出来，复制或移动到一个干净目录。

不绑定任何音乐平台：清单可以是浏览器插件导出的 txt、Excel 导出的 csv，或手工粘贴的「歌名 - 歌手」列表。纯本地运行，不联网、不上传。

## 特性

- **清单驱动**：任何来源的 `歌名 - 歌手` 列表都能用（txt / csv / 粘贴）
- **分层匹配**：精确 → 忽略 `(Live)/(Remix)` 等版本标记 → 歌名 + 路径中的歌手 → 模糊 0.86，逐级降级，报告里标出匹配方式与置信度
- **两阶段执行**：先匹配算总量再写入，进度按真实字节走（4MB 分块），中途可停止，半个文件自动清理
- **处理方式**：复制 / 移动；同名文件 跳过（记录明细）/ 替换
- **可核对**：CSV 报告（每首状态 + 源/目标路径 + 其他候选）、缺失清单、跳过清单
- **图形界面 + 命令行** 共用同一套引擎（`playlist_organizer.py`）
- **零第三方依赖**：只用 Python 标准库

## 快速开始

### 方式一：直接下载可执行文件

到 Releases 下载 `歌单整理工具-v1.1.zip`，解压后双击 `歌单整理工具.exe`（Windows，免装 Python）。

### 方式二：跑源码

```bash
python playlist_organizer.py --list 歌单.txt --src "D:\Music" --dest "D:\歌单导出" --on-exist skip
```

图形界面：双击 `启动歌单整理工具.bat`（或 `歌单整理工具.pyw`），需要 Python 3.9+ 带 Tk。

### 常用命令

```bash
# 预览，不写文件
python playlist_organizer.py --list 歌单.txt --src "D:\Music" --dest out --dry-run

# 复制，同名跳过
python playlist_organizer.py --list 歌单.txt --src "D:\Music" --dest out --on-exist skip

# 移动，同名覆盖
python playlist_organizer.py --list 歌单.txt --src "D:\Music" --dest out --mode move --on-exist replace

# 按歌单顺序重命名（001 歌名 - 歌手.ext）
python playlist_organizer.py --list 歌单.txt --src "D:\Music" --dest out --rename

# 排查：看看音乐文件夹被解析成什么样
python playlist_organizer.py --src "D:\Music" --index 库索引.csv
```

完整参数见 [`docs/使用说明.md`](docs/使用说明.md)。

## 匹配规则

| 层级 | 规则 | 置信度 |
|---|---|---|
| 1 | `歌名+歌手` / `歌手+歌名`，归一化全角半角、大小写、标点、`01.` 前缀、`无损/HQ/320k` 尾巴 | 1.0 |
| 2 | 剥掉 `(Live)` `【伴奏】` `(Remix)` 等版本标记后比对 | 0.95 |
| 3 | 歌名精确 + 歌手名出现在文件路径里（防串到翻唱） | 0.9 |
| 4 | 相似度 ≥ 0.86 的模糊匹配（只对前面未命中的歌） | 报告标注 |

同一首命中多个文件时：录音室版 > 现场/翻唱/伴奏/DJ > 非 `.ncm` > 无损 > 文件更大，其余候选写入报告。

## 配套插件

浏览器端「歌单清单导出」插件可从网页版歌单页一键导出清单：见 [playlist-export-extension](https://github.com/Bruce2991/playlist-export-extension)，或使用分发包里附带的 `歌单清单导出插件/`。

## 已知边界

- `.ncm`（网易云加密格式）只能在客户端播放，工具会提示但不会解密；其他平台的加密格式同理
- 移动模式不可撤销
- 浏览器无法直接读写本地音乐目录，所以「取清单」和「搬文件」拆成插件 + 本地工具两件事

## 开发 / 测试

```bash
python playlist_organizer.py --src testdata --index out.csv   # 解析自检
python 歌单整理工具.pyw --selftest                            # 界面自检（打包后用 exe --selftest）
```

打包单文件 exe：

```bash
pip install pyinstaller
pyinstaller --noconfirm --clean --onefile --windowed --name "歌单整理工具" --icon icon128.png 歌单整理工具.pyw
```

## 许可证

MIT，见 [LICENSE](LICENSE)。
