# pg_dml_guard

[English](README.md) | **简体中文**

使用 Rust 核心开发的 PostgreSQL 扩展，限制指定用户或角色每条语句可以 UPDATE、DELETE 的行数。支持 **PostgreSQL 12–19**，每个大版本独立构建和测试，包括 PG 12、13、14、15、16。

超过上限时返回 SQLSTATE `54000`，立即中断执行，并由 PostgreSQL 回滚整条语句。插件不会只保留前 N 行修改。所有本地业务表自动纳入保护，无需逐表登记。

[版本发布](https://github.com/lihongjie0209/pg_dml_guard/releases) · [CI](https://github.com/lihongjie0209/pg_dml_guard/actions) · [验证与性能报告](https://github.com/lihongjie0209/pg_dml_guard/blob/v0.1.x/artifacts/VALIDATION.md)

## 安装

### 方式一：使用 Release 安装包

二进制包在 **Ubuntu 22.04 / Linux x86_64** 上构建，按 PostgreSQL 大版本区分。其他发行版或架构建议从源码构建。`BUILD.json` 记录构建环境、提交及实际需要的 GLIBC 符号版本（上限检查为 2.35）。PG16 包针对 PG16.2 构建，并在 glibc 2.35 + TimescaleDB 2.14.2 + pg_stat_statements 环境实际加载打包后的 ELF 运行回归。

以 PostgreSQL 16 为例：

```sh
release_version=0.1.1
pg_major=16
package="pg_dml_guard-${release_version}-pg${pg_major}-linux-x86_64"
base_url="https://github.com/lihongjie0209/pg_dml_guard/releases/download/${release_version}"

curl -fLO "${base_url}/${package}.tar.gz"
curl -fLO "${base_url}/SHA256SUMS"
sha256sum --ignore-missing --check SHA256SUMS
tar -xzf "${package}.tar.gz"
cd "${package}"
sudo ./install.sh "/usr/lib/postgresql/${pg_major}/bin/pg_config"
```

按实际安装调整版本、大版本号和 `pg_config` 路径。确认所选安装包的校验结果通过后再解压。安装脚本会拒绝不同 PG 大版本的目标，不能将 PG 12 的 `.so` 用于 PG 16。

### 方式二：从源码构建

需要 Linux／WSL、Rust 1.85+、C 编译器、make 和目标 PostgreSQL 的 server development headers。必须使用需要保护的数据库服务所对应的 `pg_config`。

```sh
git clone --branch v0.1.x https://github.com/lihongjie0209/pg_dml_guard.git
cd pg_dml_guard
make PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config
sudo make install PG_CONFIG=/usr/lib/postgresql/16/bin/pg_config
```

### 预加载并启用

在 `postgresql.conf` 中添加插件，**保留已有的其他预加载项**，然后重启 PostgreSQL：

```conf
shared_preload_libraries = 'pg_dml_guard'
```

仅 reload 不会生效。以 SQL 超级用户在**每个需要保护的数据库**中执行：

```sql
CREATE EXTENSION pg_dml_guard;
```

库文件和扩展名为 `pg_dml_guard`，SQL 管理接口位于 `dml_guard` schema。未预加载时安装会失败；没有安装扩展的数据库不受影响。

安装会为已有本地表建立保护触发器，需要取得 DDL 锁，建议在维护窗口操作。后续新表、CTAS、临时表、分区、ATTACH／DETACH 分区及继承表由插件自动维护。

## 快速体验：验证整条语句回滚

在已启用扩展的测试数据库中，以 SQL 超级用户使用 `psql` 默认的自动提交模式执行。下面的名称需要尚未被使用；演示只创建指定的 schema 和角色。

```sql
CREATE ROLE dml_guard_demo_user NOLOGIN;
CREATE SCHEMA dml_guard_demo;
CREATE TABLE dml_guard_demo.orders (
    id integer PRIMARY KEY,
    status text NOT NULL
);
INSERT INTO dml_guard_demo.orders
SELECT id, 'pending' FROM generate_series(1, 10) AS id;
GRANT USAGE ON SCHEMA dml_guard_demo TO dml_guard_demo_user;
GRANT SELECT, UPDATE, DELETE ON dml_guard_demo.orders TO dml_guard_demo_user;

SELECT dml_guard.set_limits('dml_guard_demo_user', 3, 2);
SET ROLE dml_guard_demo_user;
```

恰好更新 3 行可以成功：

```sql
UPDATE dml_guard_demo.orders SET status = 'reviewed' WHERE id <= 3;
```

下面的语句尝试更新 4 行，会在第 4 行报错；即使把字段设为原值，这一行也会计数：

```sql
UPDATE dml_guard_demo.orders SET status = 'archived' WHERE id <= 4;
```

```text
ERROR:  pg_dml_guard: UPDATE row limit exceeded
```

没有任何行变成 `archived`，之前成功提交的语句保持有效：

```sql
SELECT status, count(*) FROM dml_guard_demo.orders GROUP BY status ORDER BY status;
```

```text
 status   | count
----------+-------
 pending  |     7
 reviewed |     3
```

删除 3 行会超过独立的 DELETE 上限 2。看到预期错误后再执行查询，行数仍为 10：

```sql
DELETE FROM dml_guard_demo.orders WHERE id <= 3;
```

```sql
SELECT count(*) FROM dml_guard_demo.orders;
RESET ROLE;
```

这些错误是有意触发的；配置为遇错停止的 SQL 客户端会在此停下。显式事务的恢复方式见下文。这里通过 `SET ROLE` 演示有效角色匹配，真实应用连接还会通过其登录身份受到保护。

## 规则管理

只有 SQL 超级用户可以设置、删除或导出规则。管理函数不会授予表权限，普通 PostgreSQL 权限检查仍然生效。配置用例中的角色需要已存在，除非示例提供了 `CREATE ROLE` 语句。

| 配置值 | 含义 |
| --- | --- |
| 正整数 | 该操作每条语句允许影响的最大行数，恰好等于上限允许执行 |
| `0` | 不允许影响任何行，但影响 0 行的语句仍可以成功 |
| `NULL` | **这一条规则**不限制该操作 |

负数以及两个额度同时为 `NULL` 均非法。删除规则应使用 `remove_limits()`。

**`set_limits()` 会替换两个额度。** 省略的参数默认为 `NULL`，不会保留原来的设置。

### 常用用例

#### 1. 限制应用登录用户

每条语句最多更新 100 行、删除 20 行：

```sql
SELECT dml_guard.set_limits('app_writer',
    max_update_rows => 100,
    max_delete_rows => 20);
```

#### 2. 对一组用户统一配置

创建组角色，将已有应用用户加入该组：

```sql
CREATE ROLE limited_writers NOLOGIN;
GRANT limited_writers TO app_writer;
SELECT dml_guard.set_limits('limited_writers', 500, 50);
```

直接和间接成员均会匹配，不受 `NOINHERIT` 或 PG 16+ 成员继承选项影响。UPDATE、DELETE 分别取匹配规则中**最小的非 NULL 上限**。如果还保留前面的用户规则，`app_writer` 的实际额度仍为更新 100 行、删除 20 行，而不是 500、50。

匹配范围包括登录身份和语句入口的有效角色。`SET ROLE` 不会移除登录用户的限制；SQL 内部的 `SECURITY DEFINER` 或触发器提权也不能放宽外层语句额度。超级用户不会仅因超级用户属性被视为所有组的成员，但其显式匹配的规则仍然生效。

#### 3. 允许有限更新，禁止删除

```sql
SELECT dml_guard.set_limits('app_writer', 100, 0);
```

如果只想在这一条规则中禁止删除，而不限制更新：

```sql
SELECT dml_guard.set_limits('app_writer', NULL, 0);
```

匹配的组规则仍可能限制 UPDATE。如果想禁止两种操作影响任何行：

```sql
SELECT dml_guard.set_limits('support_user', 0, 0);
```

这不会让账号变成完全只读，INSERT 和 DDL 权限仍需单独管理。

#### 4. 将大任务拆成小批次

使用快速体验中的演示表，每条语句最多处理 3 个待审核订单：

```sql
SET ROLE dml_guard_demo_user;
WITH batch AS (
    SELECT id FROM dml_guard_demo.orders
    WHERE status = 'pending'
    ORDER BY id LIMIT 3
)
UPDATE dml_guard_demo.orders AS orders
SET status = 'reviewed'
FROM batch
WHERE orders.id = batch.id AND orders.status = 'pending';
RESET ROLE;
```

类似地，每次最多删除 2 个已审核订单：

```sql
SET ROLE dml_guard_demo_user;
WITH batch AS (
    SELECT id FROM dml_guard_demo.orders
    WHERE status = 'reviewed'
    ORDER BY id LIMIT 2
)
DELETE FROM dml_guard_demo.orders AS orders
USING batch
WHERE orders.id = batch.id AND orders.status = 'reviewed';
RESET ROLE;
```

重复相应语句，直到影响行数为 0。使用自动提交，或在批次之间提交事务，以释放锁。触发器和级联操作也占用同一额度，因此实际批次大小可能需要小于配置的上限。

#### 5. 在事务中处理超限错误

请使用初始的 10 行演示数据；如果已经删除了演示行，先重新创建演示对象。显式事务中发生错误后，事务会进入失败状态，需要回滚。通过外部保存点可以恢复，再执行更小的语句：

```sql
SET ROLE dml_guard_demo_user;
BEGIN;
SAVEPOINT before_delete;
DELETE FROM dml_guard_demo.orders;
```

看到预期的超限错误后，执行：

```sql
ROLLBACK TO SAVEPOINT before_delete;
DELETE FROM dml_guard_demo.orders WHERE id IN (1, 2);
COMMIT;
RESET ROLE;
```

在函数或 DO 块内部捕获错误，不能让已经超限的外层语句变成成功。

#### 6. 查询、调整和删除规则

```sql
SELECT * FROM dml_guard.list_limits();
SELECT * FROM dml_guard.effective_limits();
```

`list_limits()` 显示调用者匹配的规则，超级用户可以查看全部；`effective_limits()` 返回调用者合并后的 UPDATE、DELETE 最小上限。查看应用角色的实际额度时，应以该角色执行查询。底层规则表允许读取，但普通用户不能修改。

以超级用户替换或删除用户自身的规则：

```sql
SELECT dml_guard.set_limits('app_writer', 200, 30);
SELECT dml_guard.remove_limits('app_writer');
```

删除用户自身规则不会同时删除角色组带来的限制。规则修改提交后，已有连接从下一条语句起看到变化，正在执行的语句保留开始时的快照。角色改名不会丢失规则；删除被规则引用的角色前，应先删除对应规则。

### 清理演示对象

退出失败事务后，以最初的超级用户执行：

```sql
RESET ROLE;
SELECT dml_guard.remove_limits('dml_guard_demo_user');
DROP SCHEMA dml_guard_demo CASCADE;
DROP ROLE dml_guard_demo_user;
```

## 计数和事务语义

- UPDATE、DELETE 分别累计。CTE、SQL 调用的函数、同步触发器和外键级联与外层语句共享额度。
- 计数实际完成的行操作：相同值 UPDATE 也计数，同一行多次操作分别计数；被 BEFORE 触发器跳过的行不计。
- 跨分区 UPDATE 计一次更新，不额外计一次删除。普通 INSERT 不限行数，但 UPSERT、MERGE 以及 INSERT 触发器引发的更新或删除受限。MERGE 需要 PG 15+。
- 视图操作计底层本地表的修改，不额外计一次视图行。
- DO／CALL 中独立执行的 SQL 各自计算额度。受限 DO／CALL 以原子模式执行，内部 COMMIT／ROLLBACK 被 PostgreSQL 拒绝，返回 `2D000`。
- 延迟约束触发器在提交阶段使用独立额度，该阶段的修改共同累计，不追溯叠加到已经结束的原始语句。显式 COMMIT 保存提交者身份，隐式提交使用末条语句的身份快照。
- 超限标记在外层语句／过程保持有效，内部异常处理也不能将其清除；恢复到外部保存点后可以执行新语句。
- 受限用户不能 TRUNCATE，也不能 UPDATE／DELETE 外部表；包含外部分区或外部继承子表的目标也会保守拒绝。规划前和执行前均会检查，预备语句同样适用。

插件通过 VOLATILE 的 AFTER ROW 触发器 `WHEN` 条件，在每行修改后立即计数，在第 N+1 行报错。普通 AFTER 触发器函数需要等到语句末尾，不能单独满足尽早中断的要求。BEFORE UPDATE 标记和 AFTER INSERT 检查用于识别分区迁移。保护触发器采用 `ENABLE ALWAYS`，普通用户不能删除、改名、替换或禁用，包括 `DISABLE TRIGGER USER/ALL`；`pg_dml_guard_` 触发器名称前缀为保留名称。

超级用户属于可信管理员。DDL 删除表、INSERT 行数、序列、大对象 API，以及网络／文件等外部副作用不在行数保护或事务回滚承诺内。行级保护会增加执行与 WAL 开销，应使用自己的负载评估。

## TimescaleDB 兼容性

0.1.1 增加 **TimescaleDB 2.14.2 / PostgreSQL 16.2 / Ubuntu 22.04 / glibc 2.35** 的真实回归。已有、新建 hypertable 和 chunk 均保留保护，覆盖恰好 5 行成功、6 行整条语句回滚、跨 chunk／CTE／触发器累计，以及两种 pg_stat_statements Hook 顺序。TimescaleDB 扩展自有的元数据表不计业务行数，这不是按内部 schema 整体排除 chunk。

TimescaleDB 2.14.2 即使去掉 `ONLY` 也不支持在 hypertable 上 `ALTER TABLE ... ENABLE TRIGGER`。插件通过受限的 PostgreSQL 事务性 catalog／relcache 接口维护自身触发器，并通过对象创建 Hook 保护 Timescale 内部 API 创建的新 chunk，不关闭或跳过 hypertable 保护。

PG16 包的 `BUILD.json` 内含 `verified_compatibility` 和 `elf_requirements`，记录实际加载库的 SHA256、运行时 libc、PG／Timescale 版本和测试数量。CI 确认包内 ELF 与实际加载测试的文件逐字节相同。这些测试不访问 Coal 生产服务。

## Docker

```sh
docker build --build-arg PG_MAJOR=16 --build-arg PG_VERSION=16.16 -t pg-dml-guard:16 .
docker run --rm --name guarded-pg -e POSTGRES_PASSWORD=dev-password \
    -p 127.0.0.1:55432:5432 pg-dml-guard:16
docker exec -it guarded-pg psql -U postgres
```

镜像默认预加载插件，启动后仍需在目标数据库执行 `CREATE EXTENSION pg_dml_guard;`。构建其他大版本时，同时修改两个版本参数。上面的密码用于本地演示，其他部署应使用自己的凭据。

## 备份、升级和卸载

规则按角色 OID 存储。跨集群迁移时，应按角色名导出管理 SQL：

```sh
psql -XAt -d app -c 'SELECT * FROM dml_guard.export_rules()' > guard-rules.sql
psql -X -v ON_ERROR_STOP=1 -d app -f guard-rules.sql
```

第一条在源集群以超级用户执行；第二条在目标集群先创建角色并启用扩展后执行。普通 `pg_dump` 不保存扩展规则表的内容，应单独保留这份规则导出文件。

从 0.1.0 升级时，先安装新库和所有 SQL 文件，重启 PostgreSQL，再逐个已安装数据库执行：

```sql
ALTER EXTENSION pg_dml_guard UPDATE TO '0.1.1';
```

如果原先 TimescaleDB 上安装失败且事务已回滚，就没有扩展可升级；安装新文件并重启测试服务后使用 `CREATE EXTENSION pg_dml_guard;`。升级会保留已有规则。安装包包含版本化升级脚本，不应手工覆盖数据库 SQL 对象。

卸载前先导出规则，再以超级用户执行：

```sql
DROP EXTENSION pg_dml_guard CASCADE;
```

请检查依赖清单：CASCADE 会移除自动安装的保护触发器，也可能移除自行创建的依赖对象；移除保护触发器本身不会删除对应业务表。随后从 `shared_preload_libraries` 中移除插件并重启 PostgreSQL。

## 开发和验证

默认及维护分支为 **`v0.1.x`**，版本标签使用 `0.1.N`，不加 `v` 前缀，禁止移动已发布标签。

```sh
cargo fmt --check
cargo test --locked
cargo clippy --all-targets --locked -- -D warnings
```

从官方源码构建独立的 PostgreSQL 安装，再运行真实数据库测试：

```sh
python3 -m venv /tmp/guard-venv
/tmp/guard-venv/bin/pip install 'psycopg[binary]>=3.2,<4'
scripts/build-postgres-matrix.sh 12.22 13.23 14.25 15.20 16.16
PG_GUARD_PYTHON=/tmp/guard-venv/bin/python \
    scripts/test-installed.sh /tmp/pg-dml-guard-matrix/12.22/install/bin/pg_config
```

对其余版本重复最后一步。不传参数时，构建脚本会构建 PG 12–19；CI 对每个大版本独立测试。测试脚本会安装插件，并创建、清理临时集群。以 root 运行时通过本机 `postgres` 系统用户启动数据库；非 root 需要对 PG 安装目录有写权限。对应安装需要包含 `contrib/pg_stat_statements`。

51 个集成场景覆盖回滚、N+1 行中断、角色、CTE、触发器、保存点、分区、临时表、外部表拒绝、延迟触发器、UPSERT／MERGE、预备语句、规则修改、卸载、预加载和 Hook 链。PG 12–14 跳过两个 MERGE 场景。

性能测试应使用已预加载插件的隔离 PG 实例；脚本会创建唯一名称的临时数据库和角色，并在结束后删除：

```sh
PG_GUARD_DSN='host=/tmp port=5616 user=postgres dbname=postgres' \
    /tmp/guard-venv/bin/python scripts/benchmark.py --output /tmp/benchmark.json
```

对比未安装扩展的数据库、无匹配规则、额度内操作和第 101 行拒绝四种情况，报告耗时、吞吐和 WAL。

### 自动发布

在 `v0.1.x` 更新 Cargo 版本、control 默认版本、版本化 SQL（已有安装需配套升级脚本）和 `docs/releases/0.1.N.md`，等待分支 CI 通过后推送注释标签：

```sh
git tag -a 0.1.N -m 'Release 0.1.N'
git push origin 0.1.N
```

标签版本必须与代码一致，标记的提交必须属于 `v0.1.x`。工作流在 Rust 检查和 PG 12–19 测试通过后，发布 8 个二进制包、源码包及 SHA256 校验文件。发布使用 `GITHUB_TOKEN`，无需额外个人令牌；已发布 Release 不自动覆盖，失败的草稿上传可以通过重新运行该标签工作流恢复。

## 许可证

[MIT](LICENSE)
