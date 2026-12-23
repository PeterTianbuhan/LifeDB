# 按已有数据选部件

查询只读索引。可以只带走索引和查询代码，采集设备可以离线。下面的命令从仓库根目录运行，`$DB` 指向仓库外的私有索引目录，其他路径都由使用者指定。只对确认过的输入操作。

| 入口 | 索引 | 从哪里来 |
| --- | --- | --- |
| messages | messages.sqlite | 规范化聊天导出或已有 LifeDB 消息库 |
| commits | commits.sqlite | 可信的本地 Git 仓库 |
| agents | agents.sqlite | 指定的 Codex 或 Claude Code 会话文件 |
| browsing | browsing.sqlite | Chrome 用户目录或副本 |
| transactions | finance.sqlite | 微信支付导出的 XLSX |
| photos | album.sqlite | Android MediaStore 元数据或已有 USB 备份索引 |
| phone | liferecord.sqlite | LifeRecord 接收端的 derived 目录 |
| music | music.sqlite | 网易云音乐桌面播放记录副本，或已有播放、榜单索引 |
| sql | power.sqlite | macOS 睡眠与唤醒 |
| sql | replay-transcripts.sqlite、progress.sqlite | 已导出的字幕和视频播放进度 |
| highlights | highlights.sqlite | 书摘接入示例，参考 `lifedb/demo.py` 的 highlights 表 |

## 有导出文件就能做

- `python -m lifedb --data "$DB" index-chat "$JSONL"` 导入完整快照。每行包含字符串字段 `id, sent_at, platform, chat_id, sender_id, sender`。消息 ID 全库唯一，时间带时区。正文至少填写 `sender_text, quoted, forwarded, unattributed` 之一，引用人另放 `quoted_sender`。不确定归属的文字进 `unattributed`。更新要显式给 `--replace`，传入所有平台的完整快照。
- 已有含 `conversation_id, message_kind, content_json` 等字段的 LifeDB 消息库时，直接用 `python -m lifedb --data "$DB" index-chat --from-lifedb "$OLD_DB"`。保留原库并另选输出目录。转换跳过缺发送者、时间或可用文字的记录。这里没有聊天客户端采集器。
- `python -m lifedb --data "$DB" index-git "$REPO" --alias "$NAME"` 读取当前 HEAD 的历史。重复运行按别名替换，其他仓库保留。只看提交，`mine` 是邮件地址匹配。
- `python -m components.desktop.dialogs codex "$DB" "$FILE"`，可换成 `claude`，支持多个文件。按 ID 去重追加。读 .zst 在 Python 3.12 上另装 `zstandard`。自动遮盖可能漏掉敏感文字。
- `python -m lifedb.collectors.chrome "$PROFILES" "$DB"` 增量读取根目录下 Default 和 Profile 开头的配置目录。包含页面标题、网址、搜索词和可能的同步设备名。只读指定副本就不需要正在运行的浏览器。
- `python -m components.desktop.wechat_bills "$XLSX" --root "$DB"` 另装 `openpyxl`。会在 `$DB/evidence` 保存账单原件和导入记录。多账户用稳定的 `--account` 标识。支出方向合计未扣除退款。
- `python -m lifedb --data "$DB" index-phone "$RECORD_DATA"` 读取 `$RECORD_DATA/derived/YYYY-MM-DD/HH/`。只需完整目录副本。增量更新时会移除副本里已消失的小时。
- `python -m lifedb.collectors.netease "$COPY" "$DB"`。输入是桌面客户端 `webdb.dat` 的离线 SQLite 副本，须有 `playingCount`、`dbTrack`、`historyTracks` 三张表。只导入本地曲目和播放记录，按曲目 ID 和播放时间去重。时间统一为 UTC+8。无需登录，不获取云端记录。

## 用 SQL 查新来源

[Mac 电源记录](desktop/mac_power.py)只保留日志内的顺序、UTC+8 时间和事件类型。每次运行用当前日志重建快照。日志会轮换，序号仅在本次快照内有效。确认要读这台 Mac 的电源记录后执行。

```sh
python -m components.desktop.mac_power "$DB"
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" register-source mac_power \
  --file power.sqlite --table power --fields seq,at,event \
  --description 'Mac 设备状态，UTC+8。sleep 睡眠，darkwake 后台唤醒，wake 正常唤醒。'
```

在 `execute` 中可以写 `sql("SELECT event, count(*) AS n FROM mac_power GROUP BY event")`。预定的唤醒请求不计入结果。设备唤醒不能证明有人在使用电脑。

## 回放字幕和播放进度

`python -m lifedb.collectors.playback "$DB" --subtitles "$VIDEOS" --progress "$JSON"`。两个选项可以只给一个。每次提供该来源的完整快照，缺失的记录会从对应索引移除。给不同用户分别建库。

- `$JSON` 形如 `{"records":[{"course_id":"c","episode_id":"v","position_seconds":15,"completed":false,"updated_at":"2026-04-01T12:00:00+08:00"}]}`。每段视频只保留一个进度，更新时间不能推算观看时长。
- `$VIDEOS` 是单个账号的字幕目录。每段视频一个子目录，目录名是字符串 `course_id|episode_id` 的 UTF-8 字节的 SHA-256 小写十六进制值。`episode_id` 使用播放器保存进度时的视频 ID。目录内的 `subtitles.json` 形如 `{"version":1,"cues":[{"start":10,"end":17,"text":"湖边"}]}`，时间单位是秒。只有 `subtitles.partial.json` 时会标记为未完成。没有课程目录时，课次归属留作未知。
- 同时传入两份导出时，进度表的 `excerpt` 可包含播放位置附近的字幕原文。需要时再授权这一列。字幕可能转写有误。

按[登记表说明](../queries.md)选择需要的列。下面这组授权可以搜索字幕并区分覆盖范围，查询进度时只返回视频标识、位置和更新时间。

```sh
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" register-source tracks \
  --file replay-transcripts.sqlite --table sessions --fields session_key,coverage --description '字幕完成度'
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" register-source cues \
  --file replay-transcripts.sqlite --table cues --fields session_key,idx,start,end,text --description '字幕，起止时间为视频内秒数'
python -m lifedb --data "$DB" --registry "$DB/catalog.sqlite" register-source progress \
  --file progress.sqlite --table progress --fields course_id,episode_id,position_seconds,updated_at --description '每段视频最近保存的位置'
```

```python
sql("SELECT session_key, start, text, coverage FROM cues JOIN tracks USING(session_key) WHERE instr(text, ?)", ["湖边"])
```

## 需要手机时

LifeRecord 的 Android 客户端叫「生活记录」。用[模拟上传测试](../tests/test_phone_to_query.py)可以在本机验证从接收到查询的过程。

- **相册时间和尺寸**。手机授权 ADB 后，`python -m components.desktop.album_metadata --data "$DB" --serial "$SERIAL"` 只读媒体库字段，更新整份元数据快照。不会复制图片和视频。
- **备份原件**。仅当使用者明确需要全量备份时，用 `python -m components.desktop.album_usb --root "$ARCHIVE" --adb adb --serial "$SERIAL"`。目标为单独的现有目录，会拷贝可见的照片和视频，检查剩余空间。再用 `python -m components.desktop.album_metadata --archive "$ARCHIVE" --serial "$SERIAL"` 补元数据。查询可直接指向 `$ARCHIVE/state`。两种索引分开放。
- **连续记录**。在 `components/android` 用 JDK 17、Gradle 9.5.1、Android SDK 37 运行 `gradle :app:testDebugUnitTest :app:assembleDebug :app:lintDebug`。应用要求 Android 12 及以上。录音、定位、通知、应用使用记录等按需开启，先确认权限、涉及人员的同意和存储位置。上传需要自己的 HTTPS 地址和上传令牌。应用内自动相册备份还依赖单独配对的接收设备，这里的 USB 路径可以独立用。

## 需要接收手机上传时

在 `components/server` 查阅 `deploy/liferecord.env.example`，用环境变量配置数据目录 `LIFERECORD_DATA` 和两个不同的随机令牌 `LIFERECORD_UPLOAD_TOKEN`、`LIFERECORD_READ_TOKEN`，各至少 24 个字符。运行 `python -m liferecord.app`，默认只监听回环地址。自行构建不同包名的 Android 应用时，若使用应用内更新，让接收端 `liferecord/defaults.py` 的 `ANDROID_PACKAGE` 与构建时的 applicationId 一致。手机连接需要另配 HTTPS。读取令牌也可写入小时摘要。不要把令牌放进 URL。

音频默认由本地 SenseVoice 处理，依赖和模型路径见 `requirements.txt` 和 `liferecord/local_asr.py`。只收集不转写可设置 `LIFERECORD_ASR_BACKEND=api` 并留空 `LIFERECORD_ASR_BASE_URL`，原始音频仍会保存。配置外部转写地址会向该地址发送音频。可选的 `windows` 模式等外部转写结果，仓库未附带该工作机。进行服务端测试时安装 numpy，准备 ffmpeg，再运行 `python -m unittest discover -s tests`。
