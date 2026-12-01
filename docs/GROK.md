# 找片：本地 Grok 接入

在 AstrBot 插件配置页的 **找片（影视识别）** 分组设置。默认关闭，先安装插件依赖、填写 Cookie 和 User-Agent，再开启并保存/重载插件。

## 用法和行为

- `/找片` 附带一张图片，或引用一条图片消息发送 `/找片`；也支持通用设置中的昵称，如 `小岁找片`。QQ 回复自动带出的 @ 与其他图片功能一样处理。
- 每次只提交一张图：优先当前消息第一张，其次引用消息第一张。不要一次发送多图要求联合判断。
- 沿用白名单；有独立的总开关、冷却、并发和排队上限。失败不会触发找本/搜图，也不占它们的并发名额。
- 使用已确认的 [固定提示词](../findvideo_prompt.txt)。上传 → WebSocket 临时会话 → 收齐流式结果 → 原文发送；不调用 AstrBot 的 LLM 二次整理。
- 每次新建 WebSocket 临时会话，发送 `is_temporary=True`、`disable_memory=True`；不复用对话、附件或历史。不承诺第三方服务端删除上传文件。
- 复用插件图片处理：原图最多 25 MiB / 4000 万像素，必要时缩放压缩到 5 MiB 内。结果是模型判断，状态与来源应自行核验。

## 安装与实现

使用运行 AstrBot 的同一个 Python 安装插件 `requirements.txt`，新增两个直接依赖 `curl_cffi` 和 `websockets`。插件更新时 AstrBot 通常会安装依赖；手动部署时可执行（将 `python` 替换为 AstrBot 实际解释器路径）：

```powershell
python -m pip install -r "C:\BOT\astrbot插件\soutubot\requirements.txt"
```

功能是插件自己的三个模块，不启动 FastAPI，不使用 Docker、Go、浏览器自动化，不需下载或加载参考项目。网络依赖按需导入，缺失时只报找片不可用，不影响其他模块启动。Python 要求与插件保持一致（3.11+）。

参考 [anojndr/grok.com-to-openai](https://github.com/anojndr/grok.com-to-openai) 已验证的 HTTP 上传流程、WebSocket 消息格式，结合前期验证结果实现了本插件的单图状态机。未纳入参考项目的源文件或函数实现。实现仅保留需要的上传、临时会话、文本流、错误与取消处理；没有账号池、长期记忆、多轮追问或图片生成。

## 获取登录参数

1. 在可信电脑浏览器打开 `https://grok.com/`，登录自己的账号，并确认能正常发送消息和图片。尽量让浏览器与运行 AstrBot 的机器使用相同网络出口。
2. 按 F12 → **Network / 网络**，刷新页面；选择一条发往 `https://grok.com/` 的已登录请求，例如 `/rest/notifications/list`。不要选图片 CDN 或其他域名。
3. 在 **Headers / 标头 → Request Headers / 请求标头** 中复制 **Cookie 的值**，填入 `grok_cookie`。需要一整行 `name=value; name=value`，不是 Cookie 表格、JSON、完整 cURL 或 `-b '...'`。
4. 从同一请求复制 **User-Agent 的值**，填入 `grok_user_agent`。不要把 `sec-ch-ua` 当作 User-Agent。
5. Cookie 中必须有 `sso`；建议完整复制同一会话中存在的 `sso-rw`、`x-userid`、`cf_clearance`、`__cf_bm`、`grok_device_id`。插件仅保留这六项，忽略统计跟踪项；缺少 `x-userid` 时用同一会话查询用户 ID。不要自行拼接不同电脑或不同登录会话的数据。
6. 如需显式代理，填写 `grok_proxy`，例如 `http://127.0.0.1:10808`（替换成 AstrBot 所在机器的真实端口）。上传、登录查询和 WebSocket 使用同一代理。留空不读取环境代理；系统 TUN 仍可能接管网络。不支持仅为某一阶段单独切代理。
7. 开启“启用找片”，保存并重载插件，在允许的会话发送 `/找片` 加图片。

Cookie 等同登录凭据，配置项设为密码输入，但 AstrBot 配置文件仍应按敏感文件保管。不要发到聊天、Issue、日志或提交到 Git；失效后按相同步骤覆盖。插件代码、默认配置和测试均不包含真实凭据。

## 参数

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `findvideo_enabled` | 关闭 | 独立总开关 |
| `grok_cookie` | 空 | 登录请求 Cookie，秘密字段 |
| `grok_user_agent` | 空 | 同一浏览器请求的 User-Agent |
| `grok_proxy` | 空 | 可选 HTTP/HTTPS 代理 URL，带认证时也是凭据 |
| `findvideo_timeout_seconds` | 180 | 总预算，包含排队、取图、上传、生成和发送；30–600 秒 |
| `findvideo_cooldown_seconds` | 10 | 每用户独立冷却，0–600 秒 |
| `findvideo_max_concurrency` | 1 | 同时查询数，1–3，默认避免账号并发限流 |
| `findvideo_max_pending_tasks` | 5 | 包含执行中的总任务上限，1–20 |

## 排错

- 未安装：检查同一 AstrBot Python 是否已安装 requirements.txt。找片网络依赖只在调用时加载。
- 401 / 登录失效：重新获取同一会话的 Cookie、User-Agent。
- 403 / 拒绝访问：检查浏览器能否正常访问、凭据是否有效、浏览器与插件的网络出口是否一致；不能仅凭 403 断言账号被封。
- 429：暂停后再试，降低并发和频率。插件不自动重试上传/提问，避免重复任务。
- 超时或未完成：返回明确失败提示，不把半截流式内容当作完整识别结果。卸载/重载时取消任务并关闭连接。
- 这里只验证传输和模块行为，无法保证识别准确率；网页登录与未公开协议可能变化。
