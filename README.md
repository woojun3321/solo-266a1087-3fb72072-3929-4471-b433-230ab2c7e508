# 备份控制器终结器交接（Flask + 本地 API 替身）

网页版交接演示：备份控制器换版时，把尚未开始删除的任务交给新终结器，同时让旧控制器把自己
已经开始删除的任务收尾。删除中途、创建/删除交错、删卷失败重试都可在页面上操作和观察。

本版重点优化了**交接页临时卷的读盘方式**：原来每次刷新 `/api/state` 都会对每个任务卷
逐个 `os.path.exists`（每卷一次系统调用）；现在改为卷目录级缓存 + 后台异步确认，目录没变时
反复刷新不逐卷探测、不重扫目录；值班员在盘上挪走/放回卷、替换整份目录或目录读取失败/恢复时，
页面都能按当前目录重新确认，并显示每卷最近一次确认时间。

## 启动

### 用 Docker Compose（推荐的演示方式）

```bash
docker compose up --build
```

- 页面：<http://localhost:5000>
- API 替身：<http://localhost:5001>（`/api/state` 看任务与卷状态，`/api/volume-check` 看监视线程/缓存计数）
- 首次启动自动建两个样例任务（`SEED_DEMO=1`）；数据在命名卷 `demo-data` 中，
  每个任务的临时卷是 `/data/volumes/<task-id>.volume` 一个独立文件。
- 一键演示脚本（起栈 → 等健康 → 跑 54 项端到端检查，文件操作经 `docker compose exec`
  在 api 容器内完成目录挪动/替换）：

```bash
./scripts/demo_compose.sh          # 默认先 docker compose down -v 得到干净演示
KEEP_DATA=1 ./scripts/demo_compose.sh   # 保留已有数据
```

### 本地无 Docker 时（与 compose 相同的 api + ui 双进程拓扑）

```bash
pip install -r requirements.txt pytest
DATA_DIR=/tmp/handover-data python -m app.api &       # 端口 5001
API_BASE=http://127.0.0.1:5001 python -m app.ui       # 端口 5000
```

或直接跑自带的端到端驱动（自动拉起两个子进程、使用临时 DATA_DIR、跑完即停）：

```bash
python3 scripts/verify_volume_cache.py
```

该驱动只用 Python 标准库，覆盖：重复刷新缓存命中、卷挪走/放回、同路径同 mtime 的目录替换、
注入式目录读取失败/部分读、真实 `chmod 0300` 读失败与恢复、建删与并发读交错、UI 页面渲染，
共 54 项断言。加 `--compose` 可对已运行的 compose 栈执行同样场景（FS 操作走
`docker compose exec`）。

## 卷目录缓存与异步确认（本次改动）

实现位于 `app/volumes.py` 的 `VolumeWatcher`，由 `app/store.py` 持有，API 工厂启动后台线程
（`VOLUME_WATCHER=0` 可关闭线程，测试里改为手动 `run_round()` 确定性驱动；轮询间隔由
`VOLUME_CHECK_INTERVAL` 控制，compose 设为 1 秒、端到端驱动设为 0.2 秒）。

### 状态模型

每个任务卷在 `/api/state` 的 `tasks[].volume` 中返回：

| `status` | 含义 | 页面徽标 |
| --- | --- | --- |
| `present` | 当前目录扫描/创建写入确认卷存在 | 存在（绿） |
| `absent` | 整目录扫描完成，未发现该卷文件（被挪走/已删） | 已移除（灰） |
| `unknown` | 目录读不全，该卷无法核实 | 未知（红） |
| `pending` | 本轮检查尚未覆盖/完成 | 待确认（黄） |

并带 `confirmed_at`（最近一次确认时间，UTC ISO）、`source`（`local` 创建写入确认 / `scan`
目录扫描）、`detail` 与轮次。`tasks[].volume_exists` 布尔字段保留（仅 `present` 为 true），
旧调用方不受影响。`/api/state` 顶层新增 `volume_check`：目录路径、可读性、是否正在检查、
当前/最近轮次时间、故障模式、签名、`metrics`（`dir_stats`/`dir_scans`/`cache_hits`/
`per_volume_probes`/`late_results_skipped`/`inotify_events` 等）。

### 失效与确认规则

1. **刷新路径零盘读**：`GET /api/state` 只从内存缓存组装，不做任何 stat/scandir；
   刷新最多 `kick()` 唤醒一次后台轮询（仅置事件，不阻塞响应）。发起交接 `start_handover`
   完全不接触卷检查，所以刷新和发起交接都不等整轮检查。
2. **目录没变走快路径**：后台用一次 `os.stat(目录)` 取身份签名
   `(st_dev, st_ino, st_mtime_ns, st_ctime_ns)`；签名一致且上次可读、无强制请求时，
   直接复用缓存结论（`cache_hits`），不 `scandir`、不逐卷 stat。
3. **变化才整目录扫一次**：签名变化（含 inode/ctime 变化）、启动、故障切换、手动
   「立即重新确认」时开一轮；一轮用**一次** `os.scandir` 得到全部卷条目，按
   `<task-id>.volume` 映射，不逐卷探测（`per_volume_probes` 恒为 0）。
4. **事件驱动 + 轮询兜底**：优先用 Linux `inotify` 监视卷目录的
   CREATE/DELETE/MOVED_FROM/MOVED_TO/ATTRIB，事件到达立即开轮（把同批事件合并）；
   inotify 不可用或被限制时自动退回定时 stat 轮询。安全轮询还会在目录 inode 变化
   （整份目录被替换）时把 watch 重新挂到当前目录 inode。
5. **同路径同修改时间的目录替换也会重新确认**：签名包含 inode 与 ctime，替换目录
   即使 `touch -d` 保留 mtime、路径不变，inode/ctime 仍不同；另外故障清除和手动
   rescan 会置 `force`，即使签名完全相同也强制按当前目录重扫。
6. **读不全 → 未知**：整目录读取失败（如 EACCES/EIO 或注入故障）时，所有当前任务卷
   标 `unknown`；部分扫描（枚举中途出错）时，只有已安全枚举到的卷可判 present，其余
   一律 `unknown`，绝不猜测。任务列表、交接、创建/删除照常工作。
7. **未查完即待确认**：每轮开始先把本轮已知任务置 `pending`（保留上一次确认时间），
   轮次结束才发布结论；页面在检查窗口内显示「待确认」。
8. **建删即时生效、迟到结果不回退**：
   - 创建任务成功（卷文件写入关闭）立即 `note_local_present`，页面马上显示「存在」；
   - 删除成功后任务从 `state.json` 与任务列表移除并 `forget` 缓存结论，列表立刻少一行；
   - 轮次发布带单调 revision/轮次栅栏：轮次进行中由新建写入替换出的更新本地确认不会被
     该轮迟到/陈旧扫描结果改回；删除中的任务在发布时按当前任务集合过滤。
   - 目录读取不完整时，对「本进程刚创建、从未被成功扫描否定过」的卷保留创建确认，
     其余无法核实的卷标未知；下一次成功扫描（含故障恢复）统一重新确认。
9. **读取失败恢复**：真实权限故障（非 root 下 `chmod 0300` 使目录不可列但可写）由
   ctime/ATTRIB 与轮询发现；`chmod 0755` 或页面/API 关闭故障注入后，强制按当前目录
   重新确认。

### 新增 HTTP/UI 入口

| 入口 | 作用 |
| --- | --- |
| `GET /api/volume-check` | 监视线程状态与读盘计数 |
| `POST /api/volumes/rescan` | 异步请求立即重新确认（返回 202，不等检查完成） |
| `POST /api/volumes/directory-fault` `{"mode":"none"|"error"|"partial"}` | 演示用目录读取故障注入（容器内 root 也能复现读失败/读不全；兼容 `{"fail":true/false}`） |
| 页面「临时卷目录监视」面板 | 目录可读性、轮次/最近确认时间、读盘计数、重新确认按钮、两种故障模拟/恢复按钮、每 5 秒自动刷新开关（表单输入时暂停） |

> 故障注入是演示替身的一部分（与既有「删卷失败模拟」同级），用于在以 root 运行的
> Docker 容器里复现目录不可读；真实文件系统权限错误路径也有测试与驱动覆盖。

## 原有交接规则与实现

| 规则 | 实现位置 |
| --- | --- |
| 交接前新任务用旧终结器；交接开始后新任务只用新终结器（API 拒绝指定旧终结器的新建请求） | `app/store.py` `create_task` |
| 交接只切换「尚未开始删除」的存量任务；已开始删除的任务保留原终结器 | `app/store.py` `start_handover` |
| 删除开始时记录负责人（`delete_owner`），之后重试永不改派 | `app/store.py` `delete_task` |
| 失败重试仍由原负责人处理，卷文件删掉后才移除任务 | `app/store.py` `_attempt_cleanup` |
| 页面列出旧控制器遗留任务；清零后才提示可停，并允许完成交接 | `app/store.py` `old_owned_tasks` / `complete_handover`，`app/templates/index.html` |
| 删卷失败可在页面按任务开关模拟 | `POST /api/tasks/<id>/volume-failure` |
| 卷目录缓存/异步确认/未知与待确认/栅栏 | `app/volumes.py` `VolumeWatcher`，`app/store.py` `snapshot` |

UI（`app/ui.py`）不含生命周期逻辑，所有操作都经 HTTP 调 API 替身；替身把任务元数据原子写入
`state.json`（临时文件 + `os.replace`），临时卷每任务一个文件。

## 页面操作顺序（交接主流程，建议演示）

1. 创建任务 A、B（都是旧终结器）。
2. 对 A 开启「删卷失败模拟」并点删除 → 状态阻塞，负责人为旧终结器。
3. 点「发起交接」→ B 换新终结器，A 保持旧终结器；旧控制器剩余任务 = 1，不能停止。
4. 创建任务 C → 新终结器；删除 C → 卷删除、任务立即移除。
5. 再点 A 的「由旧控制器重试」→ 仍失败、负责人不变。
6. 关闭 A 的失败模拟，再重试 → 卷删除、任务移除；剩余清零，出现「可以停旧控制器」提示。
7. 点「确认停止旧控制器 / 完成交接」。

卷目录读盘专题演示（`scripts/demo_compose.sh` 自动执行，也可手工）：

1. 打开 <http://localhost:5000>，观察「临时卷目录监视」面板与每卷的徽标/确认时间；
   反复刷新，`整目录扫描` 计数不增长、`逐卷探测` 恒为 0。
2. `docker compose exec api sh -c 'mkdir -p /data/demo-away && mv /data/volumes/<id>.volume /data/demo-away/'`
   → 页面（5 秒自动刷新或手动刷新）该卷变「已移除」，确认时间更新；移回后恢复「存在」。
3. 替换整份目录（保留路径与 mtime，副本中少一个卷）→ 面板签名 inode 变化，缺失卷变「已移除」。
4. 点「模拟目录读取失败」（或 `curl -X POST localhost:5001/api/volumes/directory-fault -d '{"mode":"error"}'`）
   → 所有卷标「未知」，但「发起交接」「创建任务」仍可用且不等检查；点「恢复目录读取并重新确认」
   → 按当前目录全部恢复。「模拟目录读不全（部分）」可看到部分卷未知、部分仍确认。

## 测试与实测结果

```bash
pip install pytest
python -m pytest -q tests
```

- 单元/接口测试 **19 项全部通过**：原有 8 项交接规则测试保持绿色；新增
  `tests/test_volume_watch.py` 11 项，覆盖：
  - 目录不变时反复 `snapshot`/`tick` 不重扫、不逐卷探测、确认时间不变；
  - 卷被挪走/放回后状态与确认时间更新（后台线程 + 轮询）；
  - 同路径同 mtime 的目录替换经 inode 身份重新确认，强制 rescan 也有效；
  - 整目录读取失败 → 全部未知且 `start_handover`/`create_task` 可用、新建卷即时 present、
    故障清除后恢复；部分读 → 仅未观测卷未知；
  - 轮次进行中状态为 pending，`/api/state` 与 `/api/handover/start` 在轮次被测试钩子
    阻塞时仍秒回；建/删与轮次交错时新建立即 present、删除立即离表；
  - 迟到的陈旧扫描结果被 revision/轮次栅栏拦截，不能把新本地确认改回；
  - `/api/volumes/*` HTTP 端点、非法 mode 400、UI 面板/徽标/故障恢复经真实 HTTP 栈渲染；
  - reset 清空缓存结论与注入故障。
- 稳定性：`pytest -q tests` 在本环境连续多轮（8 轮以上）均为 `19 passed`；
  新增测试文件单独连续 6 轮全部通过。
- 端到端驱动 `scripts/verify_volume_cache.py`（真实拉起 api+ui 两个进程、真实文件系统
  操作、HTTP 断言）：最终版本连续 **4 次运行均为 `54 checks passed, 0 failed`**
  （开发过程中各阶段也多次全绿；期间发现并修复了两个真实竞态：栅栏误把本轮 pending
  标记跳过导致任务卡在「待确认」、目录故障轮次可能覆盖故障期间新建卷的创建确认）。
  最近一次完整运行各阶段断言数：缓存与页面 11、挪走/放回 6、同 mtime 目录替换 6、
  故障注入与恢复 11、部分读 4、真实 `chmod 0300` 失败与恢复 3、建删与并发读交错 10、
  UI 表单路由 3，合计 54。
- Compose 配置：在无 Docker 守护进程的构建沙箱中安装静态 Docker CLI 27.5.1 与
  Compose v2.32.4 后执行 `docker compose config`，配置渲染/校验通过
  （api 新增 `VOLUME_CHECK_INTERVAL=1`，其余服务/卷/健康检查不变）。

## 已验证 / 未完成

**已实现并验证**
- 上述卷目录缓存/异步确认全部需求点；19 项 pytest 全过；54 项端到端驱动连续通过；
  原 8 项交接规则与 UI 经 API 的端到端测试无回归。
- `docker-compose.yml` / Dockerfile 不变拓扑且 `docker compose config` 校验通过；
  本地用与 compose 相同的 `python -m app.api` + `python -m app.ui` 双进程方式完成了
  全部真实演示动作（含目录替换、chmod 读失败、故障注入恢复、建删交错）。

**未完成 / 演示边界**
- **本沙箱没有 Docker 守护进程，且禁止 unprivileged user namespace
  （`unshare -Ur` Operation not permitted），也没有 root/newuidmap，因此未实际执行
  `docker compose up --build`**；Compose 模式的驱动后端（`--compose`，经
  `docker compose exec` 操作容器内目录）只用伪造 docker CLI 验证了命令构造与输出解析，
  未在真实 Docker 上跑过。请在有 Docker 的环境执行 `./scripts/demo_compose.sh` 做最终演示。
- 本沙箱文件系统对超快速连续 rename 的目录 `st_mtime/ctime` 偶发返回冻结值
  （`listdir` 内容始终正确）；因此监视线程以 inotify 事件为主信号、stat 签名为辅，
  单元测试的外部改动场景走后台线程 + 轮询等待而非立即 tick。正常 Docker/ext4/overlayfs
  下时间戳行为正常，且即便时间戳相同，inode/ctime 与 force 重扫也能覆盖替换场景。
- 不是真实 Kubernetes：没有 CRD、finalizer patch 或 informer；「API 替身」是本地 Flask
  服务，临时卷用文件模拟，`state.json` 是单文件而非 etcd；inotify 是单机文件监视，
  不代表多副本卷视图一致性。
- 并发为进程内锁 + 单监视线程，未做多副本/leader 选举；事件日志仅留最近 200 条。
- 交接不可回滚（开始后不能取消回退到旧终结器），仅提供重置演示环境（重置现在也会
  清空卷监视缓存与故障注入）。
- 页面自动刷新为整页 5 秒 reload（表单聚焦时暂停），未做 WebSocket/局部 DOM 更新。
