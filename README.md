# 质检月分区恢复台（Flask + PostgreSQL + Docker Compose）

质检库缺失某个月的分区时，产线补报先落在**默认分区** `qc_records_default`。
本服务提供值班网页：按月查流水/补报、上传缺失月份的备份 CSV 并挂接月分区。

## 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 缺月补报先落默认分区 | `qc_records` 按 `inspected_at` RANGE 分区 + `DEFAULT` 分区；插入由 Postgres 自动路由 |
| 网页按月查流水、补报记录 | `/records?month=YYYY-MM`、`/reports?month=YYYY-MM`，并显示实际来源分区（`tableoid`） |
| 上传备份 CSV（流水号、UTC 时间、质检结果） | `/jobs` 上传；表头支持中英文别名，UTF-8/BOM/GBK，解析见 `app/recovery/parsing.py` |
| 导入校验期间该月补报照常写入并可查询 | 备份只写暂存表 `qc_recovery_staging`，与业务表完全隔离，不锁业务表 |
| 备份行挂接成功才可见 | 暂存表不参与任何业务查询；挂接事务提交后数据才进入月分区 |
| 挂接时可短暂停写 | 单事务内 `LOCK TABLE qc_records IN ACCESS EXCLUSIVE MODE` |
| 该月已入库流水一并迁入 | 挂接时先把默认分区中该月数据 `INSERT ... SELECT` 迁入候选分区 |
| 同号保留库内值 | 备份行 `ON CONFLICT (serial_no, inspected_at) DO NOTHING`，跳过数与同号命中数交叉校验 |
| 挂接成功后原入口走新分区 | 分区结构切换后，父表 `INSERT/SELECT` 自动路由到新分区，应用代码无需改动 |
| 挂接失败默认分区继续读写、可重试 | 全程单事务，失败整体 `ROLLBACK`；任务置 `failed`，可在页面重试或放弃后重新上传 |

## 目录结构

```
app/                    Flask 应用（gunicorn 运行）
  recovery/
    __init__.py         路由与页面
    db.py               分区判定、暂存、挂接/迁移事务
    parsing.py          CSV 解析与校验（纯标准库，可离线单测）
    templates/ static/  中文值班页面
db/
  init/                 Postgres 首启自动执行：分区表结构 + 演示数据
  selftest/selftest.sql 事务回滚式挂接自检（不污染数据）
samples/                示例备份 CSV（2026-03，含一个同号冲突行）
tests/                  parsing.py 的 unittest 离线测试
scripts/run_selftest.sh 一键启动并跑 SQL 自检
```

## 启动

```bash
docker compose up -d --build
# 打开 http://localhost:8000
```

演示环境（`db/init/002_seed.sql`）：

* 已有分区：`2026-01`、`2026-02`、`2026-04`；
* **缺失 `2026-03`**，该月 4 条补报在默认分区；
* 示例备份 `samples/backup_2026-03.csv` 共 7 行，其中 `SN-03-1004`
  与库内同号但结果不同，用于验证“同号保留库内值”。

## 值班操作流程

1. **查流水/补报**：总览或顶部导航按月查询，页面标注该月是否有专属分区、每行的来源分区。
2. **正常补报**：`/reports` 填表提交。缺月期间写入默认分区，挂接后自动写入新分区；同号补报被拒绝。
3. **上传备份**：`/jobs` 选择月份和 CSV。校验失败不会写入任何数据；通过后备份进入暂存表，
   业务流水里暂时看不到这些行，补报不受影响。
4. **挂接**：任务详情页点“挂接月分区”。事务内完成：锁表停写 → 建候选分区 →
   默认分区该月数据迁入 → 备份行并入（同号跳过）→ `DETACH/ATTACH` 切换 → 清理暂存。
5. **失败处理**：页面提示错误，任务可重试；也可放弃任务（清理暂存）后重新上传。
   任何失败都会回滚，默认分区始终保留该月读写能力。

## 测试

离线单元测试（仅标准库，无需 Docker）：

```bash
python3 -m unittest discover -s tests -v
```

Postgres 分区挂接自检（在容器内执行，结束 ROLLBACK）：

```bash
./scripts/run_selftest.sh
# 期望输出：SELFTEST OK: 迁移 4 行、备份插入 2 行、同号保留库内值、原入口已切换到 qc_records_2026_03
```

## 关键设计说明

* **为什么不用 `CREATE TABLE ... PARTITION OF` 直接建月分区？**
  该月数据当前在默认分区中，范围与新分区重叠，Postgres 不允许直接创建。
  因此先建普通候选表并加匹配的 CHECK/主键，把数据迁干净后再 `ATTACH PARTITION`。
* **为什么先 DETACH 默认分区？**
  默认分区覆盖全部范围，与候选月分区范围冲突；DETACH 后才能 ATTACH 月分区，
  随后把默认分区以 `DEFAULT` 重新挂回。整个过程在同一事务内。
* **备份不可见性**：暂存表与业务表物理隔离，任何流水查询都不读它，只有挂接成功提交后才可见。
