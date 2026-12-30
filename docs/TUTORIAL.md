# bib-checker 使用教程 / Tutorial

本教程带你从零开始用 `bib-checker` 完成投稿前的 `.bib` 全面核查。

---

## 1. 最快运行方式（推荐 `uvx`）

无需手动 clone 或配置环境，先安装 [`uv`](https://docs.astral.sh/uv/)，即可直接运行：

### 1.1 离线快速体检（`lint`，秒级、不联网）

检查语法错误、重复 cite key（区分同一篇重复 vs 不同论文撞 key）、跨 key 重复论文、正文缺失引用（missing cite keys）、未引用条目（uncited keys）、畸形 DOI、未加 `{}` 保护的标题缩写（`LLM`/`RAG`/`RLHF` 等）：

```bash
uvx --from git+https://github.com/poco-ai/bib-checker bib-checker lint \
  --bib references.bib \
  --tex main.tex
```

### 1.2 全量多源在线核查（`check`）

```bash
uvx --from git+https://github.com/poco-ai/bib-checker bib-checker check \
  --bib references.bib \
  --tex main.tex \
  --out-dir bib-checker-reports
```

常用参数说明：

| 参数 | 说明 | 默认值 |
|---|---|---|
| `--bib` | 一个或多个 `.bib` 文件（必填） | — |
| `--tex` | 根 `.tex` 文件或目录，自动递归扫描 `\input` / `\include` | 可选 |
| `--name` | 报告文件名前缀 | 自动取第一个 `.bib` 文件名 |
| `--out-dir` | 报告输出目录 | `./bib-checker-reports` |
| `--cache-dir` | SQLite HTTP 缓存与 `rebiber` 索引目录 | `~/.cache/bib-checker` |
| `--env-file` | 指定 `.env` 密钥文件路径 | 自动查找 `./.env` 与安装目录 `.env` |
| `--rebiber-data` | `rebiber` 的 `rebiber/data` 目录路径 | 读取 `REBIBER_DATA_DIR` |
| `--paperlinks` | 可选：交叉核对自定义 `\csname urlKEY\endcsname{URL}` 链接文件 | 可选 |
| `--only-cited` | 仅在线核查 `.tex` 正文实际引用的条目 | 关闭（检查全部） |
| `--workers` | 并发线程数 | `6` |
| `--no-upgrades` | 跳过预印本 → 正式发表版本升级排查 | 关闭 |
| `--no-urls` | 跳过普通 URL 可达性检查 | 关闭 |
| `--no-retractions` | 跳过 Crossref Retraction Watch 撤稿检查 | 关闭 |
| `--no-recent-acl` | 跳过加载最新 ACL Anthology 卷（`EMNLP 2026` / `TACL`） | 关闭 |
| `--fail-on` | 若存在指定级别问题则返回非零退出码（`critical` / `major`），方便接入 CI | `none` |

---

## 2. 强烈建议的投稿前两步工作流

1. **配置免费 API Key**（可选但显著提升预印本升级检测与并发稳定性）：
   ```bash
   cat > .env << 'EOF'
   OPENALEX_API_KEY=你的OpenAlexKey
   S2_API_KEY=你的SemanticScholarKey
   CROSSREF_EMAIL=your-name@university.edu
   EOF
   ```
   > 提示：务必把 `.env` 加入 `.gitignore`，不要提交到仓库。

2. **可选：接入 `rebiber` 离线 DBLP + ACL Anthology 库**（376,000+ 条记录，完全本地零限流）：
   ```bash
   git clone --depth 1 https://github.com/yuchenlin/rebiber.git /tmp/rebiber
   bib-checker build-rebiber-index --rebiber-data /tmp/rebiber/rebiber/data
   bib-checker check --bib references.bib --tex main.tex --rebiber-data /tmp/rebiber/rebiber/data
   ```
   首次构建索引约 1–2 分钟，之后每次运行直接毫秒级复用 SQLite 索引。

3. **人工复核报告**：
   打开 `bib-checker-reports/<name>_report.md`，按优先级处理：
   1. `likely_hallucination` / `critical`（撤稿、虚假文献、ID 指向另一篇论文、OpenReview Rejected 被当成已录用、撞 key）
   2. `needs_review` / `major`（作者错误/漏写/顺序不对、年份/会议/Track 不符、DOI/页码错误、死链）
   3. `upgrade_available`（arXiv 预印本已查到正式发表版本，附推荐 BibTeX）
   4. `unconfirmed`（无法自动判定，需打开网页人工核对）

---

## 3. 常见误报排查技巧（必读）

学术数据库本身偶尔也会有元数据瑕疵，复核 `needs_review` 时请记住这几条经验：

- **预印本 vs 正式版作者差异**：部分作者在 arXiv 与会议 camera-ready 之间会调整顺序、删减或更换英文名（如 `Juntao Dai` ↔ `Josef Dai`）。请以你所引用版本的官方页面/PDF 首页为准。
- **CVPR / ICCV 页码差异**：Crossref/IEEE Xplore 偶尔与 CVF Open Access 页码不一致，请以 `openaccess.thecvf.com` 为准。
- **MICCAI 年份差异**：Springer LNCS 卷版权年常比 MICCAI 召开年晚 1 年（如 MICCAI 2026 记作 2027），一般以会议召开年为准。
- **ACL Anthology DOI `/v1/` 前缀**：2026 年部分新卷（如 `EMNLP 2026`）去掉了 `/v1/`（`10.18653/2026.findings-emnlp.xxx`），工具直接对照 `aclanthology.org/{id}.bib` 为准。
- **OpenReview 403**：`api2.openreview.net/notes?id=` 对未登录请求有时返回 HTTP 403；工具会自动改用 `/notes/search` 核验并记录在 `source_errors` 中，不会误判为死链。
- **Workshop vs 主会**：若 `upgrade_available` 命中 Workshop，且正文统计口径按预印本计数，保留 arXiv 通常也是完全合理的。
- **自定义引用宏**：如果论文里定义了 `\newcommand{\myref}[1]{\nocite{#1}...}`，离线 `missing_cite_keys` 里出现 `#1` 属正常宏占位符。

---

## 4. 接入 GitHub Actions（CI 自动检查）

在论文仓库中添加 `.github/workflows/bib-check.yml`：

```yaml
name: BibTeX Check
on: [push, pull_request]
jobs:
  bib:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v4
      - name: Offline BibTeX lint
        run: uvx --from git+https://github.com/poco-ai/bib-checker bib-checker lint --bib references.bib --tex main.tex --fail-on major
```

也可以将 `OPENALEX_API_KEY` 与 `S2_API_KEY` 存入 GitHub Secrets 后运行完整 `check`。

---

## 5. 本地常驻安装与卸载

```bash
# 安装
uv tool install git+https://github.com/poco-ai/bib-checker

# 更新到最新版
uv tool upgrade bib-checker

# 卸载
uv tool uninstall bib-checker
```
