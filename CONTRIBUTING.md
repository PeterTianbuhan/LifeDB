# 可以一起试的几个问题

## 手机断网后，补传会记两遍吗？

在仓库根目录用 Python 3.12 装好 `requirements.txt` 的依赖，跑这一个测试就能试。

```sh
python -m unittest discover -s tests -p test_phone_to_query.py -v
```

[测试](tests/test_phone_to_query.py)在本机临时起一个接收服务。模拟手机上传一批虚构的记录，假设没收到确认，再把整批传一遍。接着建两次索引，用 Code Mode 查「组会」。应该只转写一次、命中一条，时间线上仍然只有两条付款通知。转写用固定文本，测试不需要手机、录音、模型或任何账号。

可以试试把故障往前挪。比如文件传了一半断网，接收端要留下哪些东西，才能让手机下次少传一点？

- [Android 端「生活记录」](components/android/app/src/main/java/io/github/petertianbuhan/liferecord)里，`AudioParts` 恢复录音，`Outbox` 整理批次，`Uploader` 等服务器确认。录音写到半帧时中断的情况，可以从 [AudioPartsTest](components/android/app/src/test/java/io/github/petertianbuhan/liferecord/AudioPartsTest.java) 看起。
- [接收端](components/server/liferecord)里，`app.py` 验收文件，`processor.py` 按小时整理。两端各自的测试见[部件说明](components/AGENTS.md)。
- [手机索引和查询](lifedb/sources/phone.py)读整理过的小时目录。若转写晚到一小时，可以检查重建索引后还能不能按录音时间查到它。

## 查同一个问题，能少读多少？

[查询实验](experiments/NOTES.md)可以比较不同写法。欢迎给一个具体问题、两种查法和结果。除了读了几次、返回多少字节，也说说有没有漏掉本该找到的记录。

在 Issue 里贴最小的虚构例子和期望结果就很有用。请勿上传真实录音、通知、位置、设备标识或访问凭据。讨论耗电时，给出系统版本、记录选项、测量时长和耗电变化就够了。
