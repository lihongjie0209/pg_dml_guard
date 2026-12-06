# pg_dml_guard

使用 Rust 开发的 PostgreSQL 扩展，为指定登录用户或角色设置每条语句的 UPDATE、DELETE 行数上限。覆盖 PG 12–19，每个大版本分别构建；PG 12、13、14、15、16 均为独立测试目标。

超过上限时返回 SQLSTATE `54000`，中断执行并由 PostgreSQL 回滚整条语句。不是自动追加 LIMIT，也不保留前 N 行修改。

## GitHub 和版本发布

公共仓库：[lihongjie0209/pg_dml_guard](https://github.com/lihongjie0209/pg_dml_guard)。默认和后续开发分支为 `v0.1.x`，首发标签为 `0.1.0`。

推送 `0.1.N` 标签会自动执行 Rust 检查与 PG 12–19 数据库测试。全部通过后发布 GitHub Release，包括 8 个按 PG 大版本区分的 Linux x86_64 二进制包、源码包和 `SHA256SUMS`。二进制在 Ubuntu 24.04 构建，其他发行版／架构可使用源码编译；包内 `BUILD.json` 记录构建环境与提交 SHA。

下载所需包及 `SHA256SUMS`，执行 `sha256sum --ignore-missing --check SHA256SUMS` 后解压；在解压后的目录中安装：

```sh
sudo ./install.sh /usr/lib/postgresql/16/bin/pg_config
```

安装脚本会拒绝 PG 大版本不匹配的目标。安装完成后仍需按下文配置预加载并重启。

维护者发布补丁版本的步骤：在 `v0.1.x` 更新 Cargo 版本、control 默认版本、版本化 SQL（已有安装需配套升级脚本）和 `docs/releases/0.1.N.md`，等待分支 CI 通过，然后：

```sh
git tag -a 0.1.N -m 'Release 0.1.N'
git push origin 0.1.N
```

标签版本必须与代码一致，且标记的提交必须属于 `v0.1.x`。已发布标签和 Release 不自动覆盖；失败的草稿发布可通过重新运行该标签的工作流恢复。发布使用仓库自带的 `GITHUB_TOKEN`，无需额外配置个人访问令牌。

## 构建和安装

需要 Linux／WSL、Rust 1.85+、C 编译器、make 和目标 PG 的 server development headers。必须使用目标大版本的 `pg_config`，不可跨大版本复用 `.so`。

```sh
cargo test --locked
make PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config
sudo make install PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config
```

在 `postgresql.conf` 中添加插件并重启，保留已有的预加载项：

```conf
shared_preload_libraries = 'pg_dml_guard,pg_stat_statements'
```

在每个需要保护的数据库中，以超级用户执行：

```sql
CREATE EXTENSION pg_dml_guard;
SELECT dml_guard.set_limits('app_writer'::regrole, 100, 20);
```

PostgreSQL 保留 `pg_` schema 前缀，所以 SQL 接口位于 `dml_guard`，扩展名和库文件仍为 `pg_dml_guard`。未预加载时安装会失败；没有安装扩展的数据库不受影响。

安装会为数据库中已有的本地表建立保护触发器，需要取得 DDL 锁。应在维护窗口安装；后续新建表、CTAS、临时表、分区、ATTACH／DETACH 分区及继承表由 DDL 事件触发器自动维护，无需登记表。

## 配置

```sql
-- UPDATE 最多 100 行，DELETE 最多 20 行。
SELECT dml_guard.set_limits('app_writer',
    max_update_rows => 100,
    max_delete_rows => 20);

-- 按组角色配置；其直接和间接成员均受限。
SELECT dml_guard.set_limits('operators', 1000, 100);

-- NULL 表示该操作不限；0 表示不允许影响任何行。
SELECT dml_guard.set_limits('read_mostly', NULL, 0);

SELECT * FROM dml_guard.list_limits();
SELECT * FROM dml_guard.effective_limits();
SELECT dml_guard.remove_limits('app_writer');
```

只有超级用户可以设置或删除规则。负数和两个额度同时为 NULL 均非法。规则表允许读取，不允许普通用户写入。`list_limits()` 列出调用者匹配的规则，超级用户可查看全部；`effective_limits()` 返回当前登录身份与有效角色合并后的上限。

同一用户匹配多条规则时，UPDATE、DELETE 各自取最小的非 NULL 上限。角色成员关系按直接／间接成员匹配，不受 NOINHERIT、PG 16+ 的成员继承选项影响。超级用户不会因为其超级用户属性被视为所有组的成员，但显式配置的超级用户或其实际成员关系仍受限。

`SET ROLE` 不会移除登录用户对应的限制。普通 SQL 内部的 `SECURITY DEFINER`、触发器提权不会放宽外层语句额度。角色改名保持规则；规则通过 PostgreSQL policy 的原生共享依赖阻止删除被引用角色，需先 `remove_limits()`。使用管理接口修改规则后，已有连接从下一条语句生效；正在执行的语句保持开始时的快照。

## 计数和事务语义

- UPDATE 和 DELETE 分开累计。CTE、函数、同步触发器、外键级联与外层 SQL 共享额度。
- 计数实际完成的行操作：相同值 UPDATE 也计数，同一行多次操作分别计数；被 BEFORE 触发器跳过的行不计。
- 跨分区 UPDATE 计一次更新，不计一次删除。普通 INSERT 不限行数，但 UPSERT、MERGE 以及 INSERT 触发器产生的更新或删除受限。
- 视图操作计底层本地表修改；不额外对视图行重复计数。
- DO／CALL 中独立执行的 SQL 各自计算额度；SELECT 调用函数时，函数内 SQL 则属于该 SELECT 的总额度。受限 CALL／DO 以原子模式执行，内部 COMMIT／ROLLBACK 被 PostgreSQL 拒绝（`2D000`）。
- 延迟约束触发器在 COMMIT 阶段使用独立额度，同一提交阶段的修改累计，不追溯叠加原语句。显式 COMMIT 保存提交者身份，隐式提交使用末条语句的身份快照。
- 超限标记在外层语句／过程保持有效，内部捕获超限异常也不能把失败的外层语句变成成功。恢复到外部保存点后可以执行新语句。
- 受限用户不能 TRUNCATE，不能 UPDATE／DELETE 外部表；包含外部分区或外部继承子表的目标也会保守拒绝。后者在规划前检查，并在执行时再次检查，避免预备语句绕过。

计数使用 AFTER ROW 触发器的 VOLATILE `WHEN` 条件：该条件在每行修改后立即计算，超过上限时不再处理后续行。普通 AFTER 触发器函数在语句末尾才执行，无法单独满足这一要求。BEFORE UPDATE 标记和 AFTER INSERT 条件用于辨别跨分区迁移。

保护触发器采用 `ENABLE ALWAYS`，普通用户不能删除、改名、替换或禁用它们，包括 `DISABLE TRIGGER USER/ALL`。DDL 涉及已有保护触发器名称时保留 `pg_dml_guard_` 前缀。

## 验证

Rust 单元测试与静态检查：

```sh
cargo fmt --check
cargo test --locked
cargo clippy --all-targets --locked -- -D warnings
```

构建官方 PostgreSQL 源码并执行真实数据库测试（只写 `/tmp` 下的隔离安装及测试实例）：

```sh
python3 -m venv /tmp/guard-venv
/tmp/guard-venv/bin/pip install 'psycopg[binary]>=3.2,<4'
scripts/build-postgres-matrix.sh 12.22 13.23 14.25 15.20 16.16
PG_GUARD_PYTHON=/tmp/guard-venv/bin/python \
    scripts/test-installed.sh /tmp/pg-dml-guard-matrix/12.22/install/bin/pg_config
```

对其余版本重复最后一步。`build-postgres-matrix.sh` 不传参数时构建 PG 12–19；CI 对所有大版本独立运行。`test-installed.sh` 会安装插件，创建并清理临时集群；以 root 运行时通过本机 `postgres` 系统用户启动数据库。非 root 需对 PG 安装目录有写权限。需确保测试安装已包含 `contrib/pg_stat_statements`。

测试包含边界、全语句回滚、N+1 行中断探针、角色与提权、CTE、嵌套触发器、异常吞掉、保存点恢复、分区迁移、已有表挂载、临时表、外部表拒绝、延迟触发器、UPSERT／MERGE、预备语句、规则更新、角色依赖、未安装数据库、卸载、未预加载拒绝及 `pg_stat_statements` Hook 链。PG 12–14 跳过其原生不支持的 MERGE。

性能测试需要预加载插件的隔离 PG 实例；脚本创建唯一名称的临时数据库和角色并在结束后删除：

```sh
PG_GUARD_DSN='host=/tmp port=5616 user=postgres dbname=postgres' \
    /tmp/guard-venv/bin/python scripts/benchmark.py --output /tmp/benchmark.json
```

比较无扩展、无匹配规则、额度内和第 101 行拒绝四种情况，报告耗时、吞吐和 WAL；所有行触发器和规则读取都会有开销，应使用自己的负载评估。

## Docker

```sh
docker build --build-arg PG_MAJOR=16 --build-arg PG_VERSION=16.16 -t pg-dml-guard:16 .
docker run --rm --name guarded-pg -e POSTGRES_PASSWORD=dev-password -p 5432:5432 pg-dml-guard:16
# 启动后在目标数据库执行 CREATE EXTENSION pg_dml_guard。
```

镜像默认预加载插件。构建其他大版本时同时指定对应的 `PG_MAJOR` 和 `PG_VERSION`。

## 备份、升级和卸载

规则按角色 OID 存储。跨集群迁移时不能直接复制这些 OID，应按角色名导出管理 SQL：

```sh
psql -XAt -d app -c 'SELECT * FROM dml_guard.export_rules()' > guard-rules.sql
# 目标端先建立角色、安装插件，再恢复规则：
psql -X -v ON_ERROR_STOP=1 -d app -f guard-rules.sql
```

普通 `pg_dump` 不保存扩展配置表内容，需要单独保留这份规则文件。`export_rules()` 仅超级用户可调用。

当前首发版本为 0.1.0，没有历史升级路径。同版本替换库文件后需要重启所有使用它的 PostgreSQL 进程；未来 SQL 接口变更应提供版本化升级脚本，禁止直接覆盖数据库中的 SQL 对象。

卸载前导出规则，再执行：

```sql
DROP EXTENSION pg_dml_guard CASCADE;
```

CASCADE 用于移除用户表上自动建立的保护触发器。先检查 PostgreSQL 列出的依赖清单，避免连带删除自行创建的依赖对象；用户表本身不因保护触发器被删除而丢失。然后从 `shared_preload_libraries` 移除插件并重启。

超级用户是可信管理员；本插件不是对抗数据库管理员的安全边界。DDL 删除表、INSERT 行数、序列变化、大对象 API，以及触发器产生的网络／文件等外部副作用不在行数保护或事务回滚承诺内。
