"""GPUHawk 核心：AutoDL / 晨涧云接口封装 + 命令行单型号抢卡。

命令行盯住 AutoDL 某一款 GPU，一有空闲就按量计费开一台实例，开到即退出。
AutoDL 接口来自网页前端（参考 knight02-bit/AutoDL-monitor、nicholasdezai/autodl-radar），
需要网页登录态的 JWT（浏览器 F12 → 任意 /api/v1/ 请求 → 请求头 authorization），
开发者 Token 不行。晨涧云的库存接口免登录。

用法：
    set AUTODL_TOKEN=eyJ...            (或写进同目录 .env：AUTODL_TOKEN=eyJ...)
    python gpuhawk_core.py --gpu "RTX 4090" --dry-run      # 先只看库存，不下单
    python gpuhawk_core.py --gpu "RTX 4090" --num 1 --max-price 2.5
    python gpuhawk_core.py --list-gpus                     # 列出可选型号名

注意：开机成功即开始按量扣费，脚本只会开一台，成功后立即退出。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import requests

APP_DIR = Path(os.environ.get("GPUDESK_DATA_DIR") or (
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state") / "GPUDesk"
))
ENV_FILE = APP_DIR / ".env"
BASE_URL = "https://www.autodl.com/api/v1"
DEFAULT_IMAGE = "hub.kce.ksyun.com/autodl-image/torch:cuda12.4-cudnn-devel-ubuntu22.04-py312-torch2.5.1"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_token() -> str:
    token = os.environ.get("AUTODL_TOKEN", "").strip()
    env_file = ENV_FILE
    if not token and env_file.exists():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "AUTODL_TOKEN":
                token = value.strip().strip('"').strip("'")
    return token


class AuthError(RuntimeError):
    pass


class ApiError(RuntimeError):
    def __init__(self, code, message, request_id=None):
        self.code = code
        self.message = message
        self.request_id = request_id
        super().__init__(f"{code}: {message}")


class OrderUncertain(RuntimeError):
    pass


class OrderBusy(RuntimeError):
    pass


@contextmanager
def order_lock():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(APP_DIR / "order-lock.sqlite3", timeout=1)) as lock, lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise OrderBusy("另一个任务正在提交或核对订单。") from None
            raise
        yield


def _init_order_db(db):
    db.execute("CREATE TABLE IF NOT EXISTS pending_order (id INTEGER PRIMARY KEY CHECK (id = 1), details TEXT)")
    if "details" not in {row[1] for row in db.execute("PRAGMA table_info(pending_order)")}:
        db.execute("ALTER TABLE pending_order ADD COLUMN details TEXT")


def new_order_record(kind, machine_id, gpu, num, source_uuid=""):
    return {
        "name": f"GPUDesk-{uuid4().hex[:12]}",
        "kind": kind,
        "machine_id": machine_id,
        "gpu": gpu,
        "num": num,
        "source_uuid": source_uuid,
    }


def _order_failure(exc):
    if isinstance(exc, ApiError):
        text = re.sub(r"https?://\S+|(?i:Bearer)\s+\S+|eyJ[\w-]+\.[\w-]+\.[\w-]+",
                      "[已隐藏]", f"{exc.code}: {exc.message}")
        detail = " ".join(text.split())[:220]
        if exc.request_id and re.fullmatch(r"[\w-]{1,100}", str(exc.request_id)):
            detail += f" · 请求 ID {exc.request_id}"
        return f"AutoDL 返回 {detail}"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        prefix = f"AutoDL 返回 HTTP {exc.response.status_code}"
        try:
            body = exc.response.json()
        except ValueError:
            return prefix
        if isinstance(body, dict) and body.get("msg"):
            detail = _order_failure(ApiError(body.get("code"), body["msg"], body.get("request_id")))
            return f"{prefix} · {detail.removeprefix('AutoDL 返回 ')}"
        return prefix
    if isinstance(exc, requests.Timeout):
        return "提交请求超时"
    if isinstance(exc, requests.ConnectionError):
        return "提交时网络连接中断"
    if isinstance(exc, ValueError):
        return "AutoDL 响应缺少有效的订单结果或实例 ID"
    return f"提交时发生 {type(exc).__name__}"


def order_guard(submit, record=None):
    """Keep a durable pending marker across network failures and application restarts."""
    with order_lock(), closing(sqlite3.connect(APP_DIR / "orders.sqlite3", timeout=5)) as db, db:
        _init_order_db(db)
        if db.execute("SELECT 1 FROM pending_order").fetchone():
            raise OrderUncertain("有待核对的订单。请查看「设置 → 租用记录」中的核对状态。") from None
        db.execute("INSERT INTO pending_order (id, details) VALUES (1, ?)", (json.dumps(record) if record else None,))
        db.commit()
        try:
            result = submit()
        except Exception as exc:
            if isinstance(exc, AuthError) or isinstance(exc, ApiError) and (
                stock_rejected(exc) or exc.code in {"TORecharge", "TORealName", "InvalidParams", "PermissionDenied"}
            ):
                db.execute("DELETE FROM pending_order")
                db.commit()
                raise
            reason = _order_failure(exc)
            if record:
                db.execute("UPDATE pending_order SET details = ? WHERE id = 1",
                           (json.dumps({**record, "failure": reason}),))
                db.commit()
            raise OrderUncertain(f"{reason}。订单结果待核对。") from None
        db.execute("DELETE FROM pending_order")
        return result


_UNSPECIFIED = object()


def clear_pending_order(expected=_UNSPECIFIED):
    if not (APP_DIR / "orders.sqlite3").exists():
        return
    with order_lock(), closing(sqlite3.connect(APP_DIR / "orders.sqlite3", timeout=5)) as db, db:
        if expected is not _UNSPECIFIED and pending_order() != expected:
            raise OrderUncertain("待核对记录已变更，请重新查询。")
        _init_order_db(db)
        db.execute("DELETE FROM pending_order")


def pending_order():
    """Return a stored record, an empty legacy marker, or None when no order is pending."""
    path = APP_DIR / "orders.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(pending_order)")}
        if not columns:
            return None
        query = "SELECT details FROM pending_order" if "details" in columns else "SELECT NULL FROM pending_order"
        row = db.execute(query).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row[0] or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict) or not value.get("name") or not value.get("machine_id") or not value.get("num"):
        return {}
    return value


def reconcile_pending_order(api=None, on_match=None):
    """Resolve a pending order using a positive exact match, with no paid API calls."""
    record = pending_order()
    if record is None:
        return "empty", "没有待核对订单。"
    if not record:
        return "legacy", "旧记录没有实例识别号，请核对 AutoDL 实例列表和账单后手动清除。"
    name = record["name"]
    if api is None:
        return "auth", f"{name} 待核对，请先设置 AutoDL 登录 Token。"
    matches = [
        item for item in api.instances(name=name)
        if item.get("name") == name and item.get("machine_id") == record["machine_id"]
        and item.get("req_gpu_amount") == record["num"] and item.get("charge_type") == "payg"
        and item.get("uuid")
    ]
    if len(matches) != 1:
        if matches:
            return "review", f"{name} 有多个匹配实例，请核对账单后手动处理。"
        label = "克隆" if record.get("kind") == "clone" else "租用"
        detail = f"{label} {record.get('gpu', '')} × {record['num']} · {name} 暂未找到，继续查询。"
        if record.get("failure"):
            detail += f" 提交时：{record['failure']}"
        return "waiting", detail
    item = matches[0]
    if on_match:
        on_match(record, item)
    with order_lock(), closing(sqlite3.connect(APP_DIR / "orders.sqlite3", timeout=5)) as db, db:
        current = db.execute("SELECT details FROM pending_order WHERE id = 1").fetchone()
        if not current or current[0] != json.dumps(record):
            return "changed", "待核对记录已变更，将重新查询。"
        db.execute("DELETE FROM pending_order WHERE id = 1")
    state = {
        "running": "运行中", "starting": "开机中", "shutdown": "已关机",
        "create_failed": "创建失败", "created_clone_failed": "克隆失败",
        "creating": "创建中", "created_clone_success": "克隆完成",
    }.get(item.get("status"), item.get("status") or "状态未知")
    return "resolved", f"已找到实例 {item['uuid']}（{state}），订单拦截已解除。"


def positive_int(value):
    return value if type(value) is int and value > 0 else None


class AutoDL:
    def __init__(self, token: str, sub_user: bool = False) -> None:
        self.prefix = "/sub_user" if sub_user else ""
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": token,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Referer": "https://www.autodl.com/create",
            "AppVersion": "0.0.0",
        })

    def _call(self, method: str, path: str, *, user_scoped: bool = True, **kw):
        url = BASE_URL + (self.prefix if user_scoped else "") + path
        resp = self.s.request(method, url, timeout=15, allow_redirects=False, **kw)
        if resp.status_code in (401, 403):
            raise AuthError("登录态失效或账号无权限")
        if 300 <= resp.status_code < 400:
            raise AuthError("AutoDL 要求重新登录")
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("AutoDL 返回格式无法识别")
        if body.get("code") == "Success":
            return body.get("data")
        if body.get("code") == "AuthorizeFailed":
            raise AuthError(body.get("msg") or "登录态失效")
        raise ApiError(body.get("code"), body.get("msg") or "平台未返回详情", body.get("request_id"))

    def gpu_catalog(self) -> dict[str, int]:
        """{型号: 显存字节数}，按官网排序。"""
        data = self._call("GET", "/machine/gpu_type", user_scoped=False) or []
        return {d["gpu_name"]: int(d.get("gpu_memory") or 0) for d in data if d.get("gpu_name")}

    def gpu_models(self) -> list[str]:
        return list(self.gpu_catalog())

    def region_groups(self) -> dict[str, tuple[str, list[str]]]:
        """{data_center: (地区名, [region_sign, ...])}，与创建页的「选择地区」一致。"""
        groups: dict[str, tuple[str, list[str]]] = {}
        for r in self._call("GET", "/region/list", user_scoped=False) or []:
            if r.get("used_for") != "all" or r.get("visible") != "all":
                continue
            dc = r["data_center"]
            name, signs = groups.setdefault(dc, (r.get("region_name") or dc, []))
            signs.append(r["region_sign"])
        return groups

    def user(self) -> dict:
        return self._call("GET", "/user/detail") or {}

    def instances(self, cancelled=lambda: False, *, name="") -> list[dict]:
        result = {}
        page = 1
        while not cancelled():
            body = {
                "page_index": page, "page_size": 50, "status": [], "charge_type": [],
                "sub_name": "", "unbind_sub_user": False,
            }
            if name:
                body["name"] = name
            data = self._call("POST", "/instance", json=body)
            if not isinstance(data, dict) or not {"list", "result_total"} & data.keys():
                raise ValueError("无法识别 AutoDL 实例列表")
            items = data.get("list") or []
            for item in items:
                if item.get("uuid"):
                    result[item["uuid"]] = item
            count = data.get("result_total")
            max_page = data.get("max_page") or 0
            if not items or (max_page and page >= max_page) or (
                not max_page and (len(result) >= count if isinstance(count, int) else len(items) < 50)
            ):
                break
            page += 1
            if page > 500:
                raise ValueError("实例分页未结束，请检查平台返回的分页字段")
        return list(result.values())

    def instance_snapshot(self, uuid: str) -> dict:
        return self._call("GET", "/instance/snapshot", params={"instance_uuid": uuid})

    def power(self, uuid: str, on: bool):
        path = "/instance/power_on" if on else "/instance/power_off"
        return self._call("POST", path, json={"instance_uuid": uuid})

    def gpu_table(self, signs: list[str]) -> dict[str, dict[str, int]]:
        """该地区各型号 {型号: {"idle": 空闲, "total": 总数}}。"""
        data = self._call("POST", "/machine/region/gpu_type", json={"region_sign_list": signs}) or []
        table: dict[str, dict[str, int]] = {}
        for group in data:
            if not isinstance(group, dict):
                continue
            for gpu, info in group.items():
                if isinstance(info, dict):
                    table[gpu] = {"idle": int(info.get("idle_gpu_num") or 0),
                                  "total": int(info.get("total_gpu_num") or 0)}
        return table

    def idle_count(self, signs: list[str], gpu: str) -> int:
        return self.gpu_table(signs).get(gpu, {}).get("idle", 0)

    def _machine_page(self, signs: list[str], gpu: str, num: int, page: int = 1, machine_id: str = "") -> dict:
        """机器列表一页：{list, max_page, result_total, ...}。"""
        body = {
            "charge_type": "payg",
            "default_order": True,
            "gpu_idle_num": num,
            "gpu_type_name": [gpu],
            "page_index": page,
            "page_size": 50,
            "region_sign_list": signs,
        }
        if machine_id:
            body["machine_id"] = machine_id
        return self._call("POST", "/user/machine/list", json=body) or {}

    def machine_pages(self, signs, gpu, num, machine_id="", cancelled=lambda: False):
        for page in range(1, 21):
            if cancelled():
                return
            data = self._machine_page(signs, gpu, num, page, machine_id)
            items = data.get("list") or []
            yield items
            if not items or page >= int(data.get("max_page") or 1):
                return

    def clone_target(self, signs, gpu, num, machine_id):
        items = self._machine_page(signs, gpu, num, machine_id=machine_id).get("list") or []
        return next((item for item in items if item.get("machine_id") == machine_id), None)

    def machine_online(self, machine_id):
        state = self._call("POST", "/machine/check_machine_online", json={"machine_id": machine_id})
        return not (type(state) is int and state in (0, 1))

    def machines(self, signs: list[str], gpu: str, num: int) -> list[dict]:
        result = []
        for items in self.machine_pages(signs, gpu, num):
            result.extend(m for m in items if (m.get("gpu_idle_num") or 0) >= num)
        return sorted(result, key=lambda m: positive_int(m.get("payg_price")) or math.inf)

    def find_machine(self, signs: list[str], gpu: str, machine_id: str, max_pages: int = 20) -> dict | None:
        """按 machine_id 在「地区 + 型号」的机器列表里找一台，会翻页；找不到（下架/改型号）返回 None。"""
        page = 1
        while True:
            data = self._machine_page(signs, gpu, 0, page)
            for m in data.get("list") or []:
                if m.get("machine_id") == machine_id:
                    return m
            if page >= min(int(data.get("max_page") or 1), max_pages):
                return None
            page += 1

    def create_payg(self, machine_id: str, num: int, image: str, private_image_uuid: str, instance_name=""):
        return self._call("POST", "/order/instance/create/payg", json={
            "instance_info": {
                "charge_type": "payg",
                "instance_name": instance_name,
                "expand_data_disk": 0,
                "image": image,
                "machine_id": machine_id,
                "req_gpu_amount": num,
                "private_image_uuid": private_image_uuid,
            },
            "price_info": {
                "charge_type": "payg",
                "expand_data_disk": 0,
                "machine_id": machine_id,
                "num": num,
            },
        })

    def clone_payg(self, source, snapshot, machine_id, num, copy_data, expansion, instance_name=""):
        image = snapshot["image"]
        return self._call("POST", "/order/instance/clone/payg", json={
            "instance_uuid": source["uuid"],
            "instance_info": {
                "machine_id": machine_id,
                "charge_type": "payg",
                "req_gpu_amount": num,
                "instance_name": instance_name,
                "base_image_uuid": image.get("image_name", "") if image.get("image_type") == "public" else "",
                "private_image_uuid": source.get("private_image_uuid") or "",
                "reproduction_uuid": source.get("reproduction_uuid") or "",
                "reproduction_id": source.get("reproduction_id") or 0,
                "cg_application_uuid": snapshot.get("cg_application_uuid") or "",
                "cg_application_info": snapshot.get("cg_application_info") or {},
                "expand_data_disk": expansion,
                "copy_data_disk_after_clone": copy_data,
                "keep_src_user_service_address_after_clone": False,
                "ft_sparse": copy_data,
            },
            "price_info": {
                "coupon_id_list": [],
                "machine_id": machine_id,
                "charge_type": "payg",
                "duration": 1,
                "num": num,
                "expand_data_disk": expansion,
            },
        })


PUSH_CHANNELS = {
    "serverchan": "Server酱",
    "pushplus": "PushPlus",
    "wxpusher": "WxPusher",
    "wecom": "企业微信群机器人",
}


def push(channel: str, key: str, title: str, content: str) -> tuple[bool, str]:
    """推送到微信，返回 (是否成功, 平台返回的说明)。"""
    key = key.strip()
    try:
        if channel == "serverchan":
            # Server酱³ 的 key 形如 sctp<uid>t...，走单独域名
            m = re.match(r"sctp(\d+)t", key)
            url = (f"https://{m.group(1)}.push.ft07.com/send/{key}.send" if m
                   else f"https://sctapi.ftqq.com/{key}.send")
            if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
                return False, "SendKey 格式无效"
            r = requests.post(url, data={"title": title, "desp": content}, timeout=10, allow_redirects=False).json()
            ok = r.get("code") == 0
        elif channel == "pushplus":
            r = requests.post("https://www.pushplus.plus/send", timeout=10, allow_redirects=False, json={
                "token": key, "title": title, "content": content, "template": "txt"}).json()
            ok = r.get("code") == 200
        elif channel == "wxpusher":
            r = requests.post("https://wxpusher.zjiecode.com/api/send/message/simple-push", timeout=10, allow_redirects=False, json={
                "spt": key, "summary": title, "content": f"{title}\n{content}", "contentType": 1}).json()
            ok = r.get("code") == 1000 or r.get("success") is True
        elif channel == "wecom":
            if key.startswith("https://"):
                url = urlsplit(key)
                if (url.netloc, url.path) != ("qyapi.weixin.qq.com", "/cgi-bin/webhook/send"):
                    return False, "请输入企业微信官方机器人地址"
                key = parse_qs(url.query).get("key", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
                return False, "企业微信机器人 Key 格式无效"
            r = requests.post("https://qyapi.weixin.qq.com/cgi-bin/webhook/send", params={"key": key},
                              timeout=10, allow_redirects=False, json={
                "msgtype": "text", "text": {"content": f"{title}\n{content}"}}).json()
            ok = r.get("errcode") == 0
        else:
            return False, f"未知推送渠道：{channel}"
    except (requests.RequestException, ValueError, AttributeError):
        return False, "推送请求失败，请检查渠道配置和网络"
    return ok, f"结果码 {r.get('code', r.get('errcode', '未知'))}"


def notify(title: str, content: str, channel: str = "", key: str = "", popup: bool = True) -> None:
    """响铃 + Windows 弹窗（不阻塞）+ 可选微信推送。"""
    print("\a", end="", flush=True)
    if popup and sys.platform == "win32":
        import ctypes
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        threading.Thread(
            target=ctypes.windll.user32.MessageBoxW,
            args=(0, content, title, 0x40 | 0x40000),  # MB_ICONINFORMATION | MB_TOPMOST
            daemon=False,
        ).start()
    if channel and key:
        ok, err = push(channel, key, title, content)
        if not ok:
            log(f"{PUSH_CHANNELS.get(channel, channel)} 推送失败：{err}")


MORNAI_API = "https://api.mornai.cn/app-api"
MORNAI_KINDS = {"cloud": "云主机", "container": "云容器"}


class MornAI:
    """晨涧云（mornai.cn）。库存接口不需要登录；这里只做监控，不下单。"""

    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers.update({"tenant-id": "1", "User-Agent": USER_AGENT, "Referer": "https://www.mornai.cn/"})

    def gpu_counts(self, kind: str = "cloud") -> list[dict]:
        """[{name, shortName, gpuMemory(GB), count(空闲)}]；kind 为 cloud（云主机）或 container（云容器）。"""
        resp = self.s.get(f"{MORNAI_API}/{kind}/resource/gpu/count", timeout=15)
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(f"晨涧云：{body.get('msg') or body.get('code')}")
        return body.get("data") or []

    def gpu_table(self, kind: str = "cloud") -> dict[str, dict[str, int]]:
        """与 AutoDL.gpu_table 同形状；晨涧云不给总数，total 记 0。"""
        return {d["name"]: {"idle": int(d.get("count") or 0), "total": 0} for d in self.gpu_counts(kind) if d.get("name")}


def token_expiry(token: str) -> datetime | None:
    """不验签读 JWT 的 exp，只用于提示剩余天数。"""
    import base64
    import json
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return datetime.fromtimestamp(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:  # noqa: BLE001 - 解析不了就当未知
        return None


def try_grab(api: AutoDL, args, groups, log=log, on_table=None, cancelled=lambda: False,
             on_offer=None) -> dict | None:
    """扫一轮，抢到返回成功信息，否则 None。on_table(地区名, 各型号库存) 供界面显示。"""
    for dc, (name, signs) in groups.items():
        if cancelled():
            return None
        if args.region and name not in args.region:
            continue
        table = api.gpu_table(signs)
        if on_table:
            on_table(name, table)
        idle = table.get(args.gpu, {}).get("idle", 0)
        offer = {}
        if idle < args.num:
            if args.dry_run and on_offer:
                on_offer(name, offer)
            continue
        log(f"{name} {args.gpu} 空闲 {idle} 张")
        for m in api.machines(signs, args.gpu, args.num):
            if cancelled():
                return None
            price_milli = positive_int(m.get("payg_price"))
            if not price_milli:
                log(f"  跳过 {m['machine_id']}：报价未知")
                continue
            price = price_milli / 1000
            if args.max_price and price > args.max_price:
                log(f"  跳过 {m['machine_id']}：¥{price:.2f}/h 超过上限 ¥{args.max_price}")
                continue
            if args.dry_run:
                if on_offer:
                    offer = {"machine": m.get("machine_alias") or m["machine_id"], "price": price}
                    break
                log(f"  [dry-run] 可开 {m['machine_id']} ¥{price:.2f}/h（未下单）")
                continue
            log(f"  尝试开机 {m['machine_id']} ¥{price:.2f}/h ...")
            record = new_order_record("rent", m["machine_id"], args.gpu, args.num)
            try:
                data = order_guard(lambda: None if cancelled() else (
                    True, api.create_payg(m["machine_id"], args.num, args.image, args.private_image,
                                          instance_name=record["name"])
                ), record)
            except ApiError as exc:
                if not stock_rejected(exc):
                    raise
                log(f"  失败：{exc}")
                continue
            except OrderBusy:
                return None
            except (OSError, sqlite3.Error):
                raise OrderUncertain("无法更新本地租用记录，请检查应用数据目录和 AutoDL 账单。") from None
            if data is None:
                return None
            return {"region": name, "machine_id": m["machine_id"], "price": price, "data": data[1]}
        if args.dry_run and on_offer:
            on_offer(name, offer)
    return None


def stock_rejected(error: ApiError) -> bool:
    reason = str(error).lower().replace(" ", "")
    return bool(re.search(r"gpu.{0,8}(?:不足|已被占用)|库存不足|没有空闲gpu", reason))


def main() -> int:
    p = argparse.ArgumentParser(description="AutoDL 单型号 GPU 抢卡")
    p.add_argument("--gpu", help='型号名，需与官网一致，如 "RTX 4090"、"RTX 5090"')
    p.add_argument("--num", type=int, default=1, help="单实例卡数（默认 1）")
    p.add_argument("--max-price", type=float, default=0, help="每卡单价上限 元/小时，0 不限")
    p.add_argument("--region", action="append", help='只抢这些地区，如 --region 北京B区 --region 西北B区')
    p.add_argument("--image", default=DEFAULT_IMAGE, help="公共镜像地址")
    p.add_argument("--private-image", default="", help="私有镜像 UUID（填了优先用）")
    p.add_argument("--interval", type=float, default=15, help="轮询间隔秒（默认 15，加随机抖动）")
    p.add_argument("--sub-user", action="store_true", help="子账号 token 用这个")
    p.add_argument("--push", choices=list(PUSH_CHANNELS), help="微信推送渠道（可选）")
    p.add_argument("--push-key", default=os.environ.get("PUSH_KEY", ""), help="推送渠道的 key / token / webhook")
    p.add_argument("--sckey", default=os.environ.get("SCKEY", ""), help="Server酱 SendKey，等同 --push serverchan")
    p.add_argument("--dry-run", action="store_true", help="只监控不下单")
    p.add_argument("--list-gpus", action="store_true", help="列出官网型号名后退出")
    p.add_argument("--yes", action="store_true", help="确认允许一次按量租用")
    p.add_argument("--clear-pending", action="store_true", help="核对实例和账单后清除待确认订单")
    p.add_argument("--check-pending", action="store_true", help="查询并核对有识别号的待确认订单")
    args = p.parse_args()
    if args.check_pending:
        token = load_token()
        try:
            if token:
                api = AutoDL(token, sub_user=args.sub_user)
                with api.s:
                    state, detail = reconcile_pending_order(api)
            else:
                state, detail = reconcile_pending_order()
        except (AuthError, ApiError, OrderBusy, requests.RequestException, sqlite3.Error, OSError, ValueError) as exc:
            print(f"查询失败：{exc}")
            return 3
        print(detail)
        return 0 if state in {"empty", "resolved"} else 3
    if args.clear_pending:
        if not args.yes:
            p.error("请先核对 AutoDL 账单和实例列表，再加 --yes 确认")
        clear_pending_order()
        return 0
    if args.num <= 0 or not math.isfinite(args.max_price) or args.max_price < 0:
        p.error("卡数必须大于 0，价格上限必须为非负数")
    if not math.isfinite(args.interval) or args.interval < 5:
        p.error("轮询间隔至少 5 秒")
    if not args.dry_run and not args.list_gpus and not args.yes:
        p.error("请使用 --dry-run 查看库存，或加 --yes 确认允许按量租用")

    token = load_token()
    api = AutoDL(token, sub_user=args.sub_user)

    models = api.gpu_models()
    if args.list_gpus:
        print("\n".join(models))
        return 0
    if not args.gpu:
        p.error("请用 --gpu 指定型号（--list-gpus 查看可选值）")
    if args.gpu not in models:
        p.error(f"未知型号 {args.gpu!r}，可选：{', '.join(models)}")
    if not token:
        p.error("没有 token：设置环境变量 AUTODL_TOKEN 或在同目录 .env 写 AUTODL_TOKEN=...")

    channel, key = ("serverchan", args.sckey) if args.sckey else (args.push or "", args.push_key)
    groups = api.region_groups()
    if args.region and not set(args.region) <= {name for name, _ in groups.values()}:
        p.error("地区名称需与 AutoDL 一致")
    mode = "只监控" if args.dry_run else "监控 + 自动开机"
    log(f"{mode}：{args.gpu} x{args.num}，{len(groups)} 个地区，间隔 {args.interval}s，Ctrl+C 退出")

    rounds = 0
    while True:
        rounds += 1
        try:
            result = try_grab(api, args, groups)
        except AuthError as exc:
            log(f"token 失效：{exc}，请重新从浏览器复制")
            notify("AutoDL 抢卡停止", f"token 失效：{exc}", channel, key)
            return 2
        except OrderUncertain as exc:
            log(f"租用停止：{exc}")
            try:
                _, detail = reconcile_pending_order(api)
                log(detail)
            except (AuthError, ApiError, OrderBusy, requests.RequestException, sqlite3.Error, OSError, ValueError):
                log("暂时无法核对，请稍后使用 --check-pending。")
            return 3
        except ApiError as exc:
            log(f"租用停止：{exc}")
            return 3
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            log(f"本轮出错：{exc}")
            result = None

        if result:
            msg = (f"{result['region']} {args.gpu} x{args.num}\n"
                   f"机器 {result['machine_id']}  ¥{result['price']:.2f}/h\n"
                   f"已开始计费，去控制台查看：https://www.autodl.com/console/instance/list")
            log("抢卡成功！" + msg.replace("\n", " | "))
            notify("AutoDL 抢卡成功", msg, channel, key)
            return 0

        if rounds % 20 == 0:
            log(f"已轮询 {rounds} 轮，暂无 {args.gpu}")
        time.sleep(args.interval * random.uniform(0.8, 1.3))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("已退出")
