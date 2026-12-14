"""局域网 API 按设备、同机控制台和服务划分访问范围。"""

from ipaddress import ip_address
from secrets import compare_digest
from urllib.parse import urlsplit


DEVICE_POST_PATHS = frozenset({
    "/api/radar/event", "/api/qring/ingest", "/api/qring/gesture", "/api/qring/history_sync",
})
SERVICE_POST_PATHS = frozenset({
    "/api/utterances/ingest", "/api/chat/event", "/api/ddsd/event", "/api/sos/cancel",
    "/api/safety/estop", "/api/home/device", "/api/memory/edge", "/voiceprint/identify",
    "/api/voice/settings", "/api/reminders", "/api/reminders/ack", "/api/reminders/delete",
    "/api/proactive/trigger",
})
SERVICE_GET_PATHS = frozenset({
    "/api/context", "/api/vitals/latest", "/api/kb/search", "/voiceprint/health",
    "/api/reminders", "/api/proactive/state",
})
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def allows_edge_request(
    *, peer: str, host: str, origin: str, fetch_site: str, method: str, path: str,
    authorization: str, admin_token: str, device_token: str, service_token: str,
) -> bool:
    def matches(token: str) -> bool:
        return bool(token) and compare_digest(authorization.encode(), ("Bearer " + token).encode())

    if matches(admin_token):
        return True
    if method == "POST" and path in DEVICE_POST_PATHS and matches(device_token):
        return True
    if ((method == "POST" and path in SERVICE_POST_PATHS) or
        (method == "GET" and path in SERVICE_GET_PATHS)) and matches(service_token):
        return True
    try:
        local = ip_address(peer).is_loopback and urlsplit("//" + host).hostname in LOCAL_HOSTS
        same_origin = not origin or urlsplit(origin).netloc.lower() == host.lower()
    except ValueError:
        return False
    return local and same_origin and fetch_site not in ("cross-site", "same-site")
