# AGENTS.md — 本项目对 AI 会话的约定

> 目前只登记一项：本项目专属的 Neo4j 实例（端口 + 启停命令）。其余约定按需追加。

## 本项目专属 Neo4j 实例（跟着项目启停）

本项目的数据图谱跑在**独立**实例上，不与其他项目共用。**要用图数据之前先把它拉起来。**

| 项 | 值 |
| --- | --- |
| 服务名 | `neo4j` |
| 入口 | Bolt `bolt://127.0.0.1:7688`、HTTP `http://127.0.0.1:7475`（Browser：http://127.0.0.1:7475/browser/） |
| home / data | `D:\neo4j-gllm` / `D:\app\GLLM\neo4j_rt\data` |
| 认证 | 需要 —— 账号见本项目 `.env` 的 `NEO4J_USER` / `NEO4J_PASSWORD` |
| 启动类型 | Manual —— 开机不自启，跟着项目启停 |

```bat
D:\app\GLLM\neo4j-gllm.bat status     rem 查状态（默认动作）
D:\app\GLLM\neo4j-gllm.bat start      rem 幂等启动，已在跑就直接返回
D:\app\GLLM\neo4j-gllm.bat stop       rem 用完省内存
D:\app\GLLM\neo4j-gllm.bat console    rem 前台调试（Ctrl+C 结束）
```

**规则**

- 只操作本项目的实例（服务名 `neo4j`）；**不要** start/stop 其它项目的实例。
- `start` / `stop` 会等服务真正到达 RUNNING / STOPPED 并等 Bolt 端口开始监听才返回，可安全串联。
- 端口分配与全部实例总账：`D:\app\neo4j\notes\Neo4j工具-一项目一实例绑定表.md`（HTTP 段 7474–7485、Bolt 段 7687–7695，新项目往后顺延）。
- 需要走 `neo4j.bat` 命令行时，一律用 `D:\app\neo4j\neo4j-clean.bat` 包装：本机进程环境里有大小写重复的代理变量，会让 .NET 的进程启动直接报「已添加项。字典中的关键字」。
