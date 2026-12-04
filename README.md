# unittest 顺序依赖最小化排查台

一个 Flask 小工具，用来定位 CI 里那种“单跑能过、跟在一串用例后就失败”的
**测试顺序依赖（test-order pollution）**问题，并自动找出最短复现序列。

在顺序依赖真正修好之前，CI 也不能停跑这批用例。因此工具还提供
**CI 分批验证**（首页顶部横幅或导航栏「CI 分批验证」，地址 `/ci`）：
把一条已逐项验证的复现序列连同最多 12 个不同用例的执行顺序，按 2 或 3 个
进程上限拆成若干组，保证没有任何一组在同一个进程里完整跑完整条复现链；
随后各组用**独立解释器进程 + 独立临时目录并行验证**，网页列出每组的执行
清单、耗时与逐用例结果，只有全部用例都实际执行并通过，清单才会被标记为
「可供 CI 使用（`ci_ready`）」。

## 它做什么

1. 在网页上从本地测试树发现的 unittest 用例中选择**目标用例**和一组
   **前置用例**，前置可调整相对顺序，并填写**试跑次数上限**与单次超时。
2. 先按给定的**原顺序**整串试跑，确认目标用例在它原本的断言处失败
   （记录失败断言指纹：源文件行号 + 异常类型 + 断言消息）。
3. 确认复现后，在**保持相对顺序**的前提下逐个删减前置用例（delta-debugging
   风格），只删除仍能复现的前置，直到找不到可删项，得到最短复现序列。
4. 对最短序列中**保留的每个前置逐项单删**试跑：只有所有单删都确认
   “未复现”，任务才标记为 `reproduced`（即已逐项验证，每个前置都必要）。
5. 网页列出全部试跑记录（含每次的序列、判定、耗时、临时工作目录、完整
   输出）和找到的最短复现序列。
6. **CI 分批验证（新增）**：选取上面得到的 `reproduced` 最短序列作为
   “已逐项验证的复现序列”，编排最多 12 个不同用例的顺序并选择进程上限
   （2 或 3）；约束求解器枚举分组，确保每个用例只入一组、组内保持输入
   顺序、且任一组都不按原复现顺序包含整条复现序列；无解时页面提示冲突
   且不启动试跑。有解后并行拉起独立进程验证各组，全部通过才把清单标记
   为 `ready`（可供 CI 使用），并提供机器可读 manifest。

### 每次试跑的隔离与判定规则

- 每次试跑都启动**全新的 Python 解释器进程**（`python -I`，隔离模式），
  并在**新建的临时工作目录**中执行；同一次试跑的前置与目标在**同一个进程**
  内按顺序跑完。
- 判定分五类，只有第一类算“复现”：

| 判定 | 含义 |
| --- | --- |
| `reproduced` | 目标执行了，且在与基线**相同的断言指纹**处失败 |
| `not_reproduced` | 目标执行了，但没有在原断言处失败（通过或在别处失败） |
| `target_not_run` | 进程正常结束但目标用例未执行 → **未判定** |
| `crashed` | 进程崩溃 / runner 异常 / 输出无法解析 → **未判定** |
| `timeout` | 进程超过单次超时被杀死 → **未判定** |

未判定结果不会被当成成功或失败用于删减，而是自动重试（最多基线 3 次、
删减/验证各 1 次重试）；预算耗尽仍未判定则任务标 `inconclusive` 或
`budget_exhausted`，并在页面说明。

## 目录结构

```
app/                Flask 应用、执行引擎、子进程 runner、SQLite 存储
  config.py         环境变量配置
  discovery.py      unittest 用例发现（dotted id）
  runner.py         子进程入口：按指定顺序跑一条序列，输出 JSON 报告
  engine.py        判定分类、最小化算法、逐项验证
  partition.py      CI 分批约束求解（≤12 用例、2/3 组、复现链禁整组包含）
  ci_batch.py       CI 批次并行执行：每组独立进程+临时目录、汇总 CI-ready
  ci_routes.py      /ci 页面、提交规划、批次详情、组输出、manifest 路由
  database.py       SQLite 任务/试跑/CI 批次/分组记录持久化
  web.py            原最小化任务路由与后台 worker 线程
  templates/        页面（任务构建页、任务详情页、CI 构建页、CI 清单页）
samples/pollution/  可直接操作的顺序污染样例测试树
selftests/          本项目自身的 30 个自测
Dockerfile, docker-compose.yml, requirements.txt, wsgi.py
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据（SQLite 库、每次试跑的临时工作目录）保存在 compose 卷
`minimizer-data`（容器内 `/data`），重启不丢任务记录。

### 跟着样例点一遍（3 分钟）

样例测试树 `samples/pollution` 模拟典型的模块级共享状态污染：

- `test_04_bootstraps_environment` 把共享状态置为“已初始化”且不清理；
- `test_05_creates_account` 仅在“已初始化”时创建账户（也不清理）；
- 目标 `test_06_billing_report_has_no_account` 单跑通过，但在这两个前置
  之后于 `test_d_billing.py:18` 的 `assertEqual` 处失败；
- `test_01/02/03` 是无关噪音，用来演示自动删减。

操作步骤：

1. 打开首页，左侧“可用用例”里选中
   `tests.test_a_noise.TestNoise.test_01_sanity`、
   `...test_02_string_ops`、`...test_03_resets_own_state`、
   `tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment`、
   `tests.test_c_account.TestAccountCreation.test_05_creates_account`，
   点“加入前置”（或点“全部加入”），用上下移调整成 01→02→03→04→05。
2. 目标用例下拉选
   `tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account`。
3. 试跑次数上限填 `40`，超时保持 `60`，提交。
4. 任务页自动刷新，完成后可看到：
   - 最短复现序列：`test_04... → test_05... → test_06...`（3 个，噪音被删）；
   - 逐项验证表：删除 `test_04` 或 `test_05` 后均 `not_reproduced`，
     两项都标“必要，保留”，任务状态 `reproduced`；
   - 试跑记录表：基线 1 次、删减 5 次、逐项验证 2 次，每行可查看完整输出。

想直接看未判定分类：把目标选为
`tests.test_z_undetermined.TestUndeterminedDemos.test_99_hard_crashes_process`
（崩溃 → `crashed`）或 `test_98_loops_forever`（超时 → `timeout`），
任务最终为 `inconclusive`，且全程不会被误判成复现。

## CI 分批验证（顺序依赖修复前的并行分片）

最小化任务产出 `reproduced` 序列后，顺序依赖本身还没修，但 CI 必须继续跑齐
这批用例。`/ci` 页面把“复现链不能在同一个进程里完整跑完”转化为一个分组
约束问题：把有序批次分到 2 或 3 个进程组，污染链被拆到不同进程后，每组的
全新解释器和临时目录都是干净状态，污染无法跨组传递。

### 规则（与实现一一对应）

- 批次最多 **12 个不同用例**，顺序由网页编辑器指定（可载入已验证序列后
  增删、上下移、按发现顺序排序）。
- 可用进程数上限只能选 **2 或 3**；每个用例**恰好分到一组**，组内严格沿用
  输入顺序（每组都是原序列的子序列）。
- 约束：**任何一组都不得按原复现顺序完整包含一条已逐项验证的复现序列**。
  判定是子序列匹配（允许链上用例之间隔着别的用例），不是连续片段。
- 求解器枚举全部组归属（最坏 `3^12 = 531441`），在可行方案中取
  “组数恰为 `min(上限, 用例数)`、组大小最均衡、归属字典序最小”的确定性
  分组；同一输入永远得到同一方案。
- **无可行分组时**（例如复现序列只有 1 个用例——它无论去哪组都会被整组
  包含；或多条重叠链在 2 组下无法拆开但 3 组可以），批次落为
  `conflict`，页面展示冲突原因与可选的替代上限，**不创建任何执行进程、
  不产生试跑记录**。
- 有解后，每组由一个独立的 `python -I app/runner.py` 子进程执行，工作目录
  是各自 `tempfile.mkdtemp` 新建的临时目录；同批各组通过线程池**并发**
  运行。页面展示每组的执行清单（含逐用例 pass/fail 徽标与失败断言位置）、
  组耗时、PID、临时目录和完整输出链接。
- 只有当**全部用例都实际执行且逐条 `pass`**（无 missing / fail / error /
  skip / 超时 / 崩溃），批次才置为 `ready`，页面显示
  「✅ 可供 CI 使用（ci_ready）」并提供清单复制与 JSON manifest；否则置为
  `failed` 并说明 `x/n` 通过、哪些组异常，清单绝不标为可用。

### 跟着样例操作（两种入口，约 1 分钟）

入口 A（完整走过“已逐项验证”）：先按上一节跑完最小化任务得到
`#1 … → test_04 → test_05 → test_06` 且状态 `reproduced`；在任务详情页
右上角点「用此复现序列做 CI 分批 →」，或打开 `/ci` 在①下拉框选择
「任务 #1 · 3 个用例」点「载入序列 →」。

入口 B（直接体验分片）：打开 `/ci`，点①里的「填入内置样例链
（04→05→06）」，顺序表即为 `test_04 → test_05 → test_06`，约束框锁定
这条链。

然后：

1. 进程上限选 **3**，超时保持 `60`，提交。
   - 求解结果：3 个用例各自成组（`[[04],[05],[06]]`），3 个进程并行；
   - 每组都是干净进程：`[04]` 只置位环境、`[05]` 看不到已初始化环境、
     `[06]` 看不到账户，三个组全部通过；
   - 详情页显示 3 张组卡片、各自耗时/PID/临时目录，顶部绿色横幅标记
     「可供 CI 使用」；`GET /ci/batches/<id>/manifest` 返回
     `"ci_ready": true`、`passed_cases: 3`。
2. 把进程上限改选 **2** 再提交一次：确定性均衡分组为
   `[04, 05]` 与 `[06]`（或在更大批次下按均衡原则切分），两组仍全绿。
3. 想跑“整批 CI 顺序”：在②的池子里勾选 `test_a`（01/02/03）、`test_b`
   （04）、`test_c`（05）、`test_d`（06/07）共 7 个用例加入顺序表，
   用上下移（或「按发现顺序排序」）排成
   `01→02→03→04→05→06→07`，约束仍锁定 `04→05→06`，上限选 2。
   求解器给出的 canonical 分组是
   **第 1 组 `[01,02,03,04]`**、**第 2 组 `[05,06,07]`**：链条的
   `04` 在第 1 组、`05/06` 在第 2 组，没有任何一组包含完整链，7/7 通过。
   注意不要把 `test_z_undetermined` 的 `test_98_loops_forever` /
   `test_99_hard_crashes_process` 放进 CI 可用批次——它们是未判定分类的
   演示用例，会让对应组超时/崩溃，批次因此保持 `failed`（这正是
   “只有全部通过才标 ready”的预期行为）。
4. 看冲突提示：把顺序和约束都只留 `test_01_sanity` 这一个用例（单例
   复现序列无法拆分），上限选 2 提交；页面出现红色「⚠ 无可行分组，
   未启动试跑」，manifest 状态为 `conflict` 且 `groups` 为空，数据库里
   没有任何分组行或子进程。

### 可供 CI 消费的接口

- `GET /ci/batches/<id>/manifest`：JSON 清单，含 `status`、`ci_ready`、
  `process_limit`、扁平 `sequence`、约束 `forbidden`、每组 `cases/status/
  duration_ms/pid/per_case` 与计数 `total/executed/passed_cases`。
  CI 脚本可轮询该接口，仅当 `ci_ready == true` 时采纳该分片方案。
- `GET /ci/batches/<id>/groups/<gid>/output`：该组 runner 的完整文本输出
  （unittest 输出 + 解析后的 JSON 报告）。
- `GET /ci?source_job=<job_id>`：构建页直接载入某条 reproduced 序列；
  `GET /ci?copy_batch=<batch_id>[&limit=3]`：复制历史清单/冲突清单继续
  调整。

CI 侧落地时，可把 manifest 中每个 group 的 id 列表交给 2–3 个 CI worker，
每个 worker 在自己的 checkout / 临时目录里执行等价命令
（`python -I app/runner.py --root <test_root> --workdir <tmp> --ids ...`，
或直接用 unittest 按该顺序加载）；本工具的网页试跑就是对该分片方案的
**逐项实测背书**。

## 排查自己项目的用例

方式一：挂载你的测试目录并覆盖环境变量。新建
`docker-compose.override.yml`：

```yaml
services:
  minimizer:
    environment:
      DDM_TEST_ROOT: /myproject/tests
      DDM_TEST_PATTERN: test_*.py
      DDM_RUN_TIMEOUT: "120"
    volumes:
      - minimizer-data:/data
      - /abs/path/to/your/project:/myproject:ro
```

然后 `docker compose up --build`。runner 会把 `DDM_TEST_ROOT` 加入
`sys.path`，用标准 unittest dotted id（`pkg.module.Class.method`）加载，
所以测试树需要是可导入的包结构（目录里有 `__init__.py`）。

支持的环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DDM_TEST_ROOT` | `samples/pollution` | 测试树根目录 |
| `DDM_TEST_PATTERN` | `test_*.py` | 发现用例的文件名模式 |
| `DDM_DB_PATH` | `data/minimizer.db` | SQLite 路径 |
| `DDM_DEFAULT_MAX_ATTEMPTS` | `30` | 表单默认试跑上限 |
| `DDM_RUN_TIMEOUT` | `60` | 单次试跑默认超时（秒） |
| `DDM_POLL_INTERVAL_MS` | `1500` | 任务页自动刷新间隔 |

方式二：不用 Docker（本机已有 Python 3.11+，并 `pip install -r
requirements.txt`）：

```bash
./run-local.sh            # flask 开发服务器
./run-local.sh gunicorn   # 或 gunicorn
```

## 运行本项目自测

```bash
python -m unittest discover -s selftests -t . -v
```

14 个原有自测覆盖：子进程 runner 的顺序保持/指纹/未知 id、五类判定分类
（含真实 SIGKILL 崩溃与真实超时）、端到端最小化与逐项验证、预算耗尽、
基线未复现短路、Flask 建任务与页面/输出接口。

新增 16 个 CI 分批自测（`selftests/test_ci_batch.py` 12 个 +
`selftests/test_web.py` 中 4 个）覆盖：求解器的链拆分（k=2/3）、覆盖与
顺序保持、单例链冲突、重叠链 2 组不可行但 3 组可行、12 用例/2-3 上限
校验、确定性；真实并行分组执行（独立 workdir/PID、墙钟并行度断言）、
坏分组导致链在组内复现→批次 `failed`、超时/崩溃组、冲突批次零执行；
以及 `/ci` 页面、`?source_job` 预填、HTTP  happy-path → `ready` +
manifest + 组输出、冲突页面与非法输入 400。全套共 **30 个自测**，本机
实测 `Ran 30 tests ... OK`（约 11 秒）。

## 设计边界（已知限制）

- 最小化以“断言指纹完全一致”（文件行号+异常类型+首行消息）判定复现；
  若被测代码行号频繁变动，可改用仅异常类型+消息（修改 `engine.py` 中
  指纹比较处）。
- 删减策略是保持顺序的单元素 delta-debugging，对前缀规模在几十个以内的
  场景足够；超大规模前缀可换 ddmin 分组策略。
- 单 gunicorn worker + 后台 worker 线程的设计同一时刻只串行处理一个任务；
  多任务在 SQLite 队列里排队，适合排查工具的吞吐场景。
- runner 用 `python -I` 隔离模式启动，不继承 `PYTHONPATH`；被测代码的
  导入路径只来自 `DDM_TEST_ROOT`，依赖需已安装在镜像/环境中。
- CI 分批求解是 `n ≤ 12、k ∈ {2,3}` 的暴力枚举（最坏 53 万种归属），
  规模刻意限制在需求范围内；更大批次可先按模块人工切成 ≤12 的段再分别
  规划。求解只保证“已知的已验证复现序列”不被整组包含；若组内仍出现
  其他未登记的污染链或真实失败，并行试跑会如实把批次判为 `failed`，
  不会误标 CI-ready。
- CI 批次的组级并行在单个 gunicorn worker 进程内用线程 + 子进程实现
  （每组一个解释器进程）；与最小化任务共用同一个 SQLite 库和后台线程
  模型，但 CI 批次 worker 独立于最小化 worker，批次内各组并发执行。
