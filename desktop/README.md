# 知识大脑 · 桌面客户端

原生窗口（WebView2）封装知识大脑后端，一键启动：**自动拉起 Neo4j → MySQL → 后端服务**，然后打开主界面。

## 使用

- **双击 \`desktop\启动桌面客户端.bat\`**（推荐）：首次运行自动安装依赖
- 或命令行：

\`\`\`bat
D:\ProgramData\anaconda3\envs\clora\python.exe -X utf8 desktop\client.py
\`\`\`

## 参数

| 参数 | 作用 |
| --- | --- |
| （无） | 自检依赖 → 自动启动缺失项 → 打开窗口 |
| \`--no-autostart\` | 只开窗口；后端未运行则报错退出 |
| \`--self-test\` | 无窗口自检，逐项输出探测结果 |
| \`--port 9000\` | 指定后端端口（默认读 .env 的 PORT=8000） |

## 行为说明

- **Neo4j**：探测 7688 端口，未运行则先 \`sc start neo4j\`（服务），失败回退 \`D:\neo4j-gllm\bin\neo4j.bat start\`
- **MySQL**：可选组件（图谱镜像/全文检索）；启动失败仅告警，不阻断客户端
- **后端**：用 clora 解释器以分离进程启动 \`uvicorn main:app\`，日志写入 \`desktop\backend.log\`；客户端退出后后端保持运行（与 start.bat 行为一致）
- 窗口标题、后端地址均在 \`desktop\client.py\` 顶部配置

## 打包成 exe（可选）

\`\`\`bat
D:\app\GLLM\build_env\Scripts\pyinstaller.exe desktop\client.spec --noconfirm
\`\`\`

产物 \`dist\KnowledgeBrainClient.exe\`。注意：exe 需放在**项目根目录**（与 .env、scripts、web 同级）运行，否则找不到后端文件。
