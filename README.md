# 苹果健康监控

![Python](https://img.shields.io/badge/Python-3.10%2B-blue) ![Engine](https://img.shields.io/badge/Engine-AstrBot-green) ![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey) ![Plugin](https://img.shields.io/badge/Plugin-Apple%20Health-orange) ![License](https://img.shields.io/badge/License-MIT-yellow)

把 iPhone「健康」里导出的心率、静息心率、步数、睡眠、血氧、体重和体脂收进来，写入已经装好的 Body Monitor。查询、基线和主动关心仍由 Body Monitor 负责。

本插件不连接苹果的服务器。手机上的导出 App 把 JSON 推到运行 AstrBot 的这台电脑。

## 安装前

先安装并启用 **Body Monitor 身体数据监测**，数据端口保持 `7788`。用主人 QQ 私聊发一次 `/body_target_add here`，主动关心才知道发给谁。

## 配置

| 项 | 作用 |
| --- | --- |
| 上传口令 | 手机请求头 `api-key` 的值。留空则拒绝所有上传。 |
| 接收端口 | 默认 `7790`。 |
| 转发地址 | 找不到 Body Monitor 的数据库时，才转发到 `http://127.0.0.1:7788/upload`。 |

改完配置后重载本插件，再重载一次 Body Monitor。

不要把 `7790` 或 `7788` 映射到公网。手机和这台电脑需要在同一个 Tailscale 网络里。Windows 防火墙要允许 Tailscale 访问 `7790`。

## 手机

用 Health Auto Export 或 Marrow 建一个 REST 自动化：

- 地址：`http://<这台电脑的 Tailscale 地址>:7790/apple-health`
- 请求头：`api-key`，值与上传口令相同
- 格式：JSON
- 指标：心率、静息心率、步数、睡眠、血氧、体重、体脂
- 打开分批上传

心率固定一种推法。不聚合是逐条采样，按天聚合是当天平均。两种轮流开，基线会混在一起。

## 使用

私聊发 `/body_status` 查看最近的数据。大约连续 7 天每天都有记录之后，Body Monitor 才按个人基线主动关心。默认 23:00 到 08:00 不发。

睡眠评分沿用 Body Monitor 的算法，用深睡占比估算，不是苹果的睡眠分。心率变异性，以及水分、骨量、内脏脂肪，这里不接收。

问健康数据，或插件主动关心时，数字会交给当前正在使用的模型。
