# 备份控制器终结器交接（Flask + 本地 API 替身）

网页版交接演示：备份控制器换版时，把尚未开始删除的任务交给新终结器，同时让旧控制器把自己
已经开始删除的任务收尾。删除中途、创建/删除交错、删卷失败重试都可在页面上操作和观察。

## 启动

```bash
docker compose up --build
```

- 页面：<http://localhost:5000>
- API 替身：<http://localhost:5001>（`/api/state` 可看 JSON）
- 首次启动自动建两个样例任务（`SEED_DEMO=1`）；数据在命名卷 `demo-data` 中，
  每个任务的临时卷是 `/data/volumes/<task-id>.volume` 一个独立文件。

本地无 Docker 时：

```bash
pip install -r requirements.txt
DATA_DIR=/tmp/handover-data python -m app.api &       # 端口 5001
API_BASE=http://127.0.0.1:5001 python -m app.ui       # 端口 5000
```

## 规则与实现

| 规则 | 实现位置 |
| --- | --- |
| 交接前新任务用旧终结器；交接开始后新任务只用新终结器（API 拒绝指定旧终结器的新建请求） | `app/store.py` `create_task` |
| 交接只切换「尚未开始删除」的存量任务；已开始删除的任务保留原终结器 | `app/store.py` `start_handover` |
| 删除开始时记录负责人（`delete_owner`），之后重试永不改派 | `app/store.py` `delete_task` |
| 失败重试仍由原负责人处理，卷文件删掉后才移除任务 | `app/store.py` `_attempt_cleanup` |
| 页面列出旧控制器遗留任务；清零后才提示可停，并允许完成交接 | `app/store.py` `old_owned_tasks` / `complete_handover`，`app/templates/index.html` |
| 删卷失败可在页面按任务开关模拟 | `POST /api/tasks/<id>/volume-failure` |

UI（`app/ui.py`）不含生命周期逻辑，所有操作都经 HTTP 调 API 替身；替身把任务元数据原子写入
`state.json`（临时文件 + `os.replace`），临时卷每任务一个文件。

## 页面操作顺序（建议演示）

1. 创建任务 A、B（都是旧终结器）。
2. 对 A 开启「删卷失败模拟」并点删除 → 状态阻塞，负责人为旧终结器。
3. 点「发起交接」→ B 换新终结器，A 保持旧终结器；旧控制器剩余任务 = 1，不能停止。
4. 创建任务 C → 新终结器；删除 C → 卷删除、任务立即移除。
5. 再点 A 的「由旧控制器重试」→ 仍失败、负责人不变。
6. 关闭 A 的失败模拟，再重试 → 卷删除、任务移除；剩余清零，出现「可以停旧控制器」提示。
7. 点「确认停止旧控制器 / 完成交接」。

## 测试

```bash
pip install pytest
python -m pytest -q tests
```

覆盖：新建终结器选择、交接只切换未删除任务、交接与删除交错、完成交接在遗留任务清零前被拒、
删卷失败的重试始终归原负责人、卷文件存在性、状态持久化、UI 经 JSON API 的端到端路径。

## 已验证 / 未完成

**已实现并验证**
- 上述规则单元/接口测试 8 项全部通过；双进程（api + ui）真实 HTTP 端到端脚本跑通交接→建新任务→
  删除新任务→旧任务两次重试→清零→完成交接，并检查 `state.json` 与 `volumes/` 目录最终为空。
- `docker compose` 配置、Dockerfile、健康检查已写好；**本机没有 Docker，未实际执行
  `docker compose up`**，只用本地双进程验证了同一启动方式。

**未完成 / 演示边界**
- 不是真实 Kubernetes：没有 CRD、finalizer patch 或 informer；“API 替身”是本地 Flask 服务，
  临时卷用文件模拟，`state.json` 是单文件而非 etcd。
- 并发为进程内锁，未做多副本/leader 选举；事件日志仅留最近 200 条。
- 交接不可回滚（开始后不能取消回退到旧终结器），仅提供重置演示环境。
