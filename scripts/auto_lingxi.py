import argparse
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def adb(*args, check=True):
    result = subprocess.run(
        ["adb", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def dump_ui(path):
    adb("shell", "uiautomator", "dump", "/sdcard/window.xml", check=False)
    adb("pull", "/sdcard/window.xml", str(path), check=False)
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


def close_popups(nodes):
    for node in nodes:
        label = node["desc"] or node["text"]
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

    adb("shell", "am", "force-stop", "com.greenpoint.android.mc10086.activity")
    # monkey 在 redroid 上注入受限（SYS_KEYS 警告后以非零码退出，App 根本不启动），改用 am start 直拉启动页
    adb("shell", "am", "start", "-W", "-n",
        "com.greenpoint.android.mc10086.activity/com.mc10086.cmcc.base.StartPageActivity")
    time.sleep(8)

    for attempt in range(12):
        nodes = dump_ui(out / "startup.xml")
        # 弹窗消失即通过
        if not find_node(nodes, text="欢迎使用中国移动", contains=True):
            if attempt > 0:
                dump_ui(out / "privacy-done.xml")
            break
        # 同意后政策页 WebView 加载失败会卡流程：webview shell 常驻进程缓存了代理设置前的
        # 网络状态，先 force-stop 再 BACK，App 复活后重开会用新代理（redroid #8/#9 教训）
        if find_node(nodes, text="Webpage not available", contains=True) \
                or find_node(nodes, desc="About WebView", contains=True) \
                or find_node(nodes, text="WebView Browser Tester", contains=True):
            adb("shell", "am", "force-stop", "org.chromium.webview_shell", check=False)
            adb("shell", "input", "keyevent", "4")
            time.sleep(2)
            continue
        if close_popups(nodes):
            continue
        if args.agree_privacy.lower() == "true":
            agree = find_node(nodes, text="同意", contains=True)
            if agree:
                # 自适应勾选：cb → 触摸代理条 → 整行，每档 tap 后验证弹窗是否消失（redroid #3-#5 教训）
                tapped = False
                for target in (
                    find_node(nodes, rid="cb_privacy_service", contains=True),
                    find_node(nodes, rid="checkbox_temp", contains=True),
                    find_node(nodes, rid="lly_privacy_service", contains=True),
                    find_node(nodes, text="查阅并同意", contains=True),
                ):
                    if target:
                        tap_node(target)
                        time.sleep(1.2)
                        tapped = True
                        agree = find_node(dump_ui(out / "privacy-check.xml"), text="同意", contains=True)
                        if agree is None:
                            break  # 弹窗已消失
                tap_node(agree) if agree else None
                time.sleep(3)
                continue
        break

    for _ in range(6):
        nodes = dump_ui(out / "before-lingxi.xml")
        # 政策 WebView 卡住：force-stop webview shell（常驻进程缓存无代理状态）+ BACK 返回 App
        if find_node(nodes, text="Webpage not available", contains=True) \
                or find_node(nodes, desc="About WebView", contains=True) \
                or find_node(nodes, text="WebView Browser Tester", contains=True):
            adb("shell", "am", "force-stop", "org.chromium.webview_shell", check=False)
            adb("shell", "input", "keyevent", "4")
            time.sleep(2)
            continue
        # App 进程若被系统回收/自杀则复活
        alive = adb("shell", "pidof", "com.greenpoint.android.mc10086.activity", check=False).strip()
        if not alive:
            adb("shell", "am", "start", "-W", "-n",
                "com.greenpoint.android.mc10086.activity/com.mc10086.cmcc.base.StartPageActivity",
                check=False)
            time.sleep(4)
        if close_popups(nodes):
            continue
        entry = find_node(nodes, text="AI灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, desc="AI灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, rid="cmcc_digital_ai_tab", contains=True)
        if entry:
            tap_node(entry)
            time.sleep(4)
            break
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
        subprocess.check_output(["adb", "exec-out", "screencap", "-p"])
    )
    print(f"UI automation complete: {out / 'after-send.xml'}")


if __name__ == "__main__":
    main()
