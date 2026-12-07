# kefu 项目长期笔记

> 路径：/Users/yuqiang123/Desktop/FastAPI-demo/kefu（git 仓库根，分支 main）
> 约定：记忆与日志不记录任何 Token / AESKey / Secret 明文，只记键名与状态。

## 1. 项目定位
FastAPI 智能客服 Demo，四场景问答（产品 / 物流 / 支付 / 售后）。技术栈：FastAPI + LangGraph + LiteLLM(DeepSeek) + 阿里百炼 text-embedding-v4 + sqlite-vec。规模：141 条知识对、623 条检索文档、1024 维向量；test 集 R@1 96.9%、R@3 100%、MRR 0.984；接地率 100%、数字幻觉 0。核心思路：向量召回 + 编号间接寻址，答案 / 阈值 / 渲染由代码执行，让错误可归因。
RAG 代码与语料在初始提交 d0cd7a6 已入库（app/stores/kb_db.py、scripts/build_index.py、data/corpus/*.jsonl）。知识库数据 data/plans.db 被 .gitignore 的 `data/*.db` 排除，未入库。

## 2. 企业微信「微信客服」接入（2026-12-06 状态）
### 已打通
回调 URL 校验、AES 解密、明文返回三关均通过，后台「保存成功」。但链路通 ≠ 能回消息。

### 当前状态（2026-12-06 11:10 实测，最新）
- 已完成：Secret 有效（gettoken len=214）；接口权限已开通（`48002` 消失）；`open_kfid` 已修正为 `wk` 开头 32 位真实 ID；uvicorn 在 8000 运行、`/health` 与 `/wecom/callback` 冒烟正常；本地 RAG 问答可用（`/chat` 命中L0）。
- **当前唯一硬卡点：`60020` 企业可信 IP 白名单**。`kf/account/list` 与 `sync_msg` 都被挡。不是代码 bug，不是 Secret/权限问题。
- **出口 IP 漂移已实时复现**：12-06 11:01 连续 6 次采样全为 `183.134.43.157`，11:07 自检变成 `122.224.70.59`。历史观测池：`218.75.45.26`、`183.134.43.157`、`122.224.70.59`、`122.224.70.107`。本机设了本地 HTTP/HTTPS 代理，出站路径不统一；`curl ifconfig.me` 得到的 `101.71.39.123` 与企微观测值不同，**白名单一律以报错里的 `from ip` 为准**。
- 官方可信 IP 规则（open.work.weixin.qq.com/help2/pc/21711）：**不支持 IP 段 / 不支持含 `*` 的 IP**；英文分号分隔、上限 120 个；仅 IPv4 且必须公网 IP；第三方服务商 IP 会被拦截。故只能逐个加，建议一次把上面 4 个全部填入。
- **关键概念**：客服「接入链接」里的 `kfc...` 串（19 位）**不是** API 的 `open_kfid`；API 用 `wk` 开头的 ID，从 `kf/account/list` 获取。误填报 `95000`。
- 账号列表：杭州宇琪科技有限公司客服 = `wkpmovEAAArlnfrnURsfvuCM74LD-2hg`；AI客服-小鱼 = `wkpmovEAAAfk1YN7OhC6EzZNZyNZLjpQ`。用真实 ID 调 sync_msg 曾报 `48007` → 账号需加入「通过 API 管理微信客服账号」，IP 修好后需复验。
- **入站链路已打通（12-06 11:15）**：根因是本机 HTTP/HTTPS 代理使 quick tunnel 注册 POST 超时，且 TCP 7844（http2）边缘被拦（http2 隧道反复掉线、入站超时）。**正确启动命令必须清空代理变量 + 用 QUIC**：
  `env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy /opt/homebrew/bin/cloudflared tunnel --url http://127.0.0.1:8000 --protocol quic --no-autoupdate`
  当前域名 `https://license-methodology-signing-dig.trycloudflare.com`；公网 `/health` 200、`/wecom/callback` 返回 422（缺参，说明路由可达）。日志 `precheck suggested_protocol=quic` 可作判据。ngrok 已安装且已配 authtoken，可作备选穿透方案。
- 出口 IP 轮换进一步确认：11:12 连续 4 次采样为 `122.224.70.107 / 122.224.70.59 / 122.224.70.107 / 122.224.70.59`，两个 IP 会交替命中，白名单必须同时包含两者。
- **11:20 状态**：用户称后台已配置，实测 `60020` 仍在（`from ip: 183.134.43.157`）。出口 IP 已稳定（8 次采样全一致），45 秒后复测无变化，排除生效延迟。对照实验：`/agent/get` 与 `/kf/*` 同样被 60020 拦截 → 校验发生在**当前 Secret 所属应用**维度，配错应用等于没配。纠正：`gettoken` 成功不代表可信 IP 通过（gettoken 不校验 IP）。追问后确认当时根本未配 IP，只给了配置指引。
- **11:32 状态：出站 API 全绿，`60020` 已解除**。用户添加企业可信 IP 后自检 **退出码 0**：`token ok`、`kf/account/list ok(账号数=2)`、`sync ok(msgs=0,has_more=0)`、7 个配置键、open_kfid 格式、uvicorn 8000、隧道入站均通过；未再报 `48007`（账号接管大概率已生效，待真消息最终确认）。**模拟加密回调端到端跑通**：用真实 Token/AESKey/Corpid 构造 `event=kf_msg_or_event` 加密 XML POST 本地 → 0.00–0.02s 返回 `success`，验签/AES 解密/事件识别/BackgroundTasks/`sync_msg`/cursor 落盘全部正常，`.wecom_cursor.json` 首次生成。剩余仅 2 项：① 后台回调 URL 核对为当前域名 + `/wecom/callback`（日志里只有本地探测，无企微 URL 校验 GET，无法本地确认）；② 发真消息端到端验证。
- **日志可观测性修复（11:32）**：`app/wecom/callback.py` 显式给 `log` 加 StreamHandler + `INFO` level + `propagate=False`。此前项目无任何 logging 配置，uvicorn 只给自身 logger 配 handler，app 模块 INFO 日志被 `logging.lastResort`(WARNING) 丢弃，导致「看 uvicorn 有没有 `wecom kf event`」这条排障判据失效；修复后该行可见。
- **12:09 隧道切换到 ngrok（当前以此为准，旧 cloudflared 域名全部作废）**：cloudflared quick tunnel 运行 56 分钟后被 Cloudflare `429 [10000] Tunnelstore request failed` 限流，`Tunnel server stopped`，旧域名 `license-methodology-signing-dig.trycloudflare.com` 返回 530；重建后新域名虽 `Registered tunnel connection protocol=quic`，但本机到 104.16.x.x:443 被立即拒绝（0.001s 失败，非超时），无法验证入站。已改用 ngrok（已配 authtoken）：`env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy /opt/homebrew/bin/ngrok http 127.0.0.1:8000 --log=stdout`，公网 URL 从 `http://127.0.0.1:4040/api/tunnels` 读取。**当前域名 `https://consumer-earthlike-sizzling.ngrok-free.dev`**：公网 `/health` 200、`/wecom/callback` GET 422 / POST `success`，且无需 `ngrok-skip-browser-warning` 头。`scripts/check_wecom.py` 第 4 段已改为优先读 ngrok 本地 API、回退 cloudflared 日志。后台回调 URL 必须改为 `https://consumer-earthlike-sizzling.ngrok-free.dev/wecom/callback`。临时隧道每次重启仍会换域名。

### 代码缺口已修（app/wecom/，2026-12-04 15:48，尚未提交）
- 原 callback.py 只处理「消息正文已在 XML 里」；微信客服实际推 `event=kf_msg_or_event`，仅带 Token + OpenKfId、**无正文**；client.py 原无 sync_msg，即使 Secret 配好也只会打一行 skip 返回。
- client.py：新增 `sync_msg()`（拉增量消息）、`trans_service_state()`（转人工）；删除不存在的 `/kf/servicer/close`。
- callback.py：POST 识别 kf_msg_or_event → 用 Token 调 sync_msg → 逐条走 pipeline 回复；cursor 落盘 `.wecom_cursor.json` 防重复拉；`save_session` 补必填 `offered_plans`（原调用会 TypeError）。
- 语法检查通过，uvicorn 已热加载。`.wecom_cursor.json` 截至 12-04 仍未生成，说明端到端消息尚未跑通。

### 代码加固与官方接口规则（2026-12-06，均未提交 git）
- `callback.py`：POST 回调改用 `BackgroundTasks` 后台处理（原本同步跑 RAG+LLM 会触发企微 5 秒超时重试）；新增 msgid 去重（deque 上限 2000）+ 按 open_kfid 串行锁；转人工提示与回复合并为一条消息；send 失败遇 95018 打诊断日志。
- `client.py`：新增 `get_service_state()`（GET /kf/service_state/get）用于排查会话状态。
- `scripts/check_wecom.py`：新增 95018 映射；60020 时直接打印应填 IP 与配置路径；新增不依赖 API 的 open_kfid 格式校验；隧道域名正则排除 `api.trycloudflare.com` 误匹配；新增入站 `/health` 探测。py_compile 通过，uvicorn 热加载无异常。
- 官方规则（path/94670、94677）：sync_msg 的 `token` 10 分钟有效、可不填但有频控；翻页必须用 `has_more` 判断；`origin` 3=客户 / 4=系统事件 / 5=接待人员；**send_msg 仅允许「新接入待处理」或「由智能助手接待」状态**，人工接待 state=3 报 `95018`；客户咨询后 48 小时内最多发 5 条。

### 待办（顺序已修正，2026-12-04 16:56）
- **关键依赖：先配可信 IP，才能勾选「可调用接口的应用」**。企微官方公告（developer.work.weixin.qq.com/document/51165）：2023-12-01 起「自建应用需先设置可信IP才可成功设置为可调用接口的应用」；未配时勾选会报「未配置可信IP，不能设置」。
- 可信 IP 位置：**自建应用 AgentID 1000003 详情页 → 开发者接口 → 企业可信IP → 配置**，填 `218.75.45.26`（报错里的 from ip），约 1 分钟生效；不在微信客服应用内。cloudflared 只管入站回调，出站调 qyapi 走本机公网 IP，换网络后需同步更新。
- 顺序：① 配可信 IP → ② 微信客服 → API → 勾选可调用应用 +「通过 API 管理微信客服账号」加入测试账号（指定后原生欢迎语/分流/机器人全停，用「杭州宇璟科技有限公司客服」，勿用「AI客服-小鱼」）→ ③ 重启 uvicorn → ④ `.venv/bin/python scripts/check_wecom.py` 需退出码 0 → ⑤ 发真消息。
- 状态（12-06 11:10）：Secret、应用授权、open_kfid、uvicorn 全部就绪；**待办顺序**：① 自建应用可信 IP 一次性加入 `218.75.45.26;183.134.43.157;122.224.70.59;122.224.70.107`（分号分隔，等约 1 分钟）→ ② 「通过 API 管理微信客服账号」加入「杭州宇琪科技有限公司客服」（否则 48007）→ ③ 后台回调 URL 改为 `https://license-methodology-signing-dig.trycloudflare.com/wecom/callback`（域名每次重启必变，以 `/tmp/cf_tunnel.log` 为准）→ ④ `.venv/bin/python scripts/check_wecom.py` 退出码 0 → ⑤ 发真消息。12-06 启动的 uvicorn 已加载最新 .env，且 .py 改动已热加载，**无需再重启服务**。
- 兜底：**「企业可信IP」在「应用管理 → 自建 → 自建应用详情页 → 开发者接口」，不是「微信客服 → 客服账号详情页」**（后者只有接入链接/接待方式/机器人配置）。官方规则：2022-06-28 后**新建**的自建应用才有该入口，历史应用无 → 若 AgentID 1000003 是历史应用，被「未配置可信IP」卡住时须新建一个自建应用、配可信 IP、换 .env 的 WECOM_AGENT_ID / WECOM_SECRET 并重启。也可试关闭再开启微信客服应用让隐藏入口出现；提示 IP 属第三方服务商需联系企微客服。
- 精确入口（官方社区 + 腾讯云文档核实）：浏览器用管理员登录 `https://work.weixin.qq.com/wework_admin/frame#/index` → 应用管理 → 自建分区 → 点开对应应用 → 详情页**下拉到「开发者接口」区域 →「企业可信 IP」→ 配置**。必须配到 Secret 所属的那个应用；可用 `https://developer.work.weixin.qq.com/devtool/query` 查当前 access_token 属于哪个应用。
- 隐藏前置：**已认证企业需先配置可信域名**（备案主体与企业主体一致）才能配可信 IP；未认证企业可先配 IP 形式的消息接收服务器再配可信 IP。若详情页始终没有该入口，多半是企业认证状态或历史应用限制，按新建自建应用方案走。

### 端到端验证与排障
客服链接（后台「微信客服 → 获取客服链接/二维码」）发「我的货到哪了」→ 预期几秒内 AI 回复；答不了先回「已帮你转接人工」再进排队。
无反应时看 uvicorn 是否有 `wecom kf event open_kfid=... token_len=...`：有 = 事件已到，问题在 Secret / IP；无 = 消息没推到回调，多为第 1 步「通过 API 管理客服账号」未设。

### 运维约束
- 回调路由：`GET/POST /wecom/callback`（callback.py 里 APIRouter prefix=/wecom），完整 URL = 隧道域名 + `/wecom/callback`。
- cloudflared 窗口不能关，一关回调立即失效；**quick tunnel 每次重启都会换域名**，后台回调 URL 必须同步核对，否则消息根本推不到（表现为 uvicorn 无 `wecom kf event` 日志）。
- **config.py 在 import 时执行 `load_dotenv()`**：改完 .env 必须重启 uvicorn；`--reload` 只监听 .py 文件，不会因 .env 变化重载，否则 config.WECOM_SECRET 一直是空字符串。
- 曾截图中泄露 EncodingAESKey 与 Token 明文：联调完建议后台「随机获取」换 AESKey 并同步改 .env；换前先确认新值能正常保存，否则会连回调一起断。
- 自检脚本 `scripts/check_wecom.py` 已于 12-04 创建并跑通：`.venv/bin/python scripts/check_wecom.py`，依次检查配置有无 / gettoken / sync_msg / 8000 端口 / 隧道域名，带错误码映射、不打印密钥明文；退出码 1 表示有阻塞项。

## 3. 仓库状态（2026-12-04）
HEAD `7c742af`「智能客服增加了 RAG 问答知识库的维护」= 备注性空提交（--allow-empty），未 push，本地领先 origin/main 1 个提交；d0cd7a6 为项目初始提交，fa00fec 仅改 README。
未提交改动：`M app/api.py`、`M app/config.py`、`M app/stores/session_db.py`；未跟踪：`app/wecom/`、`.workbuddy/`、`anaconda_projects/`、`docs/面试-STAR-智能客服项目.md`。
