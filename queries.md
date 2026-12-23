# 把一次查询留下来

一个数据源可以只是某台机器上 SQLite 的一张表。登记它允许查询的列以及这些列的含义，Agent 就能自己写查询。经常用的脚本可以存成 Code Mode 里带参数的函数。

## 例子

用仓库的虚构数据回答“谁自己提过看鸟”。只看原话，在同一平台按发送者保留最近一条证据。书名引用、转发和录音转写的归属都不能从发送者名字推断。

在仓库根目录激活已安装依赖的 Python 环境。令 `DB` 指向一个新的空目录，放在仓库外。

```sh
python -m lifedb --data "$DB" demo
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" register-source talk \
  --file messages.sqlite --table messages --fields id,sender_id,sender_text,sent_at \
  --description '单个平台的聊天记录。sender_text 是发送者原话。sent_at 是 UTC+8 的 ISO 时间。'
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" discover tables
```

`discover(query="tables")` 返回登记表名、列名、类型和说明。用 `discover(query="sql")` 看参数。下面这段脚本可以直接交给 `execute`。

```python
sql("SELECT sender_id, id FROM talk WHERE instr(sender_text, ?) ORDER BY sent_at DESC, id DESC", ["看鸟"])
```

每次 `sql` 执行一条只读 SQLite 查询。用 `?` 配合列表，或 `:word` 配合字典绑定值。同一节点上的登记表可以直接 `JOIN`，即使它们在不同文件里。跨节点时分别查询，再用脚本合并。涉及远端表时，整条 SQL 和传入的参数都会发到该节点，只传这次需要的值。

`sql` 默认返回 50 行，`limit` 最多 200。结果在 `items` 中，`compact=True` 则返回 `columns` 和 `rows`。`page.has_more` 表示这条 SQL 的结果还有下一页。SQL 里的 `LIMIT` 会先截断结果。需要翻页时用包含唯一键的稳定排序，在语句末尾加 `LIMIT -1 OFFSET ?`，下一页的偏移量加上本次返回的行数。翻页过程中数据更新可能改变位置。

筛选、排序和关联也只能使用已登记的列。列名重复时用 `AS` 区分。查询可用常见的聚合、字符串、时间和窗口函数，函数清单见 [registry.py](lifedb/registry.py)。大表尽量先用有索引的字段缩小范围，`instr` 可能扫描整表。时间按表中存储的格式和精度比较。跨平台查询要把平台也纳入身份键。

## 存成函数

把要变化的值改成 `params["word"]` 这样的参数，脚本最后一个表达式就是返回值。[完整例子](experiments/who.monty) 在结果不全时拒绝下结论。

```sh
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" save-query who \
  --script experiments/who.monty --example '{"word":"看鸟","since":"2026-04-08T00:00:00+08:00"}' \
  --description '找出自己提过这个词的人，按人返回最近一条消息 ID'
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" discover api_who
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" execute \
  'api_who(word="望远镜", since="2026-04-08T00:00:00+08:00")'
```

登记库保存字段清单、脚本文本、参数名、类型和说明。例参用于试跑和推断类型，不写入库。例参也可能进入终端历史，使用虚构值。脚本里的常量会保存。重名更新须明确加 `--replace`。脚本可用 `sql`、`around`、`today`、`yesterday` 和 Monty 支持的 Python 子集。每个 API 调用计一次读取，内部查询继续扣同一份 16 次的额度。脚本没有注册、修改或递归调用其他 API 的权限。

## 聊天在这台机器，相册在另一台

假设照片索引里有一列 `day`，记录拍摄当天的日期，跟聊天用同一时区。我想知道，朋友自己提起看鸟的那天，我拍了多少张照片。

```python
hits = messages(keyword="看鸟", part="sender_text", fields=["id", "sent_at"], limit=1)["items"]
out = []
for hit in hits:
    day = hit["sent_at"][:10]
    p = sql("SELECT count(*) AS count FROM photos WHERE day = ?", [day])
    out.append([hit["id"], day, p["items"][0]["count"]])
out
```

`photos` 搬到另一台机器后，脚本照用。照片所在的机器只回传计数和分页信息。想一次统计多天，可以写 `sql("SELECT day, count(*) AS n FROM photos GROUP BY day ORDER BY day")`。没有照片的日期不会出现。

## 节点自己报到

中枢给每台机器配一条可信通道。表名、字段、说明由那台机器自己维护。节点报到时发送自己愿意共享的整份目录，新增和撤回的表在中枢下一次查询时生效。每次报到只替换这台机器的目录。不同机器争用同名表时整次登记失败，原目录保留。给来源起稳定的名字，换机器之前先在原节点撤回。

下面的例子用 SSH。两个方向都需要事先核验主机和身份。把示例路径换成自己的路径，配置和数据库放在仓库外。

**中枢**把 `$HUB` 设为私有目录，写入 `$HUB/routes.json`。每一项只有节点名和查询该节点的固定命令。

```json
{
  "album": ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "album-host",
            "cd LifeDB && exec .venv/bin/python -B -m lifedb --data ../indexes --registry ../shared.sqlite serve-table"]
}
```

**相册机**把 `$TO_HUB` 指向另一份 JSON 文件。接收端要把认证身份绑定到固定命令，例如为这台机器的专用 SSH 密钥指定只能执行下面的 `receive album`，不要允许调用者自选节点名。登记内容不能指定命令或地址。

```json
{
  "command": ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "hub-for-album",
              "cd LifeDB && exec .venv/bin/python -B -m lifedb --hub ../directory receive album"],
  "clocks": {"photos": "day"}
}
```

`clocks` 可省略。指定时间列后会额外读该列的最小值、最大值，发送到中枢作为登记时的时间范围。只选已开放的 ISO 日期或数值时间列。字段类型、表说明和时间范围本身也可能涉及隐私。登记时不会发送文件路径、原始记录、保存的脚本或其他节点的表。

假设相册机有 `../indexes/album.sqlite`，表 `photos` 有一列 `day`。只向这条通道开放一个专门的登记库。

```sh
python -m lifedb --data ../indexes --registry ../shared.sqlite --announce-to "$TO_HUB" register-source photos \
  --file album.sqlite --table photos --fields day --description '每张照片一行，day 为 UTC+8 拍摄日期'
python -m lifedb --data ../indexes --registry ../shared.sqlite --announce-to "$TO_HUB" announce
```

第一条命令在本机登记并主动上报。第二条可以单独用于开机、重连或重试。把 `--announce-to` 留在节点的启动或更新命令里，`serve` 启动、`register-source` 和 `unregister-source` 都会触发上报。用 `unregister-source photos` 撤回授权会保留原始数据。上报失败时本地变更仍然生效。中枢离线期间撤掉的权限，来源端仍会在每次读取时拒绝。

**回到中枢**，用之前的 `$DB` 和 `$HUB` 打开同一个查询入口。

```sh
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" --hub "$HUB" --readers messages discover sources
```

末尾换成 `execute` 可从标准输入读脚本，也可以换成 `serve` 或 `save-query`。只有远端表时，`$DB` 可以是空目录，省略 `--registry` 和 `--readers`。中枢的 `directory.sqlite` 只保存登记信息。停用一台机器时从 `routes.json` 移除它，已保存的目录不会因此删除。

`discover("tables")` 每台机器检查一次。离线时仍显示上次登记的字段和时间，标明 `available=false`。查询失败不能当作零条。看 `reads` 里的表名和 `node` 追溯来源。不同库没有共同的事务快照。

内置函数如 `messages(fields=["id"])` 从读取器返回的行中选字段，保留页的时间范围等信息。`compact=True` 可以让所有行共用一份列名。

## 谁能做什么

- 宿主决定启动参数、数据目录、登记库和连接方式。只读 MCP 客户端只看到 `discover` 和 `execute`，登记的函数在下次查询可见。
- 不指定登记库或中枢时，沿用内置读取器。指定任意一个后默认只读登记表和保存的函数。用 `--readers messages,browsing` 显式开放这两个完整读取器，包括相应的时间线能力。列授权仅适用于 `sql`。保存函数时只启用它需要的读取器，调用端也必须启用这些读取器。函数使用调用时的表名和字段权限。旧函数默认无此授权。
- 通道配置可以启动程序，只使用自己审核过的配置。固定命令每次从标准输入读取一条 JSON 请求，收到 EOF 后返回一条 JSON 响应并退出。传输方式可换。`serve-table` 只接受目录状态检查和本机登记表的只读 SQL，不接收 Python 脚本或转发请求。SQL 和参数可能带有其他来源的信息，只连接获准接收这些数据的主机。
- 想把整次查询交给另一台机器执行时，可以用 SSH 启动那里的 `serve`，或把 `Route(send)` 交给 `lifedb.stdio.serve(client, route=...)`。宿主的 `send` 负责鉴权、连接、超时和响应校验。默认断线报错。只有本地副本也已获授权时才考虑 `allow_local_fallback=True`，此时检查 `served_by`。这个选项只作用于整次查询的路由。

从旧接口迁移时，中枢和 `serve-table` 节点要一起更新。原有表登记可以继续使用。调用过 `select()` 的保存脚本需要改用 `sql()`，再用 `save-query --replace` 试跑并覆盖。

用 `python -m experiments.registered` 比较一次性脚本和保存后的函数。跨进程联查的完整例子在 [test_composition.py](tests/test_composition.py)。
