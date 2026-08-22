# 知识大脑 · Knowledge Brain（文献知识库版）

面向学术文献的知识图谱系统：把 arXiv 论文（PDF）抽取为知识图谱（Neo4j），
提供图谱可视化、Graph-RAG 智能问答、论文管理、争议话题分析与数学公式抽取，
并以桌面客户端交付（含 Ed25519 软件授权）。

> 说明：本仓库为**文献知识库公开版**。类脑认知引擎模块
> （Neo4jBrainCognitiveGraph：认知游走 / STDP 突触可塑性 / 睡眠重放）为私有组件，
> 不在本仓库中；其接口亦未在本仓库的服务中注册。

## 系统架构

```
文献来源 ──► 抽取管线 ──► Neo4j 知识图谱(7688) ──► FastAPI 后端(8000) ──► Web/桌面客户端
arXiv API / PDF    LLM+UIE 实体/关系        │
MinerU 公式→LaTeX   数学公式子图            └── MySQL 镜像(3306, 可选，检索/同步)      Ed25519 授权
```

- **后端**：FastAPI（`scripts/main.py` + `brain_api.py` + `inject_api.py`）
- **抽取**：DeepSeek LLM 实体/关系抽取 + PaddleNLP UIE 实体粗抽 + MinerU 公式解析（云端/本地回退）
- **图谱**：Neo4j（实体/关系/论文/公式四类节点），MySQL 做检索镜像（可选）
- **前端**：`web/brain.html`（图谱/问答/论文/争议分析）、`web/inject.html`（注入控制台）
- **桌面客户端**：`desktop/`（pywebview + WebView2，一键拉起依赖 + License 激活页）
- **授权**：`license_tool/`（Ed25519 签发/验证，生成器 GUI）

## 目录结构

| 目录 | 说明 |
| --- | --- |
| `brain_kg/` | 图谱/存储模块：驱动、嵌入、LLM 客户端、实体对齐、公式图谱、镜像存储、UIE 抽取 |
| `scripts/` | 后端服务、论文抓取/注入管线、公式抽取、定时调度、`backup.py` 一键备份 |
| `web/` | 前端页面 |
| `desktop/` | 桌面客户端源码、打包 spec、启动脚本 |
| `license_tool/` | License 生成器（GUI/核心库；主私钥不入库） |
| `backups/` | 备份归档（gitignore，默认保留 7 份） |

## 快速开始

```bat
copy .env.example .env    :: 填入自己的密钥
start.bat                 :: 一键启动（Neo4j + MySQL + Web 服务）
:: 前端: http://localhost:8000/brain
```
```bat
:: 桌面客户端（自动拉起依赖 + 原生窗口 + 授权激活）
desktop\启动桌面客户端.bat
:: License 生成器
license_tool\生成器.bat
```

## 常用命令

| 命令 | 说明 |
| --- | --- |
| `python scripts\backup.py` | 一键备份（Neo4j 离线 dump + MySQL 导出，保留 7 份） |
| `python desktop\client.py --self-test` | 客户端无窗口自检（依赖/License/端口） |
| `python desktop\client.py --no-autostart` | 只开窗口不启动后端 |

## 授权（License）

- 生成器（`LicenseGenerator.exe`）持 **Ed25519 私钥**签发；客户端仅内嵌公钥验证，无法伪造
- 授权形式：`.lic` 文件（放程序目录）或 `KB2-XXXXX-...` 序列号（客户端激活页粘贴即可）
- 主私钥 `license_tool/master_key.pem` **不入库**，请离线备份
- 默认软授权（无效仅提示）；需要硬授权时把 `check_license()` 结果接 `_fatal()` 即可

## 关键配置（.env，模板见 .env.example）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `NEO4J_URI/USER/PASSWORD` | bolt://localhost:7688 | 图数据库 |
| `MYSQL_*` | 127.0.0.1:3306 root | 镜像库（可选） |
| `LLM_BASE_URL/API_KEY/MODEL` | DeepSeek | 大模型（问答/抽取/翻译） |
| `MINERU_API_TOKEN` | 空 | 云端公式解析（可选，留空回退本地） |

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
- 类脑认知引擎（认知游走/STDP/睡眠重放）为私有模块，本仓库不提供实现
