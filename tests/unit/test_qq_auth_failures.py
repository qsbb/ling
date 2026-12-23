"""Both QQ adapters must preserve the token-stage cause without leaking the response."""

import httpx
import pytest
from connectors.qq.connector import QQConfig, QQConnector
from connectors.qqbot.connector import QQBotConnector
from connectors.qqbot.settings import QQBotConfig

from ling.application.action_tests.run import failure_reason
from ling.ports.channel import ChannelError, ChannelErrorKind


def _adapter(name, client):
    if name == "qq":
        return QQConnector(QQConfig("demo", "private-example"), http=client)
    return QQBotConnector(QQBotConfig(app_id="demo", client_secret="private-example"), http=client)


@pytest.mark.parametrize("name", ["qq", "qqbot"])
@pytest.mark.parametrize(
    ("reply", "kind", "hint", "retriable"),
    [
        (httpx.Response(401), ChannelErrorKind.unauthorized, "认证失败", False),
        (httpx.Response(403), ChannelErrorKind.unauthorized, "访问被拒绝", False),
        (httpx.Response(404), ChannelErrorKind.rejected, "不存在", False),
        (httpx.Response(429), ChannelErrorKind.rate_limited, "限流", True),
        (httpx.Response(503), ChannelErrorKind.unreachable, "服务暂不可用", True),
        (httpx.ReadTimeout("private-example"), ChannelErrorKind.unreachable, "请求超时", True),
        (httpx.ConnectError("private-example"), ChannelErrorKind.unreachable, "未能连通", True),
        (httpx.Response(200, text="private-example"), ChannelErrorKind.rejected, "有效 JSON", False),
        (httpx.Response(200, json=[]), ChannelErrorKind.rejected, "JSON 对象", False),
        (httpx.Response(200, json={"access_token": ["private-example"]}),
         ChannelErrorKind.rejected, "缺少有效", False),
        (httpx.Response(200, json={"access_token": "private-example", "expires_in": {}}),
         ChannelErrorKind.rejected, "有效期", False),
        (httpx.Response(200, json={"code": 4, "message": "private-example"}),
         ChannelErrorKind.rejected, "业务错误", False),
    ],
)
async def test_qq_token_errors_are_not_all_unauthorized(name, reply, kind, hint, retriable):
    requests = 0

    def server(request):
        nonlocal requests
        requests += 1
        assert request.url.path.endswith("/getAppAccessToken")
        if requests > 1:
            return httpx.Response(200, json={"access_token": "demo-token", "expires_in": "7200"})
        if isinstance(reply, Exception):
            raise reply
        return reply

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
        adapter = _adapter(name, client)
        with pytest.raises(ChannelError) as captured:
            await adapter.access_token()
        error = captured.value
        assert error.kind is kind
        assert error.retriable is retriable
        public = failure_reason(error, stage="鉴权")
        assert hint in public and hint in error.message
        assert "private-example" not in public + error.message
        if isinstance(reply, httpx.Response) and reply.status_code != 200:
            assert f"HTTP {reply.status_code}" in public
        assert await adapter.access_token() == "demo-token"
        assert await adapter.access_token() == "demo-token"
        assert requests == 2
