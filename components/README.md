# 可以从哪里开始

我会先翻翻手头已经有的记录。比如想知道最近在忙什么，浏览历史和 Git 提交就能提供不少线索。

| 手里有什么 | 可以试着问 | 代码 |
| --- | --- | --- |
| Chrome 历史 | 我第一次看这个项目是什么时候？ | [访问记录](../lifedb/collectors/chrome.py) |
| Git 仓库 | 哪几天在改这个问题？ | [提交历史](../lifedb/collectors/git_history.py) |
| Codex、Claude Code 会话文件 | 上次为什么放弃这个方案？ | [对话](desktop/dialogs.py) |
| 聊天导出 | 谁自己提过想去看鸟？ | [导入格式](../lifedb/sources/messages.py) · [区分原话、引用和转发](../lifedb/sources/attribution.py) |
| 微信支付账单 | 上个月常去哪家店？ | [导入与去重](../lifedb/collectors/wechat_bills.py) |
| 网易云音乐桌面记录 | 那周反复听了什么？ | [本地播放记录](../lifedb/collectors/netease.py) |
| 视频字幕和播放进度 | 上次停在哪一节，老师刚讲到哪儿？ | [字幕](../lifedb/collectors/subtitles.py) · [进度](../lifedb/collectors/playback.py) |
| Android 相册 | 上次拍照是哪天？ | [只取时间和尺寸等信息](desktop/album_metadata.py) · [备份原件](desktop/album_usb.py) |
| 手机传感器、应用使用记录、录音 | 昨天通勤时听到的那句话是什么？ | [生活记录](android/) · [接收和转写](server/) · [索引](../lifedb/sources/phone.py) |
| Mac 电源日志 | 电脑昨晚什么时候休眠？ | [休眠与唤醒](desktop/mac_power.py) |

[Health Sync 归档](desktop/health_sync.py)还可以保留导出文件的历史版本。目前只做文件备份，没有解析运动或健康指标。

挑一个来源就可以开始。聊天从已有的导出文件接入。涉及他人、定位或录音时，先确认授权和读取范围。

[怎么接入](AGENTS.md) · [怎么查](../queries.md)
