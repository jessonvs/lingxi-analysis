# run #139：灵犀 H5 的网关 10086.online-cmcc.cn:20010 在 WARP 链路上完全不可达
# （flows 全 None → "加载失败，请重试"）。同路径 API 在 wx.10086.cn:443 正常：
# #104 实锤 wx.10086.cn/gfms/front/hn/auth!getAuthCode 200；#139 实锤该主机
# sdkAuth/audiovideo-sdk 全 200。本插件把坏主机的请求改发好主机（Host 头同步
# 改写，上游 vhost 路由才会命中）。
import mitmproxy.http


def request(flow: mitmproxy.http.HTTPFlow) -> None:
    if flow.request.host == "10086.online-cmcc.cn" and flow.request.port == 20010:
        flow.request.host = "wx.10086.cn"
        flow.request.port = 443
        flow.request.host_header = "wx.10086.cn"
