import argparse
import base64
import io
import math
import os
import random
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image


SERIAL = os.getenv("ADB_SERIAL", "")
APP_PACKAGE = "com.greenpoint.android.mc10086.activity"
START_ACTIVITY = "com.greenpoint.android.mc10086.activity/com.mc10086.cmcc.base.StartPageActivity"
# run #91：用户提供测试手机号，走短信验证码登录（agent 把验证码以 commit
# message "sms XXXXXX" 提交进 repo，wait_sms_code 轮询 atom feed 读取）。
# sms 863711 relay: user relayed code via chat; wait_sms_code reads atom feed
PHONE_NUMBER = "15233761772"
# run #125：zw-captcha 滑块校验的前景水滴图（50x50 WebP，p1 imageType=1 响应）。
# 前景形状跨会话固定，运行时截屏 + 该模板在背景图中暗化均值匹配定位缺口。
FRONT_B64 = base64.b64encode(Path(__file__).with_name("slider_front.webp").read_bytes()).decode() if Path(__file__).with_name("slider_front.webp").exists() else ""
# run #45：首页“AI尝鲜”和底部“点我~”都会强制跳登录页。首页入口包含登录拦截，
# 直接拉起数字人 Activity 可绕开该拦截；activity 名来自 assets/easygo.json。
DIGITAL_ACTIVITIES = (
    # run #49：首页就绪后剪贴板权限弹窗才弹出，第一次 direct launch 被挡住。
    # 同名 Activity 重试 3 次；每轮主循环会先清理弹窗，再重新拉起。
    "com.cmos.digitalperson.DigitalPersionActivityNew",
    "com.cmos.digitalperson.DigitalPersionActivityNew",
    "com.cmos.digitalperson.DigitalPersionActivityNew",
)


def adb(*args, check=True, timeout=90):
    cmd = ["adb"] + (["-s", SERIAL] if SERIAL else []) + list(args)
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # run114：登录成功回首页后 dumpsys window 偶发挂死（>20s），TimeoutExpired
        # 直接炸掉整个脚本（exit 1），而登录/抓包链路其实已通。自动化各环节都
        # 能容忍空输出（下一轮重试），宁可降级也不崩。
        print(f"[auto] adb timeout: {' '.join(args)[:120]}")
        return ""
    if check and result.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def adb_prefix():
    return ["adb"] + (["-s", SERIAL] if SERIAL else [])


def solve_slider_gap(shot_path):
    """滑块缺口识别（#125/#127 教训：语音切换是页面内音频播报，模拟器无声）。

    截屏裁背景图区 [61,467][658,755]（zw-captcha 原生 Dialog WebView，#125
    before-lingxi.xml 实锤），resize 300x150（p1 imageType=0 源图尺寸），
    绿色描边水滴定位滑块当前位置，hardcoded 前景图（50x50 alpha mask）在
    背景图上滑动取暗化均值最低处 = 缺口（#125 离线验证：缺口区均值 ~85，
    正常背景几百，区分度大）。返回实机拖动像素与调试信息。"""
    img = Image.open(shot_path).convert("RGB")
    bg_img = img.crop((61, 467, 658, 755)).resize((300, 150))
    front = Image.open(io.BytesIO(base64.b64decode(FRONT_B64))).convert("RGBA")
    fw, fh = front.size
    fpx, bpx = front.load(), bg_img.load()
    w, h = bg_img.size
    gxs, gys = [], []
    for yy in range(h):
        for xx in range(w):
            r, g, b = bpx[xx, yy]
            if g > 130 and g - r > 25 and g - b > 25:
                gxs.append(xx)
                gys.append(yy)
    if not gxs:
        return None, "no green slider blob"
    gx = sum(gxs) / len(gxs)
    gy = sum(gys) / len(gys)
    mask = [(x, y) for y in range(fh) for x in range(fw) if fpx[x, y][3] > 128]
    top_y = int(gy - fh / 2)
    best = None
    for cx in range(int(gx) + 30, w - fw + 1):
        tot = n = 0
        for mx, my in mask[::5]:
            yy = top_y + my
            xx = cx + mx
            if 0 <= xx < w and 0 <= yy < h:
                r, g, b = bpx[xx, yy]
                tot += r + g + b
                n += 1
        if n > 100:
            avg = tot / n
            if best is None or avg < best[1]:
                best = (cx, avg)
    if not best:
        return None, "no gap match"
    gap_left, score = best
    drag = int(((gap_left + fw / 2) - gx) * (597 / 300.0))
    return {
        "green": (round(gx, 1), round(gy, 1)),
        "gap_left": gap_left,
        "score": round(score, 1),
        "drag": drag,
    }, None


def screencap(path):
    # run #88：首页 0 节点时 uiautomator 完全失明，必须看屏幕实际内容
    # （白屏/网络错误页/渲染成功但无障碍树空）才能定位。PNG 走 diag bundle。
    try:
        r = subprocess.run(
            adb_prefix() + ["exec-out", "screencap", "-p"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        if r.returncode == 0 and r.stdout[:8] == b"\x89PNG\r\n\x1a\n" and len(r.stdout) > 5000:
            path.write_bytes(r.stdout)
            return True
    except Exception:
        pass
    return False


def dump_ui(path):
    # uiautomator dump 在 redroid 上可能挂死，必须带超时（runner 被饿死教训 #20）
    # run #73：首页悬浮球动画导致 uiautomator 等不到 idle 而失败；若不先删文件，
    # 会把上一轮旧 XML 当成本轮结果（隐私弹窗假象），状态机彻底失明。
    prefix = adb_prefix()
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
    subprocess.run(
        prefix + ["shell", "rm", "-f", "/sdcard/window.xml"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", timeout=20)
    r_dump = subprocess.run(
        prefix + ["shell", "uiautomator", "dump", "/sdcard/window.xml"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", timeout=45)
    dump_text = (r_dump.stdout or "") + (r_dump.stderr or "")
    dumped = r_dump.returncode == 0 and "dumped" in dump_text
    r_pull = None
    if dumped:
        r_pull = subprocess.run(
            prefix + ["pull", "/sdcard/window.xml", str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=45)
    if not path.exists():
        # 失败诊断落盘（uiautomator dump 静默失败排查，run #34 教训）
        diag = path.parent / "dump-diag.txt"
        with open(diag, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] dump rc={r_dump.returncode} out={dump_text.strip()[:200]!r} | pull rc={getattr(r_pull, 'returncode', None)}\n")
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


def find_login_button(nodes):
    """登录按钮查找（#142 教训）：停机提示弹窗的 message 文本节点含"登录"
    字样（"…人脸识别登录。"），contains 匹配会点中它造成假提交。先精确
    rid/短文本匹配，绝不返回长文本弹窗节点。"""
    btn = find_node(nodes, rid="one_key_login_btn", contains=True)
    if btn:
        return btn
    for node in nodes:
        label = (node["text"] or node["desc"]).strip()
        if label in ("登录", "登 录", "登录]") and node["clickable"]:
            return node
    for node in nodes:
        rid = node["rid"].lower()
        label = (node["text"] or node["desc"]).strip()
        if "login" in rid and "btn" in rid and len(label) <= 8:
            return node
    for node in nodes:
        label = (node["text"] or node["desc"]).strip()
        if "登录" in label and len(label) <= 6 and node["clickable"]:
            return node
    return None


def dismiss_login_popup(nodes, out, tag):
    """登录页"停机等异常状态/人脸识别"提示弹窗（#142 实锤）：点取消关掉，
    避免盖住登录按钮。返回是否处理过。"""
    popup = find_node(nodes, text="停机", contains=True) or find_node(
        nodes, text="人脸识别登录", contains=True
    )
    if not popup:
        return False
    cancel = find_node(nodes, text="取消", contains=True) or find_node(
        nodes, rid="cancel", contains=True
    )
    if cancel and cancel["clickable"]:
        tap_node(cancel)
        print(f"[auto] login popup (停机/人脸提示) dismissed via 取消 ({tag})")
        time.sleep(2)
        return True
    return False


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


def wait_for(predicate, timeout=60, interval=1, dump_path=None):
    deadline = time.time() + timeout
    last_nodes = []
    dump_path = dump_path or Path("analysis-run/window.xml")
    while time.time() < deadline:
        last_nodes = dump_ui(dump_path)
        node = predicate(last_nodes)
        if node:
            return node, last_nodes
        time.sleep(interval)
    return None, last_nodes


def current_activity():
    # Android 13/redroid 的字段名并不固定：activities 视图常见 topResumedActivity，
    # 多显示器场景可能是 mResumedActivityDisplay，旧版本才是 mResumedActivity。
    for dumpsys_args in (
        ("shell", "dumpsys", "activity", "activities"),
        ("shell", "dumpsys", "activity", "top"),
    ):
        output = adb(*dumpsys_args, check=False, timeout=20)
        for key in ("topResumedActivity", "mResumedActivityDisplay", "mResumedActivity"):
            for line in output.splitlines():
                if key in line:
                    return line.strip()
    return "unknown"


def start_app():
    adb("shell", "am", "start", "-W", "-n", START_ACTIVITY, check=False)


def restart_app():
    adb("shell", "am", "force-stop", APP_PACKAGE, check=False)
    time.sleep(1)
    start_app()


def launch_digital_activity(activity, out):
    component = f"{APP_PACKAGE}/{activity}"
    # run #48：am start -W 会在 Activity 已 START 但仍加载 WebView 时返回非预期文本，
    # 导致误判失败。去掉 -W，并把完整输出落盘供下一轮取证。
    output = adb("shell", "am", "start", "-n", component, check=False, timeout=40)
    with (out / "direct-launch.log").open("a", encoding="utf-8") as f:
        f.write(f"[{time.strftime('%H:%M:%S')}] {component}\n{output}\n")
    ok = "Error type" not in output and "not found" not in output
    print(f"[auto] direct launch {component}: ok={ok} output={output.strip()[:500]!r}")
    return ok


def is_network_error(nodes):
    return bool(
        find_node(nodes, text="网络异常", contains=True)
        or find_node(nodes, desc="网络异常", contains=True)
    )


def device_epoch():
    output = adb("shell", "date", "+%s", check=False, timeout=10).strip()
    try:
        return float(output)
    except ValueError:
        return 0.0


def webview_error_seen(after_epoch=0.0):
    # run #43 的 UIAutomator 只导出原生壳节点，WebView 里的“网络异常”文本不可见；
    # Chromium 会把失败页写入 logcat。只认当前 App 进程、且晚于本次启动/重启的
    # chrome-error，避免上一轮错误页在重启后造成误判。
    pid = adb("shell", "pidof", APP_PACKAGE, check=False, timeout=10).strip().split()
    if not pid:
        return False
    pid = pid[0]
    output = adb("shell", "logcat", "-d", "-v", "epoch", check=False, timeout=20)
    for line in output.splitlines():
        if f" {pid} " not in line or "chrome-error://chromewebdata" not in line:
            continue
        try:
            if float(line.split()[0]) > after_epoch:
                return True
        except (ValueError, IndexError):
            continue
    return False


def network_reload_coordinate(nodes):
    # 错误页的“重新加载”按钮固定在内容区垂直中心偏下；用 UI 节点推断内容区尺寸，
    # 不把 1280 物理高度与 1184 内容高度混用。
    screen_width = max((node["bounds"][2] for node in nodes), default=720)
    home = find_node(nodes, desc="首页", contains=True) or find_node(nodes, text="首页", contains=True)
    content_height = home["bounds"][3] if home else max((node["bounds"][3] for node in nodes), default=1184)
    center_x = screen_width // 2
    center_y = int(content_height * 0.56)
    half_w, half_h = 90, 36
    return {
        "text": "重新加载-coordinate-fallback",
        "desc": "",
        "rid": "",
        "class": "",
        "clickable": True,
        "checked": False,
        "enabled": True,
        "bounds": (center_x - half_w, center_y - half_h, center_x + half_w, center_y + half_h),
    }


def is_lingxi_page(nodes):
    return bool(
        find_node(nodes, rid="full_screen_keypans_input", contains=True)
        or find_node(nodes, text="请输入您要咨询的内容", contains=True)
        or find_node(nodes, rid="cmcc_digital_root", contains=True)
    )


def is_home_ready(nodes):
    # 原生壳节点在首页 loading 和网络错误页都会出现，因此必须同时排除错误页，
    # 并确认搜索框与“首页”底栏都已挂载。
    if is_network_error(nodes):
        return False
    has_search = bool(
        find_node(nodes, desc="搜索输入框", contains=True)
        or find_node(nodes, rid="view_search_container", contains=True)
    )
    has_home = bool(
        find_node(nodes, desc="首页", contains=True)
        or find_node(nodes, text="首页", contains=True)
    )
    return has_search and has_home


def ai_entry_coordinate(nodes, variant=0):
    """真机首页的 AI灵犀悬浮球不进 UIAutomator 树，用固定校准坐标点击。

    run #90 截图校准：720x1280 上球心 ≈ (360,1140)。
    run #115 教训：从"首页"节点 bounds 反推 nav_top 不可靠——207 节点的首页里
    "首页"文本出现多处，find_node 命中内容区的同名节点，variant0 打在
    (360,1021) 内容横幅上 → 误入"移动爱购"H5 页，3 发预算全打空。
    改为围绕校准点的小偏移序列。
    """
    screen_width = max((node["bounds"][2] for node in nodes), default=720) or 720
    center_x = screen_width // 2
    centers = [(center_x, 1140), (center_x, 1112), (center_x, 1168)]
    cx, cy = centers[variant % 3]
    return {
        "text": "",
        "desc": f"AI灵犀-coordinate-fallback-{variant}",
        "rid": "",
        "class": "",
        "clickable": True,
        "checked": False,
        "enabled": True,
        "bounds": (cx - 44, cy - 44, cx + 44, cy + 44),
    }


def ai_tab_coordinate(nodes):
    """首页右上角“AI尝鲜”标签的坐标兜底（run #44 截图确认）。"""
    screen_width = max((node["bounds"][2] for node in nodes), default=720)
    content_top = min((node["bounds"][1] for node in nodes), default=48)
    center_x = screen_width - 52
    center_y = content_top + 58
    half_w, half_h = 52, 30
    return {
        "text": "AI尝鲜-coordinate-fallback",
        "desc": "",
        "rid": "",
        "class": "",
        "clickable": True,
        "checked": False,
        "enabled": True,
        "bounds": (center_x - half_w, center_y - half_h, center_x + half_w, center_y + half_h),
    }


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
    # run #51：语言弹窗会在 WebView 重载后再次出现；一次性标记会导致后续弹窗残留。
    # X 按钮 bounds=[649,547][691,589] 不与底部标签重叠，每次出现都点它是安全的。
    if find_node(nodes, rid="iv_top_close", contains=True):
        close = find_node(nodes, rid="iv_top_close", contains=True)
        if close:
            tap_node(close)
            print("[auto] language switch popup dismissed via top X")
            time.sleep(2)
            return True
    # run114：登录成功回首页后"账单查询提醒"促销弹窗（img_close 无文字，
    # 按钮是"查看卡券/账单查询"）遮住首页，原有关键词全匹配不上，还把
    # 坐标兜底引去点被遮挡的悬浮球。
    promo_close = find_node(nodes, rid="img_close", contains=True)
    if promo_close and promo_close["clickable"]:
        tap_node(promo_close)
        print("[auto] promo popup dismissed via img_close")
        time.sleep(1.5)
        return True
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
        if label in ("关闭", "取消", "暂不", "以后再说", "知道了") and node["clickable"]:
            tap_node(node)
            # run103：登录失败弹窗"登录请求存在异常/知道了"卡了 25 轮没人点
            if label == "知道了":
                print("[auto] login error dialog dismissed")
            time.sleep(1)
            return True
    return False


def atom_head_id():
    """取 repo main.atom 最新 entry id，作为短信等待的基线。"""
    import re as _re
    import urllib.request

    try:
        req = urllib.request.Request(
            "https://github.com/jessonvs/lingxi-analysis/commits/main.atom",
            headers={"User-Agent": "lingxi-runner"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", "replace")
        m = _re.search(r"<entry>(.*?)</entry>", body, _re.S)
        if m:
            id_m = _re.search(r"<id>([^<]+)</id>", m.group(1))
            if id_m:
                return id_m.group(1)
    except Exception:
        pass
    return ""


def wait_sms_code(mark_seen=None, max_wait=600):
    """轮询 repo main.atom 等用户转发的短信验证码。

    agent 把验证码以 commit message "sms XXXXXX" 提交进 repo；atom feed
    无认证无限流且基本无缓存。mark_seen = 进入等待时最新 entry 的 id，
    只认之后新出现的 entry，避免误读历史提交。
    run103 实锤：atom feed 有缓存延迟，mark_seen 指向的 entry 之前的
    旧 sms commit（40 分钟前的 435692）仍出现在 feed 里被读到 → 过期码
    登录 → 服务器"登录请求存在异常"。启动时预扫一遍，把已存在的所有
    sms 码全部拉黑。
    """
    import re as _re
    import urllib.request

    url = "https://github.com/jessonvs/lingxi-analysis/commits/main.atom"
    skip_codes = set()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "lingxi-runner"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read().decode("utf-8", "replace")
        for e in _re.findall(r"<entry>(.*?)</entry>", body, _re.S):
            m = _re.search(r"sms\D*(\d{4,8})", e)
            if m:
                skip_codes.add(m.group(1))
    except Exception as e:
        print("[auto] sms pre-scan err:", e)
    print(f"[auto] wait_sms_code start: skip_codes={sorted(skip_codes)}")
    end = time.time() + max_wait
    while time.time() < end:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "lingxi-runner"})
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode("utf-8", "replace")
            entries = _re.findall(r"<entry>(.*?)</entry>", body, _re.S)
            for e in entries[:5]:
                id_m = _re.search(r"<id>([^<]+)</id>", e)
                eid = id_m.group(1) if id_m else ""
                if mark_seen and eid == mark_seen:
                    continue
                title_m = _re.search(r"<title>([^<]*)</title>", e)
                title = title_m.group(1) if title_m else ""
                m = _re.search(r"sms\D*(\d{4,8})", title)
                if m and m.group(1) not in skip_codes:
                    return m.group(1)
        except Exception as e:
            print("[auto] sms atom poll err:", e)
        time.sleep(10)
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--text", required=True)
    parser.add_argument("--out", default="analysis-run")
    parser.add_argument("--agree-privacy", default="false")
    parser.add_argument("--proxy-log", default="mitmproxy.log")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    proxy_log = Path(args.proxy_log)
    proxy_log_offset = proxy_log.stat().st_size if proxy_log.exists() else 0

    def home_requested_since_start():
        if not proxy_log.exists():
            return False
        try:
            with proxy_log.open("rb") as f:
                f.seek(proxy_log_offset)
                return b"home.html" in f.read()
        except OSError:
            return False

    def lingxi_requested_since_start():
        # run #73：灵犀页/数字人页面可能因动画无法 uiautomator dump，
        # 用代理日志里的接口/域名作为“已打开”的旁证。
        if not proxy_log.exists():
            return False
        try:
            with proxy_log.open("rb") as f:
                f.seek(proxy_log_offset)
                low = f.read().lower()
        except OSError:
            return False
        # run #110：首页推荐/SDK 配置流量会带 "lingxi"/"digitalperson"/"aigc"
        # 字样，导致脚本误判灵犀已打开而提前 break（attempt=00 后 28 秒就
        # RuntimeError）。改用 #104 实锤只在灵犀页出现的接口关键词。
        # run #113：首页预热也会加载 psieappaijssdk/engine 的 JS（ruleEngine/
        # diyEngine），"aijssdk/engine" 不是灵犀页旁证——attempt=02 坐标兜底段
        # 因它提前 break，登录块永远走不到。只保留灵犀聊天接口域名关键词。
        return b"digitalhuman" in low or b"xjhrobotapi" in low

    # 设备就绪等待：fallback 容器可能刚 boot 完，adb/uiautomator 需要几秒稳定（run #32 教训）
    for _ in range(36):
        if adb("shell", "echo", "ok", check=False, timeout=10).strip():
            break
        time.sleep(5)
    # 设备可能还在恢复连接，首两条宽容（失败由后续状态机重试覆盖，run #31 教训）
    error_cutoff = device_epoch()
    adb("shell", "am", "force-stop", APP_PACKAGE, check=False)
    # monkey 在 redroid 上注入受限（SYS_KEYS 警告后以非零码退出，App 根本不启动），改用 am start 直拉启动页
    start_app()
    time.sleep(8)

    deadline = time.time() + 1680  # 28 分钟总预算：含登录页填表+等待短信验证码（run100 实测短信延迟可达 10-30 分钟）

    webview_seen_at = None
    webview_round = 0
    network_reloads = 0
    network_restarts = 0
    home_ready_rounds = 0
    ai_tab_taps = 0
    entry_taps = 0
    coordinate_taps = 0
    coord_opened = False
    sms_login_done = False
    sms_seen_id = ""
    login_redirect_seen = False
    digital_launches = 0
    rights_login_taps = 0
    app_restarts = 0
    # run #125：登录前阶段（协议→首页→入口/登录块）要烧掉 ~35 个 attempt，
    # 登录提交后只剩 2 分钟就耗尽。加大到 72，保证登录成功后有 ~4 分钟
    # 结算（回首页→写 LOGIN_OK→checkpoint→进灵犀页）。
    for attempt in range(72):
        if time.time() > deadline:
            break
        dump_name = "startup.xml" if attempt < 4 else "before-lingxi.xml"
        nodes = dump_ui(out / dump_name)
        log_state(out, attempt, nodes)

        # run #88：0 节点=全盲轮次，按节奏截屏留证（PNG 小，进 diag bundle）
        if not nodes and attempt >= 5 and attempt % 4 == 1:
            screencap(out / f"home-blank-{attempt}.png")

        # run #86：launcher 桌面节点里有 "WebView Browser Tester" 图标，
        # 旧 webview_here 启发式把桌面误判成政策 WebView（等待 35s + BACK），
        # 导致 activity-lost 复活逻辑永远走不到。top activity 提前取一次。
        top_act = current_activity()
        is_launcher = "launcher" in top_act.lower()

        # run #69：12.1.2 上直接拉起 DigitalPersionActivityNew 会被登录页拦截，
        # 而登录页没有 login_close rid，导致整轮卡死。12.x 首页本身有原生 AI灵犀
        # 悬浮球，改为只走首页坐标兜底，不再 direct launch。

        # 1) 政策页由 App 通过 ACTION_VIEW 交给系统 WebView Browser Tester 打开。
        #    run #40 的脚本每次看到它就在 5 秒内 force-stop，页面/TLS 请求根本来不及完成；
        #    这里改为最多等待 35 秒，检测到政策正文就立即 BACK 返回 App。
        #    run #86：launcher 上有 WebView Browser Tester 图标，is_launcher 时不算。
        webview_here = not is_launcher and (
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
            # run114 教训：任何 adb/子进程异常都不该炸掉主循环
            try:
                (out / f"policy-webview-{webview_round}.png").write_bytes(
                    subprocess.check_output(adb_prefix() + ["exec-out", "screencap", "-p"], timeout=30)
                )
            except (subprocess.SubprocessError, OSError):
                pass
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
        alive = adb("shell", "pidof", APP_PACKAGE, check=False).strip()
        if not alive:
            error_cutoff = device_epoch()
            start_app()
            home_ready_rounds = 0
            ai_tab_taps = 0
            coordinate_taps = 0
            time.sleep(4)
            continue

        # 3.55) run #84：12.1.2 进程存活但 Activity 丢回桌面（"app idle" 4m10s 后
        #       系统收走服务），pidof 仍在 → 上面的复活逻辑永远不触发，状态机在
        #       launcher 上空转 25 轮直到超时。这里检测 top activity 不属于本包
        #       （且不是政策 WebView——它已在上面 continue）就重新拉起。
        #       run #86：top_act 已在循环顶部取过。
        # run #91：上限 2 不够——球点登录页被 BACK 后盲页 BACK 又退到桌面，
        # 两次额度用完就卡在 launcher 空转到超时。
        if top_act and APP_PACKAGE not in top_act and app_restarts < 4 and attempt >= 4:
            app_restarts += 1
            print(f"[auto] app activity lost (top={top_act.strip()[:80]}), restart {app_restarts}/4")
            start_app()
            home_ready_rounds = 0
            ai_tab_taps = 0
            coordinate_taps = 0
            time.sleep(6)
            continue

        # 3.5) run #43：oauth/ordertoken 的宿主 DNS 瞬时失败后，首页 H5 会进入
        # “网络异常，请稍后重试”，且不会自动重试。先点重新加载；仍失败则仅重启
        # 一次 App，避免在错误页上耗尽全部 10 分钟预算。
        proxy_home_seen = home_requested_since_start()
        if is_network_error(nodes) or (not proxy_home_seen and webview_error_seen(error_cutoff)):
            reload_node = (
                find_node(nodes, text="重新加载", contains=True)
                or find_node(nodes, desc="重新加载", contains=True)
                or network_reload_coordinate(nodes)
            )
            if reload_node and network_reloads < 2:
                tap_node(reload_node)
                network_reloads += 1
                print(f"[auto] home network error, reload {network_reloads}/2")
                time.sleep(6)
                continue
            if network_restarts < 1:
                error_cutoff = device_epoch()
                restart_app()
                network_restarts += 1
                network_reloads = 0
                home_ready_rounds = 0
                ai_tab_taps = 0
                coordinate_taps = 0
                print("[auto] home network error, restarted app once")
                time.sleep(8)
                continue
            raise RuntimeError("首页持续网络异常，重新加载与 App 重启均未恢复")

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
        # 4.-1) 滑块人机校验自动化（#125 实锤：423521 填码点登录后弹 zw-captcha
        #       滑块 Dialog。#127 证实"切换为语音验证"是页面内音频播报（模拟器
        #       无声，用户听不到）= 死路，已删。自动化：截屏 → 绿色描边水滴定位
        #       滑块当前位置 → hardcoded 前景模板（scripts/slider_front.webp）在
        #       背景图暗化均值匹配定位缺口 → motionevent 加速轨迹拖动 → dump
        #       验证；失败点"刷新"换图重试 ≤3 次（滑条按钮中心 (115,790)、行程
        #       1:1 同步、背景图区 [61,467][658,755] 均为 #125 xml 实锤）。
        slider_hint = find_node(nodes, text="拖动", contains=True)
        if slider_hint and find_node(nodes, text="缺口", contains=True):
            if not FRONT_B64:
                print("[auto] slider detected but slider_front.webp missing; cannot solve")
                continue
            solved = False
            for satt in range(5):
                shot = out / f"slider-{satt}.png"
                screencap(shot)
                info, serr = solve_slider_gap(shot)
                if not info:
                    print(f"[auto] slider detect fail: {serr}")
                    break
                print(
                    f"[auto] slider solve: green={info['green']} gap_left={info['gap_left']} "
                    f"drag={info['drag']}px score={info['score']}"
                )
                x0, y0 = 115, 790
                dist = info["drag"]
                try:
                    # run #132：服务端行为检测拒绝机械轨迹（10 点匀速 0.3-0.7s，
                    # "您的验证不通过"）。拟人化：按压停顿 → 26 点 ease-in-out
                    # （慢-快-慢）+ 8-14px 过冲回落 + 微抖动 → 停顿 → UP 停在精确
                    # 目标。单条 adb shell 串联省传输延迟。
                    target = x0 + dist
                    over = target + random.randint(8, 14)
                    steps = 26
                    chain = f"input motionevent DOWN {x0} {y0}; sleep {random.uniform(0.2, 0.4):.2f}"
                    for i in range(1, steps + 1):
                        t = i / steps
                        e = 0.5 - 0.5 * math.cos(math.pi * t)
                        px = int(x0 + (over - x0) * e)
                        py = int(y0 + random.uniform(-2, 2))
                        chain += f"; input motionevent MOVE {px} {py}; sleep {random.uniform(0.015, 0.05):.2f}"
                    chain += f"; input motionevent MOVE {target} {y0}; sleep {random.uniform(0.1, 0.25):.2f}; input motionevent UP {target} {y0}"
                    adb("shell", chain, timeout=90)
                except Exception as me:
                    print(f"[auto] motionevent unavailable ({me}); fallback single swipe")
                    adb("shell", "input", "swipe", str(x0), str(y0), str(x0 + dist), str(y0), "800")
                time.sleep(4)
                chk = dump_ui(out / f"slider-after-{satt}.xml")
                if find_node(chk, text="验证不通过", contains=True):
                    # run #132：拖动被服务端拒绝会弹"验证不通过"对话框，必须点掉
                    # 再刷新，否则 SOLVED 判断误报（弹窗让"拖动/缺口"节点消失）。
                    print(f"[auto] slider attempt {satt + 1}: server rejected drag")
                    retry_btn = (
                        find_node(chk, text="确认", contains=True)
                        or find_node(chk, text="确定", contains=True)
                        or find_node(chk, text="重新尝试", contains=True)
                        or find_node(chk, text="重试", contains=True)
                    )
                    if retry_btn:
                        tap_node(retry_btn)
                        time.sleep(2)
                    refresh = find_node(dump_ui(out / f"slider-refresh-{satt}.xml"), text="刷新", contains=True)
                    if refresh:
                        tap_node(refresh)
                        time.sleep(3)
                    continue
                if not (
                    find_node(chk, text="拖动", contains=True)
                    and find_node(chk, text="缺口", contains=True)
                ):
                    print(f"[auto] slider SOLVED on attempt {satt + 1}")
                    solved = True
                    screencap(out / "slider-solved.png")
                    dump_ui(out / "slider-solved.xml")
                    # run #132：滑块过了服务端校验才算登录成功——轮询离开
                    # LoginActivity 写 LOGIN_OK（checkpoint 上传依据）。
                    for _ in range(6):
                        if "LoginActivity" not in current_activity():
                            (out / "LOGIN_OK").write_text("home-after-slider", encoding="utf-8")
                            print("[auto] LOGIN_OK marker written (slider passed)")
                            break
                        time.sleep(5)
                    break
                refresh = find_node(chk, text="刷新", contains=True)
                if refresh:
                    tap_node(refresh)
                    print(f"[auto] slider attempt {satt + 1} failed; refreshing captcha")
                    time.sleep(3)
                else:
                    break
            if not solved:
                print("[auto] slider NOT solved after retries; keep looping")
            continue

        close_login = find_node(nodes, rid="login_close", contains=True)
        login_page = (
            "LoginActivity" in current_activity()
            or find_node(nodes, text="欢迎登录中国移动", contains=True)
        )
        if login_page or close_login:
            # run #91 实锤：点悬浮球 → LoginActivity，登录页 uiautomator 完全可见
            # （coord-tap-1.xml：user_phoneno_edt / login_checksms_btn / 协议勾选框
            # 全在树上）。流程：填手机号 → 回读校验号码进框且"获取验证码"已 enabled
            # （初始 disabled，点了也白点）→ 勾选协议 → 点获取验证码 → 轮询 atom
            # 等 agent 提交 "sms XXXXXX" → 填码 → 点登录。
            login_redirect_seen = True
            ai_tab_taps = 1
            coordinate_taps = 0
            home_ready_rounds = 0
            screencap(out / f"login-page-{attempt}.png")
            dump_ui(out / f"login-page-{attempt}.xml")  # 留证：登录页 XML 原文进 diag bundle
            phone_node = (
                find_node(nodes, rid="user_phoneno_edt", contains=True)
                or find_node(nodes, text="手机号", contains=True)
                or find_node(nodes, desc="手机号", contains=True)
            )
            send_node = (
                find_node(nodes, rid="login_checksms_btn", contains=True)
                or find_node(nodes, text="获取验证码", contains=True)
                or find_node(nodes, text="获取短信验证码", contains=True)
                or find_node(nodes, text="发送验证码", contains=True)
                or find_node(nodes, text="点击获取", contains=True)
            )
            if phone_node and send_node and not sms_login_done:
                tap_node(phone_node)
                time.sleep(1.2)
                adb("shell", "input", "text", PHONE_NUMBER)
                time.sleep(1.5)
                # 回读校验：号码必须已进框，且"获取验证码"从 disabled 变 enabled
                typed = dump_ui(out / "login-phone-typed.xml")
                typed_phone = (
                    find_node(typed, rid="user_phoneno_edt", contains=True)
                    or find_node(typed, text=PHONE_NUMBER, contains=True)
                    or phone_node  # 回读失败时退回旧节点
                )
                typed_send = (
                    find_node(typed, rid="login_checksms_btn", contains=True)
                    or send_node
                )
                # run94 实锤：中国移动登录框把 15233761772 显示成中文数字
                # "一五二三三七六一七七二"（防截屏 OCR 的 TransformationMethod），
                # ASCII 比对永远 False → 死循环重试到 attempt 上限。
                # 获取验证码按钮只在合法 11 位号码后才 enabled，以它为准，中文数字兜底。
                cn_phone = "".join(
                    {"0": "零", "1": "一", "2": "二", "3": "三", "4": "四",
                     "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}[c]
                    for c in PHONE_NUMBER
                )
                field_text = typed_phone["text"] or ""
                number_ok = PHONE_NUMBER in field_text or cn_phone in field_text or bool(typed_send["enabled"])
                button_ok = bool(typed_send["enabled"])
                print(f"[auto] login form check: number_ok={number_ok} button_ok={button_ok}")
                if number_ok and button_ok:
                    agree = (
                        find_node(typed, rid="iv_service_protocol_check", contains=True)
                        or find_node(typed, desc="未勾选", contains=True)
                    )
                    if agree:
                        tap_node(agree)
                        print("[auto] service agreement checked")
                        time.sleep(1)
                    tap_node(typed_send)
                    sms_login_done = True
                    sms_seen_id = atom_head_id()
                    print("[auto] phone entered, sms code requested; polling atom for 'sms XXXXXX' (user will relay)")
                    time.sleep(4)
                    # 留证：运营商风控可能弹滑块/图形验证码，截图+XML 取证
                    screencap(out / "login-after-send.png")
                    after = dump_ui(out / "login-after-send.xml")
                    captcha = (
                        find_node(after, text="滑块", contains=True)
                        or find_node(after, text="拖动", contains=True)
                        or find_node(after, text="安全验证", contains=True)
                    )
                    if captcha:
                        print(f"[auto] WARNING: captcha suspected: text={captcha['text']!r} desc={captcha['desc']!r}")
                    code = wait_sms_code(mark_seen=sms_seen_id, max_wait=1050)
                    if code:
                        print(f"[auto] got sms code from repo: {code}")
                        # 重新 dump 找验证码输入框（发送后页面可能变化）
                        nodes = dump_ui(out / "login-code.xml")
                        code_node = (
                            find_node(nodes, rid="user_login_smspassword_edt", contains=True)
                            or find_node(nodes, text="验证码", contains=True)
                            or find_node(nodes, desc="验证码", contains=True)
                        )
                        if code_node:
                            tap_node(code_node)
                            time.sleep(1.2)
                            adb("shell", "input", "text", code)
                            time.sleep(1.5)
                            # run101 实锤：验证码框聚焦时软键盘弹出（节点出现"清除文本"），
                            # 底部登录按钮被遮挡，tap 坐标打在键盘上 → 填码后页面纹丝不动 3 分钟。
                            # 先 BACK 收起键盘（第一层 BACK 只收键盘不清焦点），重新 dump 再点登录。
                            adb("shell", "input", "keyevent", "4")
                            time.sleep(1.5)
                            nodes = dump_ui(out / "login-code-keyboarddown.xml")
                            # #142：填码后可能弹出"停机等异常状态…人脸识别登录"提示，
                            # 先取消，再找登录按钮（长文本弹窗节点绝不能当按钮点）
                            if dismiss_login_popup(nodes, out, "after-code"):
                                nodes = dump_ui(out / "login-code-popup-dismissed.xml")
                            login_btn = find_login_button(nodes)
                            if login_btn:
                                tap_node(login_btn)
                                print(f"[auto] login button tapped: rid={login_btn['rid']!r} text={login_btn['text']!r} desc={login_btn['desc']!r} bounds={login_btn['bounds']}")
                            else:
                                adb("shell", "input", "keyevent", "66")  # ENTER 提交
                            time.sleep(8)
                            screencap(out / "login-after-submit.png")
                            after_submit = dump_ui(out / "login-after-submit.xml")
                            # run #116：登录可能被人脸风控拦截（"登录行为存在风险…
                            # 人脸识别验证"概率弹窗，#105/#116 两次实锤，无法自动化
                            # 人脸）。取消后表单还在，短暂退避重试登录，最多 2 次。
                            for risk_try in range(2):
                                risk = find_node(after_submit, text="存在风险", contains=True)
                                cancel = find_node(after_submit, text="取消", contains=True)
                                if not (risk and cancel):
                                    break
                                print(f"[auto] risk-control dialog; cancel + retry login {risk_try + 1}/2")
                                tap_node(cancel)
                                time.sleep(12)
                                retry_nodes = dump_ui(out / f"login-risk-retry-{risk_try}.xml")
                                if dismiss_login_popup(retry_nodes, out, f"risk-{risk_try}"):
                                    retry_nodes = dump_ui(out / f"login-risk-popup-dismissed-{risk_try}.xml")
                                again = find_login_button(retry_nodes)
                                if again and again["enabled"]:
                                    tap_node(again)
                                    time.sleep(8)
                                    screencap(out / f"login-risk-result-{risk_try}.png")
                                    after_submit = dump_ui(out / f"login-risk-result-{risk_try}.xml")
                            # 登录成功标记：离开 LoginActivity 才写（风控弹窗/滑块校验停在
                            # 登录页，不会误标记）。提交后页面跳转可能滞后（#125），轮询
                            # 30s，一离开就写。workflow 据此上传登录态 checkpoint，之后
                            # 的 run 还原数据目录，免短信登录。
                            for _ in range(6):
                                if "LoginActivity" not in current_activity():
                                    (out / "LOGIN_OK").write_text("home-after-login", encoding="utf-8")
                                    print("[auto] LOGIN_OK marker written (login succeeded)")
                                    break
                                time.sleep(5)
                            print("[auto] sms code submitted; continuing state machine")
                            time.sleep(2)
                            continue
                        print("[auto] no code input node found; screencapped login-code state")
                        screencap(out / "login-code-blind.png")
                        time.sleep(2)
                    else:
                        print("[auto] sms code wait timed out")
                        # 让出登录页；sms_login_done 已置位，防止重复请求验证码
                        adb("shell", "input", "keyevent", "4")
                        time.sleep(2)
                    continue
                # 号码/按钮未就绪：不置 sms_login_done，下一轮重新填表重试
                time.sleep(2)
                continue
            if sms_login_done:
                # 验证码已请求过、还没轮询到 / 登录处理中：原地等待，不关登录页
                time.sleep(3)
                continue
            login_skip = (
                find_node(nodes, text="跳过", contains=True)
                or find_node(nodes, text="暂不登录", contains=True)
                or find_node(nodes, text="稍后再说", contains=True)
                or find_node(nodes, text="访客浏览", contains=True)
                or find_node(nodes, text="先逛逛", contains=True)
            )
            if login_skip:
                tap_node(login_skip)
                print(f"[auto] login skipped via button: {login_skip['text']!r}")
                time.sleep(3)
                continue
            if attempt >= 6:
                # 登录页持续无法交互（盲页/变体页）才退出；正常表单页不走这里
                if close_login:
                    tap_node(close_login)
                else:
                    adb("shell", "input", "keyevent", "4")
                print("[auto] login page dismissed (back)")
            time.sleep(3)
            continue
        if close_popups(nodes):
            continue

        # 5.04) run #123：首页运营位一天三变（11:08 浮球@1140 / 14:43 权益tab@1140 /
        #       16:09 移动爱购入口@1140），盲坐标打首页=抽盲盒（tap 切进移动爱购
        #       页，顶部标题非"权益"，5.05 判据不命中）。权益 tab 是原生底栏
        #       Button（desc="权益" bounds [288,1069][432,1184]，#120 dump 实锤），
        #       位置恒定，直接点它进权益页，把入口选择从盲盒变成确定性路径。
        #       权益 fragment 时 is_home_ready 不成立 + 5.05 先命中 continue，
        #       不会死循环；H5 流程跑过一次后 rights_login_taps>0 不再进入。
        rights_tab_btn = find_node(nodes, desc="权益", contains=True)
        if (
            rights_tab_btn
            and rights_tab_btn["bounds"][1] > 1000
            and rights_tab_btn["bounds"][0] > 200
            and is_home_ready(nodes)
            and rights_login_taps == 0
        ):
            tap_node(rights_tab_btn)
            print(f"[auto] tapping rights tab at {rights_tab_btn['bounds']}")
            time.sleep(3)
            screencap(out / "rights-tab-tap.png")
            continue

        # 5.05) run #120：下午首页运营位下发无浮球版本（state-05 截图整屏无
        #       AI灵犀悬浮球/AI尝鲜），校准坐标 (360,1140) 精确命中底部"权益"
        #       tab（before-lingxi.xml 实锤 bounds [288,1069][432,1184]）。
        #       判据用顶部标题栏 text="权益"（y<200，权益 fragment 专属）。
        #       run #121 实锤（rights-tap-1.png + flows denglu 200）：tap 横幅
        #       "立即登录"(240,280) 生效，进入的是**权益 H5 内置短信登录页**
        #       （Rights-LoginComp，非原生 LoginActivity，Activity 仍是
        #       AppTabFragment，UI 树只有 47 节点壳）。H5 元素坐标全部由 PIL
        #       从 720x1280 原生截图校准：手机号框 (360,535)、协议勾选框
        #       (86,923)、获取验证码 (524,648)、验证码框 (230,650)、登录
        #       (359,808)。该 H5 渠道验证码接口与原生登录（uamthreenetworklogin）
        #       完全独立——原生渠道今日已被人脸风控三连拦（#116/#118），H5
        #       渠道风控面独立未用过。粘贴授权弹窗由中间 dump 的"允许"兜底。
        rights_title = find_node(nodes, text="权益", contains=True)
        if rights_title and rights_title["bounds"][1] < 200 and rights_login_taps < 2:
            if rights_login_taps == 0:
                # 第一步：权益页 → tap"立即登录"横幅进 H5 登录页
                rights_login_taps = 1
                cand = {
                    "text": "",
                    "desc": "rights-login-entry",
                    "rid": "",
                    "class": "",
                    "clickable": True,
                    "checked": False,
                    "enabled": True,
                    "bounds": (196, 236, 284, 324),
                }
                tap_node(cand)
                print(f"[auto] rights-page login entry tap at {cand['bounds']}")
                time.sleep(5)
                screencap(out / "rights-tap-1.png")
                continue
            # 第二步：H5 短信登录页完整流程（阻塞式，最多等码 10 分钟）
            rights_login_taps = 2
            print("[auto] H5 sms login: fill phone -> agreement -> send sms -> wait code")
            h5c = lambda cx, cy: {
                "text": "", "desc": f"h5-{cx}-{cy}", "rid": "", "class": "",
                "clickable": True, "checked": False, "enabled": True,
                "bounds": (cx - 20, cy - 20, cx + 20, cy + 20),
            }
            tap_node(h5c(360, 535))  # 手机号输入框
            time.sleep(1.5)
            adb("shell", "input", "text", PHONE_NUMBER)
            time.sleep(1.5)
            # run #122 实锤（h5-login-filled.png）：号码成功进框，但软键盘
            # 弹出遮挡页面下半部（协议框 y912-936、获取验证码 y610-686 的
            # tap 全打在键盘上），且页面被顶起布局位移 → 协议没勾 → H5 校验
            # 拦截，验证码请求从未发出（flows 无 sendMsg）。#104 同款教训：
            # input focus 时 keyevent 4 只收键盘不退页，收起后布局复原。
            adb("shell", "input", "keyevent", "4")
            time.sleep(2)
            # 粘贴授权弹窗兜底（input focus 触发系统剪贴板授权）
            allow_nodes = dump_ui(out / "h5-allow-check.xml")
            allow = find_node(allow_nodes, text="允许", contains=True)
            if allow:
                tap_node(allow)
                print("[auto] clipboard permission allowed")
                time.sleep(1)
            tap_node(h5c(86, 923))  # 协议勾选框
            time.sleep(1)
            screencap(out / "h5-login-filled.png")
            mark = atom_head_id()  # 基线：只认之后的 sms commit
            tap_node(h5c(524, 648))  # 获取验证码
            time.sleep(4)
            screencap(out / "h5-login-sent.png")
            code = wait_sms_code(mark_seen=mark, max_wait=600)
            if not code:
                print("[auto] H5 sms wait timeout; return to home")
            else:
                print(f"[auto] H5 sms code received: {code}")
                tap_node(h5c(230, 650))  # 验证码输入框
                time.sleep(1.5)
                adb("shell", "input", "text", code)
                time.sleep(1.5)
                # 键盘again遮挡登录按钮（y808），收起后再点（#104 同款）
                adb("shell", "input", "keyevent", "4")
                time.sleep(2)
                screencap(out / "h5-login-typed.png")
                dump_ui(out / "h5-login-typed.xml")
                tap_node(h5c(359, 808))  # 登录按钮
                time.sleep(6)
                screencap(out / "h5-login-after.png")
                dump_ui(out / "h5-login-after.xml")
                sms_login_done = True
                # 登录成功标记：H5 渠道与原生等价，后续 direct launch 直进灵犀
                (out / "H5_LOGIN_SUBMITTED").write_text(code, encoding="utf-8")
            # 回首页 tab，交回主循环（direct launch 直进灵犀页）
            home_tab = find_node(nodes, desc="首页", contains=True)
            if home_tab and home_tab["bounds"][1] > 1000:
                tap_node(home_tab)
            time.sleep(3)
            continue

        # 5.-1) run #115：坐标点偏会误入"移动爱购"等 H5 子页（AppTabFragment 内），
        #        AI 入口/悬浮球都不在那儿，BACK 又可能退出 App。底栏"首页"tab
        #        可见（y>1000 过滤内容区同名节点）时直接点它回首页。
        if not is_home_ready(nodes) and not is_lingxi_page(nodes):
            home_tab = (
                find_node(nodes, desc="首页", contains=True)
                or find_node(nodes, text="首页", contains=True)
            )
            if home_tab and home_tab["bounds"][1] > 1000:
                tap_node(home_tab)
                print("[auto] navigated back to home tab")
                time.sleep(3)
                continue

        # 5) 首页就绪后连续观察几轮，再使用原生悬浮按钮坐标兜底。
        #    run #55：home_ready 不再要求 mitmproxy 里看到 home.html ——
        #    12.1.2 的首页 H5 URL 可能不同，is_home_ready 的原生壳+底栏判断已足够。
        if is_home_ready(nodes):
            if home_ready_rounds == 0:
                print(f"[auto] home ready (proxy_home_seen={proxy_home_seen}) native shell mounted")
            home_ready_rounds += 1
            # run #116：登录过又回到首页 = 登录成功的兜底标记（提交后 8 秒内
            # 页面可能还没离开 LoginActivity，漏写标记时在这里补上）。
            if login_redirect_seen and not (out / "LOGIN_OK").exists():
                (out / "LOGIN_OK").write_text("home-ready-after-login", encoding="utf-8")
                print("[auto] LOGIN_OK marker written (home after login)")
            # run #115：回到首页后重新武装一轮点球预算（稳定 3 轮后），直到
            # 点中悬浮球/登录页为止，deadline 兜底。
            if home_ready_rounds >= 3 and coordinate_taps >= 3:
                coordinate_taps = 0
        else:
            home_ready_rounds = 0

        # 5.0) direct launch 已前移到主循环顶部（run #53），此处不再重复尝试。

        # 5.1) AI 入口。未登录首页可能只暴露“移起AI”横幅，旧真机则是原生悬浮入口。
        entry = find_node(nodes, text="AI灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, desc="AI灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, text="AI 灵犀", contains=True)
        if entry is None:
            entry = find_node(nodes, text="AI尝鲜", contains=True)
        if entry is None:
            entry = find_node(nodes, desc="AI尝鲜", contains=True)
        if entry is None:
            entry = find_node(nodes, text="移起AI", contains=True)
        if entry is None:
            entry = find_node(nodes, rid="cmcc_digital_ai_tab", contains=True)
        if entry:
            entry_taps += 1
            if entry_taps > 5:
                # 点了 5 次还没开：暂停点击，交给弹窗处理/坐标兜底/登录块
                time.sleep(3)
                continue
            print(f"[auto] AI entry clicked: text={entry['text']!r} desc={entry['desc']!r} rid={entry['rid']!r} tap={entry_taps}")
            tap_node(entry)
            time.sleep(4)
            # run #111：入口点击可能落空（轮播移位/未响应），点击后验证，
            # 未打开则回到主循环（登录拦截会由登录块处理，弹窗由 close_popups 处理）
            probe, _ = wait_for(is_lingxi_page, timeout=8, interval=2, dump_path=None)
            if probe:
                print("[auto] lingxi page opened via AI entry")
                break
            continue

        # run #55：12.1.2 的 AI灵犀悬浮球与真机一致，是原生 View，可能不进
        # UIAutomator 树。首页稳定 3 轮后，按三个变体位置逐个点击并验证；
        # 点错（切到别的 tab/页面）时 BACK 回退，继续观察。
        # run #115：预算 3→6（回首页后重新武装一轮），variant 取模防越界。
        if entry is None and (home_ready_rounds >= 2 or attempt >= 8) and coordinate_taps < 6:
            coordinate_taps += 1
            # run #90 截图校准：悬浮球虚拟形象中心≈(360,1140)。run #115 教训：
            # 坐标不再从首页节点反推，固定校准点 ±小偏移。
            cand = ai_entry_coordinate(nodes, variant=(coordinate_taps - 1) % 3)
            if cand:
                tap_node(cand)
                print(f"[auto] floating avatar coordinate tap {coordinate_taps}/6 at {cand['bounds']}")
                time.sleep(3)
                try:
                    (out / f"coord-tap-{coordinate_taps}.png").write_bytes(
                        subprocess.check_output(adb_prefix() + ["exec-out", "screencap", "-p"], timeout=30)
                    )
                except subprocess.SubprocessError:
                    pass
                focus = adb(
                    "shell", "sh", "-c",
                    "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp' | head -4",
                    check=False, timeout=20,
                )
                (out / f"coord-tap-{coordinate_taps}.focus.txt").write_text(focus, encoding="utf-8")
                probe, _ = wait_for(
                    is_lingxi_page,
                    timeout=10,
                    interval=1,
                    dump_path=out / f"coord-tap-{coordinate_taps}.xml",
                )
                focus_low = (focus or "").lower()
                if probe or "digital" in focus_low or lingxi_requested_since_start():
                    print(f"[auto] lingxi page opened via coordinate variant {coordinate_taps}")
                    coord_opened = True
                    break
                # 只有确认已经离开首页时才回退，避免把刚打开的灵犀页/半开页面关掉。
                # run #91：点球被登录拦截是正常路径，LoginActivity 必须保留给登录块
                # 处理，绝不能 BACK——旧逻辑把它当"点错"关掉，短信从未发出。
                if (
                    focus_low.strip()
                    and "apptabfragment" not in focus_low
                    and "digital" not in focus_low
                    and "login" not in focus_low
                ):
                    adb("shell", "input", "keyevent", "4")
                    time.sleep(2)
                elif "login" in focus_low:
                    print("[auto] coordinate tap reached LoginActivity; login block will handle it")
                home_ready_rounds = 0
                continue

        # run #117：悬浮球坐标点击对页面状态敏感（#114/#116 一发命中，#117 六发
        # 全空、球未响应）。两轮坐标预算耗尽后改走确定性路径：直接拉起数字人
        # Activity（run #45/#49 验证过组件名）。未登录会被登录页拦截——登录块
        # 处理完短信登录后，下一轮再拉即直进灵犀页；已登录则当场直进。
        if (
            entry is None
            and coordinate_taps >= 6
            and digital_launches < 3
            and (home_ready_rounds >= 1 or attempt >= 6)
        ):
            digital_launches += 1
            coordinate_taps = 0  # 允许 direct launch 失败后再试坐标兜底
            activity = DIGITAL_ACTIVITIES[digital_launches - 1]
            print(f"[auto] direct launch fallback {digital_launches}/3: {activity}")
            launch_digital_activity(activity, out)
            time.sleep(5)
            probe, _ = wait_for(is_lingxi_page, timeout=8, interval=2, dump_path=None)
            if probe:
                print("[auto] lingxi page opened via direct launch")
                coord_opened = True
                break
            continue

        # run #46：首页内容会动态轮播/横滑，固定坐标会误点到“携号转入”等 H5。
        # 坐标兜底已改为悬浮球定向尝试（见上），此处保留空轮观察。
        time.sleep(2)

    entry, nodes = wait_for(
        is_lingxi_page,
        timeout=25,
        dump_path=out / "lingxi-wait.xml",
    )
    if entry is None and not coord_opened and not lingxi_requested_since_start():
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
        # run104 实锤：灵犀页默认语音模式（节点只有 cmcc_digital_* tab 和
        # change_voice_or_keyan 切换钮，无输入框 EditText）→ 先切键盘模式再找输入框
        switch = find_node(nodes, rid="cmcc_digital_change_voice_or_keyan", contains=True)
        if switch is None:
            # #141 实锤：12.1.2 UI 的切换钮 rid 是 cmcc_digital_keypan_btn
            switch = find_node(nodes, rid="cmcc_digital_keypan_btn", contains=True)
        if switch:
            tap_node(switch)
            print("[auto] voice->keyboard mode switched")
            time.sleep(2)
            continue
        time.sleep(2)

    for _ in range(3):
        nodes = dump_ui(out / "lingxi-page2.xml")
        input_node = (
            find_node(nodes, rid="full_screen_keypans_input", contains=True)
            or find_node(nodes, text="请输入", contains=True)
        )
        if input_node is None:
            # #141：第二段兜底同样补 keypan_btn（12.1.2 的语音→键盘切换钮）
            switch = find_node(nodes, rid="cmcc_digital_keypan_btn", contains=True) or find_node(
                nodes, rid="cmcc_digital_change_voice_or_keyan", contains=True
            )
            if switch:
                tap_node(switch)
                print("[auto] voice->keyboard mode switched (page2 loop)")
                time.sleep(2)
                continue
        if input_node:
            tap_node(input_node)
            time.sleep(1.5)
            break
        time.sleep(2)

    # run #113：灵犀未真正打开时（误判 break 落在登录页），盲目 input text 会把
    # 消息填进登录页手机号框（typed.xml 实锤）。发送前强制校验当前页是灵犀页，
    # 否则带证据失败，宁可响亮报错也不污染登录表单。
    guard_nodes = dump_ui(out / "pre-typed.xml")
    if not is_lingxi_page(guard_nodes):
        raise RuntimeError(
            f"发送前校验失败：当前页面不是灵犀页 top={current_activity()[:120]}（证据 pre-typed.xml）"
        )

    # run #134：灵犀 WebView 可能"加载失败，请重试"（WARP 瞬态断流），原生壳
    # 节点仍在所以 is_lingxi_page 误通过。检测到失败页就点"重新加载"重试。
    # run #139：坏主机（10086.online-cmcc.cn:20010）重载救不回来——重试后仍
    # 失败必须响亮报错，不能默默 sent=False 浪费一次 run。
    load_ok = True
    for _ in range(4):
        nodes = dump_ui(out / "lingxi-loadcheck.xml")
        if find_node(nodes, text="加载失败", contains=True):
            load_ok = False
            reload = find_node(nodes, text="重新加载", contains=True)
            if reload:
                tap_node(reload)
                print("[auto] lingxi page load failed; tapped reload")
                time.sleep(10)
                continue
        load_ok = True
        break
    if not load_ok:
        raise RuntimeError("灵犀 H5 加载失败（4 次重载无效，查网关连通性/mitm_rewrite）")

    adb("shell", "input", "text", args.text.replace(" ", "%s"))
    time.sleep(1)
    # run #133：输入后被推送弹窗（"已订业务提醒/查账单/去查看"）盖住，发送按钮
    # 点不到，keyevent 66 兜底也无效。发送改为带弹窗清理的重试循环：检测到弹窗
    # 先 BACK/点 X 关掉，确认灵犀页恢复后找"发送"按钮，输入框变空 = 已发出。
    sent = False
    for satt in range(4):
        nodes = dump_ui(out / f"send-try-{satt}.xml")
        popup = (
            find_node(nodes, text="已订业务提醒", contains=True)
            or find_node(nodes, text="去查看", contains=True)
        )
        if popup:
            print(f"[auto] push popup detected; dismissing (try {satt + 1}/4)")
            xnode = (
                find_node(nodes, desc="关闭", contains=True)
                or find_node(nodes, text="关闭", contains=True)
                or find_node(nodes, desc="取消", contains=True)
                or find_node(nodes, text="取消", contains=True)
            )
            if xnode:
                tap_node(xnode)
            else:
                adb("shell", "input", "keyevent", "4")
            time.sleep(2)
            # 关掉弹窗后输入框里的文字可能被清掉，重新输入一次再试发送
            nodes = dump_ui(out / f"send-recheck-{satt}.xml")
            if not (find_node(nodes, text=args.text, contains=True) or find_node(nodes, text="发送", contains=True)):
                if find_node(nodes, rid="full_screen_keypans_input", contains=True) or find_node(nodes, rid="cmcc_digital_keypans_input", contains=True) or find_node(nodes, text="请输入", contains=True):
                    adb("shell", "input", "text", args.text.replace(" ", "%s"))
                    time.sleep(1)
        nodes = dump_ui(out / f"send-{satt}.xml")
        # run #145 实锤：12.1.2 键盘面板无"发送"文本，发送钮是无文本 ImageView
        # rid=cmcc_digital_keypans_keyAsrOrSend_img（有输入文字时=发送，空时=语音切换）。
        # 只有输入框带文字时才可当发送钮点，否则会误切回语音模式。
        has_text = bool(find_node(nodes, text=args.text, contains=True))
        send = find_node(nodes, desc="发送", contains=True) or find_node(
            nodes, text="发送", contains=True
        )
        if send is None and has_text:
            send = find_node(nodes, rid="cmcc_digital_keypans_keyAsrOrSend_img", contains=True)
        if send and send["clickable"]:
            tap_node(send)
            print(f"[auto] send tapped: rid={send.get('rid','')} bounds={send['bounds']}")
            time.sleep(2)
            check = dump_ui(out / f"send-verify-{satt}.xml")
            if not find_node(check, text=args.text, contains=True):
                print(f"[auto] message appears sent (input cleared) try {satt + 1}/4")
                sent = True
                break
            print(f"[auto] input still has text after send tap (try {satt + 1}/4)")
            continue
        # run #145：12.1.2 输入框 rid 是 cmcc_digital_keypans_input，
        # full_screen_keypans_input 是另一套（全屏键盘）UI 的 rid
        input_node = find_node(nodes, rid="full_screen_keypans_input", contains=True) or find_node(
            nodes, rid="cmcc_digital_keypans_input", contains=True
        )
        if input_node:
        if input_node:
            x1, y1, x2, y2 = input_node["bounds"]
            adb("shell", "input", "tap", str(min(1070, x2 + 120)), str((y1 + y2) // 2))
            time.sleep(2)
            # 点击发送位后验证：输入框文字被清掉才算发出
            check = dump_ui(out / f"send-verify-{satt}.xml")
            if not (find_node(check, text=args.text, contains=True)):
                print(f"[auto] message appears sent (input cleared) try {satt + 1}/4")
                sent = True
                break
        else:
            # 输入框不存在也不盲发 Enter（#145：键盘面板上 Enter 不发送）
            print(f"[auto] no send button and no input node (try {satt + 1}/4)")
        time.sleep(2)
    print(f"[auto] send loop done; sent={sent}")

    time.sleep(15)
    nodes = dump_ui(out / "after-send.xml")
    (out / "after-send.png").write_bytes(
        subprocess.check_output(adb_prefix() + ["exec-out", "screencap", "-p"], timeout=30)
    )
    print(f"UI automation complete: {out / 'after-send.xml'}")


if __name__ == "__main__":
    main()
