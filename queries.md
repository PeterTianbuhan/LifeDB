# 把一次查询留下来

一个数据源可以只是本地 SQLite 的一张表。登记它允许查询的列以及这些列的含义，Agent 就能自己写查询。经常用的脚本可以存成 Code Mode 里带参数的函数。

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

`discover(query="tables")` 返回允许查询的表名、列名、类型和说明。`discover(query="select")` 给出筛选和分页参数。下面是可以交给 `execute` 的脚本。

```python
p = select("talk", fields=["sender_id", "id"],
           where=[["sender_text", "contains", "看鸟"]],
           order_by=["-sent_at", "-id"], limit=50)
p
```

SQLite 负责过滤、排序、选列和限制行数。程序拿到 `p["items"]` 和 `p["page"]`。如果只想读结果，`compact=True` 返回列名和按列排列的行。要继续翻页，使用相同的筛选条件、包含唯一键的稳定排序和 `offset=p["page"]["next_offset"]`。翻页期间数据更新可能改变位置。大表尽量先用有索引的字段缩小范围，`contains` 可能扫描整表。

跨表时先取少量 ID，再用 `where=[["id","in",ids]]` 批量读取另一张登记表，在脚本里合并。字段必须在该表的授权范围内，包括用来筛选、排序但不返回的列。时间值按表中存储的格式和精度比较。跨平台查询要把平台也纳入身份键。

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

登记库保存字段清单、脚本文本、参数名、类型和说明。例参用于试跑和推断类型，不写入库。例参也可能进入终端历史，使用虚构值。脚本里的常量会保存。重名更新须明确加 `--replace`。脚本可用 `select`、`around`、`today`、`yesterday` 和 Monty 支持的 Python 子集。每个 API 调用计一次读取，内部查询继续扣同一份 16 次的额度。脚本没有注册、修改或递归调用其他 API 的权限。

## 谁能做什么

能操作本地命令行的 Agent 可以按授权运行登记和保存命令。给只读客户端提供 `python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" serve`。MCP 仍然只有 `discover` 和 `execute`，新的函数在下一次查询即可见。登记模式只提供登记的字段，未指定登记库时使用原来的内置读取器。两者是分开的入口。不要让只读客户端决定启动参数、数据目录或登记库。

自行配置网络时，最简单的方式是让 MCP 客户端通过已经配置好身份和主机校验的 SSH 连接，在数据所在的机器运行上述 stdio 命令。不要把命令、令牌或目的地址放进查询脚本。需要自定义通道时，把 `Route(send)` 交给 `lifedb.stdio.serve(client, route=...)`。宿主的 `send` 负责鉴权、连接、超时和响应校验，每次只传完整的 discover 或 execute 请求。默认断线报错。只有本地副本也已获授权时才考虑 `allow_local_fallback=True`，此时检查 `served_by`。远端的查询错误直接返回。

用 `python -m experiments.registered` 检查一次性脚本与保存后的函数是否得到同样的证据。
