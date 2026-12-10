# -*- coding: utf-8 -*-
"""自测：本地起一个假的飞书服务，验证 webhook / 应用机器人两条发送链路。

不会真的发飞书、不启动浏览器：

    python daily_signal_bot.py --mode image --dry-run   # 先产出一张截图
    python tests/test_mock_feishu.py                    # 再跑自测

覆盖：Webhook 卡片（含签名校验字段）、换取 tenant_access_token、上传图片 multipart、
图片消息 image_key、应用机器人发卡片、--list-chats、只配 Webhook 时自动降级。
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

import daily_signal_bot as bot  # noqa: E402

RECORDS = []
IMG_KEY = "img_v3_test_key"
REPORT_URL = "https://yj17671311024-ux.github.io/game-intelligence-report/"


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        RECORDS.append((self.path, dict(self.headers), b""))
        if self.path.startswith("/open-apis/im/v1/chats"):
            self._reply({"code": 0, "data": {"items": [{"chat_id": "oc_test_group", "name": "游戏情报测试群"}]}})
        else:
            self._reply({"code": 404, "msg": "no route"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        RECORDS.append((self.path, dict(self.headers), body))
        if self.path.endswith("/auth/v3/tenant_access_token/internal"):
            self._reply({"code": 0, "tenant_access_token": "t-test-token", "expire": 7200})
        elif self.path.endswith("/im/v1/images"):
            self._reply({"code": 0, "data": {"image_key": IMG_KEY}})
        elif self.path.endswith("/im/v1/messages?receive_id_type=chat_id"):
            self._reply({"code": 0, "data": {"message_id": "om_test"}})
        elif "/bot/v2/hook/" in self.path:
            self._reply({"code": 0, "msg": "success", "data": {}})
        else:
            self._reply({"code": 404, "msg": "no route"})


def find(part):
    return [r for r in RECORDS if part in r[0]]


def check(cond, msg):
    print(("  OK   " if cond else "  FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def main():
    pngs = sorted((PROJECT / "out").glob("*.png")) + sorted((PROJECT / "preview").glob("*.png"))
    if not pngs:
        raise SystemExit("缺少测试截图：先跑 python daily_signal_bot.py --mode image --dry-run")
    png = pngs[-1]

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/open-apis"
    bot.FEISHU_BASE = base
    bot.render_signal_png = lambda html, out_png, **kw: (out_png.write_bytes(png.read_bytes()), out_png)[1]
    common = ["--url", REPORT_URL, "--out-dir", str(PROJECT / "out"), "--env-file", ""]

    print("[1] Webhook 卡片（带签名）+ 应用截图（digest 卡片模板）")
    bot.main(["--mode", "both", "--template", "digest", "--webhook", base + "/bot/v2/hook/test-hook",
              "--webhook-secret", "sec-test", "--app-id", "cli_test",
              "--app-secret", "secret_test", "--chat-id", "oc_test_group"] + common)
    hook = find("/bot/v2/hook/test-hook")
    check(len(hook) == 1, "Webhook 被调用 1 次")
    payload = json.loads(hook[0][2])
    check(payload.get("msg_type") == "interactive", "消息类型 interactive 卡片")
    card_text = json.dumps(payload, ensure_ascii=False)
    check("今日信号" in card_text, "卡片包含「今日信号」")
    check("play.google.com/store/apps/details" in card_text, "产品名带 Google Play 商店链接")
    check("🧩 Puzzle / 休闲" in card_text and "⚔️ 男向 / 策略" in card_text,
          "品类头部已按 Puzzle / 男向 分开")
    check(payload.get("timestamp") and payload.get("sign"), "签名校验 timestamp/sign 已带")
    check(payload["card"]["elements"][-1]["tag"] == "action", "卡片底部有按钮")
    check(len(find("/auth/v3/tenant_access_token/internal")) == 1, "换取 tenant_access_token")
    up = find("/im/v1/images")
    check(len(up) == 1 and "multipart/form-data" in up[0][1].get("Content-Type", ""),
          "上传图片是 multipart/form-data")
    check(png.read_bytes() in up[0][2], "上传内容就是本地截图")
    check(up[0][1].get("Authorization") == "Bearer t-test-token", "上传带 Bearer token")
    msgs = [(json.loads(body), json.loads(json.loads(body)["content"]))
            for path, _h, body in find("/im/v1/messages")]
    images = [m for m in msgs if m[0]["msg_type"] == "image"]
    check(len(images) == 1 and images[0][1] == {"image_key": IMG_KEY}, "图片消息用上传返回的 image_key")
    check(images[0][0]["receive_id"] == "oc_test_group", "图片发给目标 chat_id")

    print("[2] 只发卡片 + 走应用机器人（无 webhook）")
    RECORDS.clear()
    bot.main(["--mode", "card", "--no-icons", "--app-id", "cli_test",
              "--app-secret", "secret_test", "--chat-id", "oc_test_group"] + common)
    check(len(find("/im/v1/messages")) == 1, "应用机器人发出 1 条卡片")

    print("[3] --list-chats")
    RECORDS.clear()
    bot.main(["--list-chats", "--app-id", "cli_test", "--app-secret", "secret_test"] + common)
    check(len(find("/im/v1/chats")) == 1, "调用群列表接口")

    print("[4] 只配 webhook 却要求 both → 自动降级为卡片")
    RECORDS.clear()
    bot.main(["--mode", "both", "--webhook", base + "/bot/v2/hook/test-hook"] + common)
    check(len(find("/bot/v2/hook/test-hook")) == 1, "Webhook 照常发卡片")
    check(len(find("/im/v1/messages")) == 0, "没有应用凭证时不尝试发图片")

    print("[5] --mention-all：先发 @所有人 文本，再发卡片")
    RECORDS.clear()
    bot.main(["--mode", "card", "--template", "digest", "--mention-all",
              "--webhook", base + "/bot/v2/hook/test-hook"] + common)
    hooks = [json.loads(body) for _p, _h, body in find("/bot/v2/hook/test-hook")]
    check(len(hooks) == 2, "Webhook 被调用 2 次（提醒 + 卡片）")
    check(hooks[0]["msg_type"] == "text", "第一条是纯文本提醒")
    check('<at user_id="all">' in hooks[0]["content"]["text"], "@所有人 标签已带上")
    check(hooks[1]["msg_type"] == "interactive", "第二条是卡片")
    check("今日必看" in json.dumps(hooks[1], ensure_ascii=False), "完整版卡片含「今日必看」")
    check("品类头部" in json.dumps(hooks[1], ensure_ascii=False), "完整版卡片含「品类头部速览」")

    print("[6] --template brief：精简版只有今日信号")
    RECORDS.clear()
    bot.main(["--mode", "card", "--template", "brief",
              "--webhook", base + "/bot/v2/hook/test-hook"] + common)
    payload = json.loads(find("/bot/v2/hook/test-hook")[0][2])
    card_json = json.dumps(payload, ensure_ascii=False)
    check("今日信号" in card_json, "精简版含今日信号")
    check("品类头部" not in card_json, "精简版不含品类头部")
    check("明天继续跟踪" not in card_json, "精简版不含明日跟踪")

    print("[7] 默认 table 模板：卡片 JSON 2.0 + 表格 + 玩法列")
    RECORDS.clear()
    bot.main(["--mode", "card", "--webhook", base + "/bot/v2/hook/test-hook"] + common)
    payload = json.loads(find("/bot/v2/hook/test-hook")[0][2])
    card = payload["card"]
    check(card.get("schema") == "2.0", "卡片是 JSON 2.0 结构")
    tables = [el for el in card["body"]["elements"] if el.get("tag") == "table"]
    check(len(tables) == 5, "共 5 张表（3 组信号 + Puzzle / 男向 品类）")
    check(all(el["columns"][1]["display_name"] == "玩法" for el in tables[:3]), "信号表有「玩法」列")
    check(len(tables[0]["rows"]) == 7 and len(tables[1]["rows"]) == 6, "表格行数对应各组产品数")
    check("play.google.com/store/apps/details" in json.dumps(tables[0], ensure_ascii=False),
          "表格里产品名是商店链接")
    check(any(el.get("tag") == "button" for el in card["body"]["elements"]), "卡片底部有按钮")

    srv.shutdown()
    print("\n全部通过 ✅")


if __name__ == "__main__":
    main()
