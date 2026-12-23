"""Operator-facing transport failures. Never include a URL, body, file path or SDK message."""

import socket
import ssl

import httpx


def http_problem(status: int) -> str:
    label = {
        400: "请求格式错误，请检查接口版本",
        401: "认证失败，请核对接入凭据",
        403: "访问被拒绝，请检查权限和来源限制",
        404: "接口或目标不存在，请核对地址和标识",
        405: "接口不接受此请求方式",
        408: "服务端等待请求超时",
        409: "请求与服务端当前状态冲突",
        413: "请求内容过大",
        422: "请求参数未通过校验",
        429: "请求被限流，请稍后重试",
        502: "网关没有收到有效的上游响应",
        503: "服务暂不可用",
        504: "网关等待上游响应超时",
    }.get(status)
    if not label:
        if 300 <= status < 400:
            label = "服务返回重定向，请核对接口地址"
        elif 500 <= status < 600:
            label = "服务端处理失败"
        else:
            label = "接口返回了非预期状态"
    return f"{label}（HTTP {status}）"


def transport_problem(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return http_problem(exc.response.status_code)
    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return "服务地址无效或协议不受支持"
    if isinstance(exc, httpx.ConnectTimeout):
        return "建立连接超时"
    if isinstance(exc, httpx.ReadTimeout):
        return "等待服务响应超时"
    if isinstance(exc, httpx.WriteTimeout):
        return "发送请求超时"
    if isinstance(exc, httpx.PoolTimeout):
        return "等待可用连接超时"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "请求超时"
    if isinstance(exc, (httpx.ProtocolError, httpx.DecodingError)):
        return "通信协议或响应编码异常"
    # httpx may wrap the original socket or TLS failure.
    cause: BaseException | None = exc
    for _ in range(5):
        if isinstance(cause, socket.gaierror):
            return "主机名解析失败，请核对地址和 DNS"
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "服务证书验证失败"
        if isinstance(cause, ConnectionRefusedError):
            return "连接被拒绝，请检查服务和端口"
        if isinstance(cause, (ConnectionResetError, BrokenPipeError)):
            return "对端中断了连接"
        if cause is None:
            break
        cause = cause.__cause__ or cause.__context__
    if isinstance(exc, (httpx.ConnectError, ConnectionError)):
        return "无法建立连接，请检查服务地址和网络"
    if isinstance(exc, httpx.HTTPError):
        return "网络请求中断"
    if isinstance(exc, PermissionError):
        return "本机访问被拒绝，请检查权限"
    if isinstance(exc, FileNotFoundError):
        return "找不到本机文件或目录"
    if isinstance(exc, OSError):
        return f"系统操作失败（错误码 {exc.errno}）" if exc.errno else "系统操作失败"
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return "响应或配置格式异常，请核对版本"
    return f"未识别的错误（{type(exc).__name__}）"
