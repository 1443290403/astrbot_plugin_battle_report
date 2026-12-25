# 战队对战战报插件 —— 需求文档（REQUIREMENTS.md）

> 对应版本：`1.47.1`｜数据库 `SCHEMA_VERSION = 29`｜全局用户、战队角色与参赛 ID
> 代码基准：本目录（`battle-report/`）当前工作区

---

## 0. 本文档怎么用（重要）

这份文档的目标不是"描述有哪些功能"，而是**在改动时能一眼看出「要一起改的还有哪些」**。

**三条铁律：**

1. **口径是全局的，功能是局部的。** 胜率、积分、0:0 占位、玩家名解析、战队归属这些口径被十几个功能共用。改口径 = 改一批功能，不是改一个命令。
2. **同一件事在代码里有多个实现。** 例如积分公式在 Python 和两处 SQL 里各写了一遍（见 §7.3）。改一处不改其余，数据会自相矛盾。
3. **数据历史不会自动重算。** 改了判定/口径后，`matches`、`duels` 里已有数据的口径是旧的。要么加 `SCHEMA_VERSION` 迁移回填，要么写 `scripts/` 下的一次性修复脚本。

**使用流程：**

| 场景 | 动作 |
|---|---|
| 要加/改功能 | ① 在 §6 找到相关功能编号 ② 读 §5 找出它依赖的横切口径 ③ **逐行过 §7 传导矩阵** ④ 按 §9 检查清单收尾 |
| 要改统计口径 | 直接跳 §7.3「同源重复实现」清单，那里列了所有必须同步的位置 |
| 排查线上数字对不上 | 先看 §10「已知不一致」，多数是已登记的口径冲突 |
| 交接/新人上手 | §1 → §4 → §5 → §6 → §8 |

---

## 1. 系统定位与形态

面向 QQ 群聊的**战队对战战报**插件（AstrBot 插件），把线下/群内约战的排表、比分、战报统一到线上 MySQL，并提供个人与战队的统计分析。

- **运行形态**：AstrBot 插件（`Star` 子类），单文件入口 [main.py](main.py)，战报命令由 QQ 群消息触发，申请审批由 OneBot 请求与超管私聊触发
- **存储**：线上 MySQL（`aiomysql` 异步连接池，`autocommit`），插件启动时自动建库建表并执行迁移
- **渲染产出**：文本表格（[stats.py](stats.py)）+ Pillow 图片（[chart.py](chart.py)）+ CSV/JSON 文件导出 + 合并转发（QQ 富消息）
- **代码分层**（刻意做的解耦，纯逻辑层零框架依赖、可单测）：

```
main.py                    命令入口 / 权限 / 平台消息收发 / 编排
  ├── official_queue.py     QQ 官方等车、独立计时、按钮与待发提醒 ← 持久化 JSON（身份关联在 MySQL）
  ├── request_review.py     QQ 申请转发、审批与本地持久化 ← 不依赖 MySQL
  ├── help_guide.py         三类用途流程帮助 + 未完成配置的开通引导 ← 纯 Python
  ├── command_args.py       引号/空格/批量 ID 的命令参数解析        ← 纯 Python
  ├── lineup.py            排表、追加轮次、记录比分、战报文本还原  ← 纯 Python
  ├── battle_report_parser.py  战报文本解析、胜负判定、时间参数解析  ← 纯 Python
  ├── stats.py             积分/胜率/表格/帮助文案                ← 纯 Python
  ├── database.py          MySQL 建表迁移 + 全部 SQL 聚合
  └── chart.py             Pillow 绘图（趋势图 + 排行表格图）
```

**核心数据流：**

```
/排表 ──► 模板文本（发到群里，不入库 duels）
             │
             ▼  群成员在群里填比分
/第N轮 ─┐
/记录  ─┴─► 修改群聊中"最近一条战报"的文本（不入库）
             │
             ▼
/发送 ──► 按首行分流（`战队: …` = 友谊 / `A踢馆B` = 踢馆）──► 各自的解析器
             │
             ▼
        校验（含本队/对局数/胜负已定/内容未重复）──► 入库 matches + duels + player_ids
             │
             ▼
/排行 /战绩 /趋势 /我的战绩       ──► 按 home_team 跨群聚合，且 kind = 'friendly'
                                       （踢馆被排除在上述友谊口径之外）
/导出                              ──► 按 home_team 跨群取数，默认仅友谊，显式踢馆只取踢馆
/踢馆                              ──► 按 team_a/team_b 对称取数（M-02 的例外）
```

> **关键认识**：`/排表`、`/第N轮`、`/记录` 全程**不碰数据库的 duels 表**，它们只是在群聊消息里搬运文本。数据只有一道入库口：`/发送`。因此"修改战报格式"这件事会同时波及制表侧和解析侧两套代码。

---

## 2. 术语表

| 术语 | 含义 |
|---|---|
| **主体战队 / home_team** | 一个群所归属的战队。群内所有上传与统计都以此战队为视角 |
| **参赛ID / player_name** | 选手在战报里出现的原始名字，如 `红莲`。仅从已上传战报中提取 |
| **角色 / user** | 一个 QQ 对应的身份，可挂多个参赛ID（如改名前后、小号）。统计时按角色聚合 |
| **对局 / duel** | 一次 1v1 交锋：`玩家A 比分A:比分B 玩家B` |
| **比赛 / match** | 一份战报 = 一场比赛，含多轮多场对局 |
| **轮次 / round_no** | 比赛内的轮次，第一轮由 `/排表` 生成，后续由 `/第N轮` 追加 |
| **占位对局** | 比分 `0:0` 的对局，表示"还没打"，不是平局 |
| **替补 / sub** | 第一轮没出场、后续轮次才出场的选手（也可用 `(替)` 显式标记） |
| **判罚落败 / ruled** | 选手触犯规则被直接判负，用 `(规则)` 标记；判罚方比分必然更低 |
| **友谊次数** | 该选手参与过的**比赛场次**数（去重，不含只有占位对局的比赛） |
| **无双次数** | 一人击败对面全部选手、且己方队友全部阵亡的场次（每场至多一人） |
| **踢馆 / raid** | 一队去另一队的馆 1v5：踢馆方要打穿全部防守者，守馆方只要终结踢馆者一次即胜。`matches.kind = 'raid'`，与友谊赛互不干扰（§5-M13） |
| **馆主** | 守馆方的一名特殊防守者，在战报里于名字后写 `(馆主)`。作为**第 5 个**防守者出场并获胜 = SHUT DOWN（+5 分） |
| **`规则` 占位行** | 踢馆报里防守方名字恰为 `规则` 的对局行（比分 `0:0`）= 守馆方没派这个人。全占位 = 无人守馆 → 踢馆方胜、0 分、发徽章 |
| **友谊积分** | 排行里的「**友谊积分**」（v1.14.0 前叫「积分」）= 胜场 × 胜率，只算友谊赛 |
| **踢馆积分 / 总积分** | 踢馆积分独立于友谊积分；**总积分 = 友谊积分 + 踢馆积分**，排行按总积分排序，列序为 `总积分｜友谊积分｜…｜踢馆积分` |
| **守馆成功 / 守馆首轮 / 踢馆成功** | 排行末三列的**次数**（不是分数）：分别指守馆方终结踢馆者的次数、其中属于首轮的次数、踢馆方踢破成功且含馆主的次数 |

---

## 3. 角色与权限模型

### 3.1 身份与权限

| 身份 | 判定函数 | 能力 |
|---|---|---|
| **超级管理员** | `_is_super_admin()`（配置 `super_admin` 的 QQ） | 任意群战队/属性设置、战队管理员授权/撤销/查看、禁用/启用群、群列表、通告、导出群成员、QQ 好友/入群邀请审批及插件管理操作 |
| **战队管理员** | `db.is_team_admin(home_team, QQ)` | 仅对应战队的绑定/群属性设置；在本队已绑定群内兼具插件中的群管理权限 |
| **管理 / 群主** | `_is_manager()` = 超管 ∨ AstrBot 管理员 ∨ 本队战队管理员 ∨ 群主 ∨ 群管理 | 删除战报、管理ID、解绑他人ID、结算/重置；战队绑定与群属性另用严格的战队授权检查 |
| **提交者本人** | 在删除事务内匹配 `matches.submitted_by` 和 `group_id` | 按 ID 删除自己在本群提交的战报，或撤销最近一条 |
| **普通成员** | 默认 | 排表、追加轮次、记录比分、提交、查询、绑定自己的ID |

> 战队管理员权限只在本队已绑定群内生效，不修改 QQ 平台角色。超管保留任意群设置权限；QQ 群主/群管、AstrBot 全局管理员若不是超管或对应战队管理员，不能设置群战队与群属性。普通管理员重绑需同时管理原队和目标队。

### 3.2 前置校验（每个命令入口的组合）

| 校验函数 | 检查内容 | 使用者 |
|---|---|---|
| `_check_db()` | 数据库连接就绪 | `/战队列表`、`_admin_check` 的第一半 |
| `_check_enabled()` | 本群未被超管禁用 | `/第N轮`、`/记录`、**`/帮助`** |
| `_group_check()` | `_check_db()` + `_check_enabled()` | 绝大多数命令 |
| `_admin_check()` | `_check_db()` + 超管身份 | `/禁群`、`/启群`、`/查群`、`/群列表`、`/通告` |
| `_require_home()` | `_group_check()` + 群号 + **本群已绑定战队及明确群属性**，缺项返回开通流程 | 用户与身份类命令（见 §5-M02） |

**特例（改动时注意）：**

- QQ 请求监听、超管私聊审批和 `/申请列表` 不使用数据库/群绑定/群禁用前置检查，只使用平台、机器人连接及 `super_admin` 身份检查（M-15）。

- `/帮助` **只做 `_check_enabled()`** —— 群被超管禁用时不回复（v1.13.0 补上，此前完全不校验）；但**不**检查数据库就绪、**不**要求绑定战队（有意为之：它是"命令怎么不灵"的自助排查入口，被未绑定拦住会自相矛盾）
- `/导出群成员` 只检查超管身份，**不检查**数据库（它只用 QQ 接口）
- `/第N轮`、`/记录` 只用 `_check_enabled()`、不用 `_check_db()` —— 它们纯做文本搬运，**完全不碰数据库**

### 3.3 群级开关

- `group_ban` 表：超管可整群禁用插件。所有走 `_group_check`/`_check_enabled` 的命令会被拦截
- `group_chat_type` 表：群属性（友谊群/战报群/主群），决定帮助分类与**是否允许提交战报**；仅战报群可以提交（见 §5-M11）
- 配置 `submit_requires_admin`：仅在战报群中生效，开启后需 `_is_manager`。私聊始终禁止，超管也不例外。
- 超管修改战队/属性时不受群禁用限制；普通战队管理员仍受禁用限制。提交入口始终检查群禁用，不提供超管豁免。

---

## 4. 数据模型

### 4.1 表结构

| 表 | 关键字段 | 说明 |
|---|---|---|
| **matches** | `id`, `group_id`, `team_a`, `team_b`, `match_time`, `rule`, `location`, `submitted_by`, `submitted_name`, `created_at`, `winner`, `home_team`, `raw_text`, `fingerprint`, `kind`, `export_sent` | 一份战报一条。`export_sent` 为人工外发状态（0 未发送/1 已发送，历史和新报默认 0）；`raw_text` 存原始文本用于逐字回放；`fingerprint` 是内容指纹（见 §5-M12）；`kind` 为 `'friendly'`（缺省）/ `'raid'`（踢馆，见 §5-M13） |
| **duels** | `id`, `match_id`, `round_no`, `player_a`, `score_a`, `player_b`, `score_b`, `player_a_team`, `player_b_team`, `result`, `seq`, `a_sub`, `b_sub`, `ruled`, `owner` | 对局。`result` 为 ENUM('A','B','DRAW')；`seq` 是提交时的原始顺序（还原导出用）；`owner` 表示本局**防守方（右侧）**是馆主（仅踢馆报有意义，见 §5-M13）；外键 CASCADE 到 matches |
| **teams** | `group_id`, `team_name`, `player_name` | `/排表` 写入的名单（按群覆盖式）。**不参与任何统计**，仅留档 |
| **team_admins** | `home_team`, `qq_id`, `created_at` | v18 战队管理员；`PRIMARY KEY(home_team, qq_id)`；超管显式授权，不从群角色自动导入 |
| **group_home** | `group_id`, `home_team`, `created_at` | 群 → 主体战队绑定 |
| **group_ban** | `group_id`, `banned`, `created_at` | 群级功能开关 |
| **group_chat_type** | `group_id`, `chat_type` | 群属性，缺省友谊群 |
| **accounts** | `id`, `owner_id` 唯一，`created_at` | 全局用户。SnowLuma 和已验证的官机取原 QQ，其他 MC 平台保留适配器前缀。与网页密码账号分开 |
| **account_role_history** | `account_id`, `user_id`, `home_team`, `name`, `players`, `detached_at` | 解除关联时的原始角色与参赛 ID 快照，不作为权限依据 |
| **users** | `id`, `home_team`, `name`, `qq_id`, `account_id`, `created_at` | 战队角色，未认领时 account_id 为 NULL。`UNIQUE(home_team, name)` |
| **official_user_accounts** | appid、openid、user_id、qq_id、created_at | 已验证的官方身份；原用户外键，AppID 内 OpenID/QQ 各唯一 |
| **official_link_requests** | token_hash、home_team、appid、openid、user_id、owner_qq、expires_at、created_at | 10分钟一次性确认请求，只存码的哈希 |
| **official_group_accounts** | appid、openid、group_id、created_at | 已配对的官机群和数字 QQ 群，AppID 内 OpenID、QQ群号各唯一，读取时验证群仍有战队设置 |
| **player_ids** | `id`, `home_team`, `player_name`, `user_id`, `created_at` | 参赛ID池 + 绑定。`user_id` NULL = 未绑定。`UNIQUE(home_team, player_name)` |
| **settlements** | `id`, `home_team`, `month`, `player_name`, `rank_no`, `total_points`, `bonus`, `created_at` | 月度结算结果（见 §5-M14）。`month` 为 `'YYYY-MM'`；`player_name` 是**解析后的展示名**（M-03 口径，与 `get_player_ranking` 的 `player` 同源）；`UNIQUE(home_team, month, player_name)` 让重结算可以直接覆盖 |
| **cloud_battle_reports** | `cloud_id` BIGINT UNSIGNED 主键、`team_a/team_b`、`match_time/publish_date`、`winner_site/loser_site`、`publisher`、`query_team`、`source_url`、`body`、`parsed_json`、`content_hash`、`created_at/last_seen_at` | 网站 ID 全局唯一；独立归档云端原文及解析快照，重复 ID 更新，不进入本地 matches/duels 或统计 |
| **mc_profiles** | `username` 主键 | 最近成功同步的 D.P、排名、累计场次、胜负、胜率、同步月份、月场次、历史总数、待复查标志、版本和更新时间 |
| **mc_battles** | `battle_key` 主键，`(usernamea,usernameb,end_time)` 唯一键 | 双方原始账号、UTC 开始及结束时间（微秒）、胜者、双方比分和赛后 D.P，时间索引 `idx_mc_time(start_time,end_time)` |
| **mc_player_battles** | `(username,month_start,battle_key)` 主键 | 个人已同步月度范围，外键关联公开对局。按北京时间对局开始月份归档 |
| **mc_bindings_v28** | `(home_team, owner_id)` 主键 | 升级时以原子换名保存原表，仅备份 |
| **mc_bindings** | `account_id` 主键，外键指向 accounts.id | 每个全局用户一个当前 MC ID，ID 与用户标识保留大小写。不同用户可独立绑定同一 MC ID |
| **mc_bindings_v26_extra** | `(home_team, owner_id, mc_id)` 主键 | 仅迁移旧版多账号时创建，保留未选中的绑定及原始时间，不参与日常读写 |
| **schema_version** | `version` | 迁移游标，单行 |

**关系：** `accounts.id ← users.account_id`， `matches 1─N duels`；`player_ids.user_id → users.id`；`player_ids` 同时充当"参赛ID池"和"绑定关系"两张脸的单一表。

### 4.2 迁移史（`database._init_schema`，按 `current < N` 顺序执行）

| 版本 | 内容 |
|---|---|
| v2 | matches 加 `winner` |
| v3 | matches 加 `home_team` |
| v6 | `team_players` 与 `player_ids` 合并为单表；从旧表或 duels 回填 ID 池 |
| v7 | 新建 `group_ban` |
| v8 | matches 加 `raw_text`；duels 加 `seq` 并回填 |
| v9 | duels 加 `a_sub` / `b_sub` |
| v10 | 主键/外键/QQ/时间戳 `INT → BIGINT`（先删外键再改类型再重建） |
| v11 | 新建 `group_chat_type` |
| v12 | duels 加 `a_ruled` / `b_ruled` |
| v13 | 合并 `a_ruled`/`b_ruled` → 单字段 `ruled` |
| v14 | 回填替补标记（首轮未出场却在后续轮次出场者标 `a_sub`/`b_sub`） |
| v15 | matches 加 `fingerprint CHAR(64) NULL` + 唯一键 `uk_matches_fingerprint`（重复战报去重，见 §5-M12）。历史行留 `NULL`，不受约束 |
| v16 | matches 加 `kind VARCHAR(16) NOT NULL DEFAULT 'friendly'`；duels 加 `owner TINYINT NOT NULL DEFAULT 0`（踢馆，见 §5-M13）。两份 ALTER 都先探 `information_schema.COLUMNS` 再加，可重放；历史行自动落到 `'friendly'` / `0` |
| v17 | 新建 `settlements`（月度结算，见 §5-M14）。**没有 `current < 17` 分支** —— 表用 `CREATE TABLE IF NOT EXISTS` 与其它基础表并列无条件建好，语句本身幂等，不需要 `information_schema` 探测（探测只对 `ALTER` 是必需的），也没有存量数据要迁；靠末尾那句统一的「写版本行」把版本推到 17 |
| v18 | 新建 `team_admins`，`CREATE TABLE IF NOT EXISTS` 幂等创建，末尾推进版本；不修改现有战报/ID/群配置，不自动授权任何人 |
| v19 | matches 增加 `export_sent TINYINT NOT NULL DEFAULT 0`，先探测字段再 ALTER，可在中断后重放；历史数据默认未发送，不改内容指纹/战绩 |
| v20 | 新建 official_user_accounts / official_link_requests，保留 users.qq_id；CREATE TABLE IF NOT EXISTS 可重放，无角色/QQ/战绩回填；建表在 v10 BIGINT 迁移之后，兼容旧 INT 用户库外键 |
| v21 | CREATE TABLE IF NOT EXISTS cloud_battle_reports，以 cloud_id 唯一归档公开战报；无本地战报回填，旧核对 JSON 不自动迁移，重拉后入表；版本游标末尾统一推进，可重放 |
| v22 | 幂等创建 group_auto_record，记录已启用自动记分的群 |
| v23 | 幂等创建 official_group_accounts，保存官机群与 QQ 群的映射 |
| v24 | 幂等创建 mc_bindings，保留战报角色、历史对局及已有绑定。无需回填 |
| v25 | 幂等创建 mc_profiles、mc_battles、mc_player_battles，不改动 mc_bindings 或战报。旧 JSON 无完整主键，保留文件但不再读写，首次查询按账号同步本月 |
| v26 | 为 mc_battles 增加 idx_mc_time，先验证索引是否已存在，可重放，不更改对局、同步进度或绑定 |
| v27 | 检测旧主键是否包含 mc_id。每个战队、用户按 created_at 降序选最新绑定，同秒选 mc_id 二进制排序最后一项。先备份其余旧行至 mc_bindings_v26_extra，再移除已备份行并收紧主键。重放不恢复已解绑或被替换的旧 ID |
| v28 | 根据已有胜负场数重算 MC 累计场次和胜率，按已同步月份有胜者的对局重算月场次。保留原始行和上游分页总数，旧表的 athletic_draw 字段固定写 0。可重复执行，无需联网 |
| v29 | 多个实例通过同库命名锁串行升级。按已有非空角色 QQ 与 MC owner_id 去重建 accounts，回填 users.account_id。没有同队重复归属时增加唯一键 (account_id,home_team)。旧库有重复时保留原角色，继续按队加锁检查新关联。只迁移旧表，按原用户取最新 MC ID，同秒按 MC ID 二进制降序第一项。新旧表原子切换后即使版本号未写入也不会重放旧绑定。保留 v26 多账号备份。 |

> ⚠️ **写迁移的坑**（已在 v14 踩过）：MySQL 不允许 `UPDATE duels` 的子查询里直接 `SELECT FROM duels`（错误 1093）。必须把子查询包成派生表 `(…) r1` 强制物化，否则 `initialize()` 抛异常 → 全插件报"数据库未连接"。
>
> ⚠️ **迁移必须可重放**：`_init_schema` **没有外层 try/except**，且只在**所有**分支跑完后才写 `schema_version`。所以任何一条 `ALTER` 在"已经加过该列"的库上失败一次，`initialize()` 就会抛异常 → `db_ready=False` → 整个插件不可用。加列/加索引前一律先用 `information_schema.COLUMNS` / `information_schema.STATISTICS` 探测（v15 就是这么写的）。

**新增字段的标准动作：** 建表语句 + `SCHEMA_VERSION` +1 + `_init_schema` 追加 `current < N` 分支 + 历史数据回填（或 `scripts/` 脚本）+ 所有 SELECT 补列（§7.2）。

---

## 5. 全局口径（横切机制）★核心章节

以下 15 条被多个功能共用。**改动其中任何一条，都必须按 §7 矩阵检查全部使用方。**

---

### M-01 群隔离键 `group_id`

- **来源**：仅允许战报群，取 `event.get_group_id()`；私聊不能提交，`地点:` 不再用于决定落库群号。
- **落库范围**：`matches.group_id`、`teams.group_id`、`group_home`/`group_ban`/`group_chat_type` 的 `group_id`
- **真正生效的地方只有两处**：
  1. **QQ 删除校验** —— `delete_group_report()` 在事务内匹配 ID 和原提交群。本人删除同时匹配 `submitted_by`，删除他人记录须通过 `_is_manager()`
  2. **QQ 撤销** —— `delete_latest_group_report()` 在删除事务内按 `group_id + submitted_by` 锁定最近一条
- **⚠️ 统计查询完全不按 `group_id` 过滤！** 所有聚合 SQL 都是 `WHERE m.home_team = %s`，即**按战队跨群聚合**。

> 这是最容易误判的一条：群隔离**只在写入/删除**层面成立。同一个战队有 3 个群 → 排行/战绩/趋势/导出会把 3 个群的战报**合并统计**。这是设计意图（同一战队多群），但如果你以为改群隔离就是改个 `WHERE`，会把跨群聚合整个改坏。
>
> ⚠️ 这句话曾被写成"数据按群隔离"（`main.py` 模块 docstring 与旧版 README 都是这个措辞），已订正为准确说法。**新增的文档/注释不要再简写成"按群隔离"** —— 那句话只对写入路径成立。

---

### M-02 战队归属 `home_team`

**写入路径（唯一）：** 自动提交与 `/发送` 共用 `_submit_report`，要求本群已绑定战队。`matches.home_team` 取群绑定战队，该战队必须是战报对阵双方之一。

**读取路径（唯一）：** `_require_home()` —— **本群绑定，无配置兜底**。未绑定战队或未明确设置有效群属性时拒绝查询，统一返回 `help_guide.render_setup_guide` 的分步引导。使用者：`/排行`、`/战绩`、`/趋势`、`/导出`、`/踢馆`、`/我的ID`、`/查ID`、`/绑定ID`、`/解绑ID`、`/管理ID`、`/我的战绩`、`/改名`。

> **v1.13.0 起已收敛为一条路径。** 此前存在 `_get_effective_home()`（群绑定 → 配置 `home_team` 兜底），导致"未绑定的群 `/排行` 能出 KC 的数据、`/查ID` 却报未绑定"。配置项 `home_team` 已随之删除。
>
> ⚠️ 新增命令若需要战队，只能用 `_require_home()`；**不要再引入任何形式的配置兜底** —— 那会让未绑定群的数据挂到别的战队名下。

**绑定后回填：** `/绑定战队` 会调 `backfill_group_home()`，把该群 `home_team = ''` 的旧战报补上。**只补空值**，不会改已有归属。

**官机群配对（F-54）：** 已同步的 `(AppID, group_openid)` 可以读取配对 QQ 群的战队及群属性。官机群单独设置战队时，读取该官机群的设置。任一端群被禁用时拦截官机群功能。战报、排表和撤回仍以原事件的 `group_id` 隔离，呼叫全体继续使用显式的连接及目标账号配置。

**SQL 侧约定：** 几乎每条聚合 SQL 都带 `m.home_team = %s`。新增查询漏了它 → 跨战队串数据。

> ⚠️ **唯一的例外是踢馆（§5-M13）**：踢馆的战队/个人统计按 `(m.team_a = %s OR m.team_b = %s)` **对称取数**，不看 `home_team`。因为踢馆报的 `home_team` 只是提交方（通常是踢馆方），照 M-02 取数的话**守馆方永远拿不到守馆积分**。踢馆报的 `home_team` 仍然照常写入（写入路径不变），只是踢馆查询不用它。

---

### M-03 玩家名解析口径（角色聚合）

**命令输入（v1.16.0）：** 统一使用 `command_args.parse_command_args` / `single_name` / `parse_managed_ids`，
引号中的空格、逗号和关键字属于 ID；支持英文单双引号和中文弯引号。
绑定/解绑若未加引号且没有逗号，先精确匹配整段 ID，存在则视为一个名字；不存在才沿用空白分隔批量。
`/管理ID` 保留逗号分隔 ID、末尾角色名规则，双方都支持引号；单名字查询和改名保留完整名字。
这只是输入边界解析，不改写数据库 ID，不合并引号内名字的空格，不改变 SQL 的角色归并口径。
排表、记录与追加轮次也使用统一解析器；生成的战报正文写原始 ID，不把引号存入 ID。


**定义：** 显示名 = `COALESCE(users.name, 参赛ID)`。即：参赛ID 若被绑定到某角色，就用**角色名**展示并聚合该角色下**全部**参赛ID；未绑定则直接用参赛ID。

**两套实现必须一致：**

- **SQL 侧**（`get_player_ranking` 的 `sides` CTE ×2、`get_player_match_stats` ×2）：
  ```sql
  LEFT JOIN player_ids pi ON pi.home_team = <队> AND pi.player_name = <参赛ID>
  LEFT JOIN users u ON u.home_team = pi.home_team AND u.id = pi.user_id
  -- COALESCE(u.name, d.player_a)
  ```
- **Python 侧**（`resolve_role()`）：先按参赛ID命中 → 再按角色名命中 → 取该角色全部参赛ID。供 `/战绩`、`/趋势`、`/导出` 把"名字"翻译成"参赛ID集合"。

**跨队同名处理（三处，缺一不可）：**

1. `get_player_match_stats(team=...)`：只统计该玩家在指定战队一侧出场的比赛
2. `get_player_record()`：SQL 里带 `d.player_a_team = home_team`
3. `filter_report_outcome(member_team=...)`：导出时排除他在对手一侧的场次

**⚠️ 新增任何统计/查询/导出，必须复用这套解析**，否则同一个人会出现两个名字、数字对不上。

---

**QQ / OpenID 同一账号（v1.25.0）：** `/等车ID` 从已有角色/参赛 ID 定位原用户，只生成 10 分钟一次性请求；原 QQ 在 aiocqhttp 端 `/确认关联` 后才创建 official_user_accounts，不能根据公开名字直接取得权限。关联表保存原 users.id 及 qq_id 快照，保留 users.qq_id；AppID/OpenID 用 ascii_bin，机器人应用之间隔离，同一 AppID 的 WS/Webhook 可复用。身份解析官方平台先查 get_official_identity，再用原 QQ 查询当前战队用户；OneBot 直接用平台发送者 QQ，绝不写 OpenID 进 users.qq_id。

- 已验证账号的 own-ID、改名、我的战绩以及 _is_super_admin/_is_manager、绑定战队、群属性、群列表等权限统一使用 `_identity_qq`。权限仍按原 QQ 的当前配置/战队管理员表判断，已有超管/管理权限完整继承；不额外给普通用户管理权，不修改 AstrBot event.role 或 QQ 服务器权限。平台不支持的 API 不能因关联而获得。
- official_user_accounts 以 (appid,openid) 为主键，(appid,qq_id) 唯一，指向原用户并保留原 QQ。原用户 QQ 归属变化或记录删除时映射失效；改名不改变身份。允许原 QQ 在不同战队已有角色共用这一 AppID 身份，仍按目标群 home_team 取用户。
- official_link_requests 只保存确认码 SHA256；请求记录目标 users.id、原 QQ 快照与截止。确认事务加原有身份锁和行锁，检查原 QQ、当前归属、有效期与唯一关联后才写入并消费。错误 QQ 不消费、过期/重发/已消费码不能使用，已有其他关联不能覆盖。`/解除官方关联` 仅原 OneBot QQ 可撤销自己的映射及待确认请求。
- 未设置官方群战队时，find_official_link_home 仅为身份验证定位名称所指的唯一原 QQ；多个原账号同名则拒绝。这个过程不设置 group_home，不作为战绩查询的战队兜底，确认后仍由有权限账号设置群战队。
- 旧 v1.24 JSON 中的公开展示别名仅可继续读公开战绩，绝不作为认证/授权来源；已验证用户显示优先于旧别名，角色改名后用原 ID 查询，不再依赖旧展示名。

---

### M-04 占位对局 `0:0` 口径 ★最易出错

**语义：** `0:0` = **还没打**，不是平局。平局是 `1:1` 这类非零平分。

**已正确处理的地方：**

| 位置 | 处理 |
|---|---|
| `_winner_headcount` / `_winner_kof` | 跳过，不参与胜负 |
| `get_player_ranking` / `get_player_record` 的 `draw` | `result='DRAW' AND NOT(0:0)` 才算平 |
| 友谊次数 SQL | `AND NOT (d.score_a = 0 AND d.score_b = 0)` |
| `compute_match_stats`（无双） | 完全忽略该对局 |
| `_player_has_duel_result`（导出胜负过滤） | 不算胜也不算负 |
| KOF 容量 | 计入"可出战人数"，但不计"落败" |

**注意两个 total 不是同一个数：** SQL 侧的 `total` / `COUNT(*)` 含 `0:0`，而文字/图片排行表用的是 `played_total = wins + losses + draws`（不含 `0:0`）。受影响的判定有三处：

1. `min_games` 用含 `0:0` 的 `total`（`HAVING total >= %s`）
2. 排名并列判定 key = `(points, wins, total)`
3. `/战绩` 显示的"总N" = 胜 + 负 + 平 + 占位场次

> **实际上不构成问题**：带未填比分的战报会被 `/发送` 的胜负判定直接拒收（`determine_match_winner` 返回 `None`），根本进不了库。理论上唯一漏网场景是"占位行落在**胜方**、且对方已全员落败"——此时胜负可判、战报会带着 `0:0` 入库。§10-2 留了一条只读查证 SQL 可确认库里有没有这种行。
>
> **新增统计时必须显式决定：算不算 `0:0`。** 不要默认沿用旁边那行的写法 —— 旁边可能就是这两种口径之一。

**踢馆侧多一种等价写法（§5-M13）：** 无人守馆的踢馆报里，防守方名字写占位符 `规则`，比分一律 `0:0`。所以踢馆的「没打」判定是**两个条件的并集** —— 防守方是 `规则` **或** 比分 `0:0`（`stats._unplayed`）。只判其中一条都会漏。

> ⚠️ **占位行照常入库**（不是解析期丢弃）。丢掉整行会让"无人守馆"的战报里连踢馆者的名字都查不到，徽章也就发不出去。占位行走全库通用的 `0:0` 口径自动被排除在胜负与人数之外；**唯一需要额外处理的是建参赛ID**：`insert_report` 跳过 `name == RAID_PLACEHOLDER` 的两侧，否则 ID 池里会多出一个叫「规则」的假人（`player_ids.UNIQUE(home_team, player_name)` 会让它固化下来）。

---

### M-05 比分、结果与判罚 `ruled`

- `duels.result` 在**插入时**由比分比较算好落库（A / B / DRAW），后续统计全部读它，**不回读比分**
- `ruled`（单字段，v13 合并自 a_ruled/b_ruled）：本对局有判罚落败
  - **判罚方比分必然更低** → 必为败方 → `result` 自然正确，无需特殊处理
  - **双方不会被同时判罚**（保证单一字段够用）；v1.15.4 起解析阶段强制校验：带标记的一方必须比分更低，否则整份拒收
  - `_clean_player_name()` 循环剥离 `(规则)` 与 `(替)` 标记，可叠加
- **还原时补标记**：`lineup.format_duels_block()` 给败方 ID 补 `(规则)`；`format_duel_results()`（提交后核对）**不显示**替补/判罚标记，只显示干净 ID

> 若要新增"判罚类型/裁判/申诉"等字段：单字段 `ruled` 的表达力就到此为止了，需要改表 + 解析器（`_RULED_RE`）+ 还原（`format_duels_block`）+ CSV 列。

---

### M-06 替补标记 `sub`

**两个来源，会叠加：**

1. **显式标记**：ID 后 `(替)`、`（替补）` 等（`_SUB_RE`），提交时剥离，只存干净 ID
2. **隐式推断**（v14）：`round_no > 1` 且该侧**第一轮名单中没有此人** → 视为替补。即使文本没写 `(替)`

**生效范围：**

| 受影响 | 不受影响 |
|---|---|
| KOF 可出战容量（key 含 sub，替补不扩容） | 无双判定（用首轮名单 `roster`，不看 sub 标记） |
| 导出/回放（`format_duels_block` 补 `(替)`） | 排行、友谊次数、积分 |
| 提交后核对（**不显示**，见上） | 胜负判定的人头赛分支 |

**⚠️ 关键不变量：** 同一场比赛里，同一个名字可以同时以"首发"和"替补"两种身份存在（KOF 的 last 字典 key 是 `(玩家, 是否替补)`）。改动前先读 `test_kof_same_name_regular_and_sub_distinct`。

**领域规则（用户确认，勿擅改）：** 替补是**替换**首轮选手、**不扩容**总出战人数；替补可能真的没被淘汰。

---

### M-07 比赛胜负判定 `determine_match_winner`

**入口：** 规则行含「人头」→ `_winner_headcount`；否则按 KOF `_winner_kof`。

| 规则 | 判定 |
|---|---|
| 人头赛 | 获胜对局数多者胜；平局返回 None |
| 2/3【KOF】 | 某队"不可出战"人数 ≥ 该队**第一轮出场人数** → 该队负 |

**返回 `None` = 胜负未定 → `/发送` 直接拒录**（不落库，并列出未填比分的对局）。这是**有意为之**：宁少一条，不记错一条。

**下游依赖 `matches.winner` 的功能（改判定逻辑等于同时改这些）：**

1. 战队总战绩 `get_home_team_record` —— `winner` 是唯一依据
2. 战队对战记录 `get_home_team_vs_opponents`
3. 导出 胜场/负场 过滤（未指定玩家时：`winner == home_team` 为胜）
4. 无双的 `winner` 守卫（非空时仅给胜方成员记无双，保证每场至多一人）

> ⚠️ **历史数据不会重算。** 改判定逻辑后，旧 `matches.winner` 仍是旧口径，需要迁移或脚本回填。
> **无双兜底已按规则门控（v1.13.0）**：`compute_match_stats` 里"排除败方首轮名单却最后一场为胜的选手"这条兜底**只在 KOF 成立**，现在由 `is_kof(rule)` 把关，人头赛不套用。判定 `rule` 是否 KOF 的**唯一实现**是 `battle_report_parser.is_kof()` —— `determine_match_winner` 与 `compute_match_stats` 共用它，不要再各写一份 `"人头" in rule`。

**踢馆赛不走上面任何一条（v1.14.0）：** `determine_match_winner` **开头**按 `report.kind` 分流到 `determine_raid_winner` —— 踢馆**看最后一场**，与 KOF/人头赛无关（踢馆报的 `规则:` 行照样要写，但不参与判定）。分流点刻意放在唯一入口内部（M-07 不变），调用方（`/发送`、导出过滤、无双守卫）一律不需要知道有两种判定。详见 §5-M13。

---

### M-08 时间范围口径

**三种形态：** `X月` / `最近N天` / 默认本月

| 参数 | 解析函数 | 说明 |
|---|---|---|
| `七月`、`7月`、`时间=7月` | `_parse_month_filter` | **纯数字不带"月"不识别**（避免与"最近7天"的裸数字冲突） |
| `最近7天`、`7天` | `_DAYS_RE` / `_TOKEN_DAYS_RE` | 仅 `/趋势`、`/导出` |
| `csv` / `json` | `parse_export_payload` | 仅 `/导出`，**顺序无关** |

- 月份区间：`month_range(month)` → 按**当前年份**算当月 1 号 ~ 月末
- `最近N天`：`_date_from(d)` → 只有起点，**无终点**
- **优先级：月份 > 最近N天 > 默认本月**（`/趋势`、`/导出`）
- 使用者：`/排行`、`/战绩`、`/趋势`、`/导出`、`/我的战绩`

> 配置项 `default_days`（"默认统计时间范围"）曾是**死配置、代码从未读取**，已于 v1.13.0 删除。实际默认恒为"本月"。

---

### M-09 输出与渲染

**调试模式（v1.39.9）。** 布尔配置 `debug_mode` 默认关闭。开启后记录以下战报耗时及 OneBot 发送探针，并输出引用消息与原文直发的诊断 INFO。每次操作开始时读取计时开关。关闭时直接使用原发送方法，写库采用正常路径。

**战报阶段耗时（v1.39.4）。** `[战报耗时]` 使用单调时钟、每次指令的 trace 和入站平台、连接、群号、消息 ID。字段以毫秒计，批量处理的各阶段时间累计。写库计时包含连接获取、命名锁请求及事务，锁请求包含数据库往返。排表记录群草稿锁、群历史和直接发送返回。标准回复记录移交和 AstrBot `after_message_sent` 回调的时间，该回调表示框架回复阶段结束。日志只记录操作与计时元数据。

**OneBot 回执发送耗时（v1.39.5）。** `[战报耗时]` 在同一回复的事件实例上记录实际 `event.send` 的进入与返回。`pre_send_ms` 从该条回复移交框架开始计时，`platform_send_ms` 为当前发送调用的耗时。发送异常保留原传播路径，日志记录耗时和异常类型。回复结束或关闭时恢复事件原有发送方法。

**OneBot 连接耗时（v1.39.6）。** 连接可用时通过 OneBot `self_id` 或唯一活动连接观察反向 WebSocket 的 `send`。`ws_before_write_ms` 记录写入开始前的耗时，`ws_write_ms` 记录发送方法写入的耗时，`ws_after_write_ms` 从最后一次已返回的写入计到平台发送返回，包含等待 API 回包的时间。写入返回代表传输层调用已返回。`loop_lag_ms` 为本次平台发送中按 100 毫秒采样观测到的最大调度延迟。并发回执共用临时观察器，日志按任务上下文归属，最后一次观察结束后恢复连接的方法。发送参数与帧内容沿用原处理流程。

**OneBot 写入前等待（v1.39.8）。** 活跃连接上首次写入等待达到 500 毫秒时，定时观察器从发送入口记录一次协程等待链。长等待链保留发送入口及前 20 层中的模块、函数、行号，以及末尾 12 层。只读取发送任务可见的协程帧信息。

**Web 日期排序（v1.39.3）。** 本地战报及友谊明细按数据库比赛日期、战报编号升序分页。云端按比赛日期或备用发布日期、云端编号升序分页。友谊检查汇总按日期和对手升序，核对结果按表格显示的比赛日期升序分页，日期未知排在最后。

**先行包下载进度（v1.40.2）。** 后台管理员通过 `GET comparison/management/superpre` 读取本次或最近一次更新的内存状态。用实际写入字节数计算进度，总大小取官网响应，缺失时显示已下载大小。备用源从零计数，缓存发布成功后显示完成，异常或任务取消更新状态。页签可见时每两秒查询，切换页签或账户后丢弃旧响应。查询无需数据库连接，重启后从空闲状态开始。

**删除回执（v1.40.4）。** QQ 删除和撤销成功时回复战报编号及 `matches.raw_text`，保留已存文本的换行和对局空格。网页删除成功后在确认弹窗显示同一份提交原文并提供复制。旧记录缺原文时明确提示未存档。原文只有在事务提交后才返回。

| 输出形态 | 实现 | 触发条件 |
|---|---|---|
| 文本表格 | `stats.format_player_ranking` / `_format_table`（按显示宽度对齐，CJK 算 2） | `ranking_image=false` 或图片生成失败 |
| 排行图片 | `chart.make_ranking_image` | `ranking_image=true`（默认）；标准响应阶段发送，生成失败回退文本 |
| 趋势图 | `chart.make_trend_chart` | `/趋势` 恒为图片；胜率左轴自动缩放，累计场次右轴独立 |
| 合并转发 | `_send_responses`（≥2 条时封装 Node） | 提交结果、导出 |
| 文件 | `File` 组件 + `data_dir/exports/` | `/导出 csv/json`、`/导出群成员` |

**维多利亚图表样式（v1.41.4）**。排行图、战绩卡和独立趋势图共用暖纸配色及 `_draw_victorian_border`。单层细线连接四角 `assets/victorian_corner.png` 的镜像卷叶纹。角花资源缺失时绘制单线框。标题优先使用中文衬线字体，表格用浅褐细线和米色标注汇总，趋势用墨蓝实线与灰褐虚线区分累计胜率和场次。内嵌趋势沿用战绩卡纸色及外框。`test_chart.py` 校验三种图片的单线底边、花纹外侧留白及队伍数据表与排名表紧贴。

**战绩背景纹章（v1.46.4）**。个人与战队战绩、排行、MC 战绩及独立趋势图默认隐藏纹章。新装和升级时，配置项 `show_chart_crest` 缺失或为假均跳过纹章加载与绘制。只有开启「显示背景纹章」后，每张图才印一枚蓝灰色雕刻纹章。底纹由 v1.46.2 的彩色素材按原像素亮度转色，以单一蓝灰色 `#344F70` 的透明度表达深浅，暗部叠加交叉排线，细节边缘减弱排线。构图和尺寸保持不变，纹章本身不加花边。纸面保留原有卷叶角花和细线，战绩卡内嵌趋势图不重复叠印。

`chart._draw_crest` 缓存一份 `assets/duelist_crest.png` 的 RGBA 数据，按可用区域等比缩放居中。仅在纸张和表格底色上叠印。战绩、排行、MC、独立趋势的最大不透明度分别为 23%、19%、20%、17%。素材缺失或无法读取时沿用无底纹样式。图表尺寸、数据口径、文本及 CSV / JSON 导出保持不变。

默认素材随安装包提供。`scripts/build_crest_tool.py` 可另外打包离线工具。用户在本地选择完整的 PRIDE AND SOUL 卡图，工具按 1280 × 1864 的基准坐标等比裁去标题和效果栏，兼容 1312 × 1911，四周渐隐。可在蓝灰雕刻、蓝灰单色、原图彩色之间切换，每次都从原文件读取。图片不上传，可生成包含一份 `assets/duelist_crest.png` 的安装包，也可单独保存透明 PNG。

**战绩图片（v1.21.2）：** F-06/F-09 默认生成 900px 宽的单张战绩卡；单 ID/战队使用两列指标，多 ID 将综合战绩与各 ID 按相同指标行并排展示，`stats.build_record_metrics` 同时提供图与文字回退的值，复用 `_points` / `total_points`，胜率排除平局。`chart.make_record_images` 由 `asyncio.to_thread` 渲染，综合与 ID 明细在同张图内对照，下方包含同范围趋势；每组三个 ID 横向排列，更多 ID 在图内纵向续排，长名按实际字宽换行并保留空格。顶部只列前 4 个 ID 概要，完整明细仍全部保留。`make_record_images` 保持列表返回接口，但仅返回一张图片路径。

趋势沿用 `compute_cumulative` 与抽取的 `_trend_image`，共享 `_win_rate_ticks`、整数等距刻度和点位百分比；嵌入图对密集标签错位避让，独立 `/趋势` 保留原渲染尺寸。v1.21.3 起横轴两端等量留白，留白取绘图区宽度的 5% 与 24×scale 像素较大者、最多各占 1/4；多点在内缩后的范围均匀排列，单点居中。胜率、累计场次、日期共用 px 映射，内嵌图日期抽样按内缩后宽度计算。只绘制有胜负场次的日期，无友谊胜负数据时明确显示暂无趋势，不绘制虚构的 0% 线；只有踢馆/平局仍显示相应统计。

v1.36.4 起，`stats.compute_trend_points` 从查询范围内每月首个有友谊胜负记录的日期开始，按整日累计。累计达到 10 场、已纳入三个有效日期，或已到当月最后一个有效日期时，取当前日期的累计值作为首点。合并多个日期时保留首个有效日期用于起止标签。之后继续逐日显示累计值。跨月查询按各月自己的场次判断首点门槛，胜率及场次曲线从查询起始日期连续累计。独立趋势、战绩卡和文字回退共用该数据，有胜负记录的日期才计入有效日数，胜率分母为胜场与负场之和。

无名字的 `/战绩` 使用 `get_home_team_record` + `get_team_trend(home,home)` 的友谊整场口径。未绑定角色的指定玩家用 `get_player_record` + `get_player_trend(..., side_team=home)`；角色/我的战绩用 ID 集合聚合及 `get_players_trend`。统计与趋势传入完全相同的 home_team/date_from/date_to，保留跨群、同名队伍隔离与月份解析。`get_players_aggregate` 复用已经计算的集合踢馆结果，补回 raid_success/hold/first_round，不能把各 ID 的踢馆积分或次数直接相加。

趋势查询失败保留战绩卡并显示「趋势暂时不可用」；图片生成失败逐行回退同份数据与日期胜率，统计查询失败维持原错误。PNG 使用 UUID 独立路径，完整单图生成后 yield 一条 Image 标准回复；不直接 event.send、不 stop_event、不新增模型调用或图片上传重试，数据库 schema 与配置不变。

**零场次 ID 展示过滤（v1.21.1）：** `get_players_aggregate` 在原有逐 ID 查询中收集 total>0 的 `active_players`，沿用友谊总场次口径，非零平局计入，0:0 占位不计。只影响角色/我的战绩图片中的 ID 列表和明细以及文字回退；全部为零时隐藏 ID 列表但仍保留汇总卡。只有一个活跃 ID 时不重复生成明细列。仅有踢馆、友谊总场次为零的 ID 也不列入此展示列表，但原集合的踢馆汇总仍保留。

`players` 始终保留完整绑定集用于汇总和趋势；`visible_players` 单独传入展示，不能把筛选当成解绑或改变统计范围。筛选复用 get_player_record 已有结果，不增加 SQL 查询；v1.21.2 角色查询与我的战绩共用 `_record_id_details`，多个活跃 ID 均提供并排明细。

**排行标准发送（v1.20.4）：** 图片生成成功后，通过 `yield event.chain_result([Plain, Image])` 交给 AstrBot 标准回复阶段；点评同样 yield 普通文本。排行不能调用 stop_event 或直接 event.send 来接管响应阶段，以保留第三方回复装饰、TTS 与持久化的框架接入流程。v1.20.3 的 `_send_ranking_image` 与上传失败文字替代已撤回；仅图片生成失败沿用文字回退，上传异常由平台/响应阶段记录，不能伪装为成功。此修改恢复框架路径，不代表已验证所有第三方插件兼容或普通聊天已恢复。

`EAI_AGAIN htdata3.qq.com` 是 SnowLuma 所在部署环境的 DNS 解析失败；图片能否上传需在该环境验证。普通聊天/LLM 无响应需结合新的请求日志判断，不能仅从图片上传异常推定原因；插件不修改宿主/容器 DNS、不管理其他插件会话状态。

**趋势图纵轴（v1.17.6）：** `_win_rate_ticks` 按全部累计胜率的最小/最大值选取窗口，跨度取 `max(10, 数据跨度 × 1.2)` 并限制在 100 内，窗口在 0%～100% 内平移后按整齐刻度向外取整。最终上界取 `min(100, (floor(最高胜率 / 5) + 1) × 5)`，按 5 个百分点一档取整且最多高于最高值 5 个百分点，全部刻度均为整数；步长按范围从 5/10/20 中选择，并保证整除上界，所有刻度均为等间隔整数，不额外插入间距不同的顶部刻度。通常向下补足至少 10 个百分点跨度，接近 0% 时优先上界限制，最小跨度为 5；0%/100%、单点/恒定数据均可显示。每个蓝色点位上方标注实际胜率，使用 `:g` 去掉多余小数（如 60%、59.4%），加白色描边以便与虚线交叉时阅读。网格、左轴标签和蓝线共用同一映射，图底部标注实际范围，图例不遮曲线；累计场次虚线继续按独立右轴 0～最大场次绘制。只调整绘图，不修改累计胜率公式、查询或存储。

**★ 文本表格与图片表格必须同源：** 两者共用 `stats.build_ranking_cells()`（表头 + 单元格值 + 并列名次规则全在这）。**新增排行列只能改这一个函数**，改 `format_player_ranking` 或 `make_ranking_image` 单独加列会导致两种输出不一致。

**列对齐只有一份（v1.13.0 收敛，v1.15.0 改为函数）：** `stats.rank_aligns(ncols) -> ["center"] * ncols`。v1.13.0 时它是个常量 `RANK_ALIGNS = ["right", "left"] + ["right"] * (len(_RANK_HEADERS) - 2)`；v1.15.0 改成**按列数生成的函数**，因为「仅已结算月份显示奖金列」让列数在 **14/15** 之间浮动，定长常量跟不动。语义也一并从「队员左对齐 + 其余右对齐」改为**全部居中**。`main.py` 的 `ranking()`、`format_player_ranking` 都引用它；测试里也不再手写字面量（`_aligns(cells)` 辅助）。加列时它自动跟随 —— 但**数据行是手写的定长列表，必须手动同步**（`build_ranking_cells` 的 docstring 里有提醒）。

---

### M-10 平台消息收发（QQ 适配器口径）

**指令大小写（v1.41.5）。** 英文字母在指令名和固定选项中忽略大小写。`我的ID`、`查ID`、`绑定ID`、`解绑ID`、`管理ID` 在 AstrBot 注册时覆盖四种 ID 写法和带斜杠形式。`auto` 及 `on/off`、官机 `等车ID`、完整车次编号和导出格式 `csv/json` 也可混输。按完整指令词匹配，沿用平台唤醒条件和标准权限键。用原消息提取参数，保留参赛 ID、角色名、引号内空格、战报正文和链接。平台连接 ID、QQ 和 OpenID 仍按原规则校验。

**战报提交失败回执（v1.40.6）。** 自动提交与 `/发送` 共享失败回执格式。逐份业务失败返回原因、可选详情和提示，由 `_ReportSubmissionFailure.receipt` 从对应批次原文生成回执。SnowLuma 多份回执按最多 100 个节点转发。

v1.40.12 移除格式错误回执中的通用战报示例。回执包含具体解析错误、引用提交时可用的重试提示和已取得的战报原文。

**动态处理器身份（v1.29.5）：** AstrBot StarManager在构造插件后用partial(raw_handler, instance)绑定回调，initialize又将round_cmd的显示名改为/第N轮。partial没有__name__，不得因此把动态处理器当未知入口移出activated_handlers。platform_policy.handler_command优先读取handler_full_name中精确匹配handler_module_path前缀的原函数名；缺完整元数据时解包partial及__wrapped__，用seen防循环，再兜底原handler_name。不能通过显示名或消息文本放行任意处理器，原平台配置仍是授权来源。构造期过滤与运行期路由共用同一身份解析；重载时过滤器指向新实例。注册/显示名/包装的变化不影响指令权限键第N轮。

**第N轮自定义唤醒（v1.29.1）：** RoundCommandFilter 严格匹配动态指令，框架 custom-filter 通过只保证 is_wake，不保证 is_at_or_wake_command。round_cmd 不得把后者当作已匹配指令的额外门槛，也不改写全局唤醒标志。保留首位平台权限过滤、私聊拒绝、群禁用和数据库检查、群历史读取、中文/数字解析、存活池与双空格直发流程；普通聊天不匹配，不新增 LLM 或 SQL 写入。

**外部战报只读核对（v1.28.0）：** 后台Pages页面 `pages/report-comparison` 与 `ComparisonWebUI` 使用AstrBot官方bridge/`astrbot.api.web`和后台登录授权，不自开端口，不接受QQ侧用户权限代替后台登录。后台管理员显式选择本地home_team（跨群）和网站groupname；这不是群命令的战队解析兜底，不改_require_home或原群/角色检查。默认上个月按北京时间计算。网站starttime/endtime是发布时间，本地范围是比赛日期，分别校验；单次至多93天。只比较friendly，保留排除的踢馆数量。

`report_site`固定HTTPS域名和查询路径，禁止用户信息、异站/非HTTPS跳转及选手/发布者过滤；全部分页成功、页码/总页数/记录数/唯一网站ID通过后才读取本地快照并比较。限时/重试/数据量边界防止无限抓取；失败不把部分网页数据当完整范围。任务原子保存，单实例一次一任务，最多保留20次；取消/重启不自动重跑，卸载先取消任务再关数据库，清理仅当前实例注册的API。

v1.40.5 起，网页核对使用异步 HTTP 串行抓取，前一次请求完成、失败或取消后，下一次至少等待 5 秒。翻页、重试、站内跳转及同一实例内连续任务共用单调时钟限速。任务基础时限 300 秒，首个有效分页确定总页数后加上每页两次请求的等待预算。分页上限为 200 页。查看历史与浏览已有归档从本地读取。

`Database.get_comparison_reports`复用get_reports_for_export只读SELECT，include_team_sides仅用于核对快照，不改变普通导出字段；按每条duel实际战队侧对齐，并重建本地正文。比较键是比赛日期、双方战队、地点、规则及完整有比分对局序列，保留轮内顺序/ID内部空格/替补/判罚，忽略0:0未打占位。左右战队互换可对齐。此键只用于核对，**不得改已有report_fingerprint及历史提交去重**。网站/本地重复按同规范内容分组；同日同队同地点而内容不同只是候选，不自动删除/合并，也不将网站独有或未检出作为真实性证明。网站无法解析/日期越界/其他队名分列，不混进匹配。

网站HTML及用户原文只按文本渲染，分页展示、历史与下载均要求后台登录；不暴露本地提交QQ或数据库凭据。旧CLI入口继续可用，共用解析/比较模块，HTML缓存按查询指纹隔离，不复用其他队伍/日期的网页。

**云端归档与批量 QQ 发送（v1.29.0，覆盖上述 v1.28 仅 SELECT 范围）：** 全部分页校验通过后，事务 UPSERT 独立 `cloud_battle_reports`（schema v21）。正整数网站 ID 主键，原文/解析快照/日期/来源/首次及最近抓取时间持久化，同 ID 更新不重复插入；整批失败回滚，不发布残缺差异，不改 matches/duels/统计/指纹。归档不随最近20次任务淘汰，网站未再检出的旧记录不自动删除。旧 JSON 历史未归档的云端记录须重新拉取。

WebUI 三 Tab：本地上传（首位、默认打开）、核对（第二位）、云端归档（第三位）。战报视图外层grid的左右轨道宽度改为0，轨道自身在容器外偏移，body整体预留外侧操作空间；搜索栏、选择篮与战报视图使用同一个内容宽度，不得只缩窄战报。箭头在外侧轨道sticky，不固定浏览器边缘。library-records的同排卡片stretch/height100%等高，pre全文不截断；html始终overflow-y:scroll并保留scrollbar-gutter:stable，空结果/加载不能因纵向滚动条显隐横向跳动。v1.29.7加载本地/云端列表时先将旧卡片inert/aria-busy并保留其高度，不先清空或隐藏底部分页；禁用新旧翻页，响应到达后原子替换。只由最新librarySequence解除忙状态；失败清旧结果并显式报错，避免旧筛选内容误认成新结果。report-layout和library-view至少保留一个视口高度，使短列表/空结果时sticky轨道也有足够空间；右轨道固定两列，隐藏页码也不移动下一页箭头的X位置。禁止通过恢复全页旧高度造成永久长空白。箭头按当前Tab代理原底部分页，右箭头左侧为原生纵向滚动页码栏；最多同时显示10行（低屏按可用高度缩短），overscroll-behavior隔离正文滚动。pagingState共用当前响应total/limit/offset，点击页码按原查询范围重载对应页，当前页aria-current高亮，保留跨页勾选；只调整页码栏自身scrollTop确保当前页可见，不调用全页scrollIntoView。加载禁用页码与方向，空结果隐藏页码、首末方向禁用；切Tab/类别/范围同步更新，comparisonLoading按最新sequence释放，旧响应不得提前解锁。手机grid缩窄轨道，控件在正文外，不靠覆盖正文腾位置。本地/云端列表以全文卡片呈现，核对两侧也直接显示完整正文，仍保留单独原文对照弹窗。列表与弹窗共用复制函数，复制原始body，不拼入页面元信息、不压缩空白、不解析HTML；优先在点击回调同步创建只读textarea并execCommand(copy)，放入当前打开dialog或body以兼容焦点限制和opaque sandbox/HTTP。清理临时字段、恢复焦点及选择；失败后尝试Clipboard API，全部失败显示明确失败，不能显示假成功。复制不修改iframe权限、后台数据或原文。本地按 home_team/比赛月份分页，可选全部/友谊/踢馆；比较仍只含友谊。跨页勾选用 source+ID 去重，本地还校验 home_team，服务端按 ID 重读原文，忽略客户端正文。后台登录用户可选择 OneBot 连接和发送 QQ、自定义1至20个 QQ 或目标战队管理员中的指定子集。准备阶段只读取机器人登录信息，冻结最多200份/8MiB原文和收件人并预览，显式确认后每50节点分包调用 send_private_forward_msg；节点 content 是 typed text，保持双空格和字面 CQ 文本。只支持 aiocqhttp，不将官方 OpenID 当 QQ。管理员列表及机器人账号在确认时复核。

每收件人/分包保存回执，只有 message_id 确认才标记成功；网络/超时/缺回执为 unknown，不自动重试。手动重试仅 failed/cancelled，跳过成功和 unknown；重启/卸载不自动重放，进行中标记未知、尚未发送标记中断。每次请求25秒，整批15分钟，预览30分钟有效、重试24小时内。最近20批快照原子存 data_dir/report_dispatches（活动批保留），按后台用户名隔离历史和操作；关闭先停发送和核对任务、再关DB，失败仍移除本实例路由。发送回执独立于 matches.export_sent，不自动改变人工外发标记。



**WebUI胜负筛选（v1.29.6）：** report-outcome为全部/胜场/负场，参照当前查询战队；切换后页码归零，选择篮保留。本地SQL按home_team/比赛日期/kind及winner筛选后再COUNT和分页比赛ID，未知胜方、胜方不在双方及本队未参赛不算负场。云端按网站winner_site/loser_site与site_team筛选，排除空标注和胜负同队，不重新推算或改写站点胜负；全量归档不变。Database两种分页方法新增可选outcome关键字，默认all兼容旧调用，不改schema21。后台入口校验参数，拒绝其他值。

核对结果GET在原分类记录上按胜负过滤后再分页，不重抓网站、不重算完整分类统计；任一侧记录命中就保留整组对照。网站侧用winner/loser（新JSON增加loser），旧历史无loser时按已解析双方与展示胜方判断，无法判断则只在全部显示；本地侧按原核对展示胜方。上方统计及JSON下载仍保留完整任务范围，UI标明列表筛选状态。不得因筛选拆散不一致的双方原文，也不得写入本地比赛、指纹或人工发送标记。

**冷却剩余时间消息（v1.36.2，覆盖旧code2反馈）：** QQ互动回应只提供固定code，无自定义弹窗文案。冷却点击改为code0确认接收，沿OneBotCallAll.execute持久事件去重后取得冷却提示；不调用全体发送回调。抽出verify_target供真正呼叫和冷却文字发送共同使用，保留指定账号登录核验、映射/连接/权限/DB/源和目标禁群复核。冷却分支在核验后重取remaining并共用onebot_call_all.cooldown_message格式，typed text仅发送“呼叫全体冷却中，还需X分YY秒喵。”，不含at/reply，不改变until。点击时记录was_cooling并以status_only传给同一房间锁内的execute；即使ACK或核验期间到期，也只回冷却已结束、可再次点击，不自动调用全体；真正全体发送失败沿原失败提示，不重新核验/重试全体。提示发送异常仅日志，不自动重发，原成功消息回执才开始冷却的规则不变。新面板隐藏、旧面板回调、手动命令共享同份状态，无配置/SQL/JSON迁移。

**呼叫全体的请求人和时间（v1.45.5）**

- @全体邀请正文末尾另起一行显示 `群昵称 YYYY-MM-DD HH:mm:ss`，昵称与时间之间用一个空格分隔，省略字段标签。按钮使用 QQ 互动事件的 `timestamp`，兼容秒、毫秒和 ISO 8601。缺失或异常时取回应互动前记录的接收时刻。手动指令使用请求时刻，时间均为北京时间并精确到秒。开放时段和冷却沿用本地时钟。
- 仅在通过去重、时段、冷却和目标账号检查后查昵称，整个查询限时 2 秒。用当前 AppID 和 `group_member_openid` 查已验证身份，未关联时可通过官机增强的 `resolve_qq` 获取已确认的 QQ。使用映射的 SnowLuma 连接、机器人 QQ 和群号调用 `get_group_member_info`，优先群名片，其次 QQ 昵称。无对应 QQ 时可查询官方单个群成员，兼容官机增强新旧接口。不遍历群成员，不写入绑定。
- 昵称获取失败时，尝试互动事件和同连接、同应用、同群当前在队的原昵称。仍缺失时显示“未获取到群昵称”，不以角色名、QQ 或 OpenID 代替。昵称按单行文本处理，官方 Markdown 转义。发送前复核映射、应用、权限、禁群和开放时段。失败或冷却提示不附带请求人，不另发消息。

**呼叫全体开放时段（v1.37.2）**。`call_all_closed_message` 按固定 UTC+8 判断起点包含、终点排除的每日整点区间，默认 08:00–24:00。`24` 为次日 00:00，结束早于开始时跨午夜，起止相同或非法配置回到默认。映射按钮、SnowLuma 指令与官方指令都检查请求时刻和发送前时刻，核验或等待期间跨越边界时只提示时段。映射按钮沿用 code 0 接收确认、目标账号复核和纯文本提示，拒绝时不进入发送回执后的冷却。新面板在非开放时段或冷却中隐藏呼叫按钮。队列通知和已有冷却时间继续按原逻辑运行。

**互动回应格式兼容（v1.36.1）：** 用户现场已收到SDK互动事件、通过映射与前置权限，但acknowledge以“QQ互动回应未确认”阻断，未调用OneBot且未进入冷却。按实际qq-botpy1.2.1 _handle_response复现：HTTP成功码200/202/204中，非精确application/json的Content-Type会走text，204无正文为''，application/json; charset=utf-8会返回JSON字符串；旧版只允许None/字典而误判。新增validate_ack_response：None/空白字符串成功，非空字符串解析为JSON对象，字典的code/err_code/retcode只允许整数0或文本0；失败状态、非零/无效码、无效文本/非对象仍拒绝。SDK抛出的HTTP错误/网络异常/超时不转换为成功；原3秒ACK限时、一次回应、幂等、权限/群/账号复核与成功消息ID才计冷却不变。ACK成功只新增不含响应原文的INFO日志，不据此宣称全体已送达。旧群映射与状态无需迁移。

**无@回调按钮（v1.36.0，覆盖v1.35.0按钮行为）：** 呼叫按钮action.type=1，data为固定命名空间battle_report:queue:call_all:v1，不带enter/reply，不生成用户消息或假指令，其他六个按钮仍type=2。新配置official_queue_call_all_routes为template_list：enabled/name、official_platform_id、official_group_openid、onebot_platform_id、onebot_self_id、onebot_group_id。以原官方连接+group_openid精确唯一匹配，目标必须为OneBot及指定数字机器人QQ/QQ群号；缺失、重复、禁用或无效映射拒绝，不能从点击数据指定目标。默认空映射，需要用户在同群两端/sid取得连接及群ID后配置，不推测两种群标识的关系。

QueueCallbackHooks只挂接现有可信qq-botpy客户端的on_interaction_create，无新增HTTP入口或全局SDK修改；WebSocket保持原鉴权，Webhook保留核心验签。initialize、on_platform_loaded、on_astrbot_loaded及定时循环同步实例；on_platform_loaded在SDK登录任务运行前加入INTERACTION=1<<26订阅，热安装已登录客户端需重启，Webhook需开放平台订阅互动事件。只截获本插件button_data，其他回调交原处理器；重复同步不叠加，卸载恢复原处理器并取消/等待在途任务后再关DB。原core按会话权限过滤/聊天/其他插件不变。

业务验证type11、group场景、d.id、group_openid、group_member_openid与可选AppID匹配原连接；不可用网关event_id或带INTERACTION_CREATE前缀的ID替代互动ID。按AppID+互动ID在回应前去重，调用原SDK on_interaction_result（PUT /interactions/{id}），3秒限时、只回应一次，失败不发送。无效配置回应1、无权限4；v1.36.2起已有冷却也回应0并通过SnowLuma普通消息反馈剩余时间；0仅确认收到点击，不代表业务通知成功。官方至少开放一项等车入口、目标OneBot需允许呼叫全体，保留等车总开关、DB、源和目标禁群检查；get_login_info核验指定账号，发送前再次核验映射/连接/权限/群状态，变化即取消。无管理员点击要求，与原公开呼叫入口一致。

回调使用与手动命令相同OneBotCallAll实例/文件/作用域，事件键qqinteraction:AppID:互动ID，成功回执后30分钟冷却，失败/超时/取消/缺回执不占冷却，不自动补发。后续官方面板按显式映射读取OneBot冷却并移除call_all按钮，保留原键盘对象与其他按钮，不多发面板；到期后下次刷新恢复。旧历史消息无法改按钮类型，需重新/友谊等车；v1.36.2起旧回调在冷却中发送剩余时间普通群消息。SnowLuma仍只发送邀请，官方原车次/计时/存档/广播与SQL schema21不变。

**平台默认权限与SnowLuma呼叫全体（v1.35.0，覆盖旧版默认范围）：** 新增固定object配置platform_command_defaults，qq_official（WS/Webhook共用）、aiocqhttp、other各有mode与allowed_commands，实际默认勾选直接呈现，schema默认由AstrBot自动补齐，不创建虚假的连接ID规则。连接专属platform_command_profiles仍首个精确匹配优先，完整替代而非合并默认项；升级不覆写已有规则。缺字段兼容内置默认，显式非法模式/字段拒绝；运行时实时读取，构造期前置过滤与路由、动态轮次、AI工具继续同权限。默认官方只等车且排除呼叫全体；OneBot保留原范围并新增呼叫全体；其他平台保留通用范围。呼叫全体仅OneBot/官方可用，其他队列操作仍仅官方；原OneBot专属能力限制不变。

SnowLuma呼叫全体沿高优先级自定义路由精确匹配裸指令或/指令，无需is_at_or_wake_command；保留平台权限、私聊、DB、禁群、等车总开关检查，以原event.bot/self_id/group_id调用send_group_msg，typed at.qq=all加文本。只接受有效非零message_id及成功状态；按平台连接ID+机器人QQ+群号锁隔离，独立JSONv1文件onebot_call_all.json，发送前原子保存最近200条事件ID、失败则不发送；成功回执后计1800秒并保存，磁盘失败保留进程内冷却。失败/超时/取消/无回执不占冷却，无后台重试，同消息不重放，新消息允许手动重试。不能把OpenID当QQ群号或猜测两端群映射，SnowLuma只发邀请，原官方队列及通知存档不变。v1.36.0起官方面板按显式映射隐藏SnowLuma冷却中的呼叫按钮；手动重新开放的官方入口保留完整面板及原冷却隐藏规则。旧专属配置若两端均开放，需用户取消一侧以免重复。SnowLuma仍受账号权限及QQ额度限制。

QQ官方文档type=2按钮强制插入@bot data，reply控制引用，无不@参数。v1.35.0仅取消引用仍会自动@，v1.36.0按用户授权改为type1回调；官方默认静默，OneBot读取顶层Plain命令并处理，不改原消息链或全局唤醒标志。不得伪造skip_at_bot字段或把取消引用描述成取消@。

**平台指令配置（v1.27.0）：** platform_command_profiles 为命名 template_list，每项包含 platform_ids 精确连接ID列表、mode（仅开放勾选指令/全部开放/全部屏蔽）及 allowed_commands 多选。首个匹配项生效，空目标不匹配，未匹配连接使用v1.35.0平台默认权限；同协议不同实例独立。只按连接ID匹配，不按平台类型、QQ号或群号解析。COMMANDS/HANDLER_COMMANDS/COMMAND_ALIASES 是配置与执行共同目录，别名统一规范；第N轮通过稳定函数名映射，不依赖显示名。

构造时只对本模块 AdapterMessageEvent 处理器，在原过滤器之前插入 PlatformCommandPermissionFilter；通过 get_handlers_by_module_name 包含暂时禁用的处理器，重装时先移除旧标记过滤器。允许回调绑定当前实例并实时读取配置，拒绝先于参数解析，不调用DB或网络，不重排/修改其他插件。分流器自身不受单指令过滤，继续禁止默认LLM并防御性过滤本插件不允许的处理器；官方端已允许业务处理器不得再被固定白名单剔除。队列命令入口另外按归一动作校验；lineup_tool 共用排表权限，不能绕过。

OneBot 的两条先行包指令由处理器校验配置权限，未开放时回复提示。升级时仅为与旧版原始列表完全相同的 OneBot 默认勾选补上两条指令，以数据目录标记记录一次性升级。

`/下载先行包` 在核对或传输前先发处理回执。同群并发请求提示等待，核对和上传期间保留所选缓存。当前补丁有已发或待确认记录时，查询群文件根目录及子文件夹，以文件名和大小核对。只有成功核对且文件缺失才重新上传，查询失败或超时提示重试并保留原记录。

等车除呼叫全体外仅官方；原QQ确认/解除、申请监听及列表/刷新、群成员导出保留OneBot能力限制，不被全部开放覆盖。开放不替代原有身份关联、超管/战队管理员、DB、群禁用、战队绑定或群属性要求。不迁移DB/队列，不删除或重计已有队列，不改普通聊天和其他插件权限。

**QQ 群命令隔离（v1.26.6）：** 两个 QQ 接入的官方端范围保留；aiocqhttp 群消息以原始顶层 Plain 拼接的文字判断命令意图，兼容 wake_prefix 剥掉斜杠，不读取 Reply 内被引用的指令，不改原文/消息链。以 `/` 开头均视为命令；裸形式通过全局注册表 AdapterMessageEvent/only_activated=False 的 CommandFilter/CommandGroupFilter.get_complete_command_names 识别名称、别名和父组，规范空白后按完整词边界匹配。动态重载后即时读取，不调用第三方 filter、不校验参数/权限、不污染 parsed_params。未知裸自定义指令无法可靠识别，需加 `/`。

除呼叫全体之外的等车消息继续静默 stop；其他 OneBot 群命令只 should_call_llm(True) 禁止默认 LLM，立即交回标准插件分发，不 stop_event、不清结果、不查本插件DB或队列。未处理命令不会进入默认 Agent 或被追加至默认活跃对话；插件主动 ProviderRequest/模型调用仍由插件控制。普通聊天、私聊和其他平台不新增限制，不要求 chat 前缀。需要本插件在两个配置中均启用；不改数据库、身份权限或队列存档。

**人工外发标记（v1.20.2）：** 管理员提供单个本队截止战报 ID，将本队 ID≤截止 ID 的所有战报标记已发送/未发送，不限类型、月份和数量；状态按战队持久化，默认友谊导出按状态隔离成包。导出与入库不能自动标记，不修改战报正文或指纹；详见 F-08/F-36/F-37。

**可复制战报直发（v1.19.3）：** `/排表`、`/记录`、`/第N轮` 成功时统一调用 `_send_report_text`。先由 `lineup.normalize_duel_spacing` 仅规范轮次内对局行的左右分隔为两个 ASCII 空格，保留 ID 内空格、标记、比分原写法、头部与换行；再 stop_event 并 await event.send(plain_result(text))，不 yield 战报到回复装饰/分段/转图阶段。成功后记录不含正文的 INFO，部分失败提示也通过 event.send 直接在战报后发送。原权限/禁群/参数校验在直发之前保留；发送失败不通过普通回复重试，避免不确定结果下重复发送。此处不改 OneBot 适配器或战报解析/入库口径，其他命令仍用原发送流程。现场证据为生成器及部署文件均保留双空格，但 Prepare to send 日志已变单空格；具体修改正文的处理器尚未确认，新路径需 QQ 端验证。

**LLM 排表工具（v1.23.0）：** `@filter.llm_tool(name="battle_report_lineup")` 接收唯一的 `lineup_text:string` 参数，当前 event 由框架注入，不开放群号、日期、权限或 SQL 参数。工具与 `lineup_cmd` 共用 `_prepare_lineup`，沿用 `_group_check`、仅群聊、`parse_lineup`、`replace_teams`、默认规则与随机种子；不要求绑定战队或明确属性，不调用提交入口。错误返回文本供模型追问；成功通过 `_send_report_text` 直发原文、清空待处理结果并返回 None，按 AstrBot v4.27.3 本地工具执行器约定结束循环，防止模型重写、重复发送遗留消息。文档描述要求只使用用户给出的队名和名单，缺项先问、不编造；不修改会话人格或另发模型请求。

**注册边界（v1.25.1）：** 单独的 `filter.custom_filter` 参数传过滤器类（如 `OfficialQueueFilter`），v4.27.3 内部会调用 `custom_filter(raise_error)`；不能提前实例化。RequestReviewFilter/OfficialQueueFilter/RoundCommandFilter 均按此契约注册，审批保留 priority=100。测试桩也必须实例化、校验类型和 raise_error，不能让装饰器无操作返回而跳过导入错误；安装包元数据检查与 Python 插件模块导入检查分别执行。组合过滤器实例遵循上游另行处理的 API，不在这次修改范围。

**官方端功能范围（v1.27.0 可配置）：** 未配置规则时官方机器人仅开放友谊等车、加入/离队/发车/新车、等车ID和对应新旧帮助入口；本插件的泛用帮助及其他业务/管理指令默认静默，可按平台配置开放，普通聊天不触发 AstrBot 默认 LLM；第三方插件自行匹配的处理器继续交由框架执行，不按音乐命令名硬编码，不阻止它们主动请求 LLM。lineup_tool 共用平台排表权限，未开放时提前停止并返回 None。保留已有身份表、原账号授权和队列存档，ID 管理及其他功能在 SnowLuma 继续使用；原生 OneBot 的非等车指令与 LLM 工具不受这个平台限制。

**友谊等车命名（v1.25.4）：** 对外主入口 `/友谊等车`，帮助 `/友谊等车帮助`、`/帮助 友谊等车`；原 `/等车`、`/蹲车`、`/等车帮助` 及旧帮助主题兼容。parse_command 将新入口归一到已有内部动作，不改存档文件、作用域、车 token 或配置键；原队列和旧按钮继续生效。面板标题、帮助按钮、引导统一新名称，加入/离队/发车/等车ID 命令名保留；OneBot 对新旧入口同样静默终止。当月胜率原“未绑定战队”状态文案改为“未绑定角色”，只改展示，不改变本群战队校验或身份关联逻辑。

**QQ 官方等车（v1.24.0）：** `OfficialQueueFilter` v1.25.5 起接收官方 WS/Webhook 全部消息，priority=10000；处理器先解析等车白名单；非等车官方消息先 should_call_llm(True) 禁止默认聊天，再原地过滤 activated_handlers 中本插件不允许的处理器，保留当前分流入口以免迭代下标移动而跳过第三方处理器。其他插件的顺序、参数和会话等待继续由 AstrBot 管理，不直接调用它们；没有其他处理器时才 stop_event + clear_result。此路径先于本插件配置/DB/群禁用检查，数据库故障或等车关闭也不拦其他插件。aiocqhttp 等车分支（含新旧帮助主题）仍 stop_event + clear_result 静默终止；v1.26.6 另接管其他群命令的默认 LLM 隔离，插件分发保留。等车分支不发送提示、不查 DB、不读写队列，防止继续触发普通聊天；OneBot 普通闲聊和其他平台不接管。实际队列操作仅官方平台允许，拒绝私聊/频道、群禁用和 DB 未就绪；定时发送另验原连接的平台类型和 AppID，不能通过 OneBot 发送。`WaitingQueues` 仅持久化队列及展示关联，不写比赛/统计/权限表。作用域为平台实例 ID + bot AppID + group_openid，成员取官方 member_openid；SDK `post_group_message` 直接发送 Markdown + 动态键盘，不能用 OneBot 或普通 At 组件替代。发车按钮 action.type=2、enter=false，填群号后发送；加入/离开/再开/帮助为 enter=true。按钮带不可复用的 C 前缀随机车 token，不接受其他群或其他机器人的车 token。

- **v1.26.0 当前规则覆盖 v1.24～v1.25.6 的旧计时/单车面板规则。** 新车600秒截止；首次 len(members)>=3 时设置 ready=True 并 deadline=now+600，同时仅发送满员专属通知 @ 当时3人、提醒接友谊。ready 是持久化的“曾满员”而非当前人数；后续进队/离队/再次满员均不得改截止。重复事件不重新操作，进队与普通离队通知分别快照原成员/剩余成员，首次满员不再叠加普通入队提醒。
- 房间 next_refresh 按240秒广播一次全车合并面板；不为各车开独立广播，进出/新开其他车不重启广播周期，各车 deadline 独立。过期移除仅本车；剩余队伍可即时更新合并面板。所有成员仍保留真实 joined_at。
- v1.26.1 主入口 `/离队`、`/解散` 和 `/发送群号 群号`，按钮 action.data 同步简写，旧名称兼容。按官方群作用域一人一队，离队/发群号/解散按本人队伍定位，无需车号；加入可指定 token 或由服务器优先选未满3人队伍。允许超过3人；已在队内另开空队。解散仅当前成员或空队创建者可操作。发送群号至少3人，@其他队员并移除该车。
- 底部原有2行×3按钮，v1.27.1增加第三行“呼叫全体”：进队等车、跑路了再见、发送群号／再开一车、解散队伍、帮助。每车另给原生 cmd-input 选择该车。旧“我也要等车”“人齐了发车”等入口兼容映射，不新增 LLM 工具。v1.35.0起OneBot仅执行呼叫全体，其他新旧等车入口均静默；官方端本插件其他功能默认静默，可按平台指令配置开放，不阻止第三方插件。
- 面板标题用正文加粗，自动清理与 4 分钟广播间隔同一行。同车成员同一逻辑行，保留 32px 头像与等待时间。成员姓名用 `qqbot-cmd-input`，`show` 为名字，`text` 为 `@名字` 加空格，均 URL 编码。定向通知按原 OpenID 发送单个原生 @。
- **v1.41.1 面板姓名优先级。** `WaitingQueues.panel` 每次刷新批量读取一次当前车上成员的角色名。按群对应战队、官机 AppID 和已验证的成员 OpenID 查询，显示唯一匹配的 `users.name`。未关联、跨队无角色、归属失效、同队同 QQ 对应多个角色或查询超时时，依次使用已保存的群名片、QQ 昵称及车友标识。角色名只参与渲染，后续关联、改名或解除关联在下一次刷新生效。读取角色关联与角色名即可生成面板。
- v1.26.3 通知仅保留原生 qqbot-at-user，按 uid 去重；移除旁附名字cmd-input，避免原生群名片后再叠加缓存QQ昵称。入退队/发车正文使用不含缓存人名的提示，保持原收件人规则。历史names快照留存但不再用于标签渲染；即使车辆已移除，补发也仅按原uid生成原生@。原生@点击行为交给QQ，不宣称点击能回填消息框。v1.26.2 群号改为后续单独 msg_type=0/content=纯数字消息，不套 Markdown/模板/键盘/输入标签，让 QQ 自行识别原生号码操作；不宣称已经验证具体客户端的下划线或弹层。帮助按钮与推荐指令为 `/等车帮助`，保留旧长名称兼容。
- 每房间 number_day 按北京时间日界重置 next_number 为1；跨日旧车保留 day 并在标题加日期，唯一C前缀随机token不重用。裸数字车号重复时拒绝，让用户通过面板token明确队伍。
- 存档 official_waiting_queues.json **JSON v2**，房间新增 next_refresh/number_day、车次新增day/owner，ready 改为粘性曾满员标志。v1先校验后自动迁移并原子落盘，保留成员、token、关联及outbox；旧截止不复活、最多保留600秒剩余。旧版未存历史满员，按已有ready初始化，不能声称恢复未记录的历史。MySQL schema仍20。
- 消息 outbox 追加收件人名字快照，成员、截止和通知在同一edit原子提交。入队/离队/满员/发群号/解散提醒先落盘，API确认id才移除，失败240秒或下一交互补发；重启后即使车已移除，通知仍按收件人uid生成原生@，不依赖姓名快照。单次API 20秒，无自动重试，未知送达结果维持至少一次语义。
- v1.40.9 等车提醒以主动消息发送且 QQ 返回 `40034105` 或 SDK 仅保留「主动消息失败，无权限」时，在该条 outbox 记录原子保存 `awaiting_passive_reply` 并写一条告警。后续有本群可用的被动回复额度才补发，收到成功回执后移除。关闭主动消息且没有被动回复额度时保留通知，等有额度后再发送。其他异常延用既有重试规则。等车指令处理待发提醒时为指令预留一个被动序号。旧 JSON v2 存档省略此字段时按普通待发提醒处理。
- v1.40.10 自动解散提醒的 `expires_at` 取车次原定截止加 600 秒。检查时已达有效期的车次仍会清理，曾满员车保留手动补发群号资格。待发队列在发送前丢弃到期提醒，定时重试、权限降级和新交互共用该规则。旧存档缺少有效期且严格匹配既有自动解散文案的待发提醒，在处理队列时清理。入退队、满员、手动解散和发车群号继续使用原有发送及重试规则。
- v1.40.11 `/进队等车 [车号]` 在清理到期车次后发现队列为空时，复用建队逻辑创建车次并加入操作者。队列中仍有车次时，显式指定的车号或面板标识按原规则核验。创建、加入、重复入队及离队结果随面板回执显示。最后一人离队时由面板说明车次已解散。
- v1.26.2 outbox 可选 format=markdown/text 及 after 依赖。发车时在同一 edit 保存 @ 通知和纯数字记录，数字依赖 @ 通知的 id；前条未确认时跳过数字，但不阻塞其他车的独立通知。每条确认后单独原子移除，数字失败只留数字重试，不重复 @；复用原平台/AppID/群禁用与被动序号隔离。启动时只转换严格匹配旧发车文本中的数字 cmd-input 链接，保留原通知 id/收件人/重试时间，追加依赖数字记录，可重放且写失败不覆盖原文件。JSONv2与MySQL schema20不变。
- **v1.41.2 发车名单。** 正常发车及满员车超时补发共用 `queue_departure`。在移除车次的同一次存档写入集合通知、纯数字群号和普通文本名单 `战队:成员1 成员2 成员3`。名单取发车时的车内成员顺序，含发车者。战队名使用当前群绑定，成员名沿用面板的已验证角色和昵称顺序。无可用战队名时使用 `参赛成员:`。含空格、逗号或以引号开头的成员名按排表参数规则转义。名单 `format=roster`，依赖群号成功回执，无原生 @ 或键盘。按条保留待发记录，重试只补发待确认的消息。被动回复额度优先用于发车消息，用尽时省略即时面板。
- v1.27.1 `/呼叫全体` 及同名按钮发送原生 `<qqbot-at-everyone />` 友谊邀请，允许无车时主动摇人。同房间所有人/车次共享1800秒冷却，按原平台实例/AppID/group_openid隔离；可选字段call_all_until校验非负有限数，旧JSONv2缺省0。v1.34.1起仅在成功消息回执后，在同一房间锁内原子保存冷却；跨日编号重置/空房/重启均不清零，保留事件去重。冷却中仅显示剩余时间，不修改车次截止或广播节奏。全体提醒不进入outbox；失败/超时/取消或缺少成功回执不进入冷却，不由后台自动重试，允许用户用新消息显式重试；事件或回复序号的发送前持久化失败不得发送。QQ管理员权限和每日额度仍由平台限制，SDK文档注明每群每天1次，不能声称30分钟冷却即可重复实际@全体。平台指令目录/schema同步新增“呼叫全体”，旧勾选配置需手动开放；v1.35.0起呼叫全体默认移至OneBot，详见本节新口径。
- v1.27.2 呼叫全体复用panel渲染器，announcement仅供本次显式呼叫传入，同一消息发送原生全体标签、摇人文案、全房间当前车次及成员/计时/键盘；空房间显示没有队伍，不创建车辆。执行前已过期的车次移除后不再展示；普通查看/交互/广播仍不传全体标签，不增加发送次数、不改变冷却和截止。
- v1.27.3 所有新生成panel按同一房间call_all_until与当前渲染时刻判断呼叫按钮：now<截止隐藏，now>=截止恢复。v1.34.1起呼叫面板通过本次渲染参数先隐藏按钮，只有成功回执后才写冷却；查看/交互/广播及重启同规则，无空键盘行，其他六个按钮及顺序保留。历史消息按钮与文字命令仍由execute校验冷却，不修改历史消息或额外推送恢复消息。
- edit 内无 await，写失败只还原变化房间，保留其他群在途引用；每群锁、多群tick并发。initialize启动任务，terminate先取消任务再关DB，其他战报功能不变。

战报文本在群里"流浪"，读写消息是本插件的一大块隐式依赖：

| 工具 | 用途 | 关键点 |
|---|---|---|
| `_read_latest_report()` | 读"最近一条战报" | `get_group_msg_history(count=50)`，取 `time` 最大且**首行匹配 `TEAM_RE`** 的消息（支持中英文冒号） |
| `_extract_reply_reports()` | 从引用消息提取 | 支持引用**合并转发**（`get_forward_msg` 逐条提取），单条消息或单个节点里的多份战报均再次 `split_reports` 拆分 |
| `_extract_msg_text()` | 提取纯文本 | message 段拼接 vs `raw_message` **取较长者**（防平台截断） |
| `_read_msg_by_id_from_history()` | 截断兜底 | `get_msg` 结果解析失败时，按 ID 回群历史重取 |
| `_send_responses()` | 分段回复 | **1 条** → `plain_result` 逐条发；**≥2 条** → `Node` 合并转发，每条最多 100 个节点 |
| 导出分批 | 合并转发节点上限 | `max_nodes = 100`（QQ 限制） |
| `split_reports()` | 拆分多份战报 | 以 `TEAM_RE` 或 `is_raid_header` 为分隔标志，支持中英文冒号；前导空行不产出空报 |

> **头部识别共用 `TEAM_RE` / `is_raid_header`**：解析、最近战报、引用、批量拆分必须同步。更改格式时保留历史消息兼容。

**v1.17.8 提示精简：** 面向群成员的提示只保留结果、必要限制及下一步操作。去掉括号里的重复说明和内部过程；改动按具体文案定位，不统一剥离括号。ID、月份/战队范围、权限、单位、表格数据与战报标记仍保留；完整清单见 `MESSAGE_CHANGES.md`。配置面板只调整 description/hint，不改变配置键、类型或默认值。

**★ 文案口吻（v1.15.0）：改「句子」，不改「数据」。** 所有面向用户的**叙述性**回复统一为猫娘口吻，中等浓度：句尾「喵」/「喵～」，关键回执配**一个**颜文字（取固定小集合 `(=^･ω･^=)` / `(；・∀・)` / `(๑•̀ㅂ•́)و` / `🐾`，与既有结算公告一致；不是每句都配，长回复只在结尾）。绝对**不**自称「人家」、**不**称用户「主人」。

**不在此列**（一字不动，改了一处就会连锁出 bug 或被测试钉死）：

- 命令名与参数（`/绑定战队 <战队名>`、`/结算 [月份] [名次数]`）
- 表格表头 `_RANK_HEADERS` / `_BONUS_HEADER`、图片面板标签 `_TEAM_PANEL_LABELS`、CSV 表头
- `lineup.generate_template` 的战报模板与 `main._FORMAT_EXAMPLE` —— **对局行的双空格是 `battle_report_parser` 的解析契约**
- `lineup.format_duel_results` / `format_raid_results` 的**逐场数据行**
- `/查ID` `/管理ID` `/群列表` `/战队列表` 中的**ID、角色归属与群号数据**、数值与小数位
- `stats.render_help` 保留为命令索引，命令语法不可改错；默认流程在 `help_guide.py`，描述必须符合真实权限与命令行为

> **「结算完成」/「结算查询」的措辞是判据，不是文案**（§5-M14、§7.1）—— 这两个词分别承担「写过库」与「只读查询」的区分，且 CLAUDE.md 要求两个回执**刻意不同形**，不许当文案顺手改得一致。
>
> **「改句子不改数据」这条线的守卫在测试里**：叙述句只断言「含语气词且关键信息仍在」，数据行则断言**逐字不变**（`test_match_stats.py` 的 `format_player_record` 第二行、`test_settlement.py` 的 `_settlement_lines` 行体）。见 §10.4-31。

---

**战队网页登录（v1.31.0，F-48）：** 默认独立入口新增 `/battle-report/auth/{action}` 与 `/battle-report/api/comparison/...`，只接受插件自有随机会话，不能签发或复用核心后台JWT。核心 `/api/plug` 原鉴权保留。原后台账号权限不变，战队身份由密码记录绑定QQ或OneBot私聊登录码证明；服务端按 `team_admins` 当前QQ名单查询授权，不按群角色或公开ID认领。`get_admin_teams` 只读参数化SELECT，无schema变化。

v1.31.1：设置管理员成功后同步密码账号；DB就绪后用`get_team_admin_qqs`只读去重名单补齐，私聊取码也可重试同步。QQ默认账号，名称冲突用qq_前缀与后缀；同QQ跨队、重复授权、重启均保留已有账号、密码及启停状态。文件失败不撤销已提交管理员授权，回执明确部分成功，QQ登录码独立可用。原后台仅可同步／查看初始密码／重置／启停，禁止手工创建与删除；私聊仅向已证明的原OneBot QQ提供自身账号及初始密码，群回执不含口令。

密码账号文件 `web_accounts.json` 版本1，可选initial_key及initial_password兼容旧账号。安装密钥32随机字节，HMAC-SHA256以账号UUID及固定域区分派生独立初始密码；密钥与哈希同属0600敏感文件，未改初始密码可恢复，不得称全部凭据不可逆。缺失／损坏密钥且有初始账号时拒绝载入，改密／重置清初始标记，公开列表仅含标记、无口令／密钥。后台显式查看及私聊可取默认密码，关闭弹窗／切换身份清除已展示秘密，拒绝关闭后的迟到响应。PBKDF2-SHA256 600000轮／独立随机盐／0600原子写；同名大小写不敏感、QQ唯一，不存明文。密码重置／修改／停用／删除以revision撤销旧密码会话，不撤销QQ取码身份。QQ授权删除后两方式的后续请求都拒绝，观察到全部授权撤销的会话作废；恢复授权需重新登录。登录码8位字母和数字（secrets随机、排除0/1/I/O、必须两类都有、不区分大小写），5分钟、30秒换码间隔／新码废旧／限用一次；v1.33起会话固定7天，服务器只存令牌摘要并在0600文件原子持久化，退出撤销，重载保留未过期会话。限流和线程池限制在插件会话，不改核心中间件／配置／LLM。v1.33起公网登录与敏感密码操作要求HTTPS，仅本机／SSH回环HTTP例外；HTTPS及可信代理转发HTTPS的Cookie Secure，HttpOnly／SameSite Strict／path=/battle-report；令牌只在页面内存，不入storage／URL。身份过期／切换清空旧正文和选择，generation拒绝旧异步响应，不自动重放POST。

所有本地／云端COUNT分页前的原SQL战队范围保持；战队会话额外校验home_team和site_team均授权。云端按服务端team_a/team_b/winner_site/loser_site/query_team归属，按ID选取再校验，不能信客户端scope或body。核对历史按授权战队过滤，get/cancel/download都重新检查，后台抓取归档／读取本地时再核验；战队创建者每QQ保留20次，原后台核对保留原共享20次。QQ目录仅自己授权战队；自定义QQ仍可转发本队原文。发送owner为team-qq:QQ，两登录方式共享；plan.team_qq、cloud access_teams只能由服务端生成，预览／详情／确认／重试按当前权限检查，逐分包重新核验，撤销／DB异常停止未发部分，unknown仍不重试。发送历史每创建者保留20批。ContextVar按请求及异步任务隔离身份，密码账号管理只允许原后台；不会给战队会话开放模型／配置等核心接口。

**后台队伍／队员管理（v1.32.0，F-49）：** 新增六个comparison/management核心插件API：teams、members、players各GET/POST，由原SDK认证后require_master先于解析参数／读写DB执行。战队密码或QQ码会话均403，不因当前QQ是本队管理员或前端role字段放行。两Tab默认hidden，options只在role严格等于master时显示，切身份清空资料／弹窗与表单，generation丢弃旧异步结果；管理Tab隐藏战报筛选／选择／外侧分页，返回时恢复原布局，不将管理查询送往云端。

**全局用户管理（v1.47.0）**。仅 AstrBot 核心管理员可访问 `GET comparison/management/users` 和「用户管理」标签。按全局用户分页，支持 QQ、MC ID、战队、角色名及参赛 ID 搜索，展开一行展示当前角色及其 ID、已验证的 OpenID、历史关联。界面使用纯文本，切换身份后清空。保持战队级统计、权限、官机归属校验和命令入口。

- 同一 QQ 跨队复用同一用户，队内最多一个角色。认领角色、绑定本人参赛 ID、管理员关联 QQ 或绑定 MC 成功才写入全局用户。未认领角色、无主参赛 ID、管理员授权、排表、提交战报与各类查询不创建用户。不按同名合并。
- 角色改绑或清空 QQ 时，在同一事务中保留原用户的战队、原角色名、参赛 ID 与解除时间，并撤销该角色的官机关联。原用户的 MC 绑定不转移。只记录升级后解除的关联，不推断真实离队时间。

「队员管理」在参赛 ID 下方单独显示 MC ID。管理员接口 `GET comparison/management/members` 每个角色返回 `mc_ids` 数组。按当前页非空 QQ 批量读取 `accounts` 和 `mc_bindings`，只返回当前唯一绑定，保留大小写和内部空格。未关联 QQ 或未绑定时返回空数组。改绑 QQ 仅改变该角色展示的账号，不迁移原 QQ 的绑定。页面用纯文本只读展示，不调用 MC 外部接口，原有参赛 ID 编辑范围不变。

战队目录独立聚合group_home/users/player_ids/team_admins/matches中非空归属／双方，涵盖只有管理员或角色的队伍；不修改原战队查询与统计口径。COUNT与LIMIT前搜索，绑定群／用途／禁用只读。管理员名单沿用覆盖式set_team_admins，传expected旧名单在原身份锁内核验；同步密码失败单独提示，保留已保存授权和原密码。角色搜索限定home_team并匹配名／QQ／关联ID，ID精确保留内部空格，JSON角色ID字符串避免JS精度丢失。角色新增拒绝本队同名／重复非空QQ，编辑同事务核验原name+qq，改名保留关联，QQ变化在同一事务删除该角色官方关联及待确认请求，失败全部回滚；不改team_admins授权。绑定仅本队已有player_ids，校验目标本队角色及expected_owner，转绑界面确认，不新造ID／删除角色／删除或改写历史战报。所有身份写入复用_identity_cursor并发锁，已有QQ命令与网页互斥，名称／QQ／分页有边界，SQL均参数化；搜索采用LOCATE按字面子串处理百分号等字符。

**满员超时补发（v1.31.0，F-39）：** JSONv2 rooms新增可选late_cars，曾满员的活动车超时后原子转为成员快照和eligible发起人，活动面板／广播移除且原超时通知保留；未满员超时、人工解散、已发车不存补发。只在原scope内，当发送人未加入新车时可补发一次并通知快照中其他成员；第一次补发原子消耗整辆旧车，通知与普通数字群号仍走原outbox／after顺序。新车实际入队与eligible清除同事务，之后离队不恢复，按用户只保留最近一辆可补发旧车，空eligible快照删除；重启不复活活动队伍，旧版已删除的历史无法补建。不延长原计时或放宽活动车至少3人的要求，跨群／AppID／连接仍隔离。

---

**自动记分（v1.37.0）**。SnowLuma／OneBot QQ 群通过 `/自动记录 on` 或 `/auto on` 开启。`group_auto_record` 表按 QQ 群号保存启用状态，schema v22 幂等建表，既有群默认关闭。禁群和平台指令权限对开关和裸比分都生效。处理器接收独立的两位分数或单数字对单数字的冒号格式，`0:0` 为待记占位。群名片完整匹配队标及参赛 ID 时优先使用，大小写宽容只用于队标。没有名片匹配时联查该 QQ 在对阵双方战队的角色与参赛 ID 绑定。用发送者视角填分，唯一匹配的 `0:0` 对阵才更新，已填比分及替补标记保留。自动记分、排表、手动记分与追加轮次共用群锁，刚发出的草稿用于补足平台历史回显延迟。自动记分沿用 `_send_report_text` 发送完整草稿，正式战报由 `/发送` 提交。

**自动记分开关（v1.38.1）**。`AutoRecordCommandFilter` 精确识别 `/auto` 和 `/自动记录`，可独立于全局唤醒前缀激活。群成员可设置当前 QQ 群的开关，保存前检查数据库就绪和群启用状态。OneBot 的白名单允许「记录」或「自动记录」即允许开关和裸比分处理，连接专属配置优先，全部屏蔽仍生效。

**比分附备注（v1.40.8）**。`_automatic_score` 从单行 QQ 群纯文本的开头提取两位比分或单数字冒号比分，允许后接文字备注。比分后的首个文字或数字为数字时跳过，避免截取长数字、日期、时刻或并列比分。备注仅用于识别消息边界。填分继续使用 `parse_score_token` 和发送者视角，只更新唯一的待记对阵。

**无队标名片匹配（v1.38.2）**。优先匹配带队标的名片，其次查询发送者在对阵双方战队的 QQ 绑定。名片没有匹配的队标且 QQ 在对阵两队都未绑定时，用完整群名片匹配去掉替补等标记后的参赛 ID。按战队和 ID 在整份草稿中去重，同一 ID 出现在双方时跳过，即使其中一边的对局已记分。身份唯一后仍由 `lineup.record_automatic_score` 定位唯一待记对阵并按发送者视角填分。

### M-11 群属性、流程帮助与提交限制

**主群 MC 竞技场（F-56）**

- v1.42.1 的一次性升级使用 `mc-defaults-v2` 标记，按集合匹配先前发布的 OneBot 平台默认勾选（含 v1.35、v1.37）和其他通用平台的旧默认勾选。只补 MC 指令，保留其余缺项。已有 v1 标记且名单仍为 v1 处理过的精确顺序时，保留管理员后续取消勾选的决定。部分 MC 授权、专属连接规则、全部屏蔽和自定义子集不自动扩权。
- OneBot 非空的「仅开放勾选指令」名单遗漏 MC 时，平台前置过滤和运行期分流保留标准 MC 处理器用于回复配置位置。`_mc_command` 在访问数据库、解析参数及排队前复核实际权限。拒绝时只提示连接专属规则或平台默认权限，其他平台、全屏蔽和空名单保留静默规则。调试模式下记录标准命令名、平台、连接、唤醒、授权和处理器是否入选，不写账号名。
- 单发 `/MC` 在主群返回本地用法。v1.42.2 起，绑定和解绑只操作本地数据库，不检查 MC 账号是否存在，不访问 MC 客户端、缓存、查询队列或限频状态。
- 四个入口统一使用 `_require_home(main_only=True)`。先检查禁群、战队、主群属性，再读取绑定或访问 MC。QQ 官方端可继承已配对群的设置，个人操作只取已验证的原 QQ。非 QQ 平台将适配器名加入用户标识。绑定仅用于个人快捷查询，不能作为账号归属证明，不参与本地角色聚合或权限判断。
- 切换成功后回复“你的 MC ID 已切换为「新账号」，用 /我的MC 查询喵。”
- `/MC` 和 `/我的MC` 命中缓存时直接返回结果，队列满或限流仍提示原因。普通查询进度提示统一为“正在查询 MC 竞技场，请稍候喵。”
- 每个全局用户最多绑定一个账号。`single_name` 保留大小写和内部空格，长度 1 至 64 个可见字符。使用 `bind_mc_id` 在同一事务内建号和写入，依靠唯一 owner_id 和 account_id 主键限制并发。新绑定返回成功，重复提交同名不改时间，换名直接切换并刷新绑定时间，无需先解绑。切换和解绑均不改竞技资料、对局或参赛 ID。
- 主群发送 `/解绑MC` 即可解除本人当前的全局绑定。仅从本地读取当前 ID，按本人及读取到的原 ID 条件删除，期间换绑不误删新 ID。未绑定时只提示，不创建用户。旧写法提供名字时仍需精确匹配。
- `/我的MC` 仅查询当前账号，兼容旧参数 1，其他页码提示正确用法。查不到账号时仍保留绑定。公开查询无需绑定。
- 参照 [MyCard 服务端](https://github.com/mycard/ygopro-arena-revive/blob/aef690fdd42cff1b04570a15a7c43c0805395b01/src/app.service.ts#L1484-L1610) 与 [官方战绩页](https://github.com/mycard/ygopro-arena-web/blob/301f9b722a1fc670c20d894e9e7521bd908575e4/src/components/Profile.vue#L22-L49)。`user` 使用 `pt`、`arena_rank` 和 `athletic_*`。累计和本月胜率都按胜场 ÷（胜场 + 负场）计算，零场显示「—」。竞技记录为空、无排名且仅有默认 1000 分时提示未查到。
- MC 战绩图表格仅显示统计周期、胜场、负场和胜率，文字回退使用同一份统计。顶部只显示一次数据时间，移除时区、平局和赛后积分说明。保留无对局和同步失败提示。
- `history` 取 `type=1&page_num=100&page=N`，按 `start_time` 倒序读取 `data` 到上月或 `total`。对局开始时间转北京时间，`winner` 先与双方名字匹配。无胜者的条目只计入上游分页进度，跳过入库、统计和绘图。胜者姓名异常时按格式错误处理。按本人在 A 或 B 侧取 `pta` 或 `ptb` 赛后分。月统计和 D.P 走势仅使用北京时间本月 1 日零点至查询时刻的同一批对局。每页解析成功后合并本月数据，按开始时间正序绘图。横轴按场次等距排列，单场居中，5 场以内逐场标注。超过 5 场时，`_mc_tick_indices` 保留首尾，取最靠近四等分位置的实际场次，中点恰在两场之间时向后取。共 5 个标签，相邻间隔最多相差 1 场，20 场时显示 1、6、11、15、20。刻度和标签复用对应数据点的横坐标，不改变曲线取数。遇到上月或更早记录后不再请求下一页，不为画图增加请求。本月无对局时隐藏曲线，保留累计数据。满 10 页仍未覆盖全月、缺页、重复、数据异常或限流时月值留空，不从未提交的对局生成走势，提示未同步原因。图片失败回退文字，列出本月最近最多 8 场的 D.P。
- v1.43.0 仅保留按 MC ID 原文及北京时间年月区分的 5 分钟查询结果缓存。缓存未命中时先查 `user`，与 MySQL 中最后一次成功同步的 `athletic_win`、`athletic_lose` 和两者之和比较。计数相同时只更新资料，排名、D.P 单独变化不拉历史。跨到新月且没有新增对局时当月从零开始。若历史修订未改变计数，基础资料无法识别。依据 [MC 竞技场记录和计数事务](https://github.com/mycard/ygopro-arena-revive/blob/aef690fdd42cff1b04570a15a7c43c0805395b01/src/app.service.ts#L823-L860)。
- [MC 对局表](https://github.com/mycard/ygopro-arena-revive/blob/aef690fdd42cff1b04570a15a7c43c0805395b01/src/entities/mycard/BattleHistory.ts) 没有独立的数字 ID。按 `usernamea`、`usernameb` 和 `end_time` 构成唯一键，保留大小写及先后顺序，时间统一到同一时区。此三项的 SHA-256 十六进制摘要作为本地关联键。不得使用积分、比分、胜者或开始时间代替主键。缺失主键字段时不提交。
- 首次查询按需同步本月。计数变化时倒序读取 `history`，核对新增场数、胜负增量、历史总数增量和新旧分页的重叠记录。一致时提前停止翻页，无法衔接则继续查至月初或上限。重复场次、计数滞后、缺页或失败不推进数据库同步进度。查询期间出现晚于查询时刻的对局时标记待复查，下次缓存未命中时重新核对。
- 所有外部请求结束后再获取账号级写锁并检查资料版本。资料、变更对局和本人月度关联由同一事务写入并回读当月记录，提交成功后按时间正序计算胜负与 D.P 趋势。重放不重复计数，同一场被双方查询时各自读取 A 或 B 方赛后积分。更正范围只调整本人当月关联，不清除对手和过往月份的记录。解绑只改 `mc_bindings`。
- 仅战绩查询按平台、连接、群标识独立排队，单群最多 8 个任务，含 1 个执行中和 7 个等待。每个插件实例同时最多发出 1 个 MC HTTP 请求。所有群、账号和分页共用历史请求锁，前一次 `history` 完成至下一次 `history` 发起至少间隔 3 秒。`user` 没有固定间隔，也不重置历史请求的计时。等待历史间隔时不占用 HTTP 请求锁，实际发送前再次检查全局暂停状态。相同账号共享在途请求、资料和按月区分的查询结果。成功和未找到均缓存 300 秒，不缓存同步失败的结果。只读固定官方端点，禁止自动重试和跟随重定向。403、429 及带 Retry-After 的 503 全局暂停至少 900 秒，按更长的服务端要求等待。超时等异常暂停 60 秒。成品缓存和节流状态仅在本插件实例有效，基础信息和对局在 MySQL 中持久保存。开发及回归只用本地模拟响应验证并发行为，禁止对官网压测。

**WebUI 的 MC 对局（F-57）**

- 「MC 对局」默认隐藏，仅在服务端返回 `role=master` 时显示。页面复用 AstrBot Pages 和独立站的身份验证。切换页面或退出时清空列表并丢弃迟到响应，退出时同时清空筛选。独立站的战队密码或 QQ 码登录即使伪造角色也无法访问。
- `GET comparison/management/mc-battles` 先执行 `require_master`，再检查数据库和查询参数，响应设置 `Cache-Control: no-store`。读取已入库、胜者为对局一方且至少有一条个人关联的唯一对局，跳过已移除所有关联的更正记录。只返回比赛字段，不暴露关联账号、QQ 或内部键，不请求 MC 服务。
- `keyword` 按双方 MC ID 区分大小写进行字面子串匹配，`month` 可选，按北京时间开始月份换算为 UTC 左闭右开区间。先筛选再计数与分页，`offset` 从 0 开始，`limit` 默认 30，最大 100。按开始时间、结束时间、唯一键稳定排序，`order` 可选 asc（默认）或 desc。双方赛后 D.P、比分和胜方分别读取，缺失比分和 0 分区分显示。


- 群名维持友谊群、战报群、主群；未设置时默认友谊群，不新增别名、不改写旧行。
- v1.17.2：面向用户的固定示例统一使用虚构队名 a队/b队、云玩家/萌新/遗老与复读机/鸽子/柠檬；空格 ID 用“示例 玩家”。覆盖流程帮助、命令索引、排表错误、格式与参数错误提示、README 和帮助预览；不替换用户输入、数据库中的真实名称或生成战报的实际名单。
- `help_guide.py` 的 `WORKFLOWS` 是三类流程的唯一文案源：友谊群排表/记分/追加/交接，战报群提交/回执/先删后改/删除，主群查ID/绑定/战绩/排行/趋势/导出。
- `render_setup_guide` 只提示联系超管或本队战队管理员，展示缺少的绑定战队/群属性命令；不展示超管配置、授权管理员的命令或权限范围说明。
- `database.get_group_chat_type_setting` 返回已设置的有效属性或 None；`get_group_chat_type` 返回默认友谊群但不自动写行。无需新增字段或变更 schema。
- 友谊群默认可排表、记录、追加轮次；`_require_home` 对依赖战队的查询/身份/导出检查战队与明确属性，缺项返回开通流程。属性明确为友谊群后仍可使用查询。
- **仅战报群可提交**。`/发送` 保留旧别名、引用、批量和踢馆，设置缺项时给出开通路径。v1.38.0 起，自动提交识别群成员直接发送的单份纯文本战报，并按当前群属性和战队绑定收取。其他群用途的纯文本候选静默交回消息分发。
- 战队或属性设置成功后立即发送对应流程；超管先设置属性但尚未绑定战队时，仍提示剩余步骤。
- 默认 `/帮助` 不要求开通，只展示当前用途的流程；无属性时直接显示友谊群流程，不显示默认、未设置或未绑定状态，不附带开通步骤。`/帮助 全部` 分条发三类流程；`/帮助 友谊群|战报群|主群` 只读预览；`/帮助 设置` 看开通步骤；`/帮助 命令` 保留旧索引；`/帮助 超管` 保留管理索引。
- 主群流程与预览均在通用帮助导航后，以引导前往战报群的提示收尾。MC 部分保留四条指令，绑定说明只写每人绑定一个 MC ID，各队通用，省略重复的大小写提示。
- 帮助读取数据库失败时提示状态暂不可读并提供通用流程，不能把数据库错误说成“本群未绑定”；群禁用仍拦帮助。
- 设置权限维持超管任意群、本队管理员本队；普通 QQ 群角色不单独提供这两项设置权限，重绑仍要求管理两队。

---

### M-12 重复战报去重（内容指纹）★v1.13.0 新增

**定义：** `battle_report_parser.report_fingerprint(report, home_team)` → sha256 十六进制，覆盖「这份战报说了什么」：

| **进**指纹（改了就换一条记录） | **不进**指纹（改了仍是同一条） |
|---|---|
| `home_team`（strip + 大写）、`team_a`、`team_b`（**保持原序，不排序**）、`match_time`、`rule`（小写）、逐局的 `(round_no, player_a, score_a, player_b, score_b, a_sub, b_sub, ruled)`；踢馆报**另加**逐局的 `owner` | `group_id`、`location`、`submitted_by`、`submitted_name`、`raw_text`、`created_at` |

**`kind` 只在非友谊赛时才进指纹（v1.14.0）：**

```python
if kind and kind != "friendly":
    payload["kind"] = kind
```

这样**友谊赛的指纹与引入踢馆之前逐字节一致** —— 已有行的指纹仍然有效（改算法 = 破坏历史去重，见下面的警告），`tests/test_fingerprint.py` 里写死的锚点也仍然成立；踢馆报则自带类型区分，不会被当成"同内容的友谊报"。同理 `owner` 也只对踢馆报写入 payload —— 否则 `S4`（含馆主）与 `S5`（不含）会算出同一个指纹。

**为什么 `group_id` 不进指纹：** 统计按战队**跨群聚合**（M-01）。KC 群和 DYG 群各提交一次同一场比赛是同一件事；指纹若含 `group_id`，库里会留两条、统计直接翻倍 —— 那正是本机制要防的问题。

**落库与拒收：**

- `matches.fingerprint CHAR(64) NULL` + `UNIQUE KEY uk_matches_fingerprint`（v15）。**用 NULL 而不是 NOT NULL 是关键**：MySQL 唯一索引允许多个 NULL，历史行留 NULL 即不受约束 —— 无需回填、不会因存量重复导致迁移失败。
- `insert_report`：先 `SELECT` 预检 → 命中抛 `DuplicateReportError(match_id)`；INSERT 再捕获 MySQL **1062**（`ER.DUP_ENTRY`）作**并发兜底**（两个请求同时穿过预检时靠唯一索引拦住）。
- 1062 分支必须在**回滚后用新连接**回查已有 ID：InnoDB 唯一键冲突会阻塞到对方事务提交，同一事务内（REPEATABLE READ）重查看不到那一行。
- 注意：aiomysql **没有** `IntegrityError`，异常要从 `pymysql.err` 导入。

> ⚠️ **改指纹算法 = 破坏历史去重。** 已有行的指纹是按旧算法算的，改算法（哪怕只是字段顺序）会让同一份战报能再存一次。`tests/test_fingerprint.py` 里钉了一个写死的期望值作回归锚点。
>
> ⚠️ **只按"完全一样"判重。** 同一天同一对阵打多场是正常的（用户已确认），不做软警告、不做时间窗启发式 —— 由用户自己控制内容。

---

### M-13 踢馆赛 ★v1.14.0 新增

踢馆 = 一支战队去另一支战队的馆 1v5：**踢馆方**要从头打穿全部防守者，**守馆方**只要终结踢馆者一次就算守住。踢馆产生独立的「踢馆积分」，与友谊积分**合计**为「总积分」参与排名。

#### 格式与解析

```
KC踢馆BAR                     ← 首行：左=踢馆方(team_a)，右=守馆方(team_b)
规则：OCG.2026.7.1.MATCH      ← 与友谊赛同一个 RULE_RE；不参与胜负判定
2026.8.30 21:00               ← 裸时间行，无 `时间:` 前缀
踢馆开始！                     ← 标记行，静默跳过
雨落 2:1 念心                  ← 对局行，左恒为踢馆方
雨落 1:2 云猫(馆主)            ← `(馆主)` = 本局防守方是馆主
```

- **分流**：`main._is_report_text` / `_parse_chunk` 按首行认 `战队:` 或踢馆头（`battle_report_parser.is_raid_header` → `RAID_RE`）；`split_reports` 同样按这两种首行切分多份。友谊赛路径**零改动**（`parse_raid_report` 是独立实现）。
- **无轮次**：所有对局的 `round_no` 恒为 `0` → `format_duels_block` 对 `round_no == 0` 不输出轮次头。
- **`(馆主)` 只认右侧**（防守方），左侧出现时剥离但忽略 —— 馆主只可能是守馆方。
- **`2.1` 小数比分升级为错误**（v1.14.0 起）：`_DOT_SCORE_RE` 命中但 `SCORE_RE` 未命中 → **整份拒收**，不再静默丢行。**友谊赛同样生效**（此前是静默忽略该行）。

#### 占位与「没打」

- 防守方名字恰为 `规则`（`RAID_PLACEHOLDER`）的对局行 = **空位占位**（守馆方没派这个人），比分一律 `0:0`。
- 踢馆的「没打」= **`规则` 占位 ∪ 比分 `0:0`**（`stats._unplayed`）—— 见 §5-M04 的补充。
- 全占位 = **无人守馆** → 判踢馆方胜，**0 分**，只发徽章。
- **占位行照常入库**（不丢整行），只是**不建参赛ID**。

#### 胜负判定

**看最后一场**（跳过没打的）：最后一场踢馆者胜 → 踢馆成功；最后一场防守者胜 → 守馆成功；平局 → `None`（`/发送` 拒收，与 M-07 一致）。无人守馆（全是占位）→ `team_a` 胜。

#### 积分公式

**踢馆方（成功踢破才得分，按场）：**

| 条件 | 分 |
|---|---|
| 防守者 ≥ 4 人 | +3（规则原文「3 个防守者以上，不包括 3 个」） |
| 防守者 1–3 人 | +2 |
| 无人守馆 | +0（只发徽章） |
| 该馆有馆主守且被踢破 | **再 +2**（与人数档**叠加**，所以 4 人 + 馆主 = 5 分） |

**守馆方（月度累计）：** `ceil(守馆成功/3) + ceil(守馆首轮/3) + 5 × SHUT DOWN`，**上限 10 分**。

- ⚠️ **是 ceiling 不是 floor**（v1.14.0 修正）：规则原文「守馆总数除以 3 由上取整」。曾经误写成 `n // 3`（floor），导致**守馆成功 1~2 次时得 0 分** —— 用户实测 2 把首轮守馆（守馆成功 2、守馆首轮 2）积分仍显示 0 才暴露。`stats._ceil_div3(n) = -(-n // 3)` 是唯一实现，两项奖励**各自取整后再相加**（`(1,1)` → 1+1 = 2，而合并成 `ceil(2/3)` 会只得 1）。
- **首轮被终结同时计一次「守馆成功」和一次「守馆首轮」**（用户确认口径，两条奖励独立累积）
- **SHUT DOWN** = 馆主作为**第 5 个**防守者出场并击败踢馆者 → +5
- **上限 10 包含 SHUT DOWN 的 +5**（规则只写「守馆积分的上限为 10」，未排除 +5；用户确认按包含实现）

**月度降重（踢馆方）：** 当月**重复踢穿同一战队不累计**，按对手队取**最高分那场**再求和；踢不同队才累计。守馆侧没有这条，直接按次数进上面的公式（受上限约束）。

**个人与战队同一套规则：** 个人积分**不是**把场次直接相加 —— 同一套降重与封顶要在**合并后的集合上**重算（`get_raid_stats_for_players` 先按 `(match_id, 阵营)` 去重再 `aggregate_raid`），否则一个用户挂多个参赛ID时会重复计分。

#### 统计取数（M-02 的例外）

踢馆的战队/个人统计按 `(m.team_a = %s OR m.team_b = %s)` **对称取数**，**不看 `home_team`** —— 否则守馆方永远拿不到守馆积分。查询入口：`get_raid_matches` → `_raid_infos` → `get_raid_team_stats` / `get_raid_player_stats` / `get_raid_stats_for_players`。玩家名照 M-03 解析。

> **守馆积分摊不到单个对手头上**（它是月度封顶的总额），所以 `get_raid_points_by_opponent` 只含踢馆**加点**。

#### 与友谊统计的隔离 ★最易出错

**踢馆对局不进任何友谊口径**（否则「友谊积分」列的数值会变，与「积分只算友谊、另加总积分列」的展示口径自相矛盾）。

实现方式：`matches.kind = 'friendly'` 过滤。**这是一次全表扫描式的改动，漏一处就是静默的数据污染** —— 已加过滤的 18 处：

| 文件 | 位置 |
|---|---|
| `database.py` | `get_player_ranking`（2 个 sides CTE）、`get_player_match_stats`、`get_player_record`（2 个 CTE + 1 个友谊子查询）、`get_players_aggregate` 的友谊查询、`get_home_team_vs_opponents`、`get_home_team_record`、`get_player_trend`（2）、`get_players_trend`（2）、`get_team_trend` 的 team_sides（2） |

**刻意不加过滤的：** `get_export_rows` / `get_reports_for_export`（踢馆报也要能导出，`m.kind` 随行返回）、`delete_match` / `get_last_match_by_submitter` / `backfill_group_home`（按 group/id 定位，与类型无关）、`get_all_teams`（队名并集，踢馆队名应当收录）、`replace_teams`。

> **自查命令**：改完任何统计查询后跑 `grep -n "FROM duels\|FROM matches" database.py`，逐个确认新加的查询**要么**带 `AND m.kind = 'friendly'`，**要么**在上一段的例外清单里。验收标准见 §12 的 `test_raid_does_not_move_friendly_numbers`。

#### 展示口径

- 排行（14 列，v1.14.0 定稿顺序）：

  `排名｜队员｜总积分｜友谊积分｜胜场｜负场｜总场数｜友谊次数｜胜率｜无双次数｜踢馆积分｜守馆成功｜守馆首轮｜踢馆成功`

  **按总积分排序**，并列 key = `(total_points, wins, total)`。**该月已结算时末尾追加第 15 列「奖金」**（v1.15.0，见 §5-M14）。友谊的那一列叫「**友谊积分**」（v1.14.0 从「积分」改名）—— 它与「踢馆积分」同一量纲、都不含另一侧；「总积分」= 两者之和且排在**第 3 位最前**，因为它是实际排序依据。
- **末三列「守馆成功 / 守馆首轮 / 踢馆成功」是次数不是分数**（v1.14.0 新增），放在「无双次数」之后与其它的次数字段连成一片。踢馆方看末列、守馆方看前两列，同一场两个数可能都非零（首轮终结同时计守馆成功与守馆首轮）。
- 排序在 **Python** 侧完成（`stats.sort_ranking`）—— 踢馆积分是在 SQL 之外并进来的，`ORDER BY … LIMIT` 会在合并前把被踢馆顶上去的选手截掉，所以 `get_player_ranking` 的 SQL 只留 `ORDER BY`、不留 `LIMIT`。
- 4 个计数字段 = **踢馆成功 / 踢馆成功含馆主 / 守馆成功 / 守馆首轮**；另有 `shutdown`（SHUT DOWN 次数）与 `badge`（无人守馆次数）两个附加计数。**`/战绩`、`/我的战绩`、战队战绩、`/踢馆` 卡**都带上「踢馆成功 / 守馆成功 / 守馆首轮」三个数与排行末三列同源（`get_player_record(with_raid=True)` / `get_home_team_record` 现各多返回 `raid_success` / `hold` / `first_round` 三个键）。
- **回执措辞整段按提交方视角**（逐局 v1.14.0，**结论行 v1.15.0 补齐**）：`lineup.format_raid_results` 里 ✅/❌ 后缀是「进攻成功 / 进攻失败」还是「防守成功 / 防守失败」，由**本群 `home_team` 是 `team_a` 还是 `team_b`** 决定（不是由左侧恒为踢馆方决定）。对局行本身恒为 `踢馆方 分数 守馆方`，只有措辞跟随视角；平局/未完走 `➖ 未打`。

  **末尾那行结论也是同一个视角**，四种组合：

  | 视角 | 踢穿（`raider_success`） | 没踢穿（`hold`） |
  |---|---|---|
  | 踢馆方（`home_team == team_a`） | `⚔️ 踢馆成功（防守者N人[，含馆主]），踢馆积分+X` | `💀 踢馆失败（team_a），防守者N人[，含馆主]` |
  | 守馆方（`home_team == team_b`） | `💀 守馆失败（team_b），防守者N人[，含馆主]` | `🛡️ 守馆成功（team_b），防守者N人[，含馆主]` |

  ⚠️ 这行**曾经恒用守馆方措辞**（不论视角都说 `🛡️ 守馆成功（team_b）`），于是没踢穿的战队在自己群里看到的是**对手**的守馆成功、被踢穿的守馆方看到的却像自己赢了 —— 与同一函数里跟随视角的 ✅/❌ 自相矛盾。`tests/test_raid.py` 的 `test_format_raid_results_hold_verdict`（踢馆方）/ `_hold_verdict_defender_perspective` / `_breached_verdict_defender_perspective` 三种组合分别钉住。

#### 未覆盖 / 已决定的边界

- **多踢馆者**：格式上恒为 1 人。若左侧出现多个出场者，**每个出场者都拿到该场的踢馆方得分**（规则未覆盖，按此实现）。
- **只踢馆不打友谊的玩家**：不出现在 `/排行`（被 `min_games` 的 `HAVING` 卡在友谊场次上），但可用 `/踢馆` 和 `/战绩` 查到。
- **同一条踢馆记录可能被重复提交**：`kind` 进指纹后，踢馆报与同内容的友谊报不再互判重复；踢馆报之间仍按 M-12 判重。

### M-14 月度结算 / 奖金 ★v1.15.0 新增

管理员用 `/结算 [月份...] [名次数]` 把各月份的榜单前 N 名连同奖金**快照**进 `settlements` 表。v1.22.0 支持空格、英文/中文逗号及顿号分隔多个月份，中文月份与 `时间=7月` 仍可用；重复月份去重后按实际年月排列，只允许一个统一名次数，默认 4。未指定月份仍为上个月。`/重置结算` 仍只接收一个月份，多月输入拒绝。

v1.15.0 起同一个命令对**非管理/群主**开放为**只读查询**（查已结算的名单与金额），**不写库、不重算** —— 见下方「只读查询」小节。

#### 奖金公式（`stats.rank_bonus`，唯一实现）

```
个人奖金 = floor( min(总积分 × 3, 该名次上限) )
```

| 名次 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 上限 | 130 | 100 | 80 | 50 | 40 | 35 | 30 | 25 | 15 | 15 | 15 | 15 |

- 基数恒为**总积分**（= 友谊积分 + 踢馆积分，即排行榜的排序键，M-13 展示口径），**不是**友谊积分。
- 名次不在 1~12（含 0、负数、13+）→ **0 分**（`RANK_BONUS_CAPS.get(rank)` 返回 `None`）。
- **奖金是派生的展示值**：不写回 `total_points`、不参与排序、不影响任何其它统计。结算**不改变排行榜上的任何数字**。
- **向下取整**（v1.15.0 用户口径）：总积分是小数（`胜场²/场次`、踢馆加点都可能带小数），×3 后几乎必定带尾巴，奖金一律**只舍不入**抹成整数 —— `34.17 → 34`、`35.97 → 35`（**不是四舍五入的 36**）。上限表全是整数，`floor` 对触顶的那批无影响。
  > 此前是 `round(…, 2)`，会发出 `34.17` 这种带分的金额；`DECIMAL(8,2)` 的列宽保留着（够用且不用改表），只是值恒为整数。

#### 名次口径：`stats.ranks_for`（与排行表格**共用同一实现**）

并列 key = `(total_points, wins, total)`（与 §5-M13 展示口径的排序 key 完全一致），三者全同才并列，并列后名次跳到 `i`（`1,1,3`）。返回的是**每行的展示名次**，与表格「排名」列逐行相同。

> ⚠️ **这是 v1.15.0 的消重项**：这段逻辑此前只长在 `build_ranking_cells` 里。结算若另写一遍，一旦两处口径漂移就会出现「榜上显示第 1 名、奖金却按第 2 档发」。所以抽成 `ranks_for(rows)` 由两边共用，`test_ranks_for_matches_table_column` 钉住一致性。

#### 月份：缺省=上个月 + 必须已结束 + 跨年回退（`battle_report_parser.settle_month_range`）

```python
if month is None:                       # `/结算` `/重置结算` 不带月份
    month = 12 if now.month == 1 else now.month - 1   # 上个月
year = now.year - 1 if month > now.month else now.year
```

- **缺省 = 上个月**：没人会想结算一个还没过完的当月，「不写月份」的自然含义就是刚过完的那个月。1 月的上个月是 12 月，**由下面那句回退顺带处理**，不用另写一套跨年逻辑（`12 > 1` → 去年）。因此缺省目标**永远不会是当前月**，也就永远不会撞上「当月拒结」那道挡板。
- **`/重置结算` 用同一个函数**取 key —— 重置的目标月份必须与结算时算出的 `key` 一致，否则删不到东西。

- **当月一律拒绝**：`settle_month_range` 只做回退、不做校验（它无法区分「本月」与「回退后仍是本月」），**调用方 `main.settle` 必须自己挡**：`if date_to >= today: 报错「X 月尚未结束」`。这同时挡住最危险的路径 —— 9 月里手滑跑 `/结算 9月`，若不挡会静默落到**去年 9 月**去结算。
- 回执（`stats.format_settlement`）**必须回显年份**（「2026年7月」）：`/结算 十二月` 在 9 月落的是去年 12 月，只写「12月」会误导。
- ⚠️ **跨年只在 `/结算` 生效**。`month_range` 仍然**没有年份参数**（恒取 `now.year`），所以 `/排行 十二月` 在 1 月查的是**今年** 12 月，看不到去年 12 月的奖金列。这是既有的 `month_range` 年份缺口，v1.15.0 **未扩大改动面**去修（见 §10）。

#### 覆盖重算

`database.set_settlements(home_team, [(month, entries), ...])` 在**单一事务**中逐月先 `DELETE` 本队该月旧行、再 `INSERT` 新快照；`set_settlement` 单月接口委托它。任意写入错误或取消则全部回滚，其他队和其他月份不变，schema v19 不变。

- `settle` 先校验所有月份均已结束，再查询各月榜单和旧记录；准备全部结果成功后才写库，查询失败不写任何月份。
- 空榜月份跳过并回执，不删除该月原有快照；全部为空时不写、不发公告。
- 重跑按月份覆盖，默认名次数仍为 4；奖金公式、封顶、排名及边界并列截断不变。
- 结算只写本队，按 home_team 跨群统计，不能按群号筛榜。奖金不改变排行数字。

#### QQ 群公告与群内 @ 提醒 ★v1.22.0

每次管理员成功保存至少一个月份后，使用当前事件的 bot、self_id 与群号调用 `_send_group_notice` **一次**，即使获奖名单未变也发布；不能广播到本队其他群。公告正文 `stats.format_settlement_notice` 复用本次结算数据与 `_settlement_lines`，包含年份明确的各月明细/合计、每人跨月领取合计与总额，提醒向战队管理员领取。仅包含成功写入的月份，跳过月份在群消息回执说明。

- 平台调用开启弹窗和确认收到，关闭改群昵称引导、不置顶。需要机器人 QQ 本身具备公告发布权限，插件管理员身份不能代替平台权限。
- API 用 `asyncio.wait_for` 限时 20 秒，不自动重试；失败与超时分别报告「结算已保存，公告发布失败/结果未确认」，不会撤销奖金快照或把成功结算误报为失败。未支持 OneBot 的平台不调用 QQ 扩展接口。
- 普通成员查询不写快照、不发公告、不查排行。
- 另保留群消息中的 `At` 领奖提醒，按下述旧规则触发，并在一次指令中合并、去重姓名；获取 QQ 失败只降级为文字 @，不能影响已发公告和结算回执。

**群消息 @ 的触发条件只有两种**（`stats.settlement_awards_changed`，不控制 QQ 群公告）：

| 场景 | 是否 @ |
|---|---|
| 该月**第一次**结算（库里查不到旧记录） | ✅ @ |
| 重跑，但 `(名次, 获奖人)` 列表变了（追加名次 / 缩回前 4 / 有人被反超） | ✅ @ |
| 重跑，名单与名次**一模一样** | ❌ 不 @，回执提示「获奖名次未变」；QQ 群公告仍发布|
| 非管理/群主（只读查询） | ❌ 不 @（见下节）|

- **比对键是 `(rank_no, player)`，不含奖金**：奖金由总积分派生，事后补录战报让积分微调、名次却没动时不该再 @ 一次全群。这是刻意选的（见 §10.4）。
- **读旧记录必须在 `set_settlements` 之前**：写完再读拿到的是自己刚写进去的，永远比不出变化。
- **@ 的是 `users.name` 而不是参赛ID**：榜单的 `player` 是 `COALESCE(u.name, d.player_a)`（M-03），所以 `get_qq_ids_by_names` 按 `users.name` 查。
- **@ 不出来就退化成字面「@名字」**：没绑定角色、绑了角色但没存 QQ 的成员（`users.qq_id` 为空）没有可 @ 的目标，降级成纯文本 —— 一行字面 @ 好过整条公告不发。
- **只在 QQ 平台真弹提醒**：`At` 是消息组件，非 QQ 平台（如 WebChat）渲染成什么由平台适配器决定，插件不做平台判断。
- **文案在 `stats.settlement_announcement`**，返回 `[("text", …) / ("at", 名), …]` 的**分段**而不是成品字符串 —— 拼成字符串就只剩字面的「@名字」，必须让 `main.py` 翻译成 `At` 组件。`stats.py` 不依赖 AstrBot，故只描述「哪一段要 @ 谁」。

#### 只读查询：同一个命令的第二种模式 ★v1.15.0

`/结算` 对**非管理/群主**开放为**纯查询**，支持多月，只读不写、不发布公告：

- 走的是**同一条命令的另一个分支**，判据是入口处的 `_is_manager(event)`（与 F-20 等管理命令同一个判定），**不是**新命令、不是新参数。
- **只读 `settlements` 表**（`database.get_settlement_entries`），**不重算、不覆盖**：查到的就是当初结算那一刻的快照，之后榜单怎么变都不影响。这是刻意的 —— 重算会绕过 `set_settlement` 的覆盖语义，等于把「发过就算数」变成「随时可被任何人改写」。
- **未结算的月份只回一句「该月尚未结算」**，**不预览**「如果现在结算会发多少」。预览要把 `get_player_ranking` → `ranks_for` → `rank_bonus` 整条写路径跑一遍，等于把发钱逻辑暴露给所有群员当查询用；用户明确选择不预览。
- 回执抬头是「📋 … 结算**查询**」；v1.17.8 删除重复解释只读状态的尾注，与写路径的「⚔️ … 结算**完成**」**刻意不同形** —— 一字不差的话非管理员会以为钱刚发出去。
- 名次数那行两边不同也是刻意的：写路径回显管理员要的 `reward_ranks`，读路径只有库里实际存了几行（`len(entries)`）。**行体与「合计发放」逐字相同**（共用 `stats._settlement_lines`），`test_format_settlement_view_rows_match_settlement_receipt` 钉住。
- **`settle_month_range` 两条路径共用**（它在分叉之前调用）：读路径必须算出**同一个 `key`**，否则查不到管理员刚写进去的那份。所以 1 月里非管理员跑 `/结算 十二月` 查的是**去年** 12 月 —— 与管理员结算的是同一份，这是对的。
- **只有「当月未结束」的校验是写路径独有**：读路径查本月不拦，直接回「尚未结算」—— 本月本就不可能结算过，挡它只会让人白跑一趟还看不懂为什么。

#### 重置结算（`/重置结算`，管理/群主）★v1.15.0

把某个月**打回未结算**：删掉该队该月在 `settlements` 里的全部行，别的什么都不动。

- **只删不补**。`set_settlement` 里那句 DELETE 是「重算前先清空」的中间步骤，`clear_settlement` 把它单独暴露出来当**终点**用。
- 效果是**三个口一起回到未结算的样子**：`get_settlement` 空 dict → `/排行` 少一列奖金（14 列）；`get_settlement_entries` 空 list → `/结算` 回「该月尚未结算」；`settlement_awards_changed([], entries)` 为真 → 重新结算会**重新 @ 一遍获奖成员**。
- **该月本来就没结算过**（返回 0 行）不是错误，只回一句「无需重置」—— 管理员连点两次、或对上个月跑一次，都是正常操作。
- **不受「当月未结束」校验**：重置一个还没结算过的月份本来就无事发生，多一道挡板只会让人白跑。这与写路径 `/结算` 的校验**刻意不同**。
- **权限是硬拦**：非管理/群主直接拒（不像 `/结算` 那样有只读分支）。它是纯破坏性写操作，没有「只读版」可言。
- **参数解析复用 `_parse_settle_args`**，取出的名次数直接丢掉 —— `/重置结算 7月 12` 与 `/重置结算 7月` 等价。`_parse_month_filter` 用不了（正则末尾锚定，见上）。

#### 接口

| 位置 | 签名 | 说明 |
|---|---|---|
| `stats` | `rank_bonus(rank, total_points) -> float` | 公式唯一实现 |
| `stats` | `ranks_for(rows) -> list[int]` | 展示名次，与表格共用 |
| `stats` | `_settlement_lines(entries) -> list[str]` | 两个回执**共用的行体 + 合计**（唯一实现） |
| `stats` | `format_settlement(home_team, year, month, entries, reward_ranks) -> str` | **写路径**回执（⚔️「结算完成」） |
| `stats` | `format_settlement_view(home_team, year, month, entries) -> str` | **读路径**回执（📋「结算查询」抬头） |
| `stats` | `build_ranking_cells(rows)` | `any("bonus" in r for r in rows)` 为真才加第 15 列 |
| `database` | `set_settlement(home_team, month, entries)` | 单月兼容接口，委托 set_settlements |
| `database` | `set_settlements(home_team, settlements)` | 单事务覆盖本队多月，异常/取消全部回滚 |
| `stats` | `format_settlement_notice(home_team, settlements)` | 本次各月明细与每人领取合计，生成 QQ 群公告正文 |
| `database` | `clear_settlement(home_team, month) -> int` | 只 DELETE、不 INSERT，返回删掉的行数；0 = 本来就没结算过（`/重置结算`） |
| `database` | `get_settlement(home_team, month) -> dict[str, float]` | `{玩家名: 奖金}`；未结算 → **空 dict**（只服务 `/排行` 的奖金列） |
| `database` | `get_settlement_entries(home_team, month) -> list[dict]` | `[{rank_no, player, total_points, bonus}]`，`ORDER BY rank_no`；未结算 → **空 list**（服务只读 `/结算`，也充当结算公告的「旧记录」基准） |
| `database` | `get_qq_ids_by_names(home_team, names) -> dict[str, str]` | **展示名 → qq_id**，`qq_id` 为空或查不到的**不返回**；按 `users.name` 查（见上节） |
| `stats` | `settlement_awards_changed(old_entries, new_entries) -> bool` | 获奖名次变没变（仅控制群消息 @，不控制 QQ 群公告） |
| `stats` | `settlement_announcement(names, period) -> list[tuple[str, str]]` | 公告分段（`text` / `at`），由 `main.py` 翻译成 `At` |
| `stats` | `format_settlement_repeat() -> str` | 名单没变时的简短提示 |

> ⚠️ 两个 `get_settlement*` **不是重复**：前者是 `{名字: 奖金}` 的查表（给榜单贴第 15 列），后者是**有序明细**（给 `/结算` 回执逐行念）。合并任一种都会让另一边多绕一圈。注意后者的 `total_points` 取自 `settlements` 表（`DECIMAL(10,2)`，**已截断到 2 位**），与榜单的实时值可能有末位差 —— 这正是「快照」的应有之义。

> ⚠️ `get_settlement` 返回空 dict 时调用方**不要给 rows 加 `bonus` 键** —— 这正是「仅已结算月份显示该列」的开关。加了键就会给所有月份都渲染出一整列 0。`/排行 全部` 同理不加。

#### 未覆盖 / 已决定的边界

- **并列跨奖励边界时按行位置截断**：`/结算 7月 4` 遇到第 4、5 行同为展示名次 4 时，第 4 行拿满 50、第 5 行没有（截断依据是 `enumerate` 的行位置，不是名次）。见 §10。
- **`_parse_settle_args` 不按位置解析**：正则 `_TOKEN_MONTH_RE.fullmatch` 逐个 token 试，月份去重为列表，纯数字 token 当唯一名次数 → `7月 12` 与 `12 7月` 都认。**不能复用 `_parse_month_filter`** —— 它的正则**末尾锚定**，`/结算 7月 12` 里月份不在末尾会解析不出。
- **`min_games` 门槛照旧生效**：只踢馆不打友谊的玩家不进榜（M-13 边界），自然也不参与结算。

---

### M-15 QQ 申请审批 ★v1.18.0

- **平台入口：** AstrBot `aiocqhttp` 将 OneBot request 转为 `AstrMessageEvent.message_obj.raw_message`；高优先级 `RequestReviewFilter` 接收 `friend`、`group/invite`，以及严格匹配的原始私聊 QQ 邀请卡。卡片须经 get_version_info 确认为 SnowLuma 后才能建立申请；忽略 `group/add`、已注明邀请其他人的事件、notice、不完整请求和其他平台。
- **通知：** QQ、昵称、验证消息；邀请附群号/群名。可选资料查询最多等待 3 秒，失败仍转发号码。通过原机器人连接 `send_private_msg` 发给有效 `super_admin`，使用文本消息段，flag 不出现在通知中。
- **回执：** 消费申请/审批事件后用 `event.send` 直接私聊发送结果；不能在 stop_event 之后仅 yield 结果，否则 AstrBot 调度器会跳过回复阶段。
- **授权：** 仅该超管在 QQ 私聊中可审批、查列表或刷新申请；AstrBot 管理员、战队管理员、群主/群管身份均不提供此权限。收到请求只转发，绝不自动同意。
- **选单：** 优先使用已发送通知的 message_id 绑定引用，同时读取原始 OneBot reply 与 AstrBot Reply，避免组件被丢弃后误当无引用。ID 变化时优先核验 AstrBot 已取回的通知，否则通过原始 ID 调 get_msg；只接受原机器人发给当前超管的私聊通知，完整匹配已保存全文。v1.18.0 旧记录无全文时核验固定抬头、编号、机器人/申请人/群号。可发送 `同意/拒绝 八位编号`。无引用/编号时仅在当前连接恰好一条 pending 时处理。引用不认识、编号与引用冲突或跨平台/机器人时拒绝，不回退到其他申请。
- **接口：** 原 request 的 flag 原样交给 `set_friend_add_request` 或 `set_group_add_request`，群邀请带 `sub_type=invite`。SnowLuma 邀请卡作为独立来源，从经过 JSON/URL 校验的 groupcode/msgseq 按其 formatGroupRequestFlag 生成 `slreq:1:msgseq:groupcode:2:0`，不修改旧记录 flag，不将旧编号自动转向新申请。所有动作携带原 `self_id` 路由，操作由当前事件对应的 bot 执行。
- **存储：** `data_dir/request_reviews.json`，独立于 MySQL/schema v18；按平台 ID + self_id + kind + flag 去重。原子替换保存，磁盘写入失败不能提前执行审批；损坏/未知格式不覆盖原文件。
- **状态：** pending → processing → approved/rejected。先持久化 processing 再调用平台；并发/重复回复不会再次调用接口。显式接口失败回 pending 允许重试；TimeoutError/OSError（包含 aiocqhttp 的 NetworkError）、任务取消或恢复 processing 时转 uncertain，需到 QQ 核实。成功后写盘失败也不允许直接重复执行。
- **QQ 已处理结果（v1.18.2）：** 仅入群请求在明确匹配 `OIDB error 120162004 on 0x10c8_1/2: already agree msg by self` 时同步 approved，并以 INFO 记录。即使本次点“拒绝”也按 QQ 的实际已同意结果保存并告知无法再拒绝；不将其他错误/好友错误当成功。已处理记录的重复回复显示实际结果，不再次调用 API。
- **邀请人结果通知（v1.18.4）：** 群邀请的 QQ 审批结果已确认且 approved/rejected 已落盘后，通过原连接 `self_id` 私聊原 `user_id`，文本段告知实际同意/拒绝及群号。QQ 明确已同意时按 approved 通知，即使本次超管选择拒绝；不泄露 flag、超管 QQ 或原验证消息。好友申请不发送入群结果，失败/未知结果/写盘失败不发送结果。重复回复、并发审批、重启不会补发旧结果。发送等待最多 10 秒，异常写入 AstrBot 日志并在超管回执提示手动告知，不改变已落盘的审批结果、不重新调用审批接口；通知取消仍保留实际处理状态。结果通知为一次发送，进程退出或发送异常时需人工告知，不保证 QQ 实际送达。
- **原始邀请卡（v1.18.2）：** 自动入口只读取实时 `message/private/friend` 顶层 json 段，sender 非机器人，self_id 匹配，有正整数 time；app 为 com.tencent.qun.invite 或 com.tencent.tuwen.lua，meta.news.jumpUrl 必须是 `mqqapi://group/invite_join`，groupcode/msgseq 唯一、为正且不超过 JS 安全整数。拒绝群聊/临时会话/自发/转发节点/普通分享/错误 JSON 或 URL；历史恢复仅由下述超管命令触发，不自动审批。
- **重新邀请（v1.18.2）：** 新卡片序号产生新编号；同连接+机器人+群+邀请人的较旧 pending 标为 superseded，保留原 flag 和记录，旧编号只提示处理新通知。已确认/结果未知/处理中状态不被新卡片覆盖。重复卡片及同 flag 的 request 不重复通知；较旧卡片不覆盖新卡片。已有相同 flag 的 pending 首次收到原始卡片时刷新一次通知。source/request_time 为可选新字段，旧存档可直接加载。
- **错误反馈（v1.18.1）：** 由入口注入 AstrBot 插件 logger，确保审批异常进入后台日志；失败回复只展示平台 wording/message/msg 或 retcode，去掉原 flag，不直接发送整段 API 响应。不改写 flag、不猜测其他请求重试；编号处理失败须结合平台实际报错定位。
- **恢复：** 超管私聊 `/申请列表` 查看当前连接的 pending/processing/uncertain，支持编号回复；通知失败保留申请，重复上报可以重发通知。超管配置为空时不转发、不审批。
- **手动找回（v1.18.3）：** 超管私聊 `/刷新申请 [八位编号]`；仅当前连接 pending 群邀请可触发，先确认 SnowLuma，再按最近顺序读取最多 10 位已知邀请人的最近 100 条 `get_friend_msg_history`，每次读取超时 10 秒。兼容 v1.14.11 `sanitizeMessageEventForApi` 删除 post_type/self_id 的返回形式，只在当前连接的历史响应中补齐缺失值，显式冲突仍拒绝。复用原始卡片校验，并严格匹配邀请人和待处理群；每群只取时间最新的卡片，同秒不同序号无法确认先后时不猜测。找回后独立生成通知/编号并保留旧 flag；相同卡片可重发通知但不新增记录。查询期间旧申请已被处理时不恢复；processing/uncertain/approved/rejected 不作为恢复入口。刷新并发互斥，不调用审批接口；查询失败保留旧状态，通知失败保留找回记录供列表核对。
- **兼容依据：** 参考 `AstrBot/astrbot/core/platform/sources/aiocqhttp/aiocqhttp_platform_adapter.py` 请求转换，以及 `SnowLuma/packages/onebot/src/event-converter/to-request.ts` 和 `actions/request.ts` 的事件/接口字段。
- **已知后端限制：** QQ `120161001 / handle async message fail` 仍属实际失败，不能直接猜为过期或已处理。v1.18.2 参考 SnowLuma v1.14.11 `msg-push/decoders/friend-message.ts` 的邀请卡审批序号说明及 `modules/request-actions.ts` 的 canonical handle 契约，补上实时卡片独立入口；v1.18.3 增加超管手动找回。历史中没有对应邀请卡、超出最近消息窗口或 QQ 已不接受该请求时仍需重新邀请；不自动用其他卡片/其他请求重试旧编号。模拟接口验证不能替代真实 QQ 验证。旧版未提供 invited_id 时，普通 group/invite 事件本身无法识别邀请其他成员。平台 get_msg 无法取回引用且无有效 Reply 内容时仍需按编号选单。

---

## 6. 功能清单

> 表格中「依赖口径」列指向 §5 的横切机制 —— **改动该功能前必须先读那些口径。**

### 域 A：排表与制表（不落库 duels）

| 编号 | 命令 | 入口 | 行为 | 依赖口径 | 落库 |
|---|---|---|---|---|---|
| **F-01** | `/排表 [规则]` + 名单 | `lineup_cmd` / `_prepare_lineup` / `lineup.parse_lineup` / `generate_template` | 解析 `队伍名: 成员1 成员2` 名单；首行非名单则视为规则；两队各自随机洗牌后按下标配对，生成第一轮 `0:0` 占位 + 空第二轮；人数少的一侧用 `TK` 占位 | M-01、M-02(校验群)、M-10(输出) | `teams`（覆盖式） |
| **F-02** | `/第N轮 [玩家A [比分] 玩家B]` | `round_cmd`（`RoundCommandFilter` 自定义过滤器）/ `lineup.build_next_round` | 读群聊最近一条战报，追加第 N 轮（N≥2，数字或中文）。完整动态指令匹配即可自定义唤醒，不再二次要求 @/全局前缀标志；平台前置权限与群禁用仍生效；运行期使用稳定注册身份或解包后的函数名识别动态处理器。无参数 → 从上一轮及本轮的空闲存活选手中随机配对（见下）；有参数 → 指定对阵或直接记比分 | M-04(胜者需非 0:0)、M-10(读群历史)、队对齐(见下) | 无 |
| **F-03** | `/记录 玩家名 比分 [对手]` | `record_cmd` / `lineup.record_from_info` | 找该选手**最后一场未记录**的 `0:0` 对阵填入比分；指定对手且无未记录对阵时，在最新轮次插入新对阵。比分支持 `2:0` 或紧凑 `20` | M-04、M-10、队对齐(见下) | 无 |
| **F-38** | `/自动记录 on`、`/自动记录 off`，别名 `/auto` | `set_auto_record` / `auto_record_score` | OneBot 群成员设置本群开关。开启后按名片或 QQ 绑定填入唯一待记对阵 | M-04、M-10、平台「记录」或「自动记录」权限 | `group_auto_record` 设置 |
| **F-38** | LLM 工具 `battle_report_lineup(lineup_text)` | `lineup_tool` / `_prepare_lineup` | 与 F-01 共用完整排表流程；按当前群保存名单，成功只直发一份原文并返回 None，错误文本交回模型。仅在用户明确要求并给出双方名单时调用；私聊/禁用/数据库检查不可绕过 | M-01、M-03、M-10、M-11 | `teams`（覆盖式，不写战报） |
| **F-39** | QQ 官方群 `/友谊等车`（兼容 `/等车`、`/蹲车`）、`/进队等车`、`/发送群号`、`/离队`、`/解散`（兼容 `/解散队伍`）、`/我也要等车 [车号]`、`/跑路了再见 [车号]`、`/人齐了发车 [车号] 群号`、`/再开一车`、`/等车ID 参赛ID`、`/友谊等车帮助`（兼容 `/等车帮助`） | `official_queue_cmd` / `WaitingQueues` | 官方群多车合并面板优先显示已关联角色名、4分钟房间广播、10分钟独立清理及首次满3人一次性重计时、满员超时未入新车可补发一次群号和名单、发车后独立发送参赛名单、入退队/满员/发车/解散定向提醒、每日车次编号；原账号关联见 F-40 | M-01、M-03、M-09、M-10、M-11 | 原子 JSON；身份 SQL 见 F-40 |
| **F-40** | `/等车ID 角色或参赛ID`、`/确认关联 确认码`、`/解除官方关联` | request_official_link / confirm_official_link / revoke_official_links / _identity_qq | 原 QQ 确认 OpenID 对原用户的关联；两端同一原 QQ 身份和已有全部插件权限；保留原 QQ/角色/参赛 ID，支持即时撤销，不信任旧 JSON 展示关联 | M-02、M-03、M-10 | official_user_accounts / official_link_requests；schema v20 |
| **F-41** | QQ群命令与默认对话隔离 | OfficialQueueFilter / official_queue_cmd / command_guard | 群内斜杠命令及已注册裸命令不回落默认LLM；保留插件分发、原参数及普通聊天，不依赖chat前缀 | M-10 | 不写数据库/队列 |
| **F-55** | 指令大小写兼容 | `_letter_aliases` / `_strip_command` / `platform_policy.match_command` / `_auto_record_action` / `official_queue.parse_command` | 普通命令和自定义入口接受大小写混输，每条消息按对应标准指令分发一次 | M-03、M-10、F-42 | 沿用原指令的数据操作 |
| **F-56** | `/绑定MC`、`/解绑MC`、`/我的MC`、`/MC` | `_mc_command`、`mc_arena.MCClient`、`chart.make_mc_image` | 在主群绑定或切换个人 MC ID，跨队共享，查询累计及本月战绩、本月 D.P 走势，查询按群排队、按实例限制历史请求频率 | M-02、M-03、M-10、M-11 | mc_bindings、mc_profiles、mc_battles、mc_player_battles |
| **F-57** | WebUI「MC 对局」 | `WebManagement.mc_battles`、`Database.get_webui_mc_battles`、`loadMC` | AstrBot 管理员只读查询 MC 对局，按双方账号或月份筛选、按时间排序、分页 | M-08、M-09、M-11 | mc_battles、mc_player_battles |
| **F-42** | 平台默认权限／平台指令配置 | platform_policy / PlatformCommandPermissionFilter / official_queue_cmd | QQ官方、SnowLuma/OneBot及其他平台默认配置直接展示并可编辑，连接专属规则首个精确匹配优先；前置静默过滤、动态轮次和AI工具共用权限，其他插件保留 | M-10、M-11 | 插件配置，无SQL或队列迁移 |
| **F-43** | `/呼叫全体` / 呼叫全体按钮 | OneBotCallAll / _call_all_onebot / WaitingQueues.execute / F-52 | 默认由SnowLuma发送原生@全体友谊邀请，官方文字命令默认静默；按钮改为回调无@，详见F-52；同群30分钟持久化冷却，成功回执后存档，失败／超时／取消不占冷却且不补发；手动开放官方时保留原面板与隐藏按钮规则 | M-01、M-10 | 独立onebot_call_all.json版本1；原官方JSONv2可选call_all_until，无SQL迁移 |
| **F-44** | AstrBot 后台战报核对 WebUI | ComparisonWebUI / ComparisonJobs / report_site / report_comparison | 固定站点完整分页，请求至少间隔 5 秒。按战队和月份核对，支持原文、进度、取消、历史与 JSON。比赛日期和发布日期分别校验，完整抓取后发布结果 | M-01、M-02、M-04、M-09、M-10 | report_comparisons 任务 JSON，完整抓取后调用 F-45 |
| **F-45** | 云端战报 Tab／拉取归档 | archive_cloud_reports / get_cloud_reports | 网站 ID 主键事务 UPSERT、首次/最近抓取时间、独立查询分页；不导入本地统计 | M-01、M-02、M-10 | cloud_battle_reports；schema v21 |
| **F-46** | 本地战报 Tab／勾选发送到 QQ | get_webui_local_reports / QQReportDispatch | 移除顶部介绍标题区并直接呈现功能Tab；本地默认首Tab、全部/友谊/踢馆分页、列表全文/直接复制、全宽等高/稳定滚动条、查询战队胜负筛选及容器外侧分页/滚动页码直跳、混合跨页勾选；自定义QQ或目标队指定管理员、预览确认、OneBot私聊合并转发、逐包回执/停止/受限重试 | M-01、M-02、M-09、M-10 | 本地 SELECT；report_dispatches 原子JSON；不改变 export_sent |
| **F-47** | 自动独立战报管理入口 | standalone_web / scripts/export_report_webui.py / webui_standalone | 现有后台端口自动挂载/battle-report/，冷启／热安装／停用清理；原账号及2FA、401不重放；可选静态导出／Nginx | M-09、F-44、F-45、F-46 | 不新增端口／配置／账号；只公开6个静态资源 |
| **F-52** | 原生呼叫回调按钮及群映射 | QueueCallbackHooks / _queue_call_all_callback / mapped_group | type1不发送指令或@，可信SDK接入、按显式双端群映射、一次互动回应、目标账号及权限复核，与手动命令共享冷却和新面板隐藏 | M-10、F-39、F-42、F-43 | 新配置official_queue_call_all_routes；复用OneBot JSONv1与官方JSONv2，无SQL迁移 |
| **F-54** | WebUI 同步官机 OpenID | `WebManagement.official_sync` / `sync_official_mappings` / `import_official_bindings` | 仅 AstrBot 后台管理员可对当前战队操作。通过 SnowLuma 群列表和群成员核对数字群号及 QQ，调用增强插件当前实例公开 API，仅读取已配对群及已确认成员。按 AppID 导入群和现有角色，事务重查归属，重复导入幂等，冲突保留原绑定 | M-02、M-03、M-10、F-49 | v23 新增 `official_group_accounts`，角色继续使用 `official_user_accounts` |
| **F-53** | `/更新先行包 [官网补丁链接]`、`/下载先行包`、后台「先行包」 | `update_superpre` / `download_superpre` / `SuperPrePackages` / `superpre_status` | OneBot 超管启动更新后从萌卡 CDN 流式拉取 `.ypk` 并校验发布缓存，后台管理员可查看进度。群内请求先发回执，再核对已发或待确认的当前补丁。文件仍在时提示查看，已删除时重新上传，查询失败时提示重试。分块传到 SnowLuma 并收到群文件回执后记为已发 | M-01、M-03、M-09、M-10、F-42 | `superpre/state.json` 与按 SHA-256 命名的补丁缓存，进度只存内存 |
| **F-51** | 每日友谊胜场检查和日期更正 | friendly_audit / get_daily_friendly_counts / get_daily_friendly_reports / move_daily_friendly_report / ComparisonWebUI | 默认北京时间本月，按日期与对手统计双方各最多 3 胜。明细展示更正后的正文，按需查看提交原文。改期前检查目标日期双方预计胜场，保存时重新校验 | M-02、M-07、M-09、M-12、F-47、F-48 | 本地友谊 matches 比赛日期和指纹在同一事务更新 |
| **F-50** | 一周会话与HTTPS访问 | WebAccounts / StandaloneFrontend / setup_report_https | 战队7天摘要会话跨重启恢复／持久撤销、管理员原Cookie及登录类型恢复、公网TLS保护、仅IP证书／代理配置生成 | M-10、F-47、F-48 | 原子JSON会话摘要；可选主机证书与Nginx配置，无schema变更 |
| **F-49** | WebUI用户／队伍／队员管理 | WebManagement / ComparisonWebUI / get_webui_users / get_webui_teams / get_webui_members / get_webui_players | 仅核心后台身份，战队／管理员及群概览、管理员成员候选／可移除标签／单QQ手动兜底、角色资料／QQ与已有参赛ID绑定管理、只读查看跨队共享的 MC ID、搜索分页及并发修改检查 | M-02、M-03、M-10、F-48 | 复用team_admins/users/player_ids/mc_bindings及原身份锁；无schema迁移 |
| **F-48** | 战队管理员密码／QQ登录码 | WebAccounts / StandaloneFrontend / ComparisonWebUI / report_web_login | 管理员授权自动建号／旧名单补齐、本人私聊获取独立初始密码及8位一次性码、当前QQ授权战队全服务端检查、私有会话不兼容核心JWT、撤权及发送分包复核 | M-01、M-02、M-09、M-10、F-47 | web_accounts.json 凭据哈希／初始密钥及7天会话摘要；码仅内存；原team_admins只读，无schema迁移 |

**共同约束：**
- 三者都只**回发新文本**，用户需再 `/发送` 才入库
- 对阵行按队伍对齐：`team_a` 的选手一定在左侧（`_align_team_order`）
- 输入按行处理，**单行失败不影响其余行**

**F-02 自动匹配（v1.17.7）：**
- 按上一轮与目标轮的对局顺序更新两侧选手的最后赛果：胜者可再次匹配，败者及非零平分双方淘汰；本轮已经出场不代表不能再匹配。
- 上一轮及本轮仍有 `0:0` 对局的双方暂不入池；用户 `/记录` 填分后，下一次 `/第N轮` 根据最新文本重算。
- 两队分别以 ID 记录状态、去重，跨队同名不互相排除；每次生成中同一选手最多出场一次。
- 只生成 `min(双方空闲人数)` 份对阵，不补 TK；没有可配对选手时返回原文、不给草稿追加对局，有未完赛则提示先完成。
- 显式指定对阵的分支继续支持手工追加；不改变战报解析、胜负统计或数据库。

### 域 B：提交与入库（唯一写入口）

| 编号 | 命令 | 入口 | 行为 |
|---|---|---|---|
| **F-04** | 直接发单份战报，或 `/发送`（别名 `/战报`） | `auto_submit_report` / `submit_report` → `_submit_report` | 友谊赛与踢馆按首行分流。两条入口共用解析、校验、写库和回执。失败标注原因并附已取得的战报文本，重复提交附可用的原记录 ID |

自动入口仅接收成员直接发出的单份纯文本。`SingleReportFilter` 识别战报首行及正文结构，`split_reports` 必须正好拆出一份。OneBot 同时检查原始消息段，引用、合并转发或附件走显式 `/发送`。两条入口共用平台「发送」权限以及以下校验。

**流程与逐项校验（顺序即代码顺序，改动时勿插队）：**

1. 无群号立即拒绝私聊；随后 `_group_check()` 检查数据库就绪与群启用。
2. 本群属性必须为战报群，必须已绑定战队；开启 `submit_requires_admin` 时额外 `_is_manager` 校验。
3. 显式指令的粘贴内容可随前置检查失败回执返回。授权成功后才读取引用消息，无正文时按缺少内容或引用读取失败给出具体提示。自动入口在群禁用、数据库未就绪或群用途未匹配时保持静默。
4. 自动入口交付单份纯文本。显式指令优先从引用消息提取（含合并转发、节点内多报），否则 `split_reports` 拆分粘贴文本。
5. 逐份解析，失败不阻断其他份。友谊赛与踢馆按首行分流。两侧选手之间的独立两位数字（如 `02`）缺少比分冒号时视为格式错误，拒绝该份战报。自动入库和 `/发送` 共用此校验，失败回执附原文及对应行号。
6. `home_team` 只取本群绑定战队。
7. 每份独立校验，失败返回结构化原因并继续处理其余记录。
8. **战报的两侧队标之一必须包含本群绑定战队**，否则阻止（v1.12.15 新增；踢馆报即 `home_team ∈ (team_a, team_b)`，同一段代码成立，无需分支）
9. **对局数 < `min_duels`（配置，默认 3）直接拒** —— **踢馆报豁免**（踢馆天然只有 1~5 局，`min_duels` 默认 3 会误杀）
10. **胜负未定（`winner is None`）拒录**，并列出未填比分的对局（踢馆报列出的对局不带轮次前缀）
11. **内容指纹已存在 → 拒收**（`DuplicateReportError`，提示已有 ID），见 §5-M12
12. `report.group_id` 取本群号，写入 `matches`、`duels` 和 `player_ids` 使用单事务。写库异常在服务器记录诊断，回执提供安全的用户提示。
13. 成功回执包含 ID、对阵、胜负、逐场结果。踢馆用 `lineup.format_raid_results` 按提交方战队视角展示。失败回执按原批次顺序显示编号、原因和该份原文。成功与失败分别发送，SnowLuma 多份回执按合并转发方式打包。

**依赖口径：** M-01、M-02、M-03、M-04、M-05、M-06、M-07、M-10、M-12、**M-13（踢馆）**

> 提交成功后回复 `ID`，这是 `/战报删除` 的唯一凭据。改动时不要动这个 ID 的位置。

### 域 C：查询与统计

| 编号 | 命令 | 入口 | 行为与口径 |
|---|---|---|---|
| **F-05** | `/排行 [个人\|队伍\|全部] [X月]` | `ranking` | 见下方详解 |
| **F-06** | `/战绩 [玩家名] [X月]` | `record` | v1.21.0 竖版图片与内嵌同月份趋势（见 M-09）；无名字 → **战队总战绩**（`get_home_team_record`，按 `winner`；另附踢馆积分 / 总积分 / 踢馆成功 / 守馆成功 / 守馆首轮）；有名字 → `resolve_role` 命中则聚合该角色全部参赛ID，否则按单个参赛ID（同上一组字段，走 `get_player_record(with_raid=True)`）。三条次数与排行末三列同源，在卡片中分别展示 |
| **F-07** | `/趋势 <玩家名\|队伍> [最近N天\|X月]` | `trend` | 三级回退：角色聚合 → 单个参赛ID → **按队名查**。默认无参数时展示**本战队**；左轴胜率按数据自动缩放（M-09），右轴累计场次独立 |
| **F-08** | `/导出 [已发送\|未发送] [踢馆] [玩家名] [胜场\|负场\|全部] [X月\|最近N天] [csv\|json]` | `export` | 见下方详解 |
| **F-09** | `/我的战绩 [X月]` | `my_record` | v1.21.2 综合、多个有场次 ID 明细及内嵌趋势均在同一张图中；按自己绑定的全部参赛ID汇总（含踢馆积分 / 总积分 / 踢馆成功 / 守馆成功 / 守馆首轮） |
| **F-27** | `/踢馆 [玩家名] [X月]` | `raid` | 无名字 → 本战队踢馆卡（踢馆成功 / 守馆成功 / 守馆首轮 / 踢馆成功含馆主 + 徽章 + 积分明细 + 合计）；有名字 → 该选手的踢馆卡。alias `/踢馆`、`/战报踢馆`。入口 `_require_home` → `get_raid_team_stats` / `get_raid_stats_for_players` → `stats.format_raid_record` |
| **F-28** | `/结算 [月份...] [名次数]` | `settle` | **双模式**。统一 `_require_home` 与 `_is_manager`；普通成员按月只读 `get_settlement_entries`，无写入和公告。管理员先校验所有日期 → 各月 `get_player_ranking(...team=home_team)`、`ranks_for/rank_bonus`、读旧记录 → `set_settlements` 单事务覆盖 → `_publish_settlement_notice` 本群发布一条含所有成功月份及每人合计的 QQ 群公告；群消息按名次变化发送去重 At。空月跳过、查询/写入失败无公告；公告失败不影响保存。默认上个月、前 4 名，上限 12；具体见 §5-M14。 |
| **F-29** | `/重置结算 [月份]` | `reset_settle` | **管理/群主**（非管理员硬拒）。把该月恢复成**未结算**：`_require_home` → `_is_manager` → `_parse_settle_args`（名次数丢掉，多月拒绝）→ `settle_month_range` → `clear_settlement`。删掉 0 行回「无需重置」而非报错；**没有「当月未结束」校验**（那是写路径独有）。见 §5-M14「重置结算」 |

**F-05 `/排行` 详解：**

| 分支 | 数据源 | 展示 |
|---|---|---|
| `队伍`/`战队`/`队` | `get_home_team_vs_opponents` | 对战各对手记录，每个对手附踢馆加点（`get_raid_points_by_opponent`；「只打过踢馆」的对手也会出现）（`get_team_ranking` 曾是死代码，已于 v1.13.0 删除） |
| `全部`/`所有` | `get_player_ranking(team=None)`，`limit=ranking_limit`(10) | 全战队个人榜，图片按 `ranking_image_max_rows`(30) 截断 |
| 默认（个人） | `get_player_ranking(team=home_team)`，**不限条数** | 只统计本战队选手，**全部队员不截断**。该月已结算则多一列「奖金」（v1.15.0，见 §5-M14）。**图片上方显示「战队战绩」表格**（v1.40.13，见下） |

**F-05 自动点评（v1.19.0）：**

- `ranking_ai_comment` 默认 true。查询和原图表/文字生成成功后先 yield 榜单，再由 `_ranking_commentary` 追加文本；v1.20.4 恢复图片和点评均使用 AstrBot 标准响应阶段。图片生成失败回退文字；查询失败、空榜、未绑定或禁群不调用模型。
- 模型继续由 `get_current_chat_provider_id(umo)` 解析，交给 `llm_generate`；无插件模型选择项。`ai_persona_id` 是插件全局通用人格配置，默认空，`_special=select_persona` 提供 AstrBot 人格下拉框。公共 `_ai_persona_prompt()` 不接收 event，用 `get_persona_v3_by_id` 读取显式选择的人格，包括内置 default。v1.19.2 起未配置/空白/[%None]/不可用人格或空提示词时，静默跳过点评且不解析模型；人格读取错误仅记日志。不回退全局默认人格，普通帮助也不追加点评引导。所有群和插件内 AI 功能共用该配置，不读取群会话人格、会话规则或聊天历史，不写会话、不提供工具或使用工具循环。模型接口需要 AstrBot 4.5.7+，人格按 v4.27.3 签名适配。
- 传入本次 home_team、范围和同一次查询的起止日期；个人表复用 `stats.build_ranking_cells` 的名次、积分、胜率、奖金，队伍表复用 `format_home_team_vs`，本队面板复用 `build_team_panel`。不新查排行，不修改排序、SQL、结算或字段公式，不传数据库行里的额外字段、QQ 关联字段、内部 ID 或连接凭据。
- v1.19.1 传入全部已展示条目，取消前 30 条采样；成功的全战队图片截断后只取实际展示条目，文字回退按文字展示条目处理。本队完整表仍照常显示所有成员。
- v1.19.2 点评观点与语气自由发挥，system_prompt 只使用插件人格；用户请求仅附排行数据与简短单段要求（100 字以内、不加标题、不分段）。输出不拼接标题，去除模型回显的「💬 排行点评」标题并合并空白；超过 160 字符时优先在句末收束，无法收束时加省略号。无需补充额外点评方向或猫娘口吻。模型生成过程限时 30 秒，无自动重试；有效人格下模型超时/错误/空回复另发简短提示，不把模型异常当成排行查询失败。取消传播并结束本次点评。

- **友谊积分 = 胜场 × 胜率(小数) = 胜场²/(胜场+负场)**，平局不计入分母。v1.14.0 前这一列叫「积分」，现改名为「友谊积分」，**只算友谊赛**
- **踢馆积分 / 总积分**（v1.14.0）：`总积分 = 友谊积分 + 踢馆积分`，**排序按总积分**
- 并列名次：`(total_points, wins, total)` 三者全同才并列 —— 唯一实现在 `stats.ranks_for`，`build_ranking_cells` 与 `/结算` 共用（v1.15.0 消重）
- 表格列（**14 列**，v1.14.0 定稿）：排名｜队员｜总积分｜友谊积分｜胜场｜负场｜总场数｜友谊次数｜胜率｜无双次数｜踢馆积分｜守馆成功｜守馆首轮｜踢馆成功
- **该月已结算**时末尾追加第 15 列「奖金」（v1.15.0）。开关是「行里有没有 `bonus` 键」（`any("bonus" in r …)`）：未结算的月份和 `/排行 全部` 都不加键 → 仍 14 列，行为逐字不变
- **加键与否的唯一实现是 `stats.attach_bonus(rows, bonus_map)`**：`bonus_map` 为空（= 未结算，`get_settlement` 返回 `{}`）时**一个键都不加**。⚠️ 这段以前直接写在 `main.py` 的 `/排行` 分支里且**无条件跑**，导致未结算月份照样长出第 15 列、整列 0；`build_ranking_cells` 侧的测试看不见这条接线，所以抽成纯函数由 `test_settlement.py` 钉住
- **所有列居中**（v1.15.0）：对齐方式来自 `stats.rank_aligns(ncols)` 函数而非定长常量（奖金列让列数在 14/15 之间浮动），文字表格与图片表格共用；`chart.draw_cell` 早有 `"center"` 分支，图片侧零改动
- `min_games` 过滤走 SQL `HAVING total >= %s`（**只看友谊场次** —— 只踢馆不打友谊的人不进榜，但可用 `/踢馆`、`/战绩` 查到）
- **LIMIT 在 Python 侧施加**：`get_player_ranking` 的 SQL 只留 `ORDER BY`、不留 `LIMIT`，合并踢馆后由 `stats.sort_ranking(rows, limit)` 截断 —— 否则 SQL 会在合并前把被踢馆积分顶上去的选手截掉

**F-05 图片上方「战队战绩」表格（v1.40.13）**

- 本队个人榜使用战队战绩表，由 `main.py` 默认分支提供 `panel` 数据。
- 表头横排 8 个指标，第二行显示数值。v1.40.14 起主标题下直接绘制指标表头，随后让战队战绩表与队员排名共享接缝。两张表共用较宽一张表的内容宽度，省略条数计入队员榜的高度。
- v1.40.15 使用统一的圆角外框、浅色表头与细分隔线。战队统计的数值使用大号字，队员表突出队员名和总积分，按实际名次给前三名的数字着色。列宽按该列实际使用的字体测量。

| 指标 | 数值 | 取自 `get_home_team_record` |
|---|---|---|
| 总场数 | 场数 | `total` |
| 守馆首轮 | 首轮积分 | `_ceil_div3(first_round)` |
| 守馆 | 守馆成功积分 | `_ceil_div3(hold)` |
| 踢馆 | 踢馆成功积分 | `attack_points` |
| 胜场 | 场数 | `wins` |
| 负场 | 场数 | `losses` |
| 胜率 | **1 位小数 + `%`** | `win_rate` |
| 积分 | 总积分 | `total_points`（`:`g，与表格「总积分」列同格式） |

- 唯一实现是 `stats.build_team_panel(record)`（纯函数，返回 `list[(label, value)]`）；`chart.make_ranking_image(..., panel=)` 只负责画，不懂语义 —— 与 `build_ranking_cells` → `cells` 的分工一致
- **面板不走 `build_ranking_cells`**：那 14/15 列的契约由它独占，掺进面板会破坏列数契约测试
- **`attack_points` 是复用来的，零额外查询**：`get_home_team_record` 内部本来就调了 `get_raid_team_stats`，只是把已有的 `raid["attack_points"]` 透传出来。在 `main.py` 里另调一次 `get_raid_team_stats` 会把整段 `_raid_infos` 重跑一遍
- **面板只在图片路径**：`ranking_image=false` 或图片渲染失败退回 `format_player_ranking` 时**没有面板**（见 §10.4）

**F-08 `/导出` 详解：**

| 维度 | 取值 |
|---|---|
| 格式 | 无 `csv`/`json` → **合并转发**（每份战报一个节点，逐字还原）；指定则输出文件 |
| 类型 | 缺省只取友谊（handler 将解析结果 kind=None 设为 friendly）；未加引号的 `踢馆` → `kind='raid'`。引号内的“踢馆”仍是玩家名 |
| 外发状态 | 缺省全部但分别打包，未发送在前、已发送在后；可显式指定 `已发送`/`未发送`，引号内仍是玩家名。`全部` 仅控制胜负范围，不覆盖状态选择 |
| 胜负 | 全部 / 胜场 / 负场 |
| 玩家 | 无 → 以 `home_team` 为参照（整场胜负）；有 → **以该玩家本人对局结果**判定（选手级口径，同一场可能同时命中胜/负） |
| 时间 | 月份 > 最近N天 > 本月 |

- 文件导出：先查 `get_export_rows`，再按比赛级过滤裁剪
- v1.19.4：`parse_export_payload` 返回独立 `kind`，类型筛选统一放在 `filter_report_outcome`，文件与转发均先筛类型再筛玩家/胜负。指定类型的文件导出也需查聚合战报取命中 ID；无人守馆的空对局战报仍可按整场胜负导出，不会误当成个人出场。未指定玩家时包含本队进攻和守馆的整场胜负；指定玩家沿用个人对局口径。默认本月、日期优先级、home_team 跨群范围与 SQL 均不变。趋势复用参数函数时传 `allow_kind=False`，不能吞掉其玩家名“踢馆”。
- 合并转发：`get_reports_for_export` → `lineup.report_to_text`，**头部逐字保留**（`raw_text`），对局段按 `seq` 双空格重建
- 单条上限 100 节点，自动分批
- **踢馆报同样可导出**：两条导出 SQL **刻意不加 `kind` 过滤**（`m.kind` / `d.owner` 随行返回）。CSV 新增「战报类型」（`踢馆`/`友谊`）与「防守方馆主」（`是`/空）两列；还原时 `owner` 为真 → 给右侧补 `(馆主)`、`round_no == 0` → 不输出轮次头

**战报发送状态（v1.20.0）：**

| 编号 | 命令 | 入口 | 行为 |
|---|---|---|---|
| **F-36** | `/标记已发送 <截止战报ID>` | `mark_export_sent` / `_mark_export_status` | 群内 `_require_home` → `_is_manager`；仅单个有效 ID，本队 id≤截止 ID 全部标记，不限数量/月份/类型 |
| **F-37** | `/标记未发送 <截止战报ID>` | `mark_export_unsent` / `_mark_export_status` | 同上，恢复未发送；重复执行幂等 |

- 状态持久化在 `matches.export_sent`，只代表人工确认外发，不代表入库或 QQ 平台投递状态；同队跨群共享。导出、发送战报入库、转发操作本身都不自动置为已发送。
- v1.20.2：标记入口只接收单个 1～BIGINT 最大值之间的整数截止 ID，拒绝多个 ID、缺参和仅引用消息；不再读取引用或扫描/解析战报内容。这里的“之前”是数据库 ID 顺序，不按比赛日期或导出时的月份/类型筛选。
- 写入由 `set_reports_export_sent_through` 使用事务与 `SELECT ... FOR UPDATE` 核验截止记录存在且 home_team 属于本队，再 `UPDATE matches SET export_sent=%s WHERE home_team=%s AND id<=%s`。截止记录不属本队/已删除时不写；其他队和更大 ID 不变，不再限制 100 份。重复执行保持相同状态，更新行数为 0 仍成功；取消或写入异常回滚。重启保留状态，删除记录时随战报删除，无额外残留。
- v1.38.3 网页「本地战报」提供「设置已发送范围」。`POST comparison/local-reports/export-status` 接收战队、截止 ID 字符串和布尔发送状态。AstrBot 后台管理员与当前负责该战队的战队管理员可保存。服务端复查权限，沿用 QQ 指令的事务及范围。确认框显示目标战队和跨月份、跨类型的范围，保存后报告实际更新份数并刷新当前列表。
- v1.38.4 从当前页本地战报直接点选截止项，确认框显示所选战报的编号、对阵和比赛日期。加载、空结果及列表与战队或月份输入不符时禁用入口，换页、重新查询、切换标签页或登录身份时退出选择。
- v1.39.1 本地战报列表的 `sent_status` 可选 `all`、`sent`、`unsent`，省略时显示全部。发送状态与类型、胜负、战队及月份共用计数和页码查询的筛选条件。切换状态时回到第一页，跨页勾选保留。
- 默认导出仅友谊，显式踢馆仅踢馆；类型内分别生成同状态的包/文件，组内保留原顺序，每包仍最多 100 节点；节点名称追加状态/ID，正文不变。CSV 末尾增加「发送状态」，JSON 返回 export_sent；没有记录的状态不生成空包。
- `sent` 条件统一在 `filter_report_outcome`，转发/文件共用。趋势复用参数时 `allow_kind=False, allow_status=False`，不吞掉同名玩家；本月默认和其他时间/胜负/类型口径不变。

### 域 D：用户与参赛身份

| 编号 | 命令 | 入口 | 权限 | 行为 |
|---|---|---|---|---|
| **F-10** | `/我的ID` | `auth` | 任意 | 查看自己的角色名与已绑参赛ID |
| **F-11** | `/查ID <关键词>` | `search_id` | 任意 | 模糊查询本战队参赛ID池及绑定状态 |
| **F-12** | `/绑定ID <ID> [ID...]` | `bind_id` | 任意 | 批量绑定到自己；若该ID已绑他人角色 → **认领该角色**（见下） |
| **F-13** | `/解绑ID <ID> [ID...]` | `unbind_id` | 本人 / 管理 | 批量解绑 |
| **F-14** | `/管理ID <ID[,ID...]> <用户名>` | `admin_id` | 管理/群主 | 无参数 → 列出全队ID；有参数 → 批量绑定到指定角色（不存在则创建） |
| **F-15** | `/改名 <新名字>` | `rename_me` | 本人 | 改角色名，战队内唯一，≤30 字 |

**绑定语义（`_bind_one_id`，最绕的一段逻辑）：**

```
参赛ID 未绑定          → 挂到我的角色（我没有角色则以该ID为初始角色名创建）
参赛ID 已绑 = 我的角色  → 提示"已在你名下"
参赛ID 已绑 ≠ 我的角色  → 若我无角色 → 认领该角色（连带其全部参赛ID）
                        若我有角色  → 拒绝（不得改绑）
```

**★ 不变量：一个 QQ 在一个战队下只有一个角色**（`find_or_create_user` 先按名字查、再按 QQ 查）。这条约束被 `/绑定ID`、`/管理ID`、`/改名`、`/我的战绩` 全部依赖。

**依赖口径：** M-02（`_require_home` 无配置兜底）、M-03（角色聚合）

### 域 E：战队与群管理

| 编号 | 命令 | 权限 | 行为 |
|---|---|---|---|
| **F-16** | `/绑定战队 <战队>` | 超管或目标战队管理员（重绑另检查原队） | 绑定本群战队 + `backfill_group_home` 回填空值；队标转大写 |
| **F-17** | `/查看战队` | 任意 | 查看本群绑定战队 |
| **F-18** | `/战队列表` | 任意 | 全部战队（来源：group_home ∪ player_ids ∪ matches 双方队标） |
| **F-19** | `/群聊属性 <友谊群\|战报群\|主群>` | 超管或本队战队管理员 | 设置群属性（默认友谊群） |

### 域 F：超级管理员

| 编号 | 命令 | 行为 |
|---|---|---|
| **F-20** | `/禁群` `/启群` `/查群` `<群号>` | 群级功能开关 |
| **F-21** | `/群列表 [战队]` | 全部群 + 绑定战队 + 禁用状态；可按战队过滤 |
| **F-22** | `/通告 <内容>` / `/通告 <群号或QQ>\n<内容>` | 广播（带北京时间戳，群发间隔 0.2s 防风控）；首行纯数字则视为指定目标 |
| **F-23** | `/导出群成员 <群号>` | 导出群成员 CSV（QQ号/昵称/名片/角色/所在地/入群时间），群主→管理员→成员排序。**不依赖数据库**（与 `/帮助` 同为两个例外） |


| 编号 | 命令 | 入口 | 权限与行为 |
|---|---|---|---|
| **F-30** | `/设置战队管理员 <战队> <QQ号[,QQ号...]>` | `set_team_admins` | 仅超管，覆盖该队名单，支持多 QQ、去重，其他队不变 |
| **F-31** | `/移除战队管理员 <战队> <QQ号>` | `remove_team_admin` | 仅超管，撤销该 QQ 在该队的授权；原本无授权时正常提示 |
| **F-32** | `/查看战队管理员 <战队>` | `view_team_admins` | 仅超管，只读查看该队管理员 |
| **F-33** | OneBot 好友申请/群邀请/原始邀请卡 + 超管私聊同意/拒绝 | `review_request` | 收到后私聊通知超管；引用通知/编号选单，仅超管私聊审批。兼容引用变化和旧版 SnowLuma 邀请卡，同群新邀请刷新通知、保留旧记录；QQ 明确已同意时同步实际状态。群邀请处理后私聊通知邀请人实际结果及群号；通知失败提示超管，重复审批不重发。持久化与去重见 M-15，不依赖数据库 |
| **F-34** | `/申请列表` | `request_list` | 仅超管私聊查看当前机器人连接的待处理/处理中/需核实申请，可按编号回复 |
| **F-35** | `/刷新申请 [编号]` | `request_refresh` | 仅超管私聊，从待处理群邀请人的最近好友历史找回原始邀请卡并发送审批通知，兼容 v1.14.11 历史响应；不自动审批，详见 M-15 |

### 域 G：战报治理

| 编号 | 命令 | 权限 | 行为 |
|---|---|---|---|
| **F-24** | `/战报删除 <战报ID>` | 提交者本人或管理/群主 | 在原提交群按 ID 删除。先按 ID、群号和发送者查找本人提交的记录，再走管理员权限校验。成功回执附提交原文 |
| **F-25** | `/战报撤销` | 提交者本人 | 撤销自己在本群最近一条，成功回执附提交原文 |
| **F-54** | Web「本地战报」删除 | AstrBot 后台管理员或所属战队的现任管理员 | 卡片逐份确认，经 `POST comparison/local-reports/<match_id>/delete` 按 ID 和 `home_team` 删除战报及对局。战队会话在事务内复核当前授权。成功后回显提交原文、移除相应勾选并刷新列表；末页清空时回到前页。 |

### 域 H：帮助

| 编号 | 命令 | 行为 |
|---|---|---|
| **F-26** | `/帮助 [友谊群\|战报群\|主群\|设置\|全部\|命令\|超管]` | 无参只显示当前用途流程；用途参数只读预览；全部只分条发三类流程；设置显式查看群设置步骤；命令保留索引。不要求开通，数据库失败有静态预览，禁用群仍拦截 |

---

## 7. 变更传导矩阵 ★本文档的核心

### 7.1 常见变更 → 必须一起改的地方

| 你要做的事 | 必须同步修改 | 容易漏的点 |
|---|---|---|
| **新增含字母的命令或别名** | 核对 AstrBot 注册、插件过滤器、平台目录、参数提取及帮助示例 | 覆盖大小写混输、唤醒前缀已被剥离、权限拒绝、相似词和参数原文 |
| **MC 查询与绑定** | 同步身份解析、群限制、平台勾选、ID 输入格式及主群帮助。绑定只写本地，查询处理 API 数据、缓存、限频及图文 | 验证队列满或接口冷却时仍能绑定和切换，覆盖并发替换、同名重试、旧 ID 解绑、旧版多账号升级和重放。模拟每群 8 个名额、基础信息请求无固定延时、跨群和跨页历史请求间隔 3 秒、同名去重、月统计与走势范围一致、分页边界、增量入库、双方去重、事务回滚和跨重启回读，禁止对真实 MC 服务做并发测试 |
| **MC 对局列表** | 同步管理接口、页面、会话清理与权限文档。不得触发外部请求 | 检查匿名和战队身份拒绝、双方去重、无关联对局、UTC 月界、同时间排序、分页、缺失比分、手机布局 |
| **改跨平台身份** | ① 两张关联表、唯一键与确认事务/原 QQ 撤销 ② _identity_qq 的 AppID 隔离和无身份拒绝 ③ _is_super_admin 异步调用全链、team_admin 与 own-ID/改名/我的战绩 ④ 等车资料优先已验证身份 ⑤ 确认/撤销的平台限制、哈希/过期/重放、同名与首次设置回归、帮助及文档 | 不能用公开角色名或旧 JSON 别名授权，不能覆盖 users.qq_id；原 QQ 权限实时判断，不能丢掉或扩大原授权 |
| **改官机 OpenID 同步** | ① 核心 WebUI 管理员鉴权及选中战队 ② 增强插件公开 API 的 AppID 作用域、SnowLuma 群号和 QQ 核验 ③ 绑定事务、同 QQ 多角色的冲突校验和重复同步 ④ 已配对群设置读取与群禁用检查 ⑤ WebUI 回执、两处列表和安装文档 | 保留原身份关联、原角色和 QQ 归属，候选映射须先确认，呼叫全体沿用显式群映射 |
| **改平台指令权限** | ① platform_policy 指令目录/别名/动作映射、可编辑协议默认及连接覆盖优先级 ② 构造期前置过滤与运行期防御过滤、队列及AI工具同权限 ③ schema 模板/选项与 README/本表/使用指南 ④ 多实例、参数异常、默认行为及真实框架分发验证 | 不绕过原角色/群权限，不改第三方处理器，不把连接ID当QQ号；新增指令同步目录 |
| **改每日友谊胜场检查** | ① 主体战队跨群统计有效本地友谊整场 ② 汇总、明细和日期接口校验当前战队权限 ③ 原文展示、目标日双向胜场预览和保存时重查 ④ 日期和指纹同事务、更新后刷新汇总及明细 ⑤ 逻辑、鉴权、隔离 MySQL、SDK 浏览器和文档 | 双方各最多 3 胜。保存只允许改有效友谊战报的日期，提交原文保留，导出采用有效日期 |
| **改网页队伍／队员管理** | ① require_master先于参数与DB、两种战队会话／匿名拒绝 ② 角色／ID本队范围与原身份锁、冲突／旧值核验／原子回滚、QQ变更撤销角色官方关联 ③ 名单自动建号与部分成功 ④ 管理Tab显隐、跨队共享的 MC ID 只读分行展示、分页搜索／空状态／移动端／切身份清数据、Pages与独立入口 ⑤ 隔离MySQL、API与实际SDK浏览器、README／指南 | 不将前端hidden当授权，不新增跨队认领或改历史战报；不自动建造参赛ID |
| **改战队网页登录** | ① 授权后自动建号／启动补齐／幂等不重置、初始密码恢复密钥及私聊提供／改密失效、加盐密码文件0600／原子落盘回滚、7天会话摘要及原子注销／改密撤销与重启恢复、独立高熵会话与一次性码、限流／过期／注销／重启／并发改密／卸载 ② OneBot私聊QQ证明与platform_policy/schema选项标签／帮助 ③ 当前team_admins授权、本地home_team／云端服务端归属、核对查询及历史／取消／下载、管理员目录、服务端重读／批次身份／每包复核 ④ ContextVar身份、核心JWT与战队会话隔离、账号管理仅原后台 ⑤ 公网TLS两端拒绝／IP证书及代理导出、三登录方式／Cookie／失效清数据／异步旧响应丢弃／不重放、实际SDK浏览器和隔离MySQL、文档 | 不信客户端角色／QQ／正文／scope，不将队名筛选当授权，不把密码账号停用当QQ授权撤销，不记录口令或原始码／会话 |
| **改独立WebUI入口** | ① 自动挂载的冷启动／热安装／重载／卸载与兼容回退、静态白名单、SPA前路由顺序、原Pages保留 ② 同源固定插件API、AstrBot原账号及可选2FA、401不重放POST、退出清UI ③ 内存JWT/可选HttpOnly Cookie、内置沿用后台协议／导出站公开HTTP拒绝 ④ Nginx登录/退出/插件前缀白名单、SSH与HTTPS两模板 ⑤ 导出防覆盖/目录权限、真实Nginx浏览器验证、README/部署指南 | 不关闭插件鉴权、不导出凭据、不把筛选当战队授权、不自开插件服务端口 |
| **改WebUI筛选/布局** | ① 本地/云端COUNT与分页ID前的筛选SQL、未知胜负口径 ② 核对任一侧命中保留整组、过滤后分页、统计/下载完整范围 ③ API参数校验与前端复位/作用域/异步序号 ④ 搜索/战报等宽、外置轨道、同排等高及固定滚动条槽位 ⑤ 实际MySQL和浏览器长短卡片/空数据/筛选计数/跳页/复制/发送回归 | 不只筛当前页，不把未知算负场，不把云端网站胜方替换为插件重算；控件不得再次占内容列，不动统计/提交指纹/人工发送标记 |
| **改云端归档/QQ批量发送** | ① schema21幂等DDL/云端ID校验/事务UPSERT与并发 ② 本地按场次分页/类型与战队隔离/服务端重读原文 ③ 三Tab与跨页选择 ④ 后台认证/创建者隔离/管理员复核/原生OneBot与账号校验 ⑤ 冻结预览确认、typed text节点、逐包回执、unknown禁止重试、取消重启落盘 ⑥ MySQL/模拟发送/真实bridge浏览器、README/指南 | 不自动导入本地、不写人工已发送标记、不把超时当失败可安全重试，不把客户端正文当权威数据 |
| **改外部战报核对** | ① report_site 查询范围/固定域名/分页完整性 ② report_comparison 序列/标记/对齐及CLI共用 ③ get_comparison_reports只读侧信息 ④ WebUI bridge/登录/分页/历史/取消/生命周期 ⑤ 默认本地Tab、全文列表/复制、opaque sandbox中实际粘贴核验/焦点恢复/失败反馈及手机布局，浏览器/服务回归、README及使用指南 | 不改变提交指纹、不自动修复DB，不混淆网站发布时间与比赛时间；失败不能导出局部差异，不把候选当重复事实 |
| **改 QQ 官方等车** | ① OfficialQueueFilter 按平台指令配置分流、第三方处理器保留和默认LLM关闭、OneBot 等车静默及群命令LLM隔离、command_guard 原始文本/注册命令识别及帮助别名 ② WaitingQueues 状态、作用域锁、呼叫全体持久化共享冷却及禁止补发、onebot_call_all独立群号作用域与成功回执、首次满员一次性计时、入退队提醒、合并广播/每日编号、出发/outbox/存档 ③ _send_waiting_message 的 Markdown/纯文本分流、通知依赖及确认、模板/被动额度及主动权限 ④ 面板名字来源/填字标签与通知原生@分流、原账号身份关联 ⑤ 可信SDK互动接入、platform_loaded订阅、唯一映射/目标账号复核、ACK与发送分离、共享冷却/新面板隐藏及卸载清理 ⑥ 生命周期任务、模拟时钟/接口/并发/失败测试、配置四处及官方帮助 | 不可把 OpenID 当 QQ 号，不得偷改 ID 归属或权限；不能把 API 调用尝试当发送成功；原 OneBot 功能不变 |
| **改 LLM 排表工具** | ① `lineup_tool` 的工具名、Google Args 描述与单文本 schema ② 共享 `_prepare_lineup` 和命令路径 ③ 私聊/群禁用/DB、空格 ID、种子、一次原文发送与无战报入库回归 ④ README、帮助及预览 | 不让模型指定群号、修改模板空格或调用管理/提交；成功返回 None 结束本轮，不能残留待发送结果 |
| **改 QQ 申请审批** | ① `RequestReviewFilter` 与 `review_request/request_list/request_refresh` 的授权和平台隔离 ② `request_review.py` 的原子持久化/引用映射/处理状态 ③ `tests/test_request_review.py` 与真实 handler 测试 ④ 超管帮助与 README | 不能自动同意、跨机器人处理、以 QQ 替代 flag 或重复执行未知结果 |
| **改战绩卡片** | ① record/my_record 与 `_record_results` 的范围和趋势分流 ② `stats.build_record_metrics` ③ `chart.make_record_images` 与共享 `_trend_image` ④ handler/渲染/指标/集合踢馆结果回归 ⑤ 帮助、预览与 README | 不把个人对局与战队整场混算、不吞掉长 ID 或截掉明细、不把趋势失败变成战绩查询失败；保留标准响应链 |
| **改排行图片发送** | ① `ranking` 的标准 yield 响应链 ② 图片生成失败回退与点评展示行一致 ③ `tests/test_main.py` 图片先输出/点评后生成、不调用 stop_event/event.send、独立请求测试 ④ README/M-09 | 不绕开 AstrBot 回复装饰/发送阶段，不修改 DNS、不把网络故障宣称已修复、不将排行测试等同普通聊天全链路验证 |
| **改排行点评** | ① `ranking` 的先发榜单/后点评路径及 `_ranking_commentary` ② `_ai_persona_prompt` 的插件统一人格解析 ③ `ranking_ai_comment`/`ai_persona_id` 配置四处 ④ `tests/test_main.py`、主群帮助与预览 | 复用本次查询的月份、范围与展示函数；不因图片提前 return 漏点评，不把 LLM 失败报成数据库查询失败，不另算积分或导入聊天历史 |
| **改动态轮次入口** | ① RoundCommandFilter边界与中文/数字/斜杠 ② 平台首位过滤和路由器识别第N轮 ③ 自定义唤醒与@/前缀标志区别、稳定注册身份/partial与__wrapped__解包 ④ 群/DB/历史前置及round_cmd原文直发 ⑤ 实际StarManager绑定+显示名修改+WakingCheckStage+StarRequestSubStage整段验证及重复重载 | 自定义唤醒仅置is_wake，不能因is_at_or_wake_command=False静默退出；不可绕过平台配置或扩大普通聊天匹配 |
| **改战报原文输出** | ① 排表/记录/轮次三个 handler 的 `_send_report_text` ② `lineup.normalize_duel_spacing` ③ handler 与格式保留测试 ④ README/M-10 | 成功正文不得回到回复整理流程；错误提示正常保留，禁群/私聊/参数检查不能绕过；只规范比分外部分隔，不压缩 ID 内空格 |
| **改战报提交失败** | ① `_prepare_report_submission` 的授权与引用读取顺序 ② `_submit_report_chunk` 的逐份检查结果 ③ `_ReportSubmissionFailure.receipt` 原文回显 ④ 批量、自动、引用和平台回执测试 | 新增失败原因沿用统一结果类型。原文取本次提交的对应文本，批次编号来自接收顺序。 |
| **改自动记分** | ① `AutoScoreFilter`、群开关和平台权限 ② 带队标名片、QQ 绑定及无队标名片匹配 ③ `lineup.record_automatic_score` ④ 群锁和草稿回显 ⑤ README、友谊群帮助及 OneBot 事件形状测试 | 开启的群处理单行文本开头的比分，允许后接备注。识别身份后，按唯一待记对阵和发送者视角填分 |
| **新增一条命令** | ① `main.py` 加 handler + `@filter.command(name, alias={"/"+name})` ② `stats.HELP_SECTIONS` 加段（官方专用等车使用独立 HELP 和 `/帮助 等车`，不混入 OneBot 索引）③ `help_guide.WORKFLOWS` 对应流程补上使用场景 ④ 前置校验（选 `_group_check`/`_require_home`/`_admin_check`）⑤ `tests/` | 别名必须**同时注册带 `/` 与不带 `/`** 两种；`ALL_SECTIONS` 会自动纳入，不用改 |
| **战报格式加一个头字段**（如 `裁判:`） | ① `parser` 加正则 + `BattleReport` 字段 ② `matches` 表加列 + `SCHEMA_VERSION` + 迁移 ③ `insert_report` ④ `lineup.generate_template` ⑤ 导出还原 `report_to_text`/`format_report` ⑥ CSV 表头 ⑦ **`_header_block` 的头部提取** | M-10：`战队:` 是 3 处的识别标志，别动它 |
| **对局加一个属性**（如 出场序号/时长） | ① `Duel` dataclass ② `parse_battle_report` ③ `duels` 表 + 迁移 ④ `insert_report` ⑤ **所有读出 duels 的 SELECT**：`get_export_rows`、`get_reports_for_export`、`get_player_match_stats` ⑥ dict 组装处（`get_reports_for_export` 逐字段手写）⑦ `format_duels_block` 还原 ⑧ CSV 列 | ⑤⑥ 是"逐字段罗列"的写法，**漏一个字段就是静默丢数据** |
| **改胜负判定** | ① `determine_match_winner` + 两个 winner 函数 ② 历史 `matches.winner` 回填脚本 ③ 战队战绩/对战记录 ④ 导出胜负过滤 ⑤ `compute_match_stats` 的 winner 守卫 ⑥ 提交时的拒录分支 | M-07：**历史数据不会自动重算** |
| **改积分/胜率公式** | 见 §7.3「同源重复实现」第 1、2 条 —— 共 **5 处** | 漏 SQL 侧 → Python 表格与 DB 排序不一致 |
| **新增排行列** | ① `stats._RANK_HEADERS` ② `stats.build_ranking_cells` 的**数据行**（文字与图片同源，手写定长列表）③ `chart.make_ranking_image` 布局宽高自适应（列宽已自动算）④ 测试里别再手写 `aligns` 字面量 | ①③④ 由 `rank_aligns(ncols)` 自动跟随（**没有定长常量了**，v1.15.0）；**② 不会**，漏了就是行列数对不上。`tests/test_chart.py::test_rank_aligns_matches_header_columns` 会拦住 ① 与 ② 不一致 |
| **改结算/奖金**（封顶表、名次截断、月份回退） | ① `stats.RANK_BONUS_CAPS` / `rank_bonus`（**唯一**公式实现）② `stats.ranks_for`（**唯一**名次实现，与排行表格共用）③ `battle_report_parser.settle_month_range`（月份缺省=上个月也在这里，**`/重置结算` 共用**）④ `main.settle` 的「当月拒结」校验 ⑤ `stats.format_settlement` 的年份回显 ⑥ `stats.attach_bonus`（bonus 键加不加的唯一实现，「未结算不长第 15 列」靠它）⑦ `tests/test_settlement.py`、真实 handler 与事务回滚测试 ⑧ 多月统一校验和 `set_settlements` 原子提交 | **③④ 必须成对**：`settle_month_range` 只回退、不校验，少了 ④ 就会静默结算去年同月。改封顶表别顺手改排序 key —— 奖金是派生值，**不影响名次**。改 ③ 的返回形态（如把年份/月也一并返回）要同时看 `main.settle` 与 `main.reset_settle` 两个调用点 |
| **改 `/重置结算`** | ① `database.clear_settlement`（**只 DELETE、不 INSERT** —— 补上 INSERT 就退化成「重算」，不再是重置）② `main.reset_settle` 的 `_is_manager` 硬拦 ③ 与 `/结算` **共用** `settle_month_range` 取 key（月份缺省=上个月的口径必须一致，否则删不到结算时写的那一行）④ 回执里「重新结算会重新 @」的说法依赖 `settlement_awards_changed([], …) == True` ⑤ `tests/test_database_stats.py` / `tests/test_settlement.py` | 重置把该月打回「从没结算过」，于是重新结算必然被判成**第一次结算**、**重新 @ 一遍全群**。想「只改金额不 @ 人」的话不能走重置 |
| **改 `/结算` 的读/写分叉** | ① `main.settle` 里 `_is_manager` 之后的那次分叉（**写路径的每一步都必须在分支之内**）② 读路径的 `get_settlement_entries`（只读 `settlements`，**不能改成跑 `get_player_ranking` 重算**）③ 只读回执 `stats.format_settlement_view` 的抬头（必须与写路径「结算完成」不同形）④ 两边共用的 `stats._settlement_lines`（改行体只改这一处，两个回执同时变）⑤ `tests/test_settlement.py` | **新加写操作时必须放进 `is_admin` 分支内** —— 放到分叉之前会让非管理员的查询也写库。回执文案两个函数刻意不同形，是为了避免非管理员误以为钱已发出 |
| **改结算公告与提醒** | ① `format_settlement_notice` 本次全部月份及每人合计 ② `_publish_settlement_notice` 当前 bot/self_id/群号与限时、失败分类 ③ `settlement_awards_changed` 仅控制群消息 @，写前读旧记录 ④ `settlement_announcement` 与 QQ 名称映射/去重 ⑤ 真实 handler 测试与文档帮助 | QQ 群公告每次成功提交都发一次；不能被名单未变化短路，失败不能误报结算失败，普通成员只读路径无副作用 |
| **改「战队战绩」表格**（加指标/改口径/换取值） | ① `stats._TEAM_PANEL_LABELS`（新增指标时）② `stats.build_team_panel` 的返回列表按相同顺序提供数值 ③ `get_home_team_record` 提供所需字段，踢馆积分使用已有的 `attack_points` ④ `tests/test_stats.py` 检查指标顺序 | 队员榜的 14/15 列由 `build_ranking_cells` 提供。战队战绩表由 `chart.make_ranking_image` 读取 `panel` 绘制 |
| **改玩家名解析口径** | ① `get_player_ranking` 的 2 处 `COALESCE` ② `get_player_match_stats` 的 2 处 ③ `resolve_role` ④ 跨队同名三处（§5-M03） | 漏一处 → 同一个人出现两个名字 |
| **改战队归属解析** | ① `_require_home`（**唯一**解析路径）② 所有聚合 SQL 的 `m.home_team = %s` ③ `backfill_group_home` ④ `/发送` 的绑定校验 | M-02：v1.13.0 起只有群绑定一条路径，别再引入配置兜底 |
| **新增配置项** | ① `_conf_schema.json` 加定义 ② `main.py` 读取 ③ `README.md` 配置表 ④ 本文件 §11 | `tests/conftest.py` 使用独立测试连接配置，不继承插件配置；`tests/test_config_schema.py` 会校验格式 |
| **删除配置项** | 同上四处**一起删** | 只从 schema 删会留下"界面没有、代码在读"的隐式默认值；只从代码删会留下界面上的死开关（`home_team`、`default_days` 就是这么来的，§10-3/§10-4） |
| **新增群级开关** | ① 建表（仿 `group_ban`/`group_chat_type`：`group_id` 主键）② 迁移 ③ 读/写函数 ④ 在**每个**命令入口串进校验链 | 漏了某个命令的入口 → 该开关对它无效 |
| **改导出** | ① `parse_export_payload`（趋势复用时禁用类型识别）② `get_export_rows`（CSV/JSON 行）vs `get_reports_for_export`（合并转发）——**两条独立链路** ③ `report_to_text` ④ `filter_report_outcome` 的类型/发送状态/胜负/玩家筛选 ⑤ main 里的 CSV 表头 ⑥ 100 节点分批及帮助 | 两条链路常被当成一条改，结果"文件导出变了、转发没变"；引号里的类型关键字仍是 ID |
| **改删除/撤销** | ① QQ 按 ID、原提交群、提交者或管理员身份校验 ② Web 以 ID、主体战队与当前管理员身份校验 ③ `_delete_report` 同事务锁定、读原文、显式删除 duels 与 matches ④ 原文回执、Web 确认和刷新、权限及并发回归 | 删除是物理删除，原文只有成功提交后返回，云端归档与已结算快照不受影响。 |
| **改命令中的名字参数** | ① `command_args.py` ② main 绑定/解绑/管理/查ID/改名/战绩/踢馆/趋势/导出 ③ parser 导出参数 ④ lineup 排表/记录/追加轮次 ⑤ 测试和用户示例 | 不改数据库原始 ID；有空格/逗号/关键字时靠引号明确边界 |
| **改用户/身份** | ① `accounts`/`users`/`player_ids` 表 ② `find_or_create_user` 的"一QQ一角色" ③ `claim_user_by_name` ④ `bind_player_to_user` / `unbind_player` ⑤ `resolve_role` ⑥ **所有依赖 COALESCE 的 SQL** | "一QQ一角色"是不变量，改绑定语义会连锁影响 6 处 |
| **新增一个战报类型**（如「擂台」「车轮战」） | ① `parser` 加 `KIND_*` + 独立 `parse_xxx_report`（**不要改造 `parse_battle_report`**，友谊赛路径零改动）② `report_fingerprint` 把新 kind 写进 payload（友谊赛不进，见 §5-M12）③ `determine_match_winner` 开头按 `report.kind` 分流 ④ `stats` 加该类型唯一的判定/计分实现 ⑤ `database` 加该类型的取数函数（**注意按哪一侧取数**，踢馆就是 M-02 的例外）⑥ `main._is_report_text` / `_parse_chunk` / `split_reports` 的**首行识别标志**扩到新类型 ⑦ `lineup` 的还原与回执 ⑧ **`grep -n "FROM duels\|FROM matches" database.py`：每个既有的聚合查询都要决定**「要不要把这一类型算进去」，要排除就补 `AND m.kind = 'friendly'` ⑨ 导出两条链路 ⑩ 文档四处（本文件 §5 加 M-xx / §6 加 F-xx / README 功能与格式示例） | **⑧ 是本次最大的静默损坏风险点**（踢馆一次要动 18 处）。漏一处 → 新类型的数据会渗进友谊统计，"积分"列数值凭空调高，且**不会报错**。验收标准是"插入一份新类型的战报后，所有友谊查询逐字段不变"（§12） |

### 7.2 新增数据库字段的固定动作

```
1. _init_schema 的 CREATE TABLE 里加列（新库）
2. SCHEMA_VERSION += 1
3. _init_schema 末尾加 if current < N: ALTER TABLE ...
4. 历史数据回填（SQL 迁移 或 scripts/ 一次性脚本）
5. 写入侧：insert_report
6. 读取侧：列出所有 SELECT 该表的地方，逐个补列 ← 最容易漏
7. 测试：tests/test_database_stats.py 的迁移与读写用例
```

> **读取侧自查命令：** `grep -n "FROM duels\|FROM matches" database.py` —— 每个命中点都要评估。

### 7.3 同源重复实现清单（改一处必须改全部）★★

这是本代码库最大的维护风险来源。以下逻辑在多个地方各写了一遍：

| # | 逻辑 | 出现位置 | 漏改的后果 |
|---|---|---|---|
| **1** | **积分公式** `wins²/(wins+losses)` | `stats._points`（Python）<br>`get_player_ranking` SQL 的 `ROUND(SUM(win)*SUM(win)/...)`<br>~~`get_team_ranking` SQL~~（v1.13.0 已随死代码删除） | 表格显示与 DB 排序不一致、名次错乱 |
| **2** | **胜率公式** `w*100/(w+l)` round 1 位 | `stats.build_ranking_cells`、`stats.format_player_record`、`stats.format_team_record` 调用处、`main.my_record`、`get_home_team_vs_opponents`、`get_home_team_record` | 同一胜率在不同页面显示不同值 |
| **3** | **玩家名解析** `COALESCE(u.name, 参赛ID)` | `get_player_ranking` ×2、`get_player_match_stats` ×2、`resolve_role` | 同人两名、数据对不上 |
| **4** | **0:0 排除** | SQL `NOT (d.score_a = 0 AND d.score_b = 0)` **6 处**（`database.py:858,902,912,1043,1052,1071`：友谊计数 2 处 + draw 的 CASE 4 处）、`compute_match_stats`、`_player_has_duel_result`、`_winner_*` | 平局数虚高 / 无双误判 |
| **5** | **中文数字 ↔ 整数** | `parser._cn_to_int`（lineup 从 parser 导入）、`lineup._int_to_cn`（**另写一份**） | 轮次显示/解析不一致 |
| **6** | **队标转大写** | `parser.parse_battle_report`、`lineup.parse_lineup`、`main.bind_home`、`main.list_groups` | 同一战队出现 `KC` 与 `kc` 两条记录 |
| **7** | **时间范围解析** | `_parse_month_filter`、`parse_export_payload`、`main._date_from` | `/导出 7月` 与 `/排行 7月` 走不同分支 |
| **8** | **战报文本还原** | `lineup.format_duels_block`、`format_report`、`report_to_text`、`format_duel_results`（**唯一不补标记的**） | 导出丢标记 / 格式与原始不符 |
| **9** | **跨队同名过滤** | `get_player_match_stats(team=)`、`get_player_record` 的 SQL、`filter_report_outcome(member_team=)` | 对方战队同名选手的成绩算进本队 |
| **10** | **规则是否 KOF** | ✅ **已收敛**：唯一实现是 `battle_report_parser.is_kof()`，`determine_match_winner` 与 `stats.compute_match_stats` 共用（v1.13.0） | 别重新各写一份 `"人头" in rule` —— 人头赛会误用 KOF 的无双兜底，无双判错（§10-7） |
| **11** | **内容指纹字段集** | ✅ **单一实现**：`battle_report_parser.report_fingerprint()`。见 §5-M12 的进/不进指纹对照表 | 改动会同时影响"该拒的没拒"和"该收的拒了"，且历史行指纹作废 |
| **12** | **踢馆积分公式** `3/2/0 + 2(馆主)` 与 `min(10, ceil(hold/3) + ceil(first/3) + 5×shutdown)` | ✅ **单一实现**：`stats.raid_attack_points` / `raid_defense_points`（取整走 `_ceil_div3`）。战队侧（`aggregate_raid(team_view)`）与个人侧（`aggregate_raid(player_views)`）**共用同一对函数与同一个 `aggregate_raid`** —— 个人不是另写一套公式，而是把视角记录换成个人的再喂给同一段代码 | 别在 `database.py` 里再算一遍积分（那里只做"取数 + 调 stats"）。另：**月度降重必须在合并后算**（一个用户的多个参赛ID先并成一个集合再取 MAX / 封顶），把各ID的汇总相加会重复计分。**取整方向别抄错成 `//`** —— 写成 floor 时 1~2 次守馆得 0 分且不报错（§5-M13） |
| **13** | **踢馆「没打」判定** | `stats._unplayed`（`规则` 占位 ∪ `0:0`）。被 `compute_raid_match`、`raid_player_views` 共用 | 只判 `0:0` → 占位行被当成"打过但 0:0"计入防守者人数；只判 `规则` → 真 `0:0` 占位行串进人数 |
| **14** | **踢馆首行识别** | `battle_report_parser.is_raid_header`（`RAID_RE` + 排除 `战队:`/含「规则」），被 `split_reports`、`main._is_report_text` 共用 | 各处各写一份正则 → 有的命令认得踢馆报、有的不认 |
| **15** | **`friendly` 过滤** | `AND m.kind = 'friendly'` 在 `database.py` 里手写 18 处（清单见 §5-M13）。**没有共用的常量或视图** | 新增聚合查询时容易整体漏写。见 §7.1「新增一个战报类型」与 §7.2 的自查命令 |
| **16** | **排行列布局（14/15 列）与三个踢馆次数** | `stats._RANK_HEADERS`（表头，`rank_aligns()` 与 `chart.py` 的列数都从它自动推导）<br>`stats.build_ranking_cells` 的**数据行是手写定长列表**，列序/列数必须逐个手工对齐<br>`stats.format_player_record` / `format_team_record` 的「踢馆成功 / 守馆成功 / 守馆首轮」三个数与末三列同源（取自 `get_player_record` / `get_home_team_record` 返回的 `raid_success` / `hold` / `first_round`） | 图片表格少一列 / 与文本表列错位（`build_ranking_cells` 不跟着改就静默串列）；同一选手在排行与 `/战绩` 里看到不同的踢馆次数 |
| **17** | **并列名次 key** `(total_points, wins, total)` | ✅ **已收敛**：唯一实现是 `stats.ranks_for(rows)`（v1.15.0）。此前只长在 `build_ranking_cells` 里，`/结算` 发奖金时若另写一遍就会漂移 | 榜上显示第 1 名、奖金却按第 2 档发（**静默错发钱**）。`tests/test_settlement.py::test_ranks_for_matches_table_column` 钉住一致性 |
| **19** | **「战队战绩」面板是踢馆原始分量的第 4 个展示位** | `stats.build_team_panel` 直取 `_ceil_div3(hold)` / `_ceil_div3(first_round)` / `attack_points`，**刻意绕开带封顶的 `raid_defense_points`**；`get_home_team_record` 只透传 `raid["attack_points"]` 一个键，**不得**改为在 `main.py` 里另调一次 `get_raid_team_stats`（会重跑整段 `_raid_infos`） | 有人「顺手修一下」让面板改用 `raid_defense_points` → 面板数字突然比 `/战绩` 小；或在 `main.py` 里另算一遍 → 面板与表格不同源（每月多一次全表扫） |
| **18** | **排行对齐方式** | ✅ **已收敛**：唯一实现是 `stats.rank_aligns(ncols)`（v1.15.0），返回 `["center"] * ncols`。此前 `RANK_ALIGNS` 常量在 `stats.py` / `main.py` / 测试里各写一遍（共 8 处） | 加列时 8 处一起错位（§10-11 的历史 bug）。v1.15.0 顺带把定长常量换成按列数生成的函数，奖金列带来的 14/15 浮动也一并解决 |
| **20** | **结算回执的行体**（`第N名 名 总积分X 奖金Y` + 「合计发放 Z」） | ✅ **已收敛**：唯一实现是 `stats._settlement_lines(entries)`（v1.15.0），由写路径 `format_settlement` 与只读路径 `format_settlement_view` 共用。两者**只有抬头不同**（「结算完成」/「结算查询」、年份与名次数的取法） | 各写一份 → 同一次结算在管理员与群员眼里金额、小数位、合计对不上。`test_format_settlement_view_rows_match_settlement_receipt` 断言两者去掉抬头后逐行相同 |
| **21** | **「展示名 ↔ 角色/QQ」的反查**（与 #1~#3 的**正查**方向相反） | 榜单的 `player` 是 `COALESCE(u.name, d.player_a)`（展示名），所以**反查必须按 `users.name`**：`get_player_binding`（单个参赛ID）、`get_qq_ids_by_names`（批量展示名 → QQ，结算公告用）。而 `resolve_role` / `get_user_players` 走的是 `player_ids.player_name`（参赛ID），是另一个方向 | 拿**参赛ID**去查 QQ → 一个都匹配不上，结算公告静默 @ 不出任何人（**不报错**）；拿**展示名**去查 `player_ids` → 同样的静默失配。两个方向的键长得一模一样，是本库最容易混的一处 |
| **22** | **同一句用户文案的多个副本** | ✅ **已收敛**（v1.15.0）：`main.py` 里逐字重复 2~4 次的几组抽成模块常量 —— `_NEED_HOME` / `_NEED_GROUP` / `_ERR_QUERY`（4 处）/ `_ERR_EXPORT`（3 处）/ `_NEED_BIND`（3 处）/ `_NO_REPORT`（2 处）/ `_ADMIN_ONLY`（2 处）/ `_USAGE_MANAGE_ID`（2 处）/ `_USAGE_BROADCAST`（2 处）/ `_GROUP_DISABLED`（2 处，含群号故用 `.format(gid)`）。与既有的 `_HELP_HINT` 是同一套做法 | 改口吻或改措辞时要手改 20+ 处，**漏一处就出现两种说法**（一半 handler 说「请稍后重试」、一半说「稍后再试一次嘛」）—— 这类不一致没有任何测试会报错 |

### 7.4 改动影响面速查（反向索引：口径 → 功能）

| 口径 | 受影响功能 |
|---|---|
| **M-01 群隔离** | F-24、F-25、仅战报群提交的 F-04 |
| **M-02 战队归属** | F-04、F-05、F-06、F-07、F-08、F-09、F-10~F-15、F-16、F-17、F-56 |
| **M-03 玩家名解析** | F-05、F-06、F-07、F-08、F-09、F-11、F-12、F-13、F-14、F-56 |
| **M-04 0:0 占位** | F-02、F-03、F-04、F-05、F-06、F-07、F-08 |
| **M-05 判罚 ruled** | F-04、F-08、F-05（胜负判定间接）、F-03/F-02（还原） |
| **M-06 替补 sub** | F-04、F-08、F-02（KOF 容量）、F-05（不直接） |
| **M-07 胜负判定** | F-04、F-05（队伍榜）、F-06（战队总战绩）、F-08（胜负过滤） |
| **M-08 时间范围** | F-05、F-06、F-07、F-08、F-09、F-57 |
| **M-09 输出渲染** | F-05、F-07、F-08、F-23、F-57 |
| **M-10 平台消息** | F-01、F-02、F-03、F-04、F-08、F-22、F-23、F-56 |
| **M-11 群属性/提交** | F-04、F-16、F-19、F-26、F-30~F-32、F-56、F-57 |
| **M-12 去重指纹** | F-04、F-24（删除后才能重提同一份） |
| **M-13 踢馆** | F-04（分流入库）、F-05（踢馆积分/总积分列、队伍榜的踢馆加点、战队战绩表的守馆首轮/守馆/踢馆指标）、F-06、F-08（导出不过滤 kind）、F-09、F-27；以及**所有友谊聚合的反向约束** —— 改 M-04 / M-07 时也要回头确认踢馆侧是否同源（§7.3 第 12~16 条）。**改 M-14 的 10 分封顶时要回头确认三个指标仍取原始分量**（§7.3 第 19 条） |
| **M-14 月度结算（10 分封顶）** | F-28（`/结算` 的**写路径**：管理/群主结算发奖金 + **@ 获奖成员的结算公告**；**读路径**：其他人只读查询已结算结果）、**F-29（`/重置结算`：把该月打回未结算，与 F-28 共用 `settle_month_range` 的月份口径）**、F-05（个人榜的奖金列，仅已结算月份）、F-12 `/绑定ID`（**间接**：公告能不能真 @ 到人取决于有没有绑 QQ，见 §10.4-27）；依赖 M-03（玩家名必须与榜单同源，否则奖金对不上人、公告 @ 错人）与 M-13 展示口径的排序 key（名次共用 `ranks_for`）。**反向约束**：改排行排序 key / `ranks_for` 时要同步 `tests/test_settlement.py`；改 `settlements` 表结构或 `month` 的 `YYYY-MM` 形态时，**两条 `get_settlement*` 都要看**（一个是查表贴列、一个是明细回执，见 §5-M14 接口表）；改 `users.name` / `qq_id` 的写入路径时要回头看结算公告的 @ 是否还能取到 QQ（§7.3 第 21 条） |

> **用法：** 改了 M-04（比如决定把 `0:0` 从 `total` 里剔除），上表告诉你 **7 个功能**要一起验证，而不是只测你想到的那一个。

---

## 8. 代码地图

### 8.1 文件职责

| 文件 | 行数 | 职责 | 框架依赖 |
|---|---|---|---|
| [main.py](main.py) | ~1770 | 全部命令入口、权限、编排、平台消息收发、文本/文件输出 | AstrBot |
| [database.py](database.py) | ~1640 | 建库建表迁移 + 全部 SQL 聚合 + `settlements` 的两条读取路径（`get_settlement` 查表贴奖金列 / `get_settlement_entries` 明细回执）+ `get_qq_ids_by_names`（展示名 → QQ，结算公告用）+ `set_settlement` / `clear_settlement`（结算的写与撤销） | aiomysql |
| [command_args.py](command_args.py) | ~90 | 引号边界、空格 ID、单名字与管理ID参数，共用于入口/导出/排表/记录/轮次 | 无 |
| [mc_arena.py](mc_arena.py) | ~450 | MC 竞技资料、当月统计、分页、独立群队列、历史请求间隔和增量对局同步 | httpx |
| [lineup.py](lineup.py) | ~755 | 排表、追加轮次、记录比分、战报文本还原、导出过滤 | 无 |
| [battle_report_parser.py](battle_report_parser.py) | ~735 | 战报解析（友谊 + 踢馆）、胜负判定、`is_kof`、内容指纹、月份/参数解析 | 无 |
| [request_review.py](request_review.py) | ~520 | OneBot 申请转发、SnowLuma 原始邀请卡与手动历史找回、按引用/编号审批、QQ 已处理结果同步、通知核验与本地持久化 | 标准库 |
| [help_guide.py](help_guide.py) | ~160 | 三类用途流程、开通步骤、配置状态与只读预览 | 无 |
| [stats.py](stats.py) | ~700 | 积分/胜率/表格/帮助文案、`rank_aligns`、**踢馆判定与计分（踢馆侧唯一实现）**、**结算奖金公式与名次（`rank_bonus` / `ranks_for` / `attach_bonus`）**、**结算回执（写 `format_settlement` / 只读 `format_settlement_view`，行体共用 `_settlement_lines`）**、**结算公告（`settlement_awards_changed` 判要不要 @ / `settlement_announcement` 分段文案 / `format_settlement_repeat` 不 @ 时的提示）**、**排行图片左侧面板的 8 行（`build_team_panel`）** | 无 |
| [chart.py](chart.py) | ~300 | Pillow 趋势图 + 排行表格图（`make_ranking_image` 的 `panel` 参数只负责画，不懂语义） | Pillow |
| [tests/](tests/) | ~3440 | 13 个纯逻辑测试 + 1 个 DB 集成测试（见 §12） | pytest |
| [report_site.py](report_site.py) / [report_comparison.py](report_comparison.py) | — | 站点查询/解析/限流完整分页及与CLI共用的比较口径 | 标准库/既有解析器 |
| [report_webui.py](report_webui.py) / [pages/report-comparison/](pages/report-comparison/) | — | 三Tab与后台认证API、核对任务、云端归档/本地分页/混合勾选、bridge静态资源 | AstrBot 4.27.3官方Web SDK |
| [report_dispatch.py](report_dispatch.py) | — | QQ私聊发送的冻结预览、确认、收件人校验、逐包回执/原子历史与取消重试 | 原生OneBot call_action；标准库 |
| [scripts/](scripts/) | — | 一次性数据修复脚本（见下） | — |

### 8.2 死代码（v1.13.0 已清理）

此前登记过四个"有定义、有测试、生产路径从不调用"的函数，**已全部删除**：

| 已删函数 | 原位置 | 取代者 |
|---|---|---|
| `get_team_ranking` | `database.py` | `get_home_team_vs_opponents` |
| `format_team_ranking` | `stats.py` | `format_home_team_vs` |
| `format_roster_display` | `lineup.py` | 配套的 `/看排表` 命令早已移除 |
| `get_teams` | `database.py` | 名单仅留档，需要时直接查 `teams` 表 |

> **`/排行 队伍` 走的是 `get_home_team_vs_opponents` + `format_home_team_vs`。** 想改队伍排行，就从这两个函数下手。
>
> 顺带删掉的死参数：`stats.format_player_ranking(rows, limit, min_games)` 的 `min_games` —— 入榜门槛真正的实现在 SQL 的 `HAVING total >= %s`，这个参数从来没被用过。
>
> **教训：** 死代码会持续误导（本文件的早期版本就把 `get_team_ranking` 当成队伍排行在讲）。发现即删，不要留着"以后可能用" —— 没有测试会因为你删了它们而变红（会变红的测试本身也是钉死代码的）。
>
> ⚠️ **删除任何函数前先查引用**：`grep -rn "函数名" *.py tests/ scripts/`。本轮就发现 §10 清单里"测试钉住了它们"的说法只对了三个，第四个（`format_team_ranking`）其实是零引用。

### 8.3 外部脚本

| 脚本 | 用途 |
|---|---|
| `scripts/fix_ruled_legacy.py` | 修复历史判罚标记数据 |
| `scripts/fix_team_label_legacy.py` | 修复历史脏队标（大小写/多余空格） |
| `scripts/diagnose_qq_requests.py` | 独立只读 QQ 申请诊断：常见目录/Docker 自动定位，按编号/最近条目选择，输出来源/序号/类型与时间；白名单字段脱敏，不加载插件、不调用 QQ/MySQL、不改记录。`--container`/`--path` 指定位置，容器内 `--worker` 禁止递归 Docker 检查；只有 `docker ps` 与只读 `docker exec` |
| `scripts/backups/` | 上述脚本运行前的数据备份 |

---

## 9. 新增功能检查清单

任何新功能落地前，逐项过一遍：

- [ ] **命令注册**：`@filter.command` + `alias`（带 `/` 与不带 `/` 两种）
- [ ] **权限**：明确选 `_group_check` / `_require_home` / `_admin_check` / 无校验（并说明理由）
- [ ] **帮助**：`HELP_SECTIONS` 更新索引 + `help_guide.WORKFLOWS` 更新实际流程
- [ ] **配置**：是否需新配置项？→ `_conf_schema.json` + 读取处 + README
- [ ] **口径核对**：过一遍 §5 的 14 条，逐条确认新代码是否遵守（尤其是 M-02 过滤、M-03 名解析、M-04 的 0:0、M-13 的 `kind` 隔离、M-14 的名次与月份）
- [ ] **`kind` 隔离**（若新功能要读 `matches`/`duels`）：跑 `grep -n "FROM duels\|FROM matches" database.py`，逐个决定「算不算友谊」，要排除就补 `AND m.kind = 'friendly'`（清单见 §5-M13，验收见 §12）
- [ ] **同源实现**：新逻辑是否与 §7.3 中某项重复？若重复，考虑先抽公用函数
- [ ] **传导矩阵**：逐行过 §7.1，确认没有连带漏改
- [ ] **数据迁移**：改了表结构？→ §7.2 七步
- [ ] **历史数据**：新口径对旧数据成立吗？→ 迁移回填 or `scripts/` 脚本
- [ ] **测试**：纯逻辑加到对应 `test_*.py`；涉及 DB 的加 `test_database_stats.py`（需显式 `ASTRBOT_TEST_MYSQL_ENABLE=1` 与独立测试连接配置）
- [ ] **文档（两份必须一起改，缺一不可）**：
  - [ ] [README.md](README.md) —— 使用者视角：核心功能条目、命令语法、配置表、必要时「💡 几个概念」
  - [ ] **本文件（REQUIREMENTS.md）** —— 开发者视角：§6 加 F-xx 条目；若引入新口径改 §5；若产生新联动改 §7；若产生新技术债改 §10；若加配置项改 §11；若加测试改 §12
- [ ] **版本号**（**三处都要改**）：`metadata.yaml` + `main.py` 的 `@register` 版本串 + `README.md` 第 3 行的版本徽章

---

## 10. 已知不一致与技术债

> 原登记 12 条，**v1.13.0 一次性处置完毕**：9 条已修复（#1、#3~#8、#10、#11）、1 条订正为"不存在"（#9）、1 条按业务判断挂起（#2）、1 条移出债表（#12，本就不是债）。
>
> 这里保留"已修复"清单不是流水账 —— 每条的**修法**和**验证方式**都指向具体位置，日后相关代码再被动到时，能立刻知道当初为什么这么改。

### 10.1 已修复（v1.13.0）

| # | 原问题 | 处置 | 验证 |
|---|---|---|---|
| **1** | 死代码四处 | 全部删除（含钉住它们的 3 处测试、1 处零引用） | §8.2 |
| **3** | 战队解析双路径 | 统一为严格模式 `_require_home`；删 `_get_effective_home` + 配置 `home_team` | §5-M02 |
| **4** | `default_days` 死配置 | 删除 | §11 |
| **5** | README 严重落后 | 已重写（2026-09-10） | 两份文档分工见 §9 检查清单 |
| **6** | 对局数下限硬编码 3 | 提为配置 `min_duels`（默认 3，取值 `max(1, …)` 保护） | §11 |
| **7** | 无双兜底未按 `rule` 门控 | 抽出 `battle_report_parser.is_kof()`，`compute_match_stats` 按规则门控 | `test_match_stats.py::test_wushuang_fallback_only_for_kof` |
| **8** | 重复提交无幂等 | 内容指纹 + 唯一键 + 预检 + 1062 并发兜底 | §5-M12、`test_fingerprint.py`、`test_database_stats.py::test_duplicate_report_rejected` |
| **9** | 私聊 `group_id` 类型混用 | **订正：此问题不存在**（详见下） | — |
| **10** | `/帮助` 不校验 | 加 `_check_enabled`（仍**不**校验绑定，有意为之） | F-26 |
| **11** | 排行 `aligns` 硬编码 | 收敛为 `stats.RANK_ALIGNS`（生产 2 处 + 测试 6 处 → 1 处）。**v1.15.0 该常量进一步被函数 `stats.rank_aligns(ncols)` 取代**（列数在 14/15 浮动，定长常量跟不动；语义也改为全部居中，见 §7.3 第 18 条） | `test_chart.py::test_rank_aligns_matches_header_columns` |

**关于 #9（订正，不是修复）：** 调研结论是 `group_id` **全链路本就是 `str`**（适配器已做 `str()` 转换），"类型混用"是文档误记。但顺带发现了真实风险：私聊用 `地点:` 当群号时**完全不校验** —— 该字段是自由文本，可能写着"上海"。现已加固为 `strip()` 后必须 `isdigit()`，否则给出明确提示（而不是拿它去查库）。

**关于 #12（移出债表）：** `/排表` 名单表（`teams`）不参与统计是**有意设计** —— 名单仅留档，参赛ID池只从战报提取。不是债。将来若要做"名单 vs 实到"的对比，再从这里扩展。

### 10.2 挂起：`total` 含 `0:0`（业务判断，不改代码）

`get_player_ranking` / `get_player_record` 的 `COUNT(*)` 含 `0:0` 占位行，而排行表"总场数"列用 `played_total = wins + losses + draws`（不含）。两者不是同一个数，波及三处：`min_games`、并列 key、`/战绩` 的"总N"（详见 §5-M04）。

**不改的理由（用户判断）：** 带未填比分的战报会被 `/发送` 的胜负判定拒收（`winner is None` → 拒录），根本进不了库；现实中不存在带 `0:0` 的记录。

**理论上唯一的漏网场景：** 占位行落在**胜方**（胜方有人全程没上场、而对方已全员落败）—— 此时胜负可判，战报会带着 `0:0` 入库。用下面这条**只读** SQL 查证线上有没有这种行：

```sql
SELECT COUNT(*) FROM duels d JOIN matches m ON d.match_id = m.id
WHERE d.score_a = 0 AND d.score_b = 0 AND m.winner <> ''
  AND m.kind = 'friendly';   -- v1.14.0 起必须带：踢馆的无人守馆战报本来就全是 0:0 行
```

> ⚠️ **v1.14.0 补充：** 踢馆引入了**合法入库**的 `0:0` 行（无人守馆的 `规则` 占位行），所以上面这条查证 SQL **必须加 `m.kind = 'friendly'`**，否则会把踢馆的占位行当成"漏网"。它们不会影响任何友谊统计（§5-M13 的 `kind` 隔离）。

| 结果 | 处置 |
|---|---|
| **0** | 该问题彻底闭合，本节可删 |
| **> 0** | 再决定是否补一道独立门禁（入库前拦掉胜方的占位行）；**不要顺手改统计口径** —— 那会牵连 §7.4 里 7 个功能 |

### 10.3 v1.14.0 新登记的取舍（不是 bug，是已知边界）

| # | 事项 | 现状与理由 |
|---|---|---|
| **13** | **`friendly` 过滤是手写的 15 处，没有共用实现** | 18 个 `AND m.kind = 'friendly'` 散在 `database.py` 各处。可选方案：给 `matches` 建一个 `friendly_matches` 视图，或抽一个 `_friendly_clause()` 常量 —— 这次没做（会把改动面从"加过滤"扩大到"改所有 SQL 的拼法"），代价是**下次加战报类型时仍要靠人肉全表扫描**。§7.3 第 15 条已登记 |
| **14** | **`get_raid_points_by_opponent` 只有踢馆加点** | `/排行 队伍` 的「踢馆」列**不含守馆加点的分摊**。守馆积分是月度封顶的总额（`min(10, …)`），不能按对手拆开 —— 硬拆会让各对手之和 ≠ 总额。守馆方的完整分只能看 `/踢馆` |
| **15** | **多踢馆者按"各记一份"处理** | 规则只覆盖单人踢馆。若一场左侧出现多个出场者，**每人都拿到该场的踢馆方得分**（会让战队总分虚高）。选这个方向是因为"更可能"的是同一人挂多个ID，而不是真的多人踢 —— 真多人踢只是规则未覆盖，不是数据错 |
| **16** | **CSV/JSON 新增两列可能影响下游脚本** | 导出 CSV 加了「战报类型」「防守方馆主」，**列数变了**。接口文档没单独维护，靠 README 与 `main.py` 的表头列表对齐 |

### 10.4 v1.15.0 新登记的取舍（不是 bug，是已知边界）

| # | 事项 | 现状与理由 |
|---|---|---|
| **17** | **并列名次跨奖励边界时按行位置截断** | `/结算 7月 4` 遇到第 4、5 行同为展示名次 4（`ranks_for` 给 `1,2,3,4,4`）时，第 4 行拿满 50、**第 5 行没有** —— 截断依据是 `enumerate` 的行位置，不是名次。两个展示名次相同的人一个有一个没有。选这个方向是因为「按名次发」无法定义发几份（并列 10 个第 4 名难道发 10 份上限？），按行位置至少总额可控。`test_settle_tie_across_boundary_cuts_by_row_position` 钉住此行为 |
| **18** | **跨年只在 `/结算` 生效，`/排行` 仍有年份缺口** | `settle_month_range` 会在 `month > now.month` 时回退一年，但 `month_range` **仍然没有年份参数**（恒取 `now.year`）。所以 1 月里 `/结算 十二月` 结算的是**去年** 12 月（正确），而 `/排行 十二月` 查的是**今年** 12 月（空榜）—— 看不到刚结算出的奖金列。这是既有的 `month_range` 缺口，v1.15.0 **刻意没扩大改动面**去动它（`month_range` 被 `/排行` `/战绩` `/趋势` `/导出` `/踢馆` 共用，改它会一次性波及 5 个功能的默认月份行为）。回执里恒显年份（「2025年12月」）就是为了让人看出落到了哪一年 |
| **19** | **结算是快照，不随新战报自动重算** | 结算把那一刻的榜单前 N 名连同总积分、奖金**存下来**。之后补录战报让排名变了，已发的奖金**不会自动跟着改**，`/排行` 的「奖金」列显示的是结算时的结果，未必与当前名次一一对应。要更新只能重跑 `/结算`（覆盖重算，见 §5-M14）。选这个方向是因为"自动重算"意味着历史某月的表彰结果会被人事后改数据悄悄改写，反而不符合"发过就算数"的直觉 |
| **20** | **`/排行 全部` 不显示奖金列** | 结算记录属于**单个战队**（`home_team`），跨队榜上显示某一队的奖金字段没有意义。故该分支**不给 rows 加 `bonus` 键** |
| **21** | **战队战绩表的原始分量与月度积分** | 「守馆首轮」「守馆」「踢馆」显示原始分量，「积分」应用守馆的 10 分月度封顶并计入 SHUT DOWN。原始分量之和可能大于「积分 − 友谊积分」。`tests/test_stats.py::test_build_team_panel_ignores_monthly_cap` 覆盖该口径 |
| **22** | **面板只在图片路径** | `ranking_image=false`，或图片渲染失败退回 `format_player_ranking` 时，**没有面板** —— 那 14/15 列的契约由 `build_ranking_cells` 独占，把面板塞进文字表格会破坏列数契约（§7.3 第 16 条）。面板是**图片独有的展示层**，不是数据层的第 15/16 列 |
| **23** | **战队战绩按比赛统计，队员榜按对局统计** | 战队战绩的胜负及总场数取自 `get_home_team_record` 与 `matches.winner`。队员榜按每人实际打过的对局聚合。「积分」与「总积分」使用相同的积分口径，M-01 的求交由 `get_home_team_record` 处理 |
| **24** | **非管理员的 `/结算` 看不到「尚未结算」月份的预览金额** | 查询命中未结算月份时**只回一句「该月尚未结算」**，不预告「如果现在结算会发多少」。要预览就得把 `get_player_ranking` → `ranks_for` → `rank_bonus` 整条发钱路径跑一遍，等于把结算逻辑变成对所有群员开放的查询接口。这是用户明确选定的方向（`/结算` 对群员是**查历史**，不是**试算**）。管理员若想看预览，等月份结束后正常跑一次 `/结算` 即可（本身就是覆盖重算，跑两次不留痕） |
| **25** | **非管理员的 `/结算` 不受「当月未结束」校验** | 「当月拒结」只挡写路径（挡的是「9 月里手滑结算 9 月」）。读路径查本月不拦，直接回「尚未结算」—— 本月本就不可能结算过，挡它只会让用户白跑一趟还看不懂原因。反过来，`settle_month_range` **两条路径共用**（在分叉之前调用）：`key` 必须一致，否则查不到管理员刚写进去的那份。副作用是 1 月里非管理员跑 `/结算 十二月` 查的是**去年** 12 月 —— 与管理员结算的正是同一份，符合直觉 |
| **26** | **结算公告的 @ 判据是「名次变了」，不是「金额变了」** | `/结算` 重跑时只有 `(名次, 获奖人)` 变了才 @ 全群；总积分/奖金因为事后补录战报而微调、名次却没动时**不 @**，只在回执后附一句「名次和上次一样」。选这个方向是因为补录是常态，为几分钱反复 @ 全群太吵。代价是：**金额悄悄变了但没人被提醒**（群里只看得到自己那份回执）。要强制重发公告，改个名次数重跑即可（能同时造出名单变化） |
| **27** | **没绑定 QQ 的获奖成员 @ 不出来** | 结算公告对绑定过 QQ 的成员发真的 `At`（会弹提醒），其余退化成字面的「@名字」纯文本 —— 不亮蓝、不提醒。**不是 bug**：`users.qq_id` 为空时插件没有任何可 @ 的目标。用 `/绑定ID` 补上后下次结算就会真 @ |
| **28** | **公告只保证在 QQ 平台上 @ 有效** | `At` 是 AstrBot 的消息组件，非 QQ 平台（如 WebChat）渲染成什么由平台适配器决定。插件**不做平台判断**（与全插件其它输出一致，那边也没有平台分支） |
| **29** | **重置后重新结算会重新 @ 一遍全群** | `/重置结算` 把该月打回「从没结算过」，于是下一次 `/结算` 必然被判成**该月第一次结算** → 一定发公告、一定 @ 所有获奖成员（§5-M14「结算公告」）。这是重置的语义决定的，不是 bug：重置的本意就是「当作没结算过，重来」。**代价**：管理员若只想悄悄改个金额，重置+重结算会让全群再收一次 @。想避免只能接受「名次没变就不 @」那条 —— 而重置恰好把「旧记录」抹了，比对基准没了 |
| **30** | **`/重置结算` 也只认月份，不认名次数** | 参数解析复用 `_parse_settle_args` 后把名次数丢掉，所以 `/重置结算 7月 12` 与 `/重置结算 7月` 等价。重置永远是**整月**清空（`settlements` 的粒度就是「队+月」），没有「只撤掉第 5~12 名」这种部分重置 —— 要做只能改完名次数重跑 `/结算`（那本来就是覆盖重算） |
| **31** | **语气只承担语气，不承担信息** | 猫娘语气词一律不进任何**需要被解析或复制**的内容 —— 战报模板、命令语法、表格行列、CSV 表头、逐场核对行都不含「喵」，用户可以直接复制粘贴回机器人（清单见 §5-M10「不在此列」）。代价是**分界只能靠位置判断，不能靠词形**：「积分」既是图片面板标签也是字段名，`（本月）` 既出现在叙述抬头也出现在数据行里，长得一样的两处处理方式相反。改文案前先确认**这一行会不会被 `parse_*` / `format_*` / 前端表格读到**，是则不动。守卫在测试里：叙述句只加「含语气词且关键信息仍在」的轻量锚点，数据行断言逐字不变（§12） |

---

### 10.5 v1.15.4 审查修复与新增约束（历史记录）

本节记录上版修复；私聊提交相关实现已由 v1.16.0 的 M-01/M-11 严格拒收策略取代。

详见 [CODE_REVIEW.md](CODE_REVIEW.md)。本次不增加数据库字段，`SCHEMA_VERSION` 仍为 17；
保留既有内容指纹及业务计分规则。

- 私聊逐份校验目标群，成员校验采用 `get_group_member_list`；失败则拒绝该份，其他份继续。
- 普通绑定统一走 `bind_player_to_self`，精确查 ID；同战队身份写操作通过 MySQL 命名锁串行化，
  校验与认领/绑定放在一个事务中。角色选择优先 QQ 身份，不能通过同名角色绕过归属检查。
  普通解绑的 UPDATE 同时约束当前 `user_id`，管理员绑定校验角色战队；管理ID也不再用限量名单做存在性判断。
- `get_players_trend` 的参数严格按 SQL 占位符顺序排列；队伍趋势读 `matches.winner`，
  原始 ID 趋势在命令入口传 `side_team=home_team`，避免对手同名串数。
- 日期必须为合法公历且处于 MySQL DATE 年份范围；拒绝同队对阵、胜方/双方判罚。
  结算/重置拒绝非法月份与未知参数，不能静默落到缺省月份写库。
- 旧 v2/v3/v8/v9/v12/v13 ADD/DROP COLUMN 支持重放，v10 中断后恢复外键；
  初始化失败关闭连接池，重复战报唯一键冲突回滚后用同一连接回查。
- 图片通过 `asyncio.to_thread` 生成；所有图片/导出文件用 UUID 避免覆盖。
  产物清理仍是待完善项，不能在 yield 之后立即删文件（框架稍后才读取文件）。
- `super_admin` 默认空，未配置不给任何 QQ 超管权限；旧安装的已保存配置需人工检查。

### 10.6 v1.16.0 权限和带空格 ID

- 权限唯一来源为配置超管 QQ、`team_admins` 授权与平台群角色。战队设置不使用宽泛的 `_is_manager`，其余管理入口共用它以继承战队管理员权限。
- 不自动导入群主/群管理为战队管理员，超管仍保留任意群设置权。
- ID 引号解析不改变指纹算法、统计 SQL 或历史 ID。引号未闭合在任何写入前拒绝。
- 裸空格绑定存在歧义时“完整现有 ID 优先”，推荐显式引号列表；原始 ID 带多个空格或命令关键字时也用引号。
- `allow_private_chat` 已从配置/代码/现行文档删除；旧配置中即使残留 true 也不能启用私聊提交。

### 10.7 v1.17.0 帮助与开通状态

- 保留原群名和 schema v18。没有属性行与明确设置为友谊群通过读取结果区分，不创建隐式默认行。
- 原来只绑定战队、尚未明确设置群属性的群，查询/身份/导出现在先显示开通步骤。由超管或本队管理员补一条 `/群聊属性 友谊群|战报群|主群` 即可恢复，并立即获得对应流程。
- 记录比分与追加轮次不新增开通门槛；友谊群内草稿修改不等于修改已入库数据，帮助明确区分。
- 已入库战报修改流程是先删旧记录再重发，没有新增原地编辑命令；结算快照规则不变。
- v1.17.1：普通帮助和全部流程不再夹带设置步骤；只有依赖群设置的功能缺项、执行群设置或显式 `/帮助 设置` 时展示简短设置引导。超管配置及授权示例不出现在群成员帮助中，权限检查不变。

## 11. 配置项（`_conf_schema.json`）

| 配置 | 默认 | 作用于 |
|---|---|---|
| `debug_mode` | false | M-09 战报计时、OneBot 发送探针、引用和直发的诊断 INFO |
| `official_queue_call_all_routes` | [] | F-52 官方连接+群OpenID → OneBot连接+机器人QQ+实际群号的唯一显式映射；为空时拒绝按钮发送，手动命令继续可用 |
| `platform_command_defaults` | 各平台实际初始勾选 | F-42 固定qq_official/aiocqhttp/other，每项mode及allowed_commands，直接可改，默认官方不含呼叫全体、OneBot包含 |
| `platform_command_profiles` | [] | F-42 连接专属命名配置：platform_ids/mode/allowed_commands，首个精确匹配优先于平台默认 |
| `submit_requires_admin` | false | F-04，战报群内额外要求 `_is_manager`（含超管和本队管理员） |
| `ranking_limit` | 10 | F-05 `全部` 分支的条数 |
| `show_chart_crest` | false | 是否显示图表背景纹章，独立于信笺花纹 |
| `ranking_image` | true | F-05 输出形态（关 → 文本表格） |
| `ranking_image_max_rows` | 30 | F-05 `全部` 分支图片截断；**默认个人榜不截断** |
| `ranking_ai_comment` | true | F-05 三类排行发出后追加自由点评；无数据/关闭时不调用模型 |
| `ai_persona_id` | 空 | 插件 AI 全局共用的人格；留空静默跳过点评，跨群一致 |
| `min_games` | 1 | F-05 入榜最低场次（SQL `HAVING total >=`，口径见 §10-2） |
| `min_duels` | 3 | F-04 单份战报最少对局数，低于即拒收。**与 `min_games` 是两件事**：一个是提交前置条件，一个是排名门槛 |
| `trend_chart_width` / `height` | 960 / 480 | F-07 图片尺寸 |
| `official_queue_enabled` | true | F-39 官方群等车指令及后台定时任务；F-43 SnowLuma呼叫全体总开关 |
| `call_all_start_hour` / `call_all_end_hour` | 8 / 24 | F-43、F-52 呼叫全体统一时段，按北京时间整点，同一份判定用于发送与按钮展示 |
| `official_queue_proactive` | true | F-39 超过被动时限/额度时用已授权的主动消息 |
| `official_queue_markdown_template_id` | 空 | F-39 留空为原生 Markdown，否则为审核模板 ID |
| `official_queue_markdown_param` | content | F-39 审核模板正文变量名 |
| `default_rule` | `2/3【KOF】` | F-01 未指定规则时的默认值；**同时决定 M-07 走哪个判定分支** |
| `super_admin` | 空 | F-20/F-21/F-22/F-23 权限，留空时不授予超管 |
| `pairing_seed` | 空 | F-01/F-02 随机种子（填空则固定，便于复现） |
| `mysql_host/port/user/password/db` | — | 数据库连接；`db` 会做标识符白名单校验防注入 |

> **删配置项时**：旧配置文件里残留的键（如 `home_team`）是无害的 —— 代码不再读它。但**四处要一起删**（schema、`main.py` 读取处、README 配置表、本表），否则会留下界面上的死开关（§7.1）。
>
> `tests/test_config_schema.py` 钉住了格式与"死配置不许回来"两条。

---

新增配置（v1.35.0）：`platform_command_defaults`（object：qq_official / aiocqhttp / other，各含mode与allowed_commands）。已有`platform_command_profiles`仅作连接专属覆盖，模板/目录保持同步；官方默认不含呼叫全体，OneBot默认含该项。其他配置与schema21不变。

## 12. 测试地图

官机 OpenID 同步覆盖 WebUI 管理员鉴权、SnowLuma 群及群员名单筛选、未配对/读取失败的回执、隔离 MySQL 上的 AppID 边界及幂等写入、冲突保留和事务回滚，以及官机群继承 QQ 群设置与禁用。等车面板覆盖已入队角色刷新、查询失败时的群名片回退、按配对群战队读取，以及改名和撤销关联后的显示。发车覆盖纯文本群号和名单依次发送、带空格角色名解析、超时补发的成员快照与额度、单独重试名单及重启恢复。

| 测试文件 | 覆盖 |
|---|---|
| `test_main.py`、`test_platform_policy.py`、`test_official_queue.py` | 注册后的指令及别名和权限目录一致，ID 各种写法、自动记分开关、等车动作与车次编号、混合大小写参数保真及相似指令拒绝 |
| `test_main.py` MC 指令升级 | 旧名单及顺序修复、保留手动设置、专属规则优先、全屏蔽、拒绝时不访问数据库或网络、本地绑定与重复提交、队列满或冷却期间绑定、无参数用法与调试日志脱敏 |
| `test_mc_arena.py`、`test_main.py`、`test_database_stats.py` | MC 使用 MockTransport 和模拟时钟验证双方赛后积分、本月走势的月初边界、无对局、超过 100 场、部分页失败、横轴近似等距、最多五个、首尾必显和标签对齐、基本信息探测、增量翻页、重启回读、复合主键、真实 MySQL 双方去重及失败回滚、各群独立排队、历史间隔内可查资料、全局暂停和失败处理。另测群权限、官机身份、自助绑定、迁移重放及图片与文字输出 |
| `test_web_management.py`、`test_report_archive_mysql.py` | 队员 MC ID 验证切换后只展示当前账号、同 QQ 跨战队共享 MC 且角色隔离、未关联、解除绑定、更换 QQ 与管理员接口响应 |
| `test_web_management.py`、`test_database_stats.py` | MC 对局管理接口验证管理员身份、查询参数、北京时间月界、双方去重、过滤后分页、索引迁移重放 |
| `test_main.py` 战报提交回执 | 自动与显式提交、前置检查、引用读取、重复 ID、写库失败、原文空格、混合批次顺序与 SnowLuma 合并转发 |
| `test_database_stats.py`、`test_main.py` 与 `test_team_webui.py` | 本地删除事务、群内本人按 ID 删除和撤销、他人和跨群限制、管理员授权与撤权、并发重复删除、对局清理、原文逐字返回与旧记录缺原文 |
| `test_superpre.py`、`test_main.py` 与 `test_web_management.py` | 官方链接、流式字节进度、备用源与取消、失败保留缓存、群下载回执和并发去重、子文件夹核对、删除后重传及查询失败、OneBot 超管和群聊权限、后台进度接口鉴权及数据库离线读取 |
| `test_report_dispatch.py` | 模拟 OneBot：准备不发送、确认幂等、typed text/双空格、分包/多收件人、跳过成功/unknown、管理员复核、官方连接拒绝、账号校验、深拷贝/过期、重启不重放、取消和落盘失败 |
| `test_friendly_audit.py` | 每日双方各3胜、3:3正常、反向对阵／大小写／跨群合并、日期和对手独立、全月汇总后分页、未知／不符记录提示和空月份 |
| `test_report_archive_mysql.py` | 可选隔离 MySQL：同 ID 更新、旧库升级/重放、并发去重、整批失败回滚、不污染本地、本地场次分页/类型/战队 ID 范围；胜负SQL的COUNT/页码/类型组合、未知/无关队排除和网站胜负列 |
| `test_web_accounts.py` | PBKDF2／0600／无明文、大小写／唯一QQ、一次性／过期／换码／重启、密码修改及停用／删除／授权撤销、Cookie会话边界、限流、存储失败回滚、并发管理员改密和卸载阻止旧写入 |
| `test_team_webui.py` | 实际路由+SDK边界桩：跨队参数／源地址／战报ID／核对ID／下载／取消／名单／批次／后台账号管理拒绝、原JWT与战队会话隔离、撤权后停止未发送分包、双用户并发ContextVar、HTTPS代理Cookie、重复码／logout／payload限额 |
| `test_standalone_web.py`／test_main.py自动入口生命周期 | 现有端口静态路由先于SPA、6文件白名单／HEAD／非法路径拒绝、原API匿名401不变、冷启／热安装、重复挂载／新旧实例卸载边界、旧core APP拒绝、保留其他路由及原Pages |
| `test_standalone_export.py` | 静态资源白名单、注入顺序、版本、保留嵌入页、Nginx可读权限、拒绝非空／文件／插件内与符号链接目标、允许空目录 |
| `test_report_comparison_webui.py` | 抓取、归档与比较顺序及失败处理，翻页、重试、跳转、取消及跨任务限速，任务等待预算，鉴权与生命周期，核对筛选先于分页且保留整组 |
| `test_platform_policy.py`（v1.29.5新增） | partial/装饰器混合包装后的动态入口、完整注册名与模块前缀核验、循环包装终止；原权限目录和配置不变 |
| `test_runtime_router_keeps_partial_bound_dynamic_round_when_allowed`（test_main.py） | 先安装平台过滤，再partial绑定与修改显示名，验证允许时路由保留并实际输出战报，禁止时仍静默且不读取群历史 |
| `test_parser.py` | 战报解析、标记剥离、**替补推断**、月份/导出参数、合法日期、中文冒号批量拆分、非法判罚及同队校验 |
| `test_official_identity.py` | SQLite 事务执行真实 SQL：哈希码/QQ确认/一次性/过期/归属变化/唯一关联/AppID/撤销/回滚/首次设置；另有可选原生 MySQL 用例 |
| `test_official_queue.py` | 240/600秒边界、首次满员粘性标志、进退队/并发/解散/跨日编号、合并广播、v1到v2迁移/重启/待发/原子写回滚、作用域与旧按钮去重、原生填入及三列按钮；全体回执／超时取消／Quota识别与不占冷却、显式重试／并发／重启、成功后存档失败保留内存冷却；不连接 QQ |
| `test_request_review.py` | 事件/卡片筛选、JSON/URL/序号边界、卡片 msgseq 审批、同群新邀请/重复/乱序隔离、旧标识保留、QQ 已同意同步与拒绝冲突；文本通知、四种审批、重启/并发/选单、跨连接隔离、引用兼容/核验、错误及存储失败；可选真实 aiocqhttp 响应/异常回归，不建立 QQ 连接 |
| `test_qq_request_diagnostics.py` | 诊断报告脱敏、审批类型/序号保留、旧记录缺字段/错误 JSON/超大文件、精确编号和最新记录选择、只读校验、Docker 定位/失败输出隔离、worker 不递归枚举容器 |
| `test_main.py` | 真实 handler + 框架桩；好友/群邀请监听、超管私聊审批与列表、原始引用/组件变化恢复、编号失败原因回执及 AstrBot 日志、越权/群内/其他事件拒绝、数据库不可用时审批；轮次命令补齐空闲存活选手且不入库；私聊/非战报群拒收、战队授权隔离、超管豁免设置限制、重绑、继承管理权限、含空格 ID 绑定/解绑/管理/查询、旧命令与结算等；新增三类帮助、部分配置引导、设置后发流程、只读预览、离线/禁群帮助及导出共用设置检查；发送状态分包/组合筛选/单个截止 ID 范围标记/恢复/无效参数/权限；不代表真实 QQ 联调 |
| `test_command_args.py` | 引号/转义/标点、裸空格兼容、查询关键字保护、导出顺序/发送状态组合与冲突、排表→记录→轮次→重新解析完整链路 |
| `test_database_lifecycle.py` | 唯一键并发冲突不得借第二条连接、初始化迁移失败释放池；发送状态迁移中断重放、截止 ID 范围包含边界、超过 100 份、战队隔离与取消回滚、导出状态字段 |
| `test_winner.py` | 人头赛 / KOF 胜负判定（含替补不扩容、同名首发与替补区分、TK 占位、判罚） |
| `test_round_custom_filter_wakeup_does_not_require_at_or_prefix_flag`（test_main.py） | 自定义唤醒但@/前缀专用标志为False时，四种中文/数字/斜杠形式实际发送战报，保持双空格、不改全局标志、不入库 |
| `test_rounds.py` | `/第N轮` 随机配对、未完赛选手排除、本轮胜者重新入池、最新败绩/平分淘汰、重复执行无追加、同名队隔离、后续轮次、记录后再匹配链路、指定对阵、紧凑比分、队对齐、部分成功 |
| `test_main.py`、`test_database_stats.py` | 自动记分覆盖默认关闭、群开关、群及平台隔离、比分后接备注与数字边界、四种群名片格式、QQ 与战队联合匹配、右侧比分、并发草稿更新和 schema v22 重放 |
| `test_record.py` | `/记录` 找未记录对阵、右侧选手、插入最新轮次 |
| `test_lineup.py` | 名单解析、模板生成、TK 占位、种子可复现 |
| `test_match_stats.py` | 友谊/无双计算（含漏记兜底回归）、**14 列排行**的单元格值/列对齐/并列名次、`format_player_record` 的踢馆三次数行、**`is_kof` 真值表与规则门控**。**v1.15.0 未改动且继续通过** —— 这是「未结算路径仍是 14 列、行为逐字不变」的验收。另含**文案口吻锚点**：抬头行断言含「喵」（如 `lines[0] == "🏆 个人积分榜（全部）喵～"`），而 `format_player_record` 断言**第二行数据行逐字不变** —— 语气只进句子、不进字段（§5-M10、§10.4-31） |
| `test_settlement.py` | **月度结算**（§5-M14）：封顶表与边界（第 1 名 130、封顶线上下、名次 0/13 → 0）、奖金不写回 `total_points`、`ranks_for` 的并列口径（含 `1,1,3` 与「必须与表格名次列逐行一致」）、`settle_month_range` 的跨年回退、当月、**缺省=上个月**（且与显式写上个月等价、永不落在当前月）、`_parse_settle_args` 的两种参数顺序、**`attach_bonus` 空 map 一个键都不加（未结算月份不长第 15 列）与已结算时每行都补键**、`build_ranking_cells` 有/无 `bonus` 键时 15/14 列、`format_settlement` 文案与年份回显、并列跨边界按行截断、**只读回执 `format_settlement_view` 的「结算查询」抬头与「明细/合计与写回执逐字相同」**、**结算公告**：`settlement_awards_changed` 的全部分支（首次 / 重跑同名次 / 追加名次 / 缩回前 4 / 两人对调 / **只动奖金与总积分不算变**）、`settlement_announcement` 的 @ 段与单人无分隔、`format_settlement_repeat` 提示获奖名次未变 |
| `test_raid.py` | **踢馆**（§5-M13）：5 份真实样例的解析与判定、`(馆主)` 只认右侧、`规则` 占位、`2.1` 报错、首轮同时计守馆成功与守馆首轮、SHUT DOWN、馆主叠加（4人+馆主=5）、月度降重取最高、守馆上限 10、无人守馆的战队/个人口径一致、排行合并与按总积分排序、踢馆指纹、**守馆积分向上取整**（`_ceil_div3`：1 次 = 1 分、2 次 = 1 分，即用户报的 0 分 bug 的回归）、**回执逐局措辞的两种视角**（提交方为踢馆方 → 进攻；提交方为守馆方 → 防守） |
| `test_fingerprint.py` | **内容指纹**（§5-M12）：同内容同指纹、改比分/换战队变指纹、换提交人/群/地点不变、写死的算法锚点（**友谊赛锚点必须继续成立** —— 这是"`kind` 只在非友谊赛进指纹"的验收） |
| `test_config_schema.py` | `_conf_schema.json` 格式合法性、死配置不许回归、`min_duels` 存在性 |
| `test_export.py` | 文本还原（raw 头部保留、双空格、`(替)`/`(规则)`/`(馆主)`、`round_no == 0` 无轮次头）、导出过滤全分支 |
| `test_help_guide.py` | 三类流程的步骤顺序、真实命令与排表示例、先删再重发、权限说明、简短缺项提示、普通帮助不夹带设置、预览无副作用 |
| `test_stats.py` | 命令索引与渲染（`test_render_help_head_and_tail_are_catgirl`：抬头与末行含语气，而 **`▎排表` / `默认本月` / `群属性：/群聊属性` / `/帮助 全部` 等命令字面量逐字不变**，§5-M10）、**`build_team_panel` 的 8 行标签顺序 / ceil 取整回归 / 不套 10 分封顶 / 空 dict 兜底 / `:g` 与表格同格式 / 胜率 1 位小数** |
| `test_chart.py` | 趋势图逐点标注真实胜率及显示位置、窄范围波动的像素跨度、轴范围包含全部数据且不超过 0～100、上界与最高值差不超过 5 个百分点、上界为 5 的整数倍、全部刻度均匀分布且为整数（含截图的 35.7～60 和小数边界）、最小跨度、单点/恒定/边界/空数据、右轴不受胜率缩放影响。排行图片覆盖行数缩放、长名、不截断、列对齐、奖金列、战队指标和值各占一行、两表上下对齐、加入战队战绩后同宽、队员榜及省略行整体下移、空 `panel` 与省略参数的尺寸一致 |
| `test_database_stats.py` | **DB 集成**（排行/战绩/趋势/导出/迁移/用户绑定/群管理/**重复战报拒收**/**踢馆**/**结算**：写入后取回、重结算行数不翻倍、追加后回到前 4 名会删掉多余行、不同战队/月份互不干扰、`player_name` 与排行同源、小数往返、**`get_settlement_entries` 的明细与排序**（只读 `/结算` 的数据源）、**`clear_settlement` 的重置**（只删本队本月、返回行数、重复重置返回 0、重置后可重新结算且不残留旧行）、**`get_qq_ids_by_names`**（空名单不查库、只返回有 QQ 的、按 `users.name` 而非参赛ID、跨战队不串门）；**`get_home_team_record` 的 `attack_points` 与 `get_raid_team_stats` 等值**——面板「零额外查询」的护栏） |

v1.18.2 的 `test_main.py` 另覆盖 v1.14.11 旧标识失败→原始卡片通知→重启后引用同意/拒绝、其他 OneBot 实现不使用 SnowLuma 标识、QQ 已同意时的准确回执和日志。

v1.18.3 验证：**601 项通过、1 项跳过**。补充旧类型 1 记录→历史邀请卡→重启后引用审批、v1.14.11 历史响应缺 post_type/self_id、最新与同秒歧义选择、同群同邀请人限制、跨连接/非超管/群聊拒绝、处理中/已处理/结果未知保护、并发刷新及读取/通知失败恢复；未启用数据库测试，未进行真实 QQ 联调。

v1.18.4 验证：**626 项通过、1 项跳过**。新增邀请人同意/拒绝文本通知、审批结果先落盘、QQ 已同意时通知真实结果、正确收件人与原机器人连接、重复/并发/重启不重发、审批失败/结果未知/写盘失败不通知、通知异常和取消不改变审批结果、真实 handler 通知失败回执；未启用数据库测试，未进行真实 QQ 联调。

v1.19.0 验证：**654 项通过、1 项跳过**。新增 `/排行` 各分支和旧别名先展示后点评、按当前会话选择模型/人格、当前月/指定月范围、并列与奖金数据、图片/文字回退、展示行与 30 条上限、配置开关/无数据/前置检查不调用、LLM 错误及空回复、限时取消、响应长度、上下文与额外字段隔离。模型使用模拟接口，未建立真实 LLM 连接；数据库测试未启用。

v1.19.1 验证：**666 项通过、1 项跳过**。覆盖插件全局人格选择、缺失/空白配置使用全局默认、跨群同人格、内置 default/禁用/失效人格、当前会话模型继续调用、仅传选中人格而无额外提示、全部展示条目与长文本不截断。保留模型失败/超时取消、先发榜单及数据口径回归；模型使用模拟接口，数据库测试未启用。

v1.19.2 验证：**672 项通过、1 项跳过**。覆盖不添加标题、模型回显标题去除、换行合并、短文本原样和长文本句末/省略号收束；未配置/禁用/失效/空提示词/缺人格接口时只发排行，不解析模型、不发提示，缺模型上下文也能正常查榜。保留有效人格生成、模型错误/取消和原排行数据回归；模型使用模拟接口，数据库测试未启用。

v1.27.0 验证：**1228 项测试通过，1 项跳过**。覆盖默认兼容、同协议不同连接隔离、首条匹配/空目标、三种模式、别名与队列旧入口、稳定轮次名、AI工具权限、前置过滤及构造/重载幂等、禁用处理器后续启用、第三方不受影响及原始空格保留。另通过真实AstrBot v4.27.3 注册/指令过滤/分发代码的182项隔离场景，其中64项针对四种接入、不同连接及无效参数，确认被屏蔽时先于参数转换、开放时本插件和第三方正常执行。两条命名平台配置通过实际配置校验器；schema模板和49项命令目录同步校验。未登录QQ、未访问生产DB，不将模拟分发等同真实平台所有接口适配。

v1.26.6 验证：**1176 项测试通过，1 项跳过**。覆盖斜杠/未知命令、被唤醒前缀剥掉的原始斜杠、已注册裸命令/别名/指令组、未启用插件、重载更新及完整词边界；保证已启用插件的参数和回复保留，普通聊天/私聊/其他平台不新增限制，引用历史命令不被误判。另通过真实 AstrBot v4.27.3 注册与分发代码的54项既有隔离、20项第三方及44项命令/聊天场景，验证受保护命令不进入默认Agent及追加对话入口。模型、音乐和QQ接口均为模拟，未登录真实QQ或访问生产数据库。

v1.26.5 验证：**1143 项测试通过，1 项跳过**。新增官方 WS/Webhook 第三方命令/选歌/监听处理器保留、原参数及列表引用保留、模块/绑定实例识别、自身处理器过滤、关闭默认LLM与等车独占回归。另用真实 AstrBot v4.27.3 注册与调度/分发代码隔离验证54项原静默场景及20项第三方模拟场景，覆盖分流前存在高优先级第三方处理器时仍不跳过后续处理器。call_llm=True 在上游表示禁止默认LLM，不能因方法名误传False。未接入真实音乐接口和QQ账号，音源与实际消息发送需现场验证。

v1.26.4 验证：**1127 项测试通过，1 项跳过**。更新面板与通知分流回归：面板没有原生@标签、只显示无新增@前缀的名字且点击填入@名字；原始群名片优先于QQ昵称；通知继续按uid原生@且不叠加姓名填字。原群号普通文本、收件人隔离、计时和旧入口回归保持通过。未登录真实QQ，填字的客户端交互不等同原生@对象。

v1.26.3 验证：**1127 项测试通过，1 项跳过**。覆盖通知按uid去重且仅原生@、面板成员用原生标签而不输出缓存QQ昵称、历史names快照不再叠加姓名、车辆移除后重试仍按原uid通知、入退队/满员/发车正文不输出缓存人名，原群名片优先缓存策略和群号普通文本发送保留。另通过 v4.27.3 真实注册与54种处理流程隔离检查；QQ API使用模拟，原生标签的姓名及点击交互由真实客户端处理，面板广播也带原生@。

v1.26.2 验证：**1125 项测试通过，1 项跳过**。覆盖帮助短名称/旧入口兼容、真实handler发车先Markdown @再纯数字msg_type=0、配置模板时仍不包裹数字、前条通知失败不先发数字、数字失败重启后只补发数字、不重复已确认@、旧待发群号转换可重放及写失败保护。QQ接口使用模拟；已验证发送参数，未验证真实客户端的下划线和号码操作弹层。

v1.26.1 验证：**1117 项测试通过，1 项跳过**。新增简写解析、无车号离队/解散/发送群号在多车下仅操作本人队伍、未入队不能回退操作他人的唯一队伍，OneBot 对新简写仍静默。另通过 v4.27.3 实际注册与处理流程54种平台/消息隔离检查；未登录真实QQ，JSONv2和MySQL schema20均不变。

v1.26.0 验证：**1103 项测试通过，1 项跳过**。队列回归按新规则重写，覆盖首次满3人专属通知且仅重计一次、并发/离队后补员不延时、离队提醒、一人一队、免车号定位、成员解散、4分钟合并广播及独立清理、北京时间日界重号/唯一token、群名片优先及QQ昵称回退、点击填入标签、旧存档v1原子迁移与重启补发。另通过 v4.27.3 真实注册与处理流程50种隔离组合检查；QQ API/时钟使用模拟，未登录真实QQ，客户端搜索弹层、自动换行和原生@令牌未作不实保证。

v1.25.6 验证：**1086 项测试通过，1 项跳过**。新增真实入队后仅 @ 同车原有成员、未满3人9分钟/满3人以上15分钟重计时、重复请求不通知/不延时、多车隔离与拒绝跨车加入、老成员等待时长及广播节奏保留、通知失败后重启补发及原子写回滚回归。QQ API 与时钟为模拟，未向真实官方群发送消息。

v1.25.5 验证：**1083 项测试通过，1 项跳过**。新增官方 WS/Webhook 的非等车命令、普通聊天、空消息、配置关闭/DB 未就绪时静默处理，以及官方排表工具绕过防护；原官方等车、OneBot 全部原命令/聊天边界与身份关联回归继续通过。另用 v4.27.3 真实注册、事件终止、处理器调用及调度/处理/回复阶段做隔离检查，44 种平台/消息组合均无误发、LLM 请求、后续处理器或队列访问；未登录真实 QQ。

v1.25.4 验证：**1049 项测试通过，1 项跳过**。覆盖新旧入口解析到同一内部动作、官方双接入发送、友谊等车帮助按钮、新旧帮助主题与 OneBot 静默处理；v4.27.3 实际注册/管道隔离检查的 28 种新旧指令形式均无 OneBot 回复或 LLM 调用。存档格式与 schema v20 保持兼容，未登录真实 QQ。

v1.25.3 验证：**1025 项测试通过，1 项跳过**。覆盖原始 OpenID 头像与已解析角色名分离、32px 图文排列、胜率/计时次级引用样式、重启刷新后头像与实际剩余时间、满3人15分钟切换，以及官方原生/模板 Markdown 参数；原队列计时、权限和 SnowLuma 静默回归继续通过。未登录真实 QQ，颜色最终由客户端主题渲染。

v1.25.2 验证：**1023 项测试通过，1 项跳过**。新增 OneBot 群聊/私聊、数据库未就绪和功能关闭时的静默拦截、帮助别名、正常聊天/身份确认不拦截、官方双接入面板发送及定时发送拒绝 OneBot 的回归。另用 AstrBot v4.27.3 的实际注册函数、事件终止方法、处理器调用、管道调度、处理及回复阶段进行隔离检查：20 种 OneBot 指令形式均无发送、无 LLM 调用、无队列访问；未登录真实 QQ。

v1.25.1 验证：**975 项测试通过，1 项跳过**。过滤器测试桩按框架契约构造，覆盖旧实例写法导入即失败、三种过滤器的类型/raise_error与审批优先级。另使用 AstrBot v4.27.3 实际 CustomFilter、register_custom_filter 和 register_llm_tool 代码对整个插件模块执行隔离导入：原 v1.25.0 ZIP 复现同一 TypeError，修复版三个自定义过滤器及 LLM 工具均注册成功。其余框架服务仍为隔离替身，未登录真实 QQ，也未在此补丁重复运行不涉及变更的数据库集成。

v1.25.0 验证：**973 项测试通过，1 项跳过**。覆盖 QQ/OpenID 同用户查询、自己的 ID 绑定/解绑/改名/我的战绩、原QQ超管/战队管理/AstrBot权限继承及无额外授权、战队/AppID范围和撤销生效、官方端不得冒充原QQ确认、未验证不得直接认领、公开展示别名不授予权限、首次无群设置时唯一原QQ定位、角色改名稳定。SQLite事务执行真实查询/写入校验仅存码哈希、原QQ验证、一次性/过期/重发、归属变化失效、唯一关联、写入回滚、撤销不删用户/ID；另在独立 MySQL 8.4 容器实测新表创建、迁移重放、原QQ确认、保留QQ及撤销，1项通过；测试容器已清理，未使用生产库。未接入真实 QQ / 官方机器人，平台权限和发送需部署验证。

v1.24.0 验证：**940 项测试通过，1 项跳过**。覆盖官方/Webhook 指令隔离与私聊/频道/禁群/DB拦截、SDK Markdown/审核模板/动态键盘参数、发车仅填输入框、未填群号不发车、180/540/900秒边界、超3人/重复加入不重置、降至不足3人重计时、多车/一人一车、发车排除本人提及与解散全员提及、旧按钮/事件去重、按平台/AppID/群隔离、存档损坏和原子写失败、跨群并发、重启保留截止及待发提醒、主动权限关闭后的补发、等待时长与资料错误降级、公开战绩关联不改归属、北京时间当月同队去重ID胜率且排除平局、任务卸载取消和配置默认值。全部 QQ 接口与时钟为模拟，MySQL 集成未启用，未向真实官方机器人发送消息。

v1.23.0 验证：**892 项测试通过，1 项跳过**。覆盖仅排表工具注册、单文本参数、命令/工具同名单同种子输出一致、默认及指定规则、引号空格 ID、命令前缀与同名前缀队名保留、当前群名单保存、TK、无比赛结果入库、原文只发送一次、无参数/不完整名单错误、私聊/禁用/数据库拦截、发送失败无自动重试。另用 AstrBot v4.27.3 实际注册方法与本地工具执行器进行隔离模拟，校验 schema、None 结束循环与 clear_result 防止遗留消息重发。MySQL 集成未启用，未连接真实 LLM 或 QQ 验证自然语言触发。

v1.22.0 验证：**875 项测试通过，1 项跳过**。覆盖多月/中文/逗号解析与去重、单一名次数、跨年/默认月、全批次当月拦截、各月独立积分/封顶/本队范围、空月跳过、普通成员只读、单条群公告含各月和每人合计、QQ/群号限定、重复结算公告与群内 @ 去重、API 失败/超时/失败封包及 QQ 查询失败降级。SQLite 事务适配验证跨队跨月隔离、第二月失败和取消全部回滚；另新增独立 MySQL 集成用例但本次未启用。平台调用均为模拟，未在 QQ 实机发布公告。

v1.21.3 验证：**845 项测试通过，1 项跳过**。覆盖独立/内嵌趋势的单点居中、两点与整月点位的两端对称留白、等距排列、日期与累计场次曲线横向对齐；已检查图片预览。MySQL 集成未启用，未进行 QQ 实机验证。

v1.21.2 验证：**839 项测试通过，1 项跳过**。覆盖多个 ID 与综合列同图同指标行并排、七个 ID 在同图续排不遗漏、单图输出、下方趋势及名字空格保留；角色/我的战绩共用有场次 ID 的明细查询，汇总/趋势/绑定与标准回复链不变。已检查虚构数据预览；数据库集成未启用，QQ 实机展示需更新后确认。

v1.21.1 验证：**838 项测试通过，1 项跳过**。覆盖角色/我的战绩在零个、一个、多个活跃 ID 时的图片与文字回退过滤、明细去重、原集合汇总和趋势不变，以及同月份总场次/平局判断和无额外 SQL 查询。schema v19 不变；数据库集成未启用，QQ 实机展示需更新后确认。

v1.21.0 验证：**825 项测试通过，1 项跳过**。新增五类战绩主体/月份/ID 集合与趋势路由、标准图片回复、多 ID 明细、零友谊/趋势不可用/生成失败回退、绑定与权限拦截、并发文件隔离；实际 Pillow 渲染验证竖版、分页不漏 ID、长名空格保留、密集整月点位标签避让，指标与集合踢馆次数同源及大积分完整显示。已人工检查虚构名称预览；MySQL 集成未启用，QQ 实机展示需安装后确认。

v1.20.4 验证：**799 项测试通过，1 项跳过**。恢复标准图片/点评路径，新增本队/全战队/别名排行先 yield 图片后生成点评、不停止事件、不直接发送，以及同会话独立请求测试。数据库 schema v19 与战报状态规则保留。未连接生产环境，无法据此确认普通聊天或服务器 DNS 已恢复。

v1.20.3 验证：**809 项测试通过，1 项跳过**。使用真实 aiocqhttp ActionFailed 模拟用户日志中的图片 Highway/DNS 失败，覆盖先文字后点评、同月同数据/奖金保留、全战队图片截断后回退完整文字行、无人格静默、未知结果不重发、文字/点评发送失败及取消传播。未连接生产 QQ、LLM 或数据库，也未修改服务器 DNS。

v1.20.2 验证：**795 项测试通过，1 项跳过**。覆盖两条命令单截止 ID/旧多 ID 和引用用法拒绝/零更新成功/权限，事务核验截止归属、异常取消回滚，以及实际 SQL 执行中超过 100 份、包含截止 ID、较新记录保持、其他战队不变、较小截止范围恢复与重复执行。schema v19 与导出规则不变；数据库集成测试未启用，未连接生产数据库或 QQ。

v1.20.1 验证：**780 项测试通过，1 项跳过**。补充默认/全部/胜场/负场在转发、CSV、JSON 和旧别名下均排除踢馆、仅有踢馆时默认无结果、两种类型各自按发送状态分包和筛选。数据库 schema v19 与标记写入路径不变；未连接生产数据库或 QQ。

v1.20.0 验证：**755 项测试通过，1 项跳过**。覆盖默认状态分包、状态/类型/胜负组合筛选、CSV/JSON 独立文件与筛选状态一致、100 节点上限、引用整包/单份及 ID 标记、恢复与重复操作、无匹配/重复/不完整引用不写、权限与群设置拦截、按战队整批事务、取消回滚、迁移中断重放及两条导出查询的状态字段。数据库集成测试未启用；未连接生产数据库或 QQ，安装后的迁移和引用节点操作需实机确认。
补充战队隔离核验：使用独立 SQLite 实际执行标记 SQL（仅转换占位符、略去 MySQL 行锁），确认 a队标记不会改变 b队、混合战队 ID 整批拒绝、a队恢复未发送不会清除 b队状态。对应 MySQL 事务/迁移测试保持不变；本次只补充测试与文档，v1.20.0 运行代码未变。


v1.19.4 验证：**711 项测试通过，1 项跳过**。新增踢馆类型解析及关键字引号保护，覆盖合并转发、CSV、JSON 与全部/胜场/负场组合，进攻/守馆双视角、绑定玩家及无人守馆、仅有友谊报时无结果、默认混合导出和趋势玩家名兼容。使用模拟数据库/平台，未连接生产数据库或 QQ。

v1.19.3 验证：**684 项通过、1 项跳过**。覆盖真实排表/记录/轮次 handler 的直接发送与普通回复流隔离、已存在单空格草稿恢复、ID 内多空格/标记/比分原写法/CRLF/头部保留、规范化幂等及解析结果不变；禁群不得直发、部分错误在战报后提示、发送异常不得普通回复重试。平台发送使用模拟接口，具体外部整理器与 QQ 端新路径仍需现场验证。

**数据库测试需显式设置 `ASTRBOT_TEST_MYSQL_ENABLE=1`**；独立使用
`ASTRBOT_TEST_MYSQL_HOST/PORT/USER/PASSWORD`，默认本机，不读取插件配置。
建删库名为 `astrbot_battle_report_test_<进程号>`，应指向隔离测试服务。
新增集成测试覆盖身份并发、同名归属、角色日期趋势、KOF 队伍趋势、中断迁移重放、跨队同名趋势，以及战队授权持久化/隔离/撤销、v17→v18 保留业务数据和现有空格 ID 的完整读写，以及默认友谊群与明确配置的区分、历史属性保持不变。

**踢馆侧的 DB 验收标准（★必跑）：** `test_raid_does_not_move_friendly_numbers` —— 插入一份踢馆报后，**所有友谊查询的返回值必须逐字段不变**（比对时把 `raid_points`/`total_points` 等踢馆字段摘掉）。这是 §5-M13 那 18 处 `kind` 过滤的**唯一**验收手段：漏写一处不会报错，只会让数据静默变脏。另有 `test_raid_same_player_keeps_friendly_untouched`（同一个人既打友谊又踢馆时，友谊口径仍不变）。

> 数据库测试默认整模块跳过；启用前请配置隔离实例。测试进程之间使用不同库名，避免互相删库。
>
> ⚠️ **指纹唯一键改变了这些测试的前提**：同一测试内插入"内容一字不差"的两份战报现在会抛 `DuplicateReportError`。此前靠"只改 `group_id`/`submitted_by`"来造两份数据的用例，必须改成有真实的 `match_time` 差异（见各用例里的注释）。

---

## 13. 运维与版本

- **版本号有三处，必须同步改**：`metadata.yaml` 的 `version`、`main.py` 的 `@register(..., "1.47.1")`、`README.md` 第 3 行的版本徽章（实际漏改的就是这一处）
- **部署**：插件目录放到 `AstrBot/data/plugins/astrbot_plugin_battle_report`，管理面板启用（`requirements.txt` 自动装 `aiomysql`、`Pillow`）
- **启动即迁移**：`initialize()` 建库建表 + 跑 `_init_schema` 迁移；迁移异常会导致全插件"数据库未连接"
- **凭据**：MySQL 密码存于 `data/config/astrbot_plugin_battle_report_config.json`；本仓库是公开仓库，勿把生产凭据写入代码或提交

---

## 附：一句话总结每条铁律的落点

| 铁律 | 落点 |
|---|---|
| 口径是全局的 | §5 的 14 条 + §7.4 反向索引 |
| 同一件事有多个实现 | §7.3 的 19 条同源实现（第 10、11、12、17、18 条已收敛，留作"别再拆开"的警示；第 15 条 `friendly` 过滤**恰恰是反例** —— 它在 18 处手写，没有共用实现；第 16 条排行列布局**也是反例** —— 数据行是手写定长列表；第 19 条是 v1.15.0 新登记的「面板必须取原始分量」） |
| 历史数据不会重算 | §7.2 七步 + `SCHEMA_VERSION` 迁移 + §5-M12「改指纹算法 = 破坏历史去重」 |
| 加一个新类型会波及全部旧类型 | §7.1「新增一个战报类型」+ §5-M13 的 18 处 `kind` 过滤 + §12 的 `test_raid_does_not_move_friendly_numbers` |

v1.27.1 验证：**1257 项测试通过，1 项跳过**。覆盖呼叫全体原生标签/按钮、官方WS与Webhook及模板发送、按群/连接/AppID共享冷却、跨车/多用户/并发/事件去重、精确30分钟边界、重启/跨日/空房、持久化失败不发送、取消/未知送达不重试、冷却格式校验、平台勾选权限与OneBot静默；另通过真实AstrBot v4.27.3注册/指令过滤/分发的184项隔离场景。平台消息使用模拟接口，未登录真实QQ或验证每日@全体额度；JSON v2及MySQL schema20不变。

v1.27.2 验证：**1259 项测试通过，1 项跳过**。覆盖呼叫全体与当前多车完整面板同条发送、头像/群名片/等待和清理时间、空房不建车、过期车排除、普通广播不重复@全体；官方WS/Webhook及审核模板使用同一完整正文，保留共享冷却与失败不补发。另通过真实AstrBot v4.27.3分发的184项隔离场景；未登录真实QQ，客户端呈现仍需现场确认。

v1.27.3 验证：**1260 项测试通过，1 项跳过**。覆盖呼叫结果/手动查看/定时广播冷却时隐藏按钮、原六按钮和顺序保留、跨群独立、重启保持及1800秒精确边界后恢复；官方WS/Webhook及模板键盘同步验证，旧按钮与文字入口仍受冷却保护。另通过真实AstrBot v4.27.3注册/分发的184项隔离场景；未进行真实QQ客户端验证。

v1.28.0 验证：**1301 项测试通过，1 项跳过**。覆盖用户查询地址/日期与固定域名限制、分页/空结果/错误页/编号/完整性、左右侧对齐、规则/比分/替补/判罚/轮内顺序/内部空格、友谊隔离/日期越界/相近队名、只读快照与原导出字段保留、取消/重启/落盘失败/最近20次、构造注册与重载清理；另通过真实AstrBot v4.27.3注册/分发的184项隔离场景。使用真实v4.27.3页面bridge和Web SDK的本地Chromium测试覆盖创建、抓取样本、分类分页、原文文本安全、390px手机/深色布局、匿名401和JSON下载。站点与数据库使用隔离样本；开发网络白名单未放行rep.ygobbs2.com，未验证线上十月数据或连接生产数据库。


v1.29.0 验证：1321 项默认回归通过、5 项跳过；隔离 MySQL 8.4 的74项回归全部通过（含旧 INT 库升级、schema21重放、云端事务/并发/分页）。真实 v4.27.3 注册/分发184项隔离检查，以及官方bridge/Web SDK的Chromium验证覆盖三Tab、混合勾选、两种收件人、预览与模拟发送、重拉去重、390px/深色、匿名401和JSON下载。未连接生产数据库或发送真实QQ；开发网络未放行战报站，线上页面未实测。


v1.29.1 验证：**1325 项测试通过，5 项跳过**；新增4项自定义唤醒回归，并使用真实 AstrBot v4.27.3／当前参考源码的唤醒阶段验证48种组合（中文/数字、带/不带斜杠、无前缀/其他前缀/斜杠前缀、平台允许/屏蔽）。另通过184项既有平台隔离检查。未登录真实QQ，不涉及数据库迁移。


v1.29.2 验证：1325 项默认回归通过、5 项跳过。使用真实 v4.27.3 bridge/Web SDK 与样本数据库、模拟 OneBot 的 Chromium 验证，iframe 使用 AstrBot 的 allow-scripts/allow-forms/allow-downloads sandbox（无 allow-same-origin）：默认本地Tab、三Tab顺序、列表全文、真实剪贴板复制后粘贴逐字比对（本地/云端/弹窗、ID内空格和双空格）、Clipboard API备选及失败反馈、临时字段清理、跨页选择/发送预览/模拟回执、文本安全、390px/深色、匿名拒绝和下载通过。未改SQL或连接生产DB/QQ。


v1.29.3 验证：Node语法检查及真实v4.27.3 bridge/Web SDK的sandbox浏览器验证通过，覆盖固定箭头在本地/核对/云端Tab的分页路由、首页/末页/单页状态、滚动后固定位置、跨页勾选保留、390px边界及正文避让；原全文复制的实际粘贴、发送预览/模拟OneBot回执、文本安全及登录保护继续通过。本次仅调整WebUI，不涉及SQL或QQ接口变更。


v1.29.4 验证：Node语法检查与真实v4.27.3 bridge/Web SDK的sandbox浏览器检查通过；366份样本分13页，验证页码栏显示高度上限、真实滚轮仅滚页码、直接跳第12/13页与当前页高亮、切Tab/恢复数据后的页码更新、首末边界及跨页勾选。2200px宽屏核验箭头与页码位于战报容器外侧，滚动停靠和390px手机边界通过；原全文复制实际粘贴、发送预览/模拟回执和登录保护继续通过。仅调整WebUI，不改数据库或QQ接口。


v1.29.5 验证：1335项默认回归通过、5项跳过；新增10项处理器包装/稳定身份/运行期路由回归。对旧v1.29.4安装包使用实际AstrBot注册、StarManager绑定、显示名修改、唤醒与分发代码复现无发送，修复版通过192种组合：v4.27.3及当前参考源码、重复加载、中文/数字及斜杠/裸形式、三种前缀、默认/仅开放/全部开放/禁止策略。测试走实际群历史读取、配对与双空格原文输出，QQ/数据库I/O模拟；另通过184项既有跨平台/第三方/未知指令LLM隔离检查。无数据库迁移，未连接生产QQ或数据库。


v1.29.6 验证：1348项默认回归通过、6项跳过；隔离MySQL8.4的75项检查通过，含胜负筛选后的COUNT/分页/类型组合及未知/无关队排除。真实v4.27.3 bridge/Web SDK sandbox浏览器验证：搜索/战报X与宽度一致、长短全文同排卡片等高、非空到空结果的视口/搜索栏几何不变、三个Tab的胜负筛选/总数/页码及核对不重抓、13页直跳和容器外侧控件、390px/深色、实际复制粘贴、发送预览/模拟回执及匿名拒绝。未连接生产QQ/DB；无schema迁移。


外部独立访问（v1.30.0，F-47）：导出器在插件目录外的新建／空目录中原子生成index/app/style/standalone.js/standalone.css/VERSION六个静态文件，明确0755目录与0644文件以兼容非root Nginx，不导出后端／凭据。原Pages继续使用bridge；导出页前置同接口HTTP适配器，固定同源 `/api/plug/astrbot_plugin_battle_report/comparison/`，保留服务端鉴权。使用AstrBot登录／退出接口及明文原密码（仅HTTPS或回环SSH入口）、可选TOTP／恢复码；JWT只在内存，Cookie由AstrBot决定。登录过期弹出登录，不自动重放读写请求，尤其不得自动重发QQ发送POST；退出调用后端再刷新清UI。Nginx仅允许登录／退出及插件核对前缀，其余API拒绝，不在插件内监听新端口。提供SSH回环和HTTPS模板，独立账号与服务端战队授权未实现；前端筛选不是授权。具体部署见STANDALONE_WEBUI_GUIDE.md。


v1.29.7 验证：Node语法及真实v4.27.3 bridge/Web SDK sandbox浏览器检查通过。使用可阻塞的模拟API保持慢请求，核验旧卡片仍在、加载交互被禁用、同页刷新全过程scrollY/右轨道Y不变，长页切短页/单条/空数据时右箭头X/Y保持一致；等宽/等高/胜负筛选、13页跳转、390px/深色、实际复制粘贴及模拟发送继续通过。无SQL或QQ接口改动，未连接生产QQ/数据库。


v1.30.0 验证：1353项默认回归通过、6项跳过。独立入口在隔离的真实Nginx上验证回环HTTP及HTTPS（测试证书）、代理白名单／匿名401／无关API404；使用AstrBot v4.27.3原密码校验、登录与JWT代码验证PBKDF2和旧MD5存储的原密码登录，2FA使用模拟校验器核验挑战与验证码传递。浏览器覆盖无iframe登录、内存token／Cookie复用、退出清UI、401后无自动POST重放、胜负筛选、全文复制实际粘贴、JSON下载、模拟OneBot发送与390px布局、公网HTTP登录禁用。未连接生产DB或真实QQ；无SQL／schema改动。


自动独立入口（v1.30.1，覆盖F-47默认部署方式）：StandaloneFrontend通过AstrBot >=4.27.3的dashboard.server.APP._app兼容层挂载两个/battle-report路径路由，必须核验app.state.core_lifecycle.star_context与当前实例context同一对象。构造期处理热安装，on_astrbot_loaded处理冷启动APP晚于插件构造；重复挂载幂等。路由位于SPA兜底前，只替换带本插件唯一标记的旧路由，不改其他路由顺序；卸载按对象身份清本实例路由，不能删除重载后新实例路由。仅白名单六个内存静态资源，HEAD长度正确，未知资源404，禁用目录遍历。API／登录仍走AstrBot原鉴权和限流，不修改中间件、源码、Nginx／Docker／防火墙，不监听新端口。兼容失败记录日志并保留Pages。内置HTML标记使页面沿用现有后台HTTP／HTTPS；手动导出不含该标记，仍要求HTTPS／回环。两模式共用build_assets与同一JS，避免版本内容分叉；无新配置或schema。


v1.30.1 验证：1358项默认回归通过、6项跳过。冷启动／热安装、重复注册、旧实例卸载不删新实例、原路由顺序和API匿名401、静态白名单／HEAD／遍历拒绝均通过。实际AstrBot v4.27.3兼容适配器构造及原鉴权中间件／密码／登录／JWT代码下的浏览器验证：无Nginx或独立端口，/battle-report/直接登录与2FA挑战传递、内存JWT／可用Cookie复用、公开HTTP沿用后台协议且无Cookie时仍可用JWT、退出清UI、401不重放、筛选／全文复制实际粘贴／JSON下载／模拟QQ发送、手机布局；手动导出站仍拒绝公网HTTP登录。真实注册／绑定／唤醒／分发192项动态轮次及184项平台隔离检查通过。未连接生产DB或真实QQ，无SQL／schema或服务器配置改动。


配置及测试补充（v1.31.0）：不新增插件顶层配置或数据库版本；platform_command_profiles目录增加“战报登录 · OneBot私聊”，受原平台前置过滤并额外校验私聊及现任战队管理员。账号在网页管理而非_conf_schema明文保存。test_main覆盖取码平台／群／权限、原自动挂载及16条核心插件路由；test_official_queue覆盖满员超时直接补发／tick后补发／重启、一次消费、入新车后永久作废、未满员及人工解散拒绝。隔离MySQL覆盖get_admin_teams查询与撤销，不使用生产配置。


v1.31.0 验证：1378项默认回归通过、7项跳过；隔离MySQL8.4的76项检查通过，含QQ管理战队查询／撤销及参数化范围。浏览器使用真实AstrBot v4.27.3 Web SDK／兼容层／鉴权及登录代码，覆盖密码账号创建／重置／启停、密码及QQ码登录、Cookie复用／改密／过期不重放、跨队／核心API拒绝、撤权清旧数据与切换QQ、全文复制／JSON下载／模拟QQ发送和390px；可选真实Nginx HTTP／HTTPS（测试证书）验证新增auth／team API转发、Secure Cookie、范围拒绝和退出。真实注册／绑定／动态轮次192项、平台隔离184项继续通过。官方等车仅模拟时钟／接口验证，覆盖满员超时后一次补发／重启、入新车后永久失效、未满员／人工解散拒绝；未发送真实QQ消息、未连接生产数据库或当前在线战报站。数据库schema21及原LLM／网络配置不变。


v1.31.1 测试补充：test_web_accounts覆盖自动账号去重／唯一初始密码／重启恢复、改密及停用不重置、旧文件兼容／名称冲突、原子失败回滚与密钥损坏拒绝；test_main覆盖授权后建号、部分失败、启动补齐、本人私聊初始密码和QQ码独立可用；test_team_webui覆盖自动同步、拒绝手工建号／删除、后台查看初始密码及跨身份拒绝；隔离MySQL覆盖现任管理员QQ去重名单及撤销。


v1.31.1 验证：1388项默认回归通过、7项跳过；隔离MySQL8.4的76项检查通过，含管理员QQ去重查询和撤销。使用真实AstrBot v4.27.3 SDK、兼容层及鉴权代码验证独立入口与原Pages中的自动账号同步、初始密码查看／清除、初始密码登录、重置／启停、QQ码、改密、跨队拒绝、撤权清数据、复制／下载／模拟发送及390px。无生产数据库或真实QQ消息，schema21不变。


v1.32.0 测试映射：test_web_management检查六条API匿名401／战队403、核心身份读写、非法参数与页码、陈旧编辑及密码文件失败后的部分成功；test_report_archive_mysql新增战队目录／搜索分页、角色QQ变更与官方映射原子回滚、同队ID转绑／陈旧归属／并发检查。核心插件注册22条路由、独立入口仍4条，无新端口／配置或schema变更。


v1.32.0 验证：1414项默认回归通过、11项跳过；隔离MySQL8.4的80项检查通过。真实AstrBot v4.27.3 SDK／桥接及鉴权代码下，独立入口与原Pages验证管理Tab显隐、队伍分页搜索及多管理员、队员新增／改名／QQ编辑、保留空格的ID绑定／解绑／确认转绑、角色资料安全文本展示、手机390px和返回原战报；战队密码／QQ码及核心API边界回归保留。数据库验证本队范围、名单／资料／归属旧值检查、并发冲突和QQ变更关联的原子回滚；未发送真实QQ消息、未使用生产数据库。


v1.32.1 管理员选择：复用master-only GET management/members，include_admins=1时额外读取当前本队管理员QQ快照，未传参数保持原响应，非法标记拒绝；不新增路由或SQL方法。编辑已知名单沿用打开时expected，未预载战队首次成功获取快照后初始化既有标签。默认成员模式、20条分页／搜索、无QQ禁选、QQ去重、单个手动兜底且不写角色，保存才提交列表。切换战队同步清空标签／草稿并禁用保存直至加载成功；搜索不清选择，隐藏手动模式不携带未添加QQ。弹窗关闭／切身份清除QQ标签和候选，序号＋目标对象＋open／role拒绝旧响应，原名单比较及自动建号不变。test_web_management覆盖候选快照／旧响应兼容／参数与越权；实际SDK浏览器覆盖标签／移除／重复／无QQ／手动无匹配／候选分页／切战队／关闭后的迟到搜索。


v1.32.1 验证：1416项默认回归通过、11项跳过。真实AstrBot v4.27.3 SDK／鉴权下，独立入口与原Pages浏览器验证默认成员候选、可移除标签、未绑定QQ禁选、候选分页／搜索保留选择、单QQ手动兜底／批量字符拒绝、QQ去重、显式保存、切队清选择、关闭后迟到搜索隔离及身份清理。原数据库SQL／schema21不变，沿用既有22条核心插件路由。


v1.33.0 会话与传输口径覆盖此前8小时／会话仅内存／内置公网HTTP例外：SESSION_TTL=604800，自首次登录固定7天，QQ码本身5分钟不变。web_accounts.json v1增加可选sessions，key只存令牌SHA256，值仅QQ／account_id／revision／expires，最多2000条、文件2MiB／0600／原子写，兼容旧文件；格式损坏拒绝加载，过期／超出一周／账号停用或版本不符不恢复。创建会话落盘失败不签发，退出落盘失败回滚并明确失败；改密／停用／删除的凭据与会话删除同一次保存，失败一起回滚。close仅清内存不删除持久记录，未用QQ码与限流窗口仍不恢复；authenticate每次重查当前战队名单，观察到撤销则删会话并保存，异步查名单后再核验账号版本与会话，不能在并发撤销后返回有效身份。

管理员沿用AstrBot现有认证／JWT／2FA／Secure HttpOnly Cookie（当前默认7天），不自发核心JWT、不保存核心JWT或原密码。前端用非认证Cookie记录最近成功的master/password/code，有偏好时只恢复该身份，防止旧team Cookie遮盖master或team失效后自动回落到旧master；修改此Cookie不提供权限，所有数据请求仍原服务端校验。密码和令牌不写localStorage/sessionStorage/URL，401仍不自动重放POST。

公网独立入口前端禁用HTTP登录，服务端auth和team API在读凭据前拒绝非TLS，后端经本机／内网可信代理的X-Forwarded-Proto=https可识别，不信公网peer伪造头。仅client与URL主机同时回环时放行HTTP供本机／SSH隧道；SSH外网段由部署者隧道加密。核心插件API options返回secure_passwords，原Pages隐藏不安全链路的密码账号入口，account_update查看初始密码／重置等在解析payload前拒绝非TLS。原AstrBot自己的登录API／原Pages桥接及中间件不改，核心后台整体HTTPS仍由部署配置保证。

scripts/setup_report_https.py仅生成可选IPv4私有CA／含IP SAN服务器证书及Nginx配置，默认独立8443，不修改系统或启动服务／开放端口。OpenSSL标准TLS1.2/1.3，CA私钥与服务器私钥0600，公网仅精确提供ca.crt和原认证／战报前缀。新／空目录且插件目录外，参数校验防配置注入，不覆盖已有密钥；CA指纹须通过可信服务器终端核对后在客户端导入信任，不建议忽略证书警告。可信公共证书可替换生成证书；只用IP不等于只能私有CA。数据库及平台QQ／LLM口径不变。

新增测试映射：test_web_accounts覆盖一周边界／跨重启／仅存摘要／注销与改密停用撤权持久撤销／存储失败回滚／坏会话文件／异步撤销；test_team_webui覆盖一周Secure Cookie、重建认证服务、明文HTTP与伪造代理头拒绝、HTTPS代理／回环及核心密码接口拦截；test_report_https_setup验证真实OpenSSL CA链／IP匹配及错误IP拒绝、权限、目录防覆盖与参数拒绝。


v1.33.0 验证：1439项默认回归通过、11项跳过。真实OpenSSL生成IP证书并校验CA链／IP匹配和错误IP拒绝；真实Nginx HTTPS配合CA验证客户端，覆盖不受信CA拒绝、私钥／其他核心API拒绝、原AstrBot Cookie助手的Secure／HttpOnly／7天期限及浏览器重开恢复、战队认证服务重建后恢复与7天过期、过期不回落到残留管理员身份。实际SDK独立入口及原Pages继续验证权限、密码管理、复制／下载／模拟QQ发送；公网HTTP连隐藏表单触发也不发密码请求。本机／SSH回环保留，源SQL及schema21不变；未部署用户服务器或发送真实QQ消息。


NAT部署文档：以实际docker port输出0.0.0.0:6185为准，公网34300由服务商NAT转发至宿主机6185，Docker为6185→6185；新公网34331经TCP NAT到宿主机Nginx8443，回源127.0.0.1:6185。专用教程加入absolute_redirect off保持相对跳转，保留Host公网端口，区分本机8443校验与公网34331访问、NAT及两侧防火墙；旧错误回源34300定向改回6185，保留证书。IP输入改为直接变量赋值，示例地址明确须替换，补充read提示语与实际输入的区别及退出等待状态的方法。仅修改教程／索引，不改插件、schema或任何已部署的Docker／NAT配置。


v1.33.1 页面精简：移除共用HTML的顶部header及专属样式（英文标题、战报管理标题、站点标签、说明、只读标记），不保留占位。Pages、自动独立入口和可选静态导出共用同一份页面；保留独立入口账号操作区及登录／详情对话框的eyebrow样式。数据库schema21、接口与权限不变。

验证：8项既有独立入口／静态导出检查通过；浏览器使用真实AstrBot v4.27.3 Pages桥接和独立入口适配器，覆盖1440px桌面与390px手机、功能Tab切换、标题移除、无横向溢出及账号操作区不遮挡。使用隔离样本和模拟连接，未连接生产数据库或发送QQ消息。


v1.33.2 短登录码：QQ私聊取码由brc_长令牌改为8位字母数字（约40位随机空间），secrets.choice生成，排除0/1/I/O且同时含字母和数字。登录大小写归一，服务端先严格校验ASCII格式再查摘要，仍仅内存SHA256、5分钟有效、限用一次、30秒取码间隔／新码废旧、现有限流及QQ当前授权复查；原brs_会话和7天持久化不变。生成时检查全部已发码，包括当前QQ的旧码，防跨QQ碰撞及旧码复用；32次失败明确拒绝，保留仍有效旧码且不新增取码冷却。前端支持手输与整条机器人回复提取，不能截取长密码／长令牌中的8位子串；自动与导出资源共用。数据库schema21、原账号密码／核心JWT／HTTPS边界不变。

验证：43项账号／战队API／独立入口／静态导出检查及9项OneBot取码／自动配置入口检查通过，包含码格式和大小写、混合字符、碰撞／换码及失败保留、失效／单次／限流和跨队权限。真实浏览器配合AstrBot v4.27.3 SDK与独立入口，验证8位手输、大小写、单行输入框自动去掉换行后的整条取码回复提取、带有效期标题的回复、长密码／长令牌不误截取及390px布局。仅使用隔离样本，未向真实QQ发码或使用生产数据库。


v1.39.2 查看本地战报原文。本地战报、友谊检查明细与改期、核对列表与对照、QQ 发送预览统一使用「查看原文」。点击时通过 `GET comparison/local-reports/<match_id>/original` 按当前授权战队及本地 ID 读取 `raw_text`，保留原始格式。友谊检查明细使用更正后的正文。云端和历史核对快照继续使用其原数据。原文弹窗以纯文本显示，关闭与切换身份时清除正文并丢弃迟到响应。

v1.39.0 日期更正。新增 `POST comparison/friendly-limits/reports/<match_id>/date`，由 `save` 区分预览和保存。校验当前战队授权、旧日期和有效友谊赛胜者。目标日按照现有主体战队、日期和对手汇总双向胜场，双方各不超过 3 胜才可保存。保存与提交、删除及主体回填共享数据库会话锁，在同一事务复查并更新日期和内容指纹。提交原文继续保存在 `raw_text`，标准导出使用更新后的日期。原战报 ID、对局及发送标记随记录保留。

v1.34.0 每日友谊检查：F-51，固定上限双方每天各3胜，不新增指令或配置。get_daily_friendly_counts按本地home_team／kind=friendly／match_time整月SQL预聚合，再由friendly_audit统一合并A/B颠倒和大小写，按日期／对手计算双方胜场及超出值；所有页共用全月汇总，胜者缺失／不符、非本队参赛或同队对阵不计并提示数量。默认只看超限，可看全部，3:3不超限。日期使用比赛DATE，独立本月默认以北京时间计算，不重置旧Tab月份。两个新GET使核心插件路由由22增至24，原四条独立挂载不变；汇总和详情都先按当前team_admins授权，详情参数化限定home_team／月份内day／对手／friendly／有效winner。原文仍走local_record和copyButton；检查无写库、不改指纹、历史胜者或积分，不将云端当本地统计。前端完整页先聚合后分页、两侧轨道复用；加载中保留旧节点但inert，失败明确未完成，关闭／切Tab／过期／切身份丢弃旧响应及清除正文。schema21不变。

验证：1459项默认回归通过、12项跳过；11项隔离MySQL归档／本地列表检查通过，包含新增整场而非duel计数、跨群和反向对阵、月份边界、home_team及kind隔离、未知胜者跳过、全月汇总／分页和查询前后原表逐行不变。实际AstrBot v4.27.3 SDK／opaque iframe与独立入口战队登录浏览器验证双方阈值、默认本月、汇总／提示、侧栏翻页、明细36份分页、弹窗内复制后实际粘贴逐字相等、空结果／数据库错误区分、关闭明细及会话失效拒绝迟到响应，覆盖1440px与390px；原三Tab切换及无标题布局继续通过。未连接生产数据库、网站或发送真实QQ消息。


v1.34.1 呼叫全体修复：现场2026-11-10北京时间16:37的QQ HTTP400返回code/err_code=40034142、message“消息发送失败，@全体成员次数超限”，确定为平台次数限制。QueueSendError保留可用平台错误码／消息，公共require_receipt统一拒绝非字典／无有效字符串id／显式错误code/err_code/retcode/status，main适配器与队列均使用；botpy1.2.1 ServerError只保留文字，按已知完整错误内容识别。取消原发送前30分钟预留，房间锁和已落盘事件ID继续防并发／重复投递；本次panel hide_call_all仅控制成功面板外观，不提前提交冷却。仅成功回执后从确认时刻开始1800秒并保存，失败／超时／取消不新增冷却、不进入outbox、不自动重试，用户新消息可显式重试。成功后冷却保存失败时日志说明已发出，当前进程保留冷却，后续保存恢复可落盘；磁盘故障未修复时不能保证重启保留。无QQ额外权限、平台额度或发送格式修改，JSONv2与schema21不变；旧已存截止不猜测成功／失败来源，不批量清除。

验证：1489项默认回归通过、12项跳过；包含额度超限／错误回执／无ID／网络异常／超时／取消不占冷却、普通操作和重启不补发、重复事件去重／并发只发一次、用户新消息显式重试、成功从回执时间开始计时和成功后保存失败保留内存冷却。下载并按PyPI SHA256核验qq-botpy1.2.1官方wheel，直接使用原始ServerError类复现现场错误，在真实插件handler配合模拟QQ接口下，WS/Webhook与原生／审核模板4项兼容检查通过。未向真实QQ群发送测试消息；失败原因依据用户现场日志确认。

### v1.35.0 平台默认配置与呼叫全体回归

- `tests/test_onebot_call_all.py`覆盖原子事件防重、成功回执起算、重启/并发/群与账号隔离、失败/取消不冷却、显式重试及存档错误。
- `tests/test_main.py`覆盖无@/裸命令OneBot发送原生全体、官方WS/Webhook默认静默、手动官方权限兼容、私聊/禁群/DB/总开关/参数拒绝。
- `tests/test_platform_policy.py`与配置schema测试覆盖直接修改各协议默认、即时读取、连接专属覆盖、默认目录一致及传输硬限制。
- 真实AstrBot配置加载与注册/唤醒/分发使用隔离I/O验证；未登录真实QQ验证按钮客户端或@全体额度。

验证结果：默认测试1521项通过、12项按测试配置跳过；另在真实AstrBot v4.27.3及当前参考源码验证默认配置补齐/修改保留和144项注册、绑定、唤醒、分发场景。QQ及数据库I/O使用模拟接口。

### v1.36.0 无@回调按钮

- test_queue_callback：SDK对象/原始字段、映射格式拒绝、透传其他按钮、订阅、重复挂接/移除/卸载及在途取消。
- test_main：原生type1、原SDKACK、OneBot目标核验、按钮/命令/重启共享冷却、新面板隐藏及不变更原键盘、并发只发一次、失败不冷却、无映射/重复映射/权限/禁群/账号/ACK失败不发全体；发送前权限和映射变化复核。
- 默认回归1555项通过、12项跳过。另通过真实qq-botpy1.2.1 ConnectionSession.parser→Interaction→Client.ws_dispatch→插件→BotAPI.on_interaction_result的WS/Webhook 2项检查，以及AstrBot v4.27.3/当前参考源码144项注册/绑定/唤醒/分发与配置补齐验证。所有外部QQ/DB I/O为模拟，不代表真实QQ客户端/平台额度实机结果。

### v1.36.1 互动成功回应兼容

默认测试1585项通过、12项跳过。新增空/空白/None/JSON对象/JSON文本/字符串零码的归一化验证，明确错误码/失败状态/非法响应保留拒绝；插件回调空ACK后只发送一次全体并共享冷却。另用原qq-botpy1.2.1 _handle_response、BotAPI.on_interaction_result、ConnectionSession解析和Client分发验证25项场景：WS/Webhook下HTTP200/202/204、空正文/Content-Type charset JSON文本/零码成功，HTTP400、JSON错误码、无效文本及失败状态不调用OneBot且不冷却，并直接运行v1.36.0原ACK方法复现同一个RuntimeError。外部QQ及DB传输均为模拟；不声称已在用户服务器验证。

### v1.36.2 冷却剩余时间反馈

默认回归1593项通过、12项跳过；tests/test_main覆盖精确18分32秒普通文字、互动回应0、按钮/手动/重启共用冷却且until不变、并发仅一次全体及其他点击仅文字、重复事件防重、账号/禁群/权限/映射变化拒绝文字、提示超时不重试，ACK或登录期间冷却到期只回结束提示。另通过25项真实qq-botpy HTTP解码/API/解析/分发验证，所有成功回应场景均追加冷却点击并确认code0/单段text/截止不变，原HTTP及错误回应拒绝行为保留。外部QQ与DB I/O模拟，未在真实QQ群验证。

### v1.36.3 月初友谊趋势合并

`tests/test_trend_opening.py` 覆盖不同场次权重、间隔日期、无胜负的日期、跨年跨月、月内不足三天和合并点的轴标签。战绩卡分发和文字回退使用同一合并数据。
