# 一次查询

比如想知道「谁自己说过想看鸟，前后我在查什么资料？」。先用 `discover(query="tables")` 看有哪些表。下面是[示例数据](lifedb/demo.py)上的一次 `execute`。

```python
sql("""
    SELECT m.id, m.sender_name, m.sender_text, b.title
    FROM messages m LEFT JOIN browsing b
      ON abs(unixepoch(b.visited_at) - unixepoch(m.sent_at)) <= 300
    WHERE instr(m.sender_text, ?)
    ORDER BY m.sent_at, m.id, b.visited_at
""", ["看鸟"])
```

只在发言正文里查，引用和转发不会算到发言人头上。网页与消息相差五分钟以内，只能说明时间接近。

`sql` 支持单条只读 SQLite 查询。用 `?` 配合列表，或 `:word` 配合字典绑定值。默认返回 50 行，最多 200 行。`compact=True` 时返回列名和行数组。检查 `page.has_more`，翻页用包含唯一键的稳定排序和 `LIMIT -1 OFFSET ?`。不同次读取之间索引可能更新。SQLite 可用函数和限制见 [sql.py](lifedb/sql.py)。

## 留下常用查法

[who.monty](experiments/who.monty) 在单个平台里按人找最近一条原话。用已有的虚构数据目录试跑。`DB` 是仓库外的空目录，`SCRIPTS` 是单独的脚本数据库路径。

```sh
python -m lifedb --data "$DB" demo
python -m lifedb --data "$DB" --scripts "$SCRIPTS" save-query who \
  --script experiments/who.monty --example '{"word":"看鸟","since":"2026-04-08T00:00:00+08:00"}' \
  --description '每人最近一次提及的消息 ID'
python -m lifedb --data "$DB" --scripts "$SCRIPTS" execute \
  'api_who(word="望远镜", since="2026-04-08T00:00:00+08:00")'
```

脚本由宿主保存，例参只用来校验和推断类型。脚本里的常量会保存，例参也可能进入终端历史，用虚构值。替换时加 `--replace`。API 调用和内部 SQL 共用读取预算，脚本不能写库、访问网络或再调用其他 API。给 MCP 启动参数加上同一个 `--scripts` 即可调用。

## 自己的表

`CodeMode(directory)` 使用[现成来源](components/README.md)。若已有自己的 SQLite 表，直接指定允许查询的列。可以把多个文件放在同一份表定义里，照常用 SQL 关联。

```python
from pathlib import Path
from lifedb import CodeMode
from lifedb.sql import Table
from lifedb.stdio import serve

db = CodeMode(tables={
    "notes": Table(Path("journal.sqlite"), "entries",
                   {"id": "INTEGER", "body": "TEXT"}, "一行一篇日记"),
})
serve(db)
```

表名、列名和声明类型要与库中一致。新列不会自动开放。需要在标准来源上增加表时，从 `lifedb.tables.indexes(root)` 取得字典再加一项。账单按账户和交易号取最新版本，原始导入记录留在来源端。类似的处理见 [tables.py](lifedb/tables.py)。

## 另一台机器

Agent 只连接一个 MCP。宿主可传入 `route=Route(send)`，把一次 `discover` 或 `execute` 整体交给另一台机器。`send` 使用自己的已认证通道，把请求交给对端的 `client.handle`，返回对应的 MCP 响应。地址、凭据和目标选择由宿主控制。不要把没有授权的代码或参数交给其他机器。

默认连接失败就报错。有授权的本地副本时可用 `Route(send, allow_local_fallback=True)`。连接不可用时返回 `None`，回退结果带 `served_by="local-fallback"`。远端 SQL 报错会原样返回。同一段脚本的所有读取都在一处执行。参见[一次转发八次查询的测试](tests/test_routing.py)。
