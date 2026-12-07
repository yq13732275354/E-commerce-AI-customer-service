"""企微微信客服 API 客户端。"""
import time
from typing import Any

import requests

from app import config


class WeComKFError(Exception):
    """企微 API 调用失败。"""


class WeComKFClient:
    BASE = "https://qyapi.weixin.qq.com/cgi-bin"

    def __init__(self, corpid: str, secret: str):
        self.corpid = corpid
        self.secret = secret
        self._token: str | None = None
        self._token_expire = 0.0

    def _get_token(self) -> str:
        """获取 access_token，带缓存（提前 60 秒刷新）。"""
        now = time.time()
        if self._token and now < self._token_expire - 60:
            return self._token

        r = requests.get(
            f"{self.BASE}/gettoken",
            params={"corpid": self.corpid, "corpsecret": self.secret},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("errcode") != 0:
            raise WeComKFError(f"gettoken 失败: {data}")
        self._token = data["access_token"]
        self._token_expire = time.time() + data["expires_in"]
        return self._token

    def _api(self, path: str, method: str = "GET", **kwargs) -> dict[str, Any]:
        """统一 API 调用封装。"""
        params = kwargs.pop("params", {})
        params["access_token"] = self._get_token()
        url = f"{self.BASE}{path}"
        r = requests.request(method, url, params=params, timeout=10, **kwargs)
        r.raise_for_status()
        data = r.json()
        if data.get("errcode") != 0:
            raise WeComKFError(f"{path} 失败: {data}")
        return data

    # ---------- 微信客服 API ----------

    def sync_msg(
        self,
        open_kfid: str,
        token: str = "",
        cursor: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        """拉取客服会话消息（POST /cgi-bin/kf/sync_msg）。

        回调只推 event + Token + OpenKfId，正文必须靠这个接口拉。
        返回 {next_cursor, has_more, msg_list}。
        """
        body: dict[str, Any] = {"limit": limit, "voice_format": 0}
        if open_kfid:
            body["open_kfid"] = open_kfid
        if token:
            body["token"] = token
        if cursor:
            body["cursor"] = cursor
        return self._api("/kf/sync_msg", method="POST", json=body)

    def get_service_state(self, open_kfid: str, external_userid: str) -> dict[str, Any]:
        """查询会话状态（POST /cgi-bin/kf/service_state/get）。

        用于诊断 kf/send_msg 报 95018（send msg session status invalid）：
        官方仅允许「新接入待处理」或「由智能助手接待」状态下发消息，
        状态 3（人工接待）时 API 不能回复。

        注意：实测该接口只接受 POST + JSON body，用 GET query 会报
        40058 missing field `open_kfid`。
        """
        return self._api(
            "/kf/service_state/get",
            method="POST",
            json={"open_kfid": open_kfid, "external_userid": external_userid},
        )

    def trans_service_state(
        self,
        open_kfid: str,
        external_userid: str,
        service_state: int = 2,
        servicer_userid: str = "",
    ) -> dict[str, Any]:
        """变更会话状态（POST /cgi-bin/kf/service_state/trans）。

        service_state：0 未处理 / 1 机器人接待 / 2 待接入（排队）/ 3 人工接待 / 4 结束
        """
        body: dict[str, Any] = {
            "open_kfid": open_kfid,
            "external_userid": external_userid,
            "service_state": service_state,
        }
        if servicer_userid:
            body["servicer_userid"] = servicer_userid
        return self._api("/kf/service_state/trans", method="POST", json=body)

    def send_kf_msg(self, open_kfid: str, external_userid: str, content: str) -> dict[str, Any]:
        """客服发送消息给 C 端用户（POST /cgi-bin/kf/send_msg）。"""
        return self._api(
            "/kf/send_msg",
            method="POST",
            json={
                "touser": external_userid,
                "open_kfid": open_kfid,
                "msgtype": "text",
                "text": {"content": content[:2000]},
            },
        )
