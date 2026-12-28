# 内置查询的登记与检查

内置查询用稳定 ID 记录权限与结果。普通查询候选和模型协议名都来自 [BUILTIN_QUERY_IDS](../src/ling/ports/tool_ids.py)。例如，模型请求中的 `clock_now` 对应 `clock.now`，已有的 `memory_source` 保持原名。只有已声明的内置查询会按此规则翻译。手动撤回仍走单独的确认和执行流程。

## 只读查看一次装配

```python
from ling.capabilities.tools import build_default_registry

registry = build_default_registry()
for item in registry.query_assembly():
    if item.registered:
        print(item.tool_id, item.wire_name, item.version, item.model_callable)
```

未提供受众、记忆回调、视频窗口和搜索来源时，只打印 `clock.now clock_now 1.0.0 True`。查看返回的只读快照不会执行处理器，不包含材料、凭据或处理器句柄。快照中的 `default` 表示由默认工厂装配，`turn` 表示在本轮具备条件时另行装配。搜索要求本轮的来源和授权。

`registered` 表示这份注册表中存在声明和处理器，`model_callable` 表示该声明允许成为模型候选。最终菜单还要核对模型能力、工具开关、窗口可见范围和本轮许可。使用显式空集合会关闭普通候选。只有特定动作获准的场景仍分别检查该动作。

## 增加一项内置查询

先按[工具注入的分层规范](TOOL-DISCOVERY.md#工具注入的分层规范)判断入口。聊天会优先保留本轮已获准的内置查询。只在特定平台、对象或业务场景下使用的工具，通常放在该来源的可选定义中，按需展示。

1. 在 [工具 ID](../src/ling/ports/tool_ids.py) 中声明稳定 ID，加入普通候选。内部 ID 必须唯一，点号换成下划线后也不能与另一项重名。
2. 在 [默认工厂](../src/ling/capabilities/tools.py) 中明确本轮需要的受众和材料条件，登记同一 ID 的工厂。工厂返回 `ToolSpec` 和异步处理器。核对真实参数、是否只读、是否需要确认、能否重复调用和结果的可信范围。需要外部访问或写入时应走对应的独立授权路径。
3. 在模型请求中核对工具名与参数，用受控输入核对处理器收到的实际内容和返回值。切换到无权限的窗口，或让模型在工具已隐藏时仍提出同名请求，核实处理器没有执行。提案期间急停又恢复，也不能执行旧请求。

可参考[装配检查](../tests/unit/test_builtin_query_assembly.py)和[聊天入口示例](../tests/integration/test_builtin_queries.py)。如需通过远程服务提供能力，请另阅 [MCP 接入](MCP.md)和[外部插件协议](EXTERNAL-PLUGINS.md)。
