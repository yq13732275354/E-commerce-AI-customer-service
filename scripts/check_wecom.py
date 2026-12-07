#!/usr/bin/env python3
"""企业微信「微信客服」接入自检（只读，不打印任何密钥明文）。

用法：
    .venv/bin/python scripts/check_wecom.py

检查顺序：本地配置 -> gettoken -> kf/account/list -> sync_msg -> 本地服务 -> 隧道域名。
退出码：0 = 全部通过；1 = 存在阻塞项。
"""
from __future__ import annotations

import pathlib
import re
import socket
import sys

import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.wecom.client import WeComKFClient, WeComKFError  # noqa: E402

OK = "[OK]"
BAD = "[BLOCK]"
WARN = "[WARN]"

ERRCODE_HINT = {
    "41004": "corpsecret missing：.env 缺 WECOM_SECRET（或值为空），从自建应用详情取 Secret 填入",
    "40001": "Secret 无效：复制不完整，或误用了微信客服账号的 Secret 而非自建应用 Secret",
    "48002": "接口权限未开：后台「微信客服 → API」勾选可调用应用 + 通过 API 管理客服账号",
    "48007": "api forbidden for no kfid privilege：该客服账号未加入「通过 API 管理微信客服账号」，或应用对此 open_kfid 无权限",
    "60020": "企业可信 IP 未配置或未生效：把报错里的出口 IP 加入自建应用可信 IP",
    "40003": "corpid 无效：检查 WECOM_CORPID 是否与 Secret 属同一企业",
    "95000": "invalid open_kfid：.env 里可能填了客服接入链接中的 kfc... 串；API 的 open_kfid 以 wk 开头，用 kf/account/list 获取",
    "95018": "send msg session status invalid：会话状态不允许 API 发消息（常见为人工接待 state=3），用 kf/service_state/get 确认",
}


def sanitize(text: str) -> str:
    """脱敏：避免异常里的 URL 带出 corpid / secret。"""
    for value in (
        config.WECOM_SECRET,
        config.WECOM_CORPID,
        config.WECOM_TOKEN,
        config.WECOM_AES_KEY,
    ):
        if value:
            text = text.replace(value, "***")
    return text


def extract_errcode(text: str) -> str:
    m = re.search(r"[\"']errcode[\"']\s*:\s*(-?\d+)", text)
    if not m:
        m = re.search(r"errcode[=\s:]+(-?\d+)", text)
    return m.group(1) if m else ""


def report_error(where: str, err: Exception) -> None:
    raw = sanitize(str(err))
    code = extract_errcode(raw)
    print(f"{BAD} {where} 失败，errcode={code or 'unknown'}")
    if isinstance(err, WeComKFError):
        print(f"      响应：{raw[:260]}")
    else:
        print(f"      异常类型：{type(err).__name__}（详情省略，防止密钥泄露）")
    hint = ERRCODE_HINT.get(code)
    if hint:
        print(f"      → {hint}")
    else:
        print("      → 无对应错误码映射，把 errcode 发我，我补进检查表")
    if code == "60020":
        ip = re.search(r"from ip:\s*([0-9.]+)", raw)
        if ip:
            print(f"      → 本次企微看到的出口 IP：{ip.group(1)}")
            print("        填到：应用管理 → 自建 → 自建应用详情 → 开发者接口 → 企业可信IP")
            print("        多个 IP 用英文分号 ; 分隔；以企微报错里的 from ip 为准，不要用本机自查 IP")


def check_kf_accounts(client: WeComKFClient) -> bool:
    """列出可被 API 调用的客服账号，并校验 .env 里的 open_kfid。"""
    try:
        data = client._api("/kf/account/list")
    except Exception as e:  # noqa: BLE001
        report_error("kf/account/list", e)
        return False

    accounts = data.get("account_list") or []
    print(f"{OK} kf/account/list ok, 账号数={len(accounts)}")
    for acc in accounts:
        kid = acc.get("open_kfid", "")
        mark = "  <- 当前 .env 使用" if kid == config.WECOM_OPEN_KFID else ""
        print(f"      {acc.get('name')}: {kid}{mark}")

    configured = config.WECOM_OPEN_KFID
    if not configured.startswith("wk"):
        print(f"{BAD} WECOM_OPEN_KFID 格式无效：前缀={configured[:3]}，长度={len(configured)}")
        print("      → API 的 open_kfid 以 wk 开头；客服接入链接里的 kfc... 串不是 open_kfid")
        return False
    if accounts and configured not in [a.get("open_kfid") for a in accounts]:
        print(f"{BAD} WECOM_OPEN_KFID 不在账号列表中，请改成上面列出的某个 open_kfid")
        return False
    return True


def main() -> int:
    blocked = False

    print("== 1. 本地配置（只报有无，不显示值）==")
    checks = [
        ("WECOM_ENABLE", config.WECOM_ENABLE is True),
        ("WECOM_CORPID", bool(config.WECOM_CORPID)),
        ("WECOM_AGENT_ID", bool(config.WECOM_AGENT_ID)),
        ("WECOM_OPEN_KFID", bool(config.WECOM_OPEN_KFID)),
        ("WECOM_TOKEN", bool(config.WECOM_TOKEN)),
        ("WECOM_AES_KEY", bool(config.WECOM_AES_KEY)),
        ("WECOM_SECRET", bool(config.WECOM_SECRET)),
    ]
    for name, present in checks:
        flag = OK if present else BAD
        print(f"  {flag} {name}: {'已配置' if present else '缺失'}")
        if not present:
            blocked = True

    # 不依赖企微 API 的纯本地格式校验：即使被 60020 挡住也能先排除配置错误
    kfid = config.WECOM_OPEN_KFID
    if kfid.startswith("wk") and len(kfid) >= 28:
        print(f"  {OK} WECOM_OPEN_KFID 格式：wk 开头，长度={len(kfid)}")
    else:
        print(f"  {BAD} WECOM_OPEN_KFID 格式无效：前缀={kfid[:3]}，长度={len(kfid)}")
        print("       → 接入链接里的 kfc... 串不是 open_kfid，API 用 wk 开头的账号 ID")
        blocked = True

    print("== 2. 企微 API 自测 ==")
    if not (config.WECOM_CORPID and config.WECOM_SECRET):
        print(f"{BAD} 跳过：corpid 或 secret 为空（此时调用必然报 41004）")
        blocked = True
    else:
        client = WeComKFClient(config.WECOM_CORPID, config.WECOM_SECRET)
        try:
            token = client._get_token()
            print(f"{OK} token ok, len={len(token)}")
        except Exception as e:  # noqa: BLE001
            report_error("gettoken", e)
            return 1

        if not check_kf_accounts(client):
            blocked = True

        try:
            data = client.sync_msg(open_kfid=config.WECOM_OPEN_KFID, limit=10)
            msgs = data.get("msg_list") or []
            print(f"{OK} sync ok, msgs={len(msgs)}, has_more={data.get('has_more')}")
        except Exception as e:  # noqa: BLE001
            report_error("sync_msg", e)
            blocked = True

    print("== 3. 本地服务 ==")
    sock = socket.socket()
    sock.settimeout(1)
    try:
        sock.connect(("127.0.0.1", 8000))
        print(f"{OK} uvicorn 127.0.0.1:8000 可连接")
    except OSError:
        print(f"{BAD} 8000 端口未监听，先启动 uvicorn")
        blocked = True
    finally:
        sock.close()

    print("== 4. 回调地址核对 ==")
    domain = ""
    source = ""
    # 优先 ngrok（本地 4040 API 直接给公网 URL，比解析日志可靠）
    try:
        ngrok = requests.Session()
        ngrok.trust_env = False
        tunnels = ngrok.get("http://127.0.0.1:4040/api/tunnels", timeout=2).json()
        for t in tunnels.get("tunnels", []):
            if t.get("proto") == "https" and t.get("public_url"):
                domain, source = t["public_url"], "ngrok"
                break
    except Exception:  # noqa: BLE001
        pass

    if not domain:
        log_path = pathlib.Path("/tmp/cf_tunnel.log")
        if log_path.exists():
            # 排除 api.trycloudflare.com（注册端点，不是分配到的域名）；日志可能含 NUL
            text = log_path.read_text(errors="ignore").replace("\x00", "")
            domains = re.findall(
                r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com", text
            )
            if domains:
                domain, source = domains[-1], "cloudflared"

    if domain:
        print(f"{WARN} 当前隧道域名（{source}）：{domain}")
        print(f"      后台回调 URL 应为：{domain}/wecom/callback")
        print("      临时隧道每次重启都会换域名，务必到后台核对是否一致")
        if "ngrok-free.dev" in domain:
            # 实测：ngrok 免费版对带浏览器特征的请求返回拦截页，企微回调校验会被挡，
            # 表现为后台「openapi回调地址请求不通过」，且 ngrok 请求记录里查不到企微请求
            print(f"{BAD} 该域名是 ngrok 免费版，会对企微校验请求返回浏览器警告页")
            print("      → 换 cloudflared（trycloudflare.com）域名再保存回调 URL")
            blocked = True
        try:
            session = requests.Session()
            session.trust_env = False  # 本机代理变量会干扰出站，探测时绕过
            resp = session.get(f"{domain}/health", timeout=10)
            if resp.status_code == 200:
                print(f"{OK} 隧道入站可达：/health -> HTTP 200")
            else:
                # 530 = 隧道无活跃连接；旧域名会 404/解析失败。必须判阻塞，
                # 只看「有没有 HTTP 响应」会把 530 误报成可达
                print(f"{BAD} 隧道入站异常：/health -> HTTP {resp.status_code}")
                print("      → 530：隧道进程在但无活跃连接，重启隧道并同步改后台回调 URL")
                print("      → 404/502：域名已失效或本地服务未启动，后台回调 URL 需同步更新")
                blocked = True
        except Exception as e:  # noqa: BLE001
            print(f"{BAD} 隧道入站探测失败：{type(e).__name__}")
            print("      → 域名不可达：隧道未运行 / 域名已过期，后台回调 URL 需同步更新")
            blocked = True
    else:
        print(f"{BAD} 未读到隧道域名：ngrok / cloudflared 都没在运行")
        print("      → 没有公网入口，企微回调推不进来；先起隧道再把回调 URL 改成新域名")
        blocked = True

    print("== 运维提示 ==")
    print("  · config.py 在 import 时执行 load_dotenv()：改完 .env 必须重启 uvicorn，")
    print("    --reload 只监听 .py 文件，不会因 .env 变化重载。")
    print("  · 以上两项通过后，再到客服链接发「我的货到哪了」做端到端验证。")

    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
