# Linux 服务部署

[English](README.md) · [项目说明](../README-zh.md)

使用 Python 3.12 和经过验证的 `requirements.lock`。版本目录放在
`/opt/avecove-harbor/releases/<commit>`，`current` 指向当前版本，虚拟环境
单独放在 `/opt/avecove-harbor/venv`。

创建无登录权限、无 sudo 的独立系统账号 `harbor`。将服务文件安装为
`/etc/systemd/system/avecove-harbor.service`。配置保存在
`/etc/avecove-harbor.env`，属主 root、权限 `0600`，由 systemd 读取。
使用独立 Bot Token，并按 JSON 数组填写 `OWNER_IDS=[123456789]`、
`FORWARD_TO=[123456789]`。如账号支持，设置 `DEEPSEEK_MODEL=deepseek-flash`。
同一个 Token 只能运行一个轮询实例。

数据保存在 `/var/lib/avecove-harbor`。启用服务后支持开机启动、故障重启，
内存上限 384 MiB，不开放入站端口。本方案不启动可选网页控制台。

## 运维

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now avecove-harbor
sudo systemctl status avecove-harbor
sudo journalctl -u avecove-harbor --since '10 minutes ago'
```

更新前只停止此服务，将数据及受保护的配置备份到仅 root 可读的位置。
按锁文件安装依赖，将 `current` 切换到审核后的提交，启动并验证 `/ping`
及双向对话。回滚时恢复旧版本、旧依赖，必要时恢复数据备份。

## 本次恢复的保护措施与边界

- 普通用户回复消息和支持的附件均进入私信转发流程。
- 管理员可回复文字、图片、文档、视频、音频、语音、贴纸、动图及视频便笺。
  相册逐条转发；尚不支持编辑、引用和相册整体同步。
- 回复映射按管理员会话隔离，重启后保留最近 10,000 条；更早记录需用户重新发消息。
- 默认每位普通用户每分钟 6 条，全体每分钟 30 条，超额静默丢弃；管理员不受入站限流影响。
- 默认每个进程每滚动小时最多 120 次 AI 请求，含重试及所有供应商；缓存命中不计次数。
  这是请求次数上限，不是金额预算；进程重启后重新计数。
- 可用 `AI_MAX_REQUESTS_PER_HOUR`、`PUBLIC_MESSAGES_PER_MINUTE`、
  `PUBLIC_TOTAL_PER_MINUTE` 调整。AI 故障或额度耗尽时，普通私信仍按备用分类转发。
- 任务存储遵循 `DATA_DIR`；启动后恢复提醒，通过主程序的事件循环发送。
- 自动周报、月报、年报尚未实现，不能将早期规划视为现成功能。
