"""Mark quoted material consistently across model context builders."""

from datetime import datetime
from html import escape

UNTRUSTED_WRAPPER = '<external_data kind="{kind}" untrusted="true">\n{body}\n</external_data>'


def history_stamp(local: datetime) -> str:
    weekday = "一二三四五六日"[local.weekday()]
    return f"{local:%Y-%m-%d} 周{weekday} {local:%H:%M}"


def wrap_external_data(text: str, *, kind: str) -> str:
    return UNTRUSTED_WRAPPER.format(kind=kind, body=escape(text, quote=False))
