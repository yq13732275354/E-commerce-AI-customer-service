"""企微回调入口。

两种请求：
1. GET（首次验签）：query 参数 msg_signature/timestamp/nonce/echostr，返回解密后的**裸明文**
2. POST（事件推送）：body 是 XML，密文在 <Encrypt> 字段

微信客服的推送只给 event=kf_msg_or_event + Token + OpenKfId，**不含消息正文**，
正文必须再调 kf/sync_msg 增量拉取，cursor 需自己持久化。

验签：SHA1(token + timestamp + nonce + Encrypt)，按字典序排序后拼接。
"""
import hashlib
import json
import logging
import pathlib
import threading
import time
import xml.etree.ElementTree as ET
from collections import deque

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app import config
from app.wecom.client import WeComKFClient, WeComKFError
from app.wecom.crypto import WeComDecryptor, WeComCryptoError
from app.stores import kb_db, session_db, shop_config
from app.pipeline import recall_and_compose, triage
from app.graph import CONF_THRESHOLD

router = APIRouter(prefix="/wecom", tags=["wecom"])
log = logging.getLogger(__name__)
# uvicorn 只给自身 logger 配 handler；不加 handler 时本模块的 INFO 日志会
# 落到 logging.lastResort(WARNING) 被丢弃，联调时看不到 "wecom kf event"。
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    log.addHandler(_handler)
log.setLevel(logging.INFO)
log.propagate = False

# sync_msg 的 cursor 落盘，避免重复拉取/漏拉
_CURSOR_FILE = pathlib.Path(__file__).resolve().parents[2] / ".wecom_cursor.json"
# 已处理 msgid 落盘：进程重启后仍能防重复回复（cursor 只能按页推进，无法按条回滚）
_SEEN_FILE = pathlib.Path(__file__).resolve().parents[2] / ".wecom_seen.json"

FALLBACK_REPLY = "亲，我暂时没听懂，可以换种说法吗？"
HANDOFF_REPLY = "暂时没找到合适的答案，已帮你转接人工客服，请稍等～"
NON_TEXT_REPLY = "亲，我这边暂时只能看懂文字消息哦，已帮你转接人工客服，请稍等～"

# 官方限制：客户主动咨询后 48 小时内最多发 5 条客服消息
SEND_QUOTA = 5
QUOTA_WINDOW = 48 * 3600

# 企微回调要求 5 秒内响应，业务必须放到后台任务，否则会触发重试并重复回复
_SEEN_MAX = 2000
_seen_msgids: set[str] = set()
_seen_order: deque[str] = deque()
_seen_loaded = False
_seen_lock = threading.Lock()
_send_times: dict[str, deque[float]] = {}
_quota_lock = threading.Lock()
_kf_locks: dict[str, threading.Lock] = {}
_kf_locks_guard = threading.Lock()


def _load_seen() -> None:
    """首次使用时把落盘的 msgid 读回内存。"""
    global _seen_loaded
    with _seen_lock:
        if _seen_loaded:
            return
        _seen_loaded = True
        try:
            ids = json.loads(_SEEN_FILE.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            ids = []
        if not isinstance(ids, list):
            ids = []
        for mid in ids[-_SEEN_MAX:]:
            if isinstance(mid, str) and mid not in _seen_msgids:
                _seen_msgids.add(mid)
                _seen_order.append(mid)


def _persist_seen() -> None:
    try:
        _SEEN_FILE.write_text(json.dumps(list(_seen_order), ensure_ascii=False), "utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("wecom msgid 落盘失败: %s", e)


def _already_handled(msgid: str) -> bool:
    """按 msgid 去重（内存 + 落盘）：防御企微回调重试 / 并发回调 / 进程重启导致的重复回复。"""
    if not msgid:
        return False
    _load_seen()
    with _seen_lock:
        if msgid in _seen_msgids:
            return True
        _seen_msgids.add(msgid)
        _seen_order.append(msgid)
        while len(_seen_order) > _SEEN_MAX:
            _seen_msgids.discard(_seen_order.popleft())
        _persist_seen()
        return False


def _quota_left(external_userid: str) -> int:
    """48 小时窗口内还能发几条（仅内存计数，进程重启后重新计）。"""
    now = time.time()
    with _quota_lock:
        dq = _send_times.setdefault(external_userid, deque())
        while dq and now - dq[0] > QUOTA_WINDOW:
            dq.popleft()
        return SEND_QUOTA - len(dq)


def _record_send(external_userid: str) -> None:
    with _quota_lock:
        _send_times.setdefault(external_userid, deque()).append(time.time())


def _send_with_recover(
    client: WeComKFClient, open_kfid: str, external_userid: str, text: str
) -> bool:
    """发客服消息：先查配额；遇 95018 查会话状态并按状态决定是否恢复重试。"""
    if _quota_left(external_userid) <= 0:
        log.warning("wecom 48h 发送配额已用尽（%d 条），跳过发送 external=%s", SEND_QUOTA, external_userid)
        return False

    try:
        resp = client.send_kf_msg(open_kfid, external_userid, text)
        _record_send(external_userid)
        log.info(
            "wecom send ok external=%s msgid=%s quota_left=%d",
            external_userid,
            (resp or {}).get("msgid", ""),
            _quota_left(external_userid),
        )
        return True
    except WeComKFError as e:
        if "95018" not in str(e):
            log.error("wecom send_kf_msg failed: %s", e)
            return False

        # 95018：会话状态不允许 API 发消息（官方仅允许 0 未处理 / 1 智能助手接待）
        log.error("wecom send_kf_msg 95018，开始诊断会话状态 external=%s", external_userid)
        state = -1
        try:
            state = int(client.get_service_state(open_kfid, external_userid).get("service_state", -1))
        except (WeComKFError, TypeError, ValueError) as se:
            log.error("wecom get_service_state failed: %s", se)
        log.error("wecom service_state=%s（0未处理/1智能助手/2待接入/3人工接待/4结束）", state)

        if state == 3:
            log.error("wecom 人工接待中，API 不得发消息，放弃重试")
            return False
        if state == 2:
            # 客户在待接入排队池：拉回智能助手接待后再试一次
            try:
                client.trans_service_state(open_kfid, external_userid, service_state=1)
                log.info("wecom service_state 2 -> 1 成功，重试发送")
            except WeComKFError as te:
                log.error("wecom trans service_state 2->1 failed: %s", te)
                return False

        try:
            client.send_kf_msg(open_kfid, external_userid, text)
            _record_send(external_userid)
            return True
        except WeComKFError as e2:
            log.error("wecom send_kf_msg 重试仍失败: %s", e2)
            return False


def _kf_lock(open_kfid: str) -> threading.Lock:
    """同一客服账号的消息串行处理，避免两个回调并发拉同一个 cursor。"""
    with _kf_locks_guard:
        return _kf_locks.setdefault(open_kfid, threading.Lock())


def _verify(token: str, timestamp: str, nonce: str, encrypt: str, signature: str) -> bool:
    """企微验签：SHA1(token+timestamp+nonce+encrypt)，字典序排序。"""
    sort_str = "".join(sorted([token, timestamp, nonce, encrypt]))
    calc = hashlib.sha1(sort_str.encode()).hexdigest()
    return calc == signature


def _make_client() -> WeComKFClient:
    return WeComKFClient(config.WECOM_CORPID, config.WECOM_SECRET)


# ---------- cursor 持久化 ----------

def _load_cursor(open_kfid: str) -> str:
    try:
        return json.loads(_CURSOR_FILE.read_text("utf-8")).get(open_kfid, "")
    except Exception:  # noqa: BLE001
        return ""


def _save_cursor(open_kfid: str, cursor: str) -> None:
    try:
        data = json.loads(_CURSOR_FILE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    data[open_kfid] = cursor
    try:
        _CURSOR_FILE.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("wecom cursor 落盘失败: %s", e)


# ---------- 单条消息处理 ----------

def _reply_and_send(client: WeComKFClient, open_kfid: str, external_userid: str, text: str) -> None:
    """走本地 pipeline 生成回复并发送，答不了就转人工。"""
    conn = kb_db.connect()
    try:
        session_id = f"wecom_{external_userid}"
        sess = session_db.get_or_create(conn, session_id)
        cfg = shop_config.load()

        t = triage(text, sess["active_scenario"])
        scenario = t["scenario"]
        reply = FALLBACK_REPLY
        plan_code = None
        level = "L3"
        product_id = sess["last_product_id"]

        if scenario in config.SCENARIOS and float(t.get("confidence") or 0) >= CONF_THRESHOLD:
            out = recall_and_compose(
                conn, cfg, scenario, text,
                ship_status="未发货", logistics_status="等待揽件",
                session_id=session_id,
                is_followup=bool(t.get("is_followup", False)),
                product_id=sess["last_product_id"],
            )
            reply = out["reply"]
            plan_code = out["plan_code"]
            level = out["fallback_level"]
            product_id = out.get("product_id") or product_id

        # 发回企微：官方限制客户主动咨询后 48 小时内最多 5 条，
        # 转人工提示与回复合并成一条，避免挤占配额、也避免连发两条打扰用户
        need_handoff = level in ("L2", "L3", "L4")
        final_reply = f"{reply}\n\n{HANDOFF_REPLY}" if need_handoff else reply
        _send_with_recover(client, open_kfid, external_userid, final_reply)

        # AI 答不好 → 转人工（service_state=2 进待接入池）；转状态不是发消息，不占配额
        if need_handoff:
            try:
                client.trans_service_state(open_kfid, external_userid, service_state=2)
            except WeComKFError as e:
                log.error("wecom trans service_state failed: %s", e)

        offered = list(sess.get("offered_plans") or [])
        if plan_code and plan_code not in offered:
            offered.append(plan_code)
        session_db.save_session(
            conn, session_id,
            active_scenario=scenario if scenario in config.SCENARIOS else sess["active_scenario"],
            offered_plans=offered,
            pending_slot=sess.get("pending_slot"),
            last_product_id=product_id,
        )
        session_db.append(conn, session_id, "user", text)
        session_db.append(conn, session_id, "assistant", reply, plan_code)

        log.info("wecom reply level=%s scenario=%s external=%s", level, scenario, external_userid)
    finally:
        conn.close()


def _non_text_handoff(client: WeComKFClient, open_kfid: str, external_userid: str) -> None:
    """客户发图片/语音/视频/文件等：不能静默丢弃，回一条提示并转人工。"""
    _send_with_recover(client, open_kfid, external_userid, NON_TEXT_REPLY)
    try:
        client.trans_service_state(open_kfid, external_userid, service_state=2)
    except WeComKFError as e:
        log.error("wecom trans service_state failed: %s", e)


def _handle_kf_event(kf_token: str, open_kfid: str) -> None:
    """收到 kf_msg_or_event：拉取增量消息并逐条处理（后台任务中执行）。"""
    client = _make_client()
    with _kf_lock(open_kfid):
        cursor = _load_cursor(open_kfid)
        for _ in range(10):  # 防御：单次回调最多翻 10 页
            data = client.sync_msg(open_kfid=open_kfid, token=kf_token, cursor=cursor)
            msgs = data.get("msg_list") or []
            for m in msgs:
                # origin: 3=微信客户发送 4=系统事件 5=接待人员发送，只处理客户消息避免自回环
                if str(m.get("origin", 3)) != "3":
                    continue
                msgid = m.get("msgid") or ""
                # 先记去重再处理：单条失败不重试，避免毒消息反复卡住 cursor
                if _already_handled(msgid):
                    continue
                external = m.get("external_userid") or ""
                if not external:
                    continue

                msgtype = m.get("msgtype")
                try:
                    if msgtype == "text":
                        text = ((m.get("text") or {}).get("content") or "").strip()
                        if not text:
                            continue
                        _reply_and_send(client, open_kfid, external, text)
                    elif msgtype == "event":
                        # 进入会话等客户侧事件：不回复
                        log.info("wecom skip customer event msgid=%s event=%s", msgid, m.get("event"))
                    else:
                        log.info("wecom non-text msgtype=%s msgid=%s，转人工", msgtype, msgid)
                        _non_text_handoff(client, open_kfid, external)
                except Exception:  # noqa: BLE001
                    # 单条隔离：一条消息出错不能中断整页，否则 cursor 永远推不动
                    log.exception("wecom 处理消息失败 msgid=%s msgtype=%s", msgid, msgtype)

            cursor = data.get("next_cursor") or cursor
            _save_cursor(open_kfid, cursor)
            # 官方：必须用 has_more 判断是否继续，不能用 msg_list 是否为空
            if not data.get("has_more"):
                break


def _handle_kf_event_task(kf_token: str, open_kfid: str) -> None:
    """后台任务包装：任何异常都只记日志，不影响回调已返回的 success。"""
    try:
        _handle_kf_event(kf_token, open_kfid)
    except WeComKFError as e:
        log.error("wecom kf event handling failed: %s", e)
    except Exception:  # noqa: BLE001
        log.exception("wecom kf event unexpected error")


# ---------- GET：首次验签 ----------

@router.get("/callback", response_class=PlainTextResponse)
async def wecom_verify(
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
) -> PlainTextResponse:
    """企微后台配置回调 URL 时触发，返回解密后的 echostr 明文（不能是 JSON）。"""
    if not config.WECOM_ENABLE:
        raise HTTPException(503, "WECOM_ENABLE=false")

    if not _verify(config.WECOM_TOKEN, timestamp, nonce, echostr, msg_signature):
        log.warning("wecom verify signature mismatch")
        raise HTTPException(400, "signature mismatch")

    decryptor = WeComDecryptor(config.WECOM_TOKEN, config.WECOM_AES_KEY, config.WECOM_CORPID)
    try:
        plain = decryptor.decrypt(echostr)
    except WeComCryptoError as e:
        log.warning("wecom verify decrypt failed: %s", e)
        raise HTTPException(400, f"decrypt failed: {e}")

    log.info("wecom verify ok, plain length=%d", len(plain))
    # 必须返回 text/plain 的裸明文：FastAPI 若按 str 序列化会加双引号，企微比对失败
    return PlainTextResponse(plain)


# ---------- POST：事件推送 ----------

@router.post("/callback", response_class=PlainTextResponse)
async def wecom_message(
    request: Request,
    background_tasks: BackgroundTasks,
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
) -> PlainTextResponse:
    """事件推送到这里。企微要求 5 秒内返回 "success"，重业务一律放后台任务。"""
    if not config.WECOM_ENABLE:
        raise HTTPException(503, "WECOM_ENABLE=false")

    raw = await request.body()
    if not raw:
        return PlainTextResponse("success")

    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        log.warning("wecom invalid xml body: %s", raw[:200])
        return PlainTextResponse("success")

    encrypt = root.findtext("Encrypt", "")
    if not encrypt:
        log.warning("wecom missing Encrypt field")
        return PlainTextResponse("success")

    if not _verify(config.WECOM_TOKEN, timestamp, nonce, encrypt, msg_signature):
        log.warning("wecom message signature mismatch")
        return PlainTextResponse("success")

    decryptor = WeComDecryptor(config.WECOM_TOKEN, config.WECOM_AES_KEY, config.WECOM_CORPID)
    try:
        decrypted = decryptor.decrypt(encrypt)
    except WeComCryptoError as e:
        log.warning("wecom message decrypt failed: %s", e)
        return PlainTextResponse("success")

    try:
        msg = ET.fromstring(decrypted)
    except ET.ParseError:
        log.warning("wecom invalid decrypted xml: %s", decrypted[:200])
        return PlainTextResponse("success")

    def field(tag: str) -> str:
        el = msg.find(tag)
        return (el.text or "").strip() if el is not None else ""

    msgtype = field("MsgType")
    event = field("Event")

    # 微信客服事件：只带 Token + OpenKfId，正文要自己拉
    if msgtype == "event" and event == "kf_msg_or_event":
        kf_token = field("Token")
        open_kfid = field("OpenKfId") or config.WECOM_OPEN_KFID
        log.info("wecom kf event open_kfid=%s token_len=%d", open_kfid, len(kf_token))
        # RAG + LLM 单次可能数秒，同步做必然触发企微 5 秒超时重试
        background_tasks.add_task(_handle_kf_event_task, kf_token, open_kfid)
        return PlainTextResponse("success")

    # 其他事件（进入会话等）目前不处理
    log.info("wecom skip msgtype=%s event=%s", msgtype, event)
    return PlainTextResponse("success")
