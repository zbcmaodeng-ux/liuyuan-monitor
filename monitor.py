#!/usr/bin/env python3
# 鎏渊公开合约持仓监控：单次运行版，供 GitHub Actions 每 5 分钟调用
# 只读取币安公开接口；不登录、不下单、不需要币安 API Key。
import json
import os
import sys
from datetime import datetime, timezone

import requests

PORTFOLIO_ID = "5108371059752839168"
NAME = "鎏渊"
BASE = "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade"
STATE_FILE = "state.json"
TIMEOUT = 20

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0",
    "clienttype": "web",
})


def api(method, path, **kwargs):
    response = session.request(
        method, BASE + path, timeout=TIMEOUT, **kwargs
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != "000000" or payload.get("data") is None:
        raise RuntimeError(
            f"币安接口返回异常：code={payload.get('code')} "
            f"message={payload.get('message')}"
        )
    return payload["data"]


def is_visible(value):
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def get_snapshot():
    detail = api(
        "GET",
        "/lead-portfolio/detail",
        params={"portfolioId": PORTFOLIO_ID},
    )
    visible = is_visible(detail.get("positionShow"))

    positions = {}
    if visible:
        data = api(
            "GET",
            "/lead-data/positions",
            params={"portfolioId": PORTFOLIO_ID},
        )
        if not isinstance(data, list):
            raise RuntimeError("币安持仓接口返回格式改变，暂不更新状态")
        for item in data:
            amount = float(item.get("positionAmount") or 0)
            if amount == 0:
                continue
            symbol = str(item.get("symbol") or "未知合约")
            side = str(item.get("positionSide") or "BOTH")
            positions[f"{symbol}|{side}"] = {
                "symbol": symbol,
                "side": side,
                "amount": amount,
                "entryPrice": item.get("entryPrice"),
                "leverage": item.get("leverage"),
                "markPrice": item.get("markPrice"),
            }

    return {
        "visible": visible,
        "positions": positions,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"读取上次状态失败：{exc}") from exc


def describe(position):
    side = position["side"]
    amount = position["amount"]
    if side == "BOTH":
        side = "多" if amount > 0 else "空"
    else:
        side = {"LONG": "多", "SHORT": "空"}.get(side, side)
    return (
        f'{position["symbol"]} {side} '
        f'数量 {abs(amount):g}，均价 {position.get("entryPrice")}，'
        f'{position.get("leverage")}x，标记价 {position.get("markPrice")}'
    )


def compare(old, new):
    messages = []
    old_positions = old.get("positions", {})
    new_positions = new.get("positions", {})

    for key in sorted(new_positions.keys() - old_positions.keys()):
        messages.append("【开仓】" + describe(new_positions[key]))

    for key in sorted(old_positions.keys() - new_positions.keys()):
        messages.append("【平仓】原仓位：" + describe(old_positions[key]))

    for key in sorted(new_positions.keys() & old_positions.keys()):
        before = old_positions[key]
        after = new_positions[key]
        a = float(before["amount"])
        b = float(after["amount"])
        if abs(a - b) <= 1e-12:
            continue
        if a * b < 0:
            action = "反手"
        elif abs(b) > abs(a):
            action = "加仓"
        else:
            action = "减仓"
        messages.append(
            f"【{action}】{before['symbol']}："
            f"{abs(a):g} → {abs(b):g}；{describe(after)}"
        )

    return messages


def send_wxpusher(title, body):
    spt = os.getenv("WXPUSHER_SPT", "").strip()
    if not spt:
        raise RuntimeError("没有设置 GitHub Secret：WXPUSHER_SPT")

    response = requests.post(
        "https://wxpusher.zjiecode.com/api/send/message/simple-push",
        json={
            "spt": spt,
            "content": body,
            "summary": title[:100],
            "contentType": 1,
        },
        headers={"Content-Type": "application/json"},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    result = response.json()
    if result.get("code") != 1000:
        # 不打印完整响应，避免意外输出敏感信息
        raise RuntimeError(
            f"WxPusher 未受理消息：code={result.get('code')} "
            f"msg={result.get('msg', '未知错误')}"
        )


def save_state(snapshot):
    with open(STATE_FILE, "w", encoding="utf-8") as file:
        json.dump(snapshot, file, ensure_ascii=False, indent=2)


def main():
    print(f"开始检查 {NAME} 的公开持仓……", flush=True)
    previous = load_state()
    current = get_snapshot()

    if not current["visible"]:
        if previous is None:
            print("首次检查：当前持仓未公开，先记录可见性状态。")
        elif previous.get("visible", False):
            send_wxpusher(
                f"{NAME} 持仓可见性提醒",
                "鎏渊的公开持仓目前已隐藏，暂时无法继续比较持仓变化。",
            )
        save_state(current)
        print("本轮完成：持仓未公开。")
        return

    if previous is None or not previous.get("visible", False):
        save_state(current)
        if previous is None:
            print(
                f"首次基准已记录：当前公开持仓 {len(current['positions'])} 个。"
                "本轮不把已有仓位误报为新开仓。"
            )
        else:
            send_wxpusher(
                f"{NAME} 持仓重新公开",
                f"持仓已重新公开，当前记录 {len(current['positions'])} 个仓位；"
                "本轮重新建立基准，不对已有仓位误报开仓。",
            )
        return

    changes = compare(previous, current)
    if changes:
        body = "\n".join(changes)
        title = f"{NAME} 交易变化（{len(changes)}项）"
        send_wxpusher(title, body)
        print(f"已发送提醒：{len(changes)} 项。", flush=True)
    else:
        print("本轮未发现持仓变化。", flush=True)

    # 只有接口读取成功且推送（如有）成功后才更新状态，失败时下轮可重试。
    save_state(current)
    print("本轮检查完成。", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"监控运行失败：{type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)
