import base64
import json
import sys
from pathlib import Path

from mitmproxy import http
from mitmproxy.io import FlowReader


def text_or_base64(content):
    if content is None:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(content).decode("ascii")}


def export_flow(flow):
    if not isinstance(flow, http.HTTPFlow):
        return None
    request = flow.request
    response = flow.response
    return {
        "method": request.method,
        "url": request.pretty_url,
        "host": request.host,
        "path": request.path,
        "request_headers": dict(request.headers),
        "request_content": text_or_base64(request.content),
        "status_code": response.status_code if response else None,
        "response_headers": dict(response.headers) if response else None,
        "response_content": text_or_base64(response.content) if response else None,
        "duration": round(flow.response.timestamp_end - flow.request.timestamp_start, 6)
        if response and response.timestamp_end and request.timestamp_start else None,
    }


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: export_flows.py <flows.mitm> <output.json>")
    source = Path(sys.argv[1])
    target = Path(sys.argv[2])
    target.parent.mkdir(parents=True, exist_ok=True)
    flows = []
    with source.open("rb") as f:
        reader = FlowReader(f)
        for flow in reader.stream():
            item = export_flow(flow)
            if item:
                flows.append(item)
    target.write_text(json.dumps(flows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"exported {len(flows)} flows to {target}")


if __name__ == "__main__":
    main()
