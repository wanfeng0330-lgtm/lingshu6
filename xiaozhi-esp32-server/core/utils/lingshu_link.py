"""只向配置的灵枢中枢发送服务凭据。"""

import os
from urllib.parse import urlsplit


def hub_headers(url: str) -> dict[str, str]:
    token = os.getenv("LINGSHU_SERVICE_TOKEN", "")
    target = urlsplit(url)
    hub = urlsplit(os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002"))
    if token and (target.scheme, target.netloc) == (hub.scheme, hub.netloc):
        return {"Authorization": f"Bearer {token}"}
    return {}
