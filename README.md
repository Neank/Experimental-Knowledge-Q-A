# 液体火箭发动机试验知识问答助手

把试验报告、故障案例、归零报告入库，用三种方式检索并作答，答案带出处的页码与块号。
单机运行，无需 GPU；三个模型走外部 API。

## 三个进程

| 进程 | 端口 | 干什么 | 它挂了会怎样 |
|---|---|---|---|
| 主程序 | 8000 | 页面、问答、向量检索、Wiki 检索 | 全部不可用 |
| MinerU | 8001 | 文档解析 | 不能上传新文档；已入库的照常问答 |
| LightRAG | 9621 | 建图与图谱检索 | 图谱模式置灰；向量、Wiki 两路正常 |

## 首次安装

```powershell
# 1. 主程序
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt --index-url https://pypi.org/simple
Copy-Item .env.example .env      # 然后填三个模型的地址与密钥（模板里没有真实密钥）

# 2. MinerU（自己一个 venv，不要装 torch）
cd services\mineru
python -m venv venv
.\venv\Scripts\pip install mineru --index-url https://pypi.org/simple
.\venv\Scripts\mineru-kit.exe models download --tier basic -s modelscope

# 3. LightRAG（自己一个 venv）
cd ..\lightrag
python -m venv venv
.\venv\Scripts\pip install "lightrag-hku[api]==1.5.8" --index-url https://pypi.org/simple
# 配置在 services\lightrag\.env，端口 9621，WORKING_DIR 指向本项目 data\lightrag
Copy-Item .env.example .env      # 填 LightRAG 自己的模型密钥；注意它和主程序是两份配置
```

## 启动与停止

双击，或在项目根目录执行：

```bat
scripts\start-all.cmd    :: 按序拉起三个进程，等健康检查，再打开浏览器
scripts\stop-all.cmd     :: 按 127.0.0.1:8000/8001/9621 停掉
```

只想单开某一个：`scripts\start-mineru.cmd` / `start-lightrag.cmd` / `start-app.cmd`。

停止只认 `127.0.0.1` 上的监听且进程名必须是本项目的 `python.exe` / `lightrag-server.exe`，本机 Docker 占着的 `0.0.0.0:8001`、`[::1]:8001` 不会被误杀。

脚本是 UTF-8（无 BOM）+ CRLF。改脚本时注意别把行尾改成 LF：cmd 解析中文批处理会按字节偏移读行，LF 行尾会让它把半行当命令执行，报一堆 `'xx' 不是内部或外部命令`。

## 四个视图怎么用

- **问答**：选检索方式（向量 / 图谱 / Wiki），提问。右侧"检索过程"分步显示校验、召回、重排、引用；答案里的 `[1]` 角标点一下能看到原文片段。
- **资料库**：拖文件上传，看六阶段进度（解析 → 清洗 → 切块 → 向量 → 图谱 → Wiki）、补建图谱、重试、删除。
- **Wiki**：左目录右正文，页面由入库时自动归纳生成，也可以人工改（改过的页面增量重建时不会被覆盖）。
- **图谱**：搜实体（或直接点下面的实体标签），用一张力导向关系图把它的关联画出来——当前实体红点、关联实体蓝点、连线上标关系名。可以拖节点、滚轮缩放、拖空白平移、悬停高亮邻居，点任一节点以它为中心继续下钻；图下面是同一批三元组的表格，带来源。

## 三种检索的分工

不是三种实现，是三种用途：

| 模式 | 找什么 | 适合的问题 |
|---|---|---|
| 向量 `vector` | 最像的 12 段 → 重排取 6 | 单点事实，"12 Hz 脉动的原因和措施" |
| 图谱 `graph` | LightRAG 的实体与关系 + 原文片段 | 跨文档汇总，"历次汽蚀都用了哪些措施" |
| Wiki `wiki` | 先命中页面，再取页内小节 | 要成体系的说明，还想点开页面接着看 |

## 几个实现上的取舍

- **向量库用 numpy 而不是 ChromaDB**：几千到几万个 500 字块，归一化后一次矩阵乘就够快；chromadb 会带进 onnxruntime、grpcio 等 200 MB 以上依赖，在这台机器上不划算。接口按"集合"抽象，要换只改 `app/store/vector.py`。
- **图谱走 RPC 不走 SDK**：抽取 pipeline 单实例串行，塞进主进程会让建图的几十分钟里问答全部排队；两个进程各自 venv 也不抢依赖。上层只认 `app/store/graph.py` 里的六个方法。
- **拒答靠规则不靠分数线**：实测重排模型会给"编号相近的另一份报告"打 0.838 分，而能回答的列举类问题只有 0.155。所以先做编号校验（查不到就一次检索都不发），`RERANK_MIN_SCORE=0.05` 只用来滤掉完全不相关的片段。
- **MinerU 档位定在服务端**：`--tier flash` 写进启动参数，主程序碰不到 `standard`，也就不存在漏传档位就跑 VLM 的可能。健康检查回填的 `tier` 是服务端实际可用的档位，是"档位守规"的现场证据。

## 已知边界

- MinerU 服务只给 queued/running/completed，没有页级进度，所以界面写"已用 X 分，预计还需 Y 分"，不假造页码。
- 图谱路的块与向量路不一一对应：LightRAG 自己重切，一个它块可能盖住我们两个块。三路对比要比"同一问题下各自召回的内容"，不是比块。
- 需要表格结构或公式文本的文档，`flash` 档不够，要用 `basic` 重跑；Office 文件固定走 `flash`，要 `basic` 得先转 PDF。
- 当前按单机、单人设计，没有账号与权限。

## 目录

```
app/            主程序（config / db / clients / ingest / rag / store / wiki / routers）
web/            单页前端（index.html / app.js / style.css / assets）
services/       两个外部项目，各自 venv，不进 Git
scripts/        启动与停止脚本
data/           uploads 原件、mineru 解析产物、vectors 索引、wiki 页面、kb.sqlite3
```
