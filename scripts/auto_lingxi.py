import argparse
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path


SERIAL = os.getenv("ADB_SERIAL", "")


def adb(*args, check=True, timeout=90):
    cmd = ["adb"] + (["-s", SERIAL] if SERIAL else []) + list(args)
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def adb_prefix():
    return ["adb"] + (["-s", SERIAL] if SERIAL else [])


def dump_ui(path):
    # uiautomator dump 在 redroid 上可能挂死，必须带超时（runner 被饿死教训 #20）
    prefix = adb_prefix()
    r_dump = subprocess.run(
        prefix + ["shell", "uiautomator", "dump", "/sdcard/window.xml"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", timeout=45)
    r_pull = subprocess.run(
        prefix + ["pull", "/sdcard/window.xml", str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", timeout=45)
    if not path.exists():
        # 失败诊断落盘（uiautomator dump 静默失败排查，run #34 教训）
        diag = path.parent / "dump-diag.txt"
        with open(diag, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] dump rc={r_dump.returncode} out={r_dump.stdout.strip()[:120]!r} err={r_dump.stderr.strip()[:160]!r} | pull rc={r_pull.returncode} err={r_pull.stderr.strip()[:120]!r}\n")
    if not path.exists():
        return []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return []
    nodes = []
    for node in root.iter("node"):
        bounds = node.get("bounds", "")
        nums = re.findall(r"\d+", bounds)
        if len(nums) != 4:
            continue
        x1, y1, x2, y2 = map(int, nums)
        nodes.append({
            "text": node.get("text", ""),
            "desc": node.get("content-desc", ""),
            "rid": node.get("resource-id", ""),
            "class": node.get("class", ""),
            "clickable": node.get("clickable") == "true",
            "checked": node.get("checked") == "true",
            "enabled": node.get("enabled") == "true",
            "bounds": (x1, y1, x2, y2),
        })
    return nodes


def tap_node(node):
    x1, y1, x2, y2 = node["bounds"]
    adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))


def find_node(nodes, *, text=None, desc=None, rid=None, contains=False):
    for node in nodes:
        values = {
            "text": node["text"],
            "desc": node["desc"],
            "rid": node["rid"],
        }
        for key, expected in (("text", text), ("desc", desc), ("rid", rid)):
            if expected is None:
                continue
            actual = values[key]
            matched = expected in actual if contains else expected == actual
            if matched:
                return node
    return None


def wait_for(predicate, timeout=60, interval=1):
    deadline = time.time() + timeout
    last_nodes = []
    while time.time() < deadline:
        last_nodes = dump_ui(Path("analysis-run/window.xml"))
        node = predicate(last_nodes)
        if node:
            return node, last_nodes
        time.sleep(interval)
    return None, last_nodes


def current_activity():
    output = adb("shell", "dumpsys", "activity", "activities", check=False)
    for line in output.splitlines():
        if "mResumedActivity" in line:
            return line.strip()
    return "unknown"


def screencap(path):
    path.write_bytes(
        subprocess.check_output(adb_prefix() + ["exec-out", "screencap", "-p"], timeout=30)
    )


def log_state(out, attempt, nodes):
    activity = current_activity()
    labels = []
    for node in nodes:
        label = node["desc"] or node["text"]
        if label and label not in labels:
            labels.append(label)
        if len(labels) >= 16:
            break
    line = (
        f"[{time.strftime('%H:%M:%S')}] attempt={attempt:02d} "
        f"activity={activity} nodes={len(nodes)} labels={labels!r}\n"
    )
    print(line, end="")
    with open(out / "ui-state.log", "a", encoding="utf-8") as f:
        f.write(line)
    screencap(out / f"state-{attempt:02d}.png")


def close_popups(nodes):
    for node in nodes:
        label = node["desc"] or node["text"]
        rid = node["rid"]
        # run #42：隐私通过后首页弹出“获取粘贴内容”权限框。
        # dialog_btn1 = 不允许；必须显式拒绝，否则会一直遮住 AI 入口。
        if label == "不允许" or rid.endswith("dialog_btn1"):
            tap_node(node)
            print("[auto] clipboard permission denied")
            time.sleep(1.5)
            return True
        if label in ("关闭", "取消", "暂不", "以后再说") and node["clickable"]:
            tap_node(node)
            time.sleep(1)
            return True
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--text", required=True)
    parser.add_argument("--out", default="analysis-run")
    parser.add_argument("--agree-privacy", default="false")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # 设备就绪等待：fallback 容器可能刚 boot 完，adb/uiautomator 需要几秒稳定（run #32 教训）
    for _ in range(36):
        if adb("shell", "echo", "ok", check=False, timeout=10).strip():
            break
        time.sleep(5)
    # 设备可能还在恢复连接，首两条宽容（失败由后续状态机重试覆盖，run #31 教训）
    adb("shell", "am", "force-stop", "com.greenpoint.android.mc10086.activity", check=False)
    # monkey 在 redroid 上注入受限（SYS_KEYS 警告后以非零码退出，App 根本不启动），改用 am start 直拉启动页
    adb("shell", "am", "start", "-W", "-n",
        "com.greenpoint.android.mc10086.activity/com.mc10086.cmcc.base.StartPageActivity", check=False)
    time.sleep(8)

    deadline = time.time() + 600  # 10 分钟总预算，防止 runner 被饿死（#20 教训）
    webview_seen_at = None
    webview_round = 0
    for attempt in range(24):
        if time.time() > deadline:
            break
        dump_name = "startup.xml" if attempt < 4 else "before-lingxi.xml"
        nodes = dump_ui(out / dump_name)
        log_state(out, attempt, nodes)

        # 1) 政策页由 App 通过 ACTION_VIEW 交给系统 WebView Browser Tester 打开。
        #    run #40 的脚本每次看到它就在 5 秒内 force-stop，页面/TLS 请求根本来不及完成；
        #    这里改为最多等待 35 秒，检测到政策正文就立即 BACK 返回 App。
        webview_here = (
            find_node(nodes, text="Webpage not available", contains=True)
            or find_node(nodes, desc="About WebView", contains=True)
            or find_node(nodes, text="WebView Browser Tester", contains=True)
        )
        if webview_here:
            if webview_seen_at is None:
                webview_seen_at = time.time()
                webview_round += 1
                print(f"[auto] policy WebView round {webview_round} opened; waiting for load")
            dump_ui(out / f"policy-webview-{webview_round}.xml")
            (out / f"policy-webview-{webview_round}.png").write_bytes(
                subprocess.check_output(adb_prefix() + ["exec-out", "screencap", "-p"], timeout=30)
            )
            policy_loaded = (
                find_node(nodes, text="儿童隐私", contains=True)
                or find_node(nodes, text="隐私保护须知", contains=True)
                or find_node(nodes, text="儿童个人信息", contains=True)
            )
            page_error = find_node(nodes, text="Webpage not available", contains=True)
            waited = time.time() - webview_seen_at
            if policy_loaded or page_error or waited >= 35:
                print(f"[auto] policy WebView done: loaded={bool(policy_loaded)} error={bool(page_error)} waited={waited:.1f}s")
                adb("shell", "input", "keyevent", "4")
                webview_seen_at = None
                time.sleep(3)
            else:
                time.sleep(3)
            continue

        # 2) 隐私协议弹窗
        if find_node(nodes, text="欢迎使用中国移动", contains=True):
            if args.agree_privacy.lower() != "true":
                break  # 未开同意开关，保持现状交由上层判断
            # run #41：cb_privacy_service 是“打开政策链接”的文本点击区，点它会再次拉起
            # childrenPrivacyPolicy WebView；真正复选框是 checkbox_temp。先只点复选框，
            # 再点 btn_agree，避免进入“政策页 → BACK → 协议弹窗”的无限循环。
            checkbox = find_node(nodes, rid="checkbox_temp", contains=True)
            if checkbox and not checkbox["checked"]:
                tap_node(checkbox)
                time.sleep(1.2)
                nodes = dump_ui(out / "privacy-check.xml")
            agree = (
                find_node(nodes, rid="btn_agree", contains=True)
                or find_node(nodes, text="同意", contains=True)
            )
            if agree and agree["enabled"]:
                tap_node(agree)
                time.sleep(4)
            continue

        # 3) App 进程死亡：复活（同意后 App 会主动退出，等政策 webview 处理完）
        alive = adb("shell", "pidof", "com.greenpoint.android.mc10086.activity", check=False).strip()
        if not alive:
            adb("shell", "am", "start", "-W", "-n",
                "com.greenpoint.android.mc10086.activity/com.mc10086.cmcc.base.StartPageActivity",
                check=False)
            time.sleep(4)
            continue

        # 4) 先清理遮挡首页的权限框 / 登录框，再寻找 AI 入口。
        #    run #42 的 clipboard 弹窗会在 AI 入口判断之前一直阻塞状态机。
        if find_node(nodes, text="将获取您的粘贴内容", contains=True):
            deny = (
                find_node(nodes, rid="dialog_btn1", contains=True)
                or find_node(nodes, text="不允许", contains=True)
            )
            if deny:
                tap_node(deny)
                print("[auto] clipboard permission denied")
                time.sleep(2)
                continue
        visitor = find_node(nodes, text="访客浏览", contains=True)
        if visitor:
            tap_node(visitor)
            time.sleep(4)
            continue
        close_login = find_node(nodes, rid="login_close", contains=True)
        if close_login:
            tap_node(close_login)
            time.sleep(3)
            continue
        if close_popups(nodes):
            continue

        # 5) AI 入口。未登录首页可能只暴露“移起AI”横幅，旧真机则是原生悬浮入口。
        entry = find_node(nodes, text="AI灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, desc="AI灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, text="AI 灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, text="移起AI", contains=True)
        if entry is None:
            entry = find_node(nodes, rid="cmcc_digital_ai_tab", contains=True)
        if entry:
            print(f"[auto] AI entry clicked: text={entry['text']!r} desc={entry['desc']!r} rid={entry['rid']!r}")
            tap_node(entry)
            time.sleep(4)
            break
        time.sleep(2)

    entry, nodes = wait_for(
        lambda ns: find_node(ns, rid="full_screen_keypans_input", contains=True)
        or find_node(ns, text="请输入您要咨询的内容", contains=True)
        or find_node(ns, rid="cmcc_digital_root", contains=True),
        timeout=45,
    )
    if entry is None:
        raise RuntimeError("AI 灵犀页面未打开，请查看 before-lingxi.xml")

    for _ in range(5):
        nodes = dump_ui(out / "lingxi-page.xml")
        if close_popups(nodes):
            continue
        input_node = find_node(nodes, rid="full_screen_keypans_input", contains=True)
        if input_node is None:
            input_node = find_node(nodes, text="请输入您要咨询的内容", contains=True)
        if input_node:
            tap_node(input_node)
            time.sleep(2)
            break
        time.sleep(2)

    adb("shell", "input", "text", args.text.replace(" ", "%s"))
    time.sleep(1)
    nodes = dump_ui(out / "typed.xml")
    send = find_node(nodes, desc="发送", contains=True) or find_node(nodes, text="发送", contains=True)
    if send and send["clickable"]:
        tap_node(send)
    else:
        input_node = find_node(nodes, rid="full_screen_keypans_input", contains=True)
        if input_node:
            x1, y1, x2, y2 = input_node["bounds"]
            adb("shell", "input", "tap", str(min(1070, x2 + 120)), str((y1 + y2) // 2))
        else:
            adb("shell", "input", "keyevent", "66")

    time.sleep(15)
    nodes = dump_ui(out / "after-send.xml")
    (out / "after-send.png").write_bytes(
        subprocess.check_output(adb_prefix() + ["exec-out", "screencap", "-p"], timeout=30)
    )
    print(f"UI automation complete: {out / 'after-send.xml'}")


if __name__ == "__main__":
    main()
