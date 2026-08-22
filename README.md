# 知识大脑 · Knowledge Brain

类脑认知知识图谱系统：把学术文献（arXiv/PDF）抽取为知识图谱（Neo4j），
由类脑算法（STDP 突触可塑性、发散/收敛认知游走、睡眠重放）驱动演化，
提供图谱可视化、Graph-RAG 问答、论文管理与公式抽取，并以桌面客户端交付。

## 系统架构

```
文献来源 ──► 抽取管线 ──► Neo4j 图谱(7688) ──► 类脑引擎(brain_kg)
arXiv API / PDF    LLM+UIE 实体/关系          ▲  │  认知游走/STDP/睡眠
MinerU 公式→LaTeX   数学公式子图              │  ▼
                              MySQL 镜像(3306)  FastAPI 后端(8000) ──► Web/桌面客户端
```

- **后端**：FastAPI（`scripts/main.py` + `brain_api.py` + `inject_api.py`）
- **引擎**：`brain_kg/brain_graph.py`（Neo4jBrainCognitiveGraph：双模认知游走、STDP 四级门控、夜间睡眠重放）
- **前端**：`web/brain.html`（图谱/问答/论文/争议分析）、`web/inject.html`（注入）
- **桌面客户端**：`desktop/`（pywebview + WebView2，一键拉起全部依赖）
- **授权**：`license_tool/`（Ed25519 签发/验证，生成器 GUI + 客户端激活页）

## 目录结构

| 目录 | 说明 |
| --- | --- |
| `brain_kg/` | 核心引擎包：认知图谱、Neo4j/MySQL 驱动、嵌入、LLM 客户端、实体对齐、公式图谱等 |
| `scripts/` | 后端服务、论文抓取/注入管线、公式抽取、定时调度、`backup.py` 一键备份 |
| `web/` | 前端页面 |
| `desktop/` | 桌面客户端源码、打包 spec、启动脚本 |
| `license_tool/` | License 生成器（GUI/核心库/主私钥） |
| `docs/` | 设计文档（认知图引擎算法说明书等） |
| `release/` | 便携绿色版（exe + 内嵌 Neo4j/MySQL/JDK + 全量数据） |
| `backups/` | 备份归档（默认保留 7 份） |

## 快速开始

```bat
:: 一键启动（Neo4j + MySQL + Web 服务）
start.bat
:: 前端: http://localhost:8000/brain
```
```bat
:: 桌面客户端（自动拉起依赖 + 原生窗口）
desktop\启动桌面客户端.bat
:: 便携版（免环境，含数据库）
release\启动知识大脑.bat
:: License 生成器
license_tool\生成器.bat
```

## 常用命令

| 命令 | 说明 |
| --- | --- |
| `python scripts\backup.py` | 一键备份（Neo4j 离线 dump + MySQL 导出，保留 7 份） |
| `python scripts\backup.py --keep 14` | 保留 14 份 |
| `python desktop\client.py --self-test` | 客户端无窗口自检（依赖/License/端口） |
| `python desktop\client.py --no-autostart` | 只开窗口不启动后端 |

## 授权（License）

- 生成器（`LicenseGenerator.exe`）持 **Ed25519 私钥**签发；客户端仅内嵌公钥验证，无法伪造
- 授权形式：`.lic` 文件（放程序目录）或 `KB2-XXXXX-...` 序列号（客户端激活页粘贴即可）
- 主私钥 `license_tool/master_key.pem` 请离线备份；更换后需同步更新 `desktop/client.py` 中
  `LICENSE_PUBKEY_HEX` 并重打包客户端
- 默认软授权（无效仅提示）；需要硬授权时把 `check_license()` 结果接 `_fatal()` 即可

## 关键配置（.env）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `NEO4J_URI/USER/PASSWORD` | bolt://localhost:7688 | 图数据库 |
| `MYSQL_*` | 127.0.0.1:3306 root | 镜像库（可选） |
| `LLM_BASE_URL/API_KEY/MODEL` | DeepSeek | 大模型（问答/抽取/翻译） |
| `SLEEP_AUTO / SLEEP_HOUR` | 1 / 3 | 每日凌晨 3 点自动睡眠重放 |
| `LTP_RATE / LTD_RATE / TAU_STDP` | 0.15 / 0.05 / 50 | 突触可塑性参数 |

## 打包

```bat
:: 后端 exe（build_env 环境）
build_env\Scripts\pyinstaller.exe brain.spec --noconfirm
:: 客户端 exe（clora 环境）
clora\Scripts\pyinstaller.exe desktop\client.spec --noconfirm
:: License 生成器 exe
clora\Scripts\pyinstaller.exe license_tool\gen.spec --noconfirm
```

## 已知边界

- Neo4j 社区版 dump 仅支持离线备份（backup.py 会自动停/起服务，约 1 分钟）
- MySQL 为可选组件：不可用时检索/问答仍可用，仅镜像同步停用
- `cge/` 为早期 CGE 引擎的编译残留（源码已不在此仓库），当前引擎实现在 `brain_kg/`
