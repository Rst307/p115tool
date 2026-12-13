# 用 AI 把 115 分享导入虚拟库

插件 0.2.85 起支持。每次提交一个分享，插件递归处理其中**所有符合媒体扩展名的视频**，按现有虚拟整理规则生成 STRM。分享混有其他剧集或电影时也会一起处理。导入不转存、不删源，播放临时副本沿用原设置。接口不提供按剧名搜索、指定季集、创建订阅、升级画质或管理网盘的操作。

## 网页登录加剧

0.2.86 起可直接使用浏览器加剧。网页和原 API 共用密钥、导入队列和限频规则，无需额外部署程序。

1. 在 MoviePilot 中更新并重新加载插件，强制刷新页面。先启用插件，保存 115 Cookie、STRM 目录和播放服务地址。播放虚拟资源还需要设置临时副本目录。
2. 打开 **配置 → 通用连接 → AI 加剧 API**。已有密钥可以继续用。首次使用点击 **开启并生成密钥**，妥善保存仅显示一次的密钥。遗失后可重置，使用旧密钥的其他客户端也需更新。
3. 通过 HTTPS 打开 `https://你的域名/api/v1/plugin/P115Tool/ai/page`。配置页按当前站点显示地址，若管理后台只在内网，请换成加剧页的 HTTPS 域名。页面只使用这一个路径，无需开放整个 MoviePilot、1Panel 或其他 API。
4. 在**实际执行任务的浏览器**中登录。使用 ChatGPT Work 时，可让它用云端浏览器打开加剧页，提示登录时由你接管浏览器输入密钥。不要将密钥写进聊天、提示词或网址。本机浏览器的登录不会同步到云端。云端浏览器需要能访问这个站点，网站登录及操作能否自动完成取决于客户端支持和确认设置。参见 [OpenAI 云端浏览器说明](https://help.openai.com/en/articles/20001280-using-cloud-browser-in-chatgpt)。
5. 填写分享链接和可选提取码，点击 **添加到虚拟库**。页面每 5 秒查询一次进度。示例指令为「请用云端浏览器打开我的加剧页，导入这份 115 分享。若需要登录请让我接管。等任务结束后告诉我成功与失败数量，不要重复提交。」

浏览器凭证仅用于加剧页，采用 Secure、HttpOnly 和 SameSite=Strict 的 Cookie。插件保存会话摘要和到期时间，最长保持 30 天，最多保留最近 10 个登录。退出仅使当前会话失效。管理员点击 **退出全部网页登录** 可保留 API 密钥并撤销所有浏览器会话。密钥可能泄露时请直接 **重置密钥** 或 **关闭并撤销**，旧密钥和全部原网页登录一起失效。已提交的任务会继续处理。

同一登录刷新页面时尝试恢复最近一次提交的任务。服务重启后登录在有效期内仍可用，但内存任务进度不会恢复。若提交结果不明，先在存储页核实。连续 60 秒内登录失败达到 20 次会暂停新登录，稍后再试。

### 仅开放网页的反向代理示例

在**独立的加剧域名**已配置好证书的 Nginx HTTPS 站点内加入以下规则。替换示例中的内部上游地址，确保从代理能访问该 MoviePilot 站点。保留外部 Host 和浏览器发送的 Origin，不要把 Origin 写死。不要在已有管理站点直接覆盖根路径。参考 [Nginx 精确路径匹配](https://nginx.org/en/docs/http/ngx_http_core_module.html#location)及 [Host 转发](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_set_header)。

```nginx
location = /api/v1/plugin/P115Tool/ai/page {
    limit_except GET POST { deny all; }
    client_max_body_size 4k;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_pass http://moviepilot:3000/api/v1/plugin/P115Tool/ai/page;
    proxy_cache off;
}
location / { return 404; }
```

请勿记录请求正文、Cookie 或授权头。页面提示无法验证站点时，检查 HTTPS、外部域名、端口和反向代理的 Host。不要将密钥作为 URL 参数传递。访问页面可以看到登录框，提交和查询必须有有效会话。

## 通过 API 接入

1. 在 MoviePilot 更新「115 工具箱」，重新加载并强制刷新页面。先启用插件、保存 115 Cookie、STRM 输出目录和播放服务地址。播放虚拟资源还需设置临时副本目录。
2. 管理员打开 **配置 → 通用连接 → AI 加剧 API**，点击 **开启并生成密钥**。操作立即生效。复制一次性显示的密钥，保存在 AI 工具的 Bearer 认证设置中。无需提供 MoviePilot 管理员令牌或 115 Cookie。
3. 下载 [OpenAPI 文件](ai-imports.openapi.json)，将 `servers[0].url` 改成 AI 能访问的 MoviePilot HTTPS 站点，例如 `https://mp.example.org`。路径已包含 `/api/v1/plugin/P115Tool`。将修改后的文件导入支持 OpenAPI 的工具，选择 HTTP Bearer 认证。若工具自动添加 Bearer 前缀，只填密钥本身。
4. 让 AI 仅在用户明确要求时导入。示例指令为「把我提供的 115 分享里的视频加到虚拟库，查到任务结束，再告诉我处理和失败数量。缺少链接或提取码时请询问我。」

外部 AI 需能访问站点。插件不会自动开端口、建立公网隧道或修改反向代理。建议仅向 AI 放行下表中的方法和路径，保留 Authorization 头，限制请求频率，避免在代理和 AI 工具日志中记录请求头和正文。密钥和分享都不要放入 API 地址的查询参数。参见 [OWASP REST 安全建议](https://cheatsheetseries.owasp.org/cheatsheets/REST_Security_Cheat_Sheet.html)。

## 请求与结果

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/v1/plugin/P115Tool/ai/imports` | 提交一个分享 |
| GET | `/api/v1/plugin/P115Tool/ai/imports/{task_id}` | 查询当前密钥提交的任务 |

两个接口都要求 `Authorization: Bearer <独立密钥>`。POST 使用 UTF-8 JSON，正文最大 4096 字节。仅接受 `link` 和可选的 `password`。链接可用 115.com、www.115.com 或 115cdn.com 的 `/s/分享码`，包含 `?password=四位提取码` 时可省略单独的密码字段。以下示例均为占位数据。

```json
{"link":"https://115.com/s/example123","password":"a1b2"}
```

新任务返回 HTTP 202。请保存返回的 `task_id`，例如

```json
{"task_id":"0123456789abcdef0123456789abcdef","state":"RUNNING","done":0,"failed":0}
```

每隔 5 秒查询一次，收到终态后停止。查询成功返回 HTTP 200，例如

```json
{"task_id":"0123456789abcdef0123456789abcdef","state":"DONE","found":12,"total":12,"done":12,"skipped":0,"failed":0}
```

- `QUEUED` 正在等待，`RUNNING` 正在处理。`found` 是已发现的视频数，扫描结束后才有 `total`。
- `DONE` 处理完成，`PARTIAL` 有项目未完成，`FAILED` 任务失败，`INTERRUPTED` 任务中断。`done` 包含跳过项和重复处理的已有资源，不能据此推断新增剧集数或 Emby 已完成扫描。失败时检查分享有效性、提取码及插件存储页。
- 同一密钥、分享码和提取码的在途请求返回原任务，已成功的任务在提交后 5 分钟内也可复用，HTTP 200。其他来源已在处理同一分享时返回 409，不提供对方的任务编号。
- 查询沿用内存队列，只保留所有来源最近 50 个已结束任务及在途任务。清空已结束记录、重启服务、重置或撤销密钥后，原任务可能无法查询。404 表示记录不可查，不能据此推断导入失败。请先在插件存储页核实。

## 限制与错误

每个密钥每 60 秒最多提交 10 次、查询 120 次。共用队列最多等待 100 项，每个分享最多 10000 个视频。错误响应的 `error` 为固定代码。

| HTTP | 处理建议 |
|---|---|
| 400、413、415、422 | 去掉 URL 查询参数，检查正文大小、JSON 类型、链接、提取码及重复字段 |
| 401 | 检查插件启用状态及当前密钥，停用或无效密钥统一拒绝 |
| 404 | 记录不可查，停止轮询 |
| 409 | `COOKIE_MODE_REQUIRED` 需配置 Cookie 模式，`SHARE_BUSY` 表示同一分享正在处理 |
| 429 | 已限频或队列已满，至少等待 60 秒 |
| 503 | 暂时无法确认任务状态，请先核实存储页 |

接口默认关闭。同一时间仅一个密钥有效。插件仅持久保存密钥的 SHA-256 摘要，重启后仍可使用。切换到 MoviePilot 原生授权时暂停，切回 Cookie 模式后恢复。**重置密钥**会立即替换原密钥，**关闭并撤销**会停用接口，二者均不取消已提交任务。
