"""分析动作的语法结构。服务端不执行脚本，也不推测用户意图。"""

from html.parser import HTMLParser

from tree_sitter import Language, Node, Parser
from tree_sitter_javascript import language

_JS = Language(language())
_FUNCTIONS = {"arrow_function", "function_expression", "generator_function"}


class HostOnly(ValueError):
    """请求宿主管理的能力，不把权限交给生成页面。"""


def _nodes(root):
    pending = [root]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        yield node


def _check_host(root):
    for node in _nodes(root):
        if node.type == "identifier" and node.text == b"Notification":
            raise HostOnly("通知由宿主管理。请用 host 打开设置或测试通知，未来提醒用 schedule。")
        if node.type not in ("member_expression", "subscript_expression"):
            continue
        key = node.child_by_field_name("property") or node.child_by_field_name("index")
        if key and key.text.strip(b"`'\"") in (b"Notification", b"showNotification", b"pushManager"):
            raise HostOnly("请通过宿主处理系统通知。")


class _PageScripts(HTMLParser):
    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name.startswith("on") and value:
                _check_host(Parser(_JS).parse(value.encode()).root_node)

    def handle_data(self, data):
        if self.lasttag == "script" and self.cdata_elem == "script":
            _check_host(Parser(_JS).parse(data.encode()).root_node)


def check_markup(html: str) -> None:
    parser = _PageScripts()
    parser.feed(html)
    parser.close()


def restricted_definitions(changes: list[dict]) -> list[int]:
    restricted = []
    for index, op in enumerate(changes):
        if op.get("op") == "define" and op.get("code"):
            try:
                _check_host(Parser(_JS).parse(op["code"].encode()).root_node)
            except HostOnly:
                restricted.append(index)
    return restricted


def _inert(node: Node) -> bool:
    if node.type in {"comment", "empty_statement", "function_declaration", "generator_function_declaration"}:
        return True
    if node.type in {"lexical_declaration", "variable_declaration"}:
        return all(_inert(v) for v in node.named_children)
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        return value is None or _inert(value)
    if node.type in {"expression_statement", "parenthesized_expression", "statement_block", "return_statement"}:
        return all(_inert(v) for v in node.named_children)
    return node.type in _FUNCTIONS or node.type in {"string", "number", "true", "false", "null"}


def _parse(code: str) -> Node:
    source = ("async function run(args,fx,scene){\n" + code + "\n}").encode()
    root = Parser(_JS).parse(source).root_node
    if root.has_error or root.named_child_count != 1:
        raise ValueError("define.code 语法错误，只写函数体。")
    body = root.named_children[0].child_by_field_name("body")
    if body is None:
        raise ValueError("缺少动作体。")
    return body


def inactive_definitions(changes: list[dict]) -> list[int]:
    """仅标注旧存档中未调用的外层函数，保留原始操作、顺序和调用位置。"""
    inactive = []
    for index, op in enumerate(changes):
        if op.get("op") != "define" or op.get("uses") is not None or not op.get("code"):
            continue
        try:
            body = _parse(op["code"])
            if _inert(body) and any(n.type == "expression_statement" for n in body.named_children):
                inactive.append(index)
        except (RecursionError, ValueError):
            # 无法判断的旧脚本继续由原有沙箱恢复流程处理。
            continue
    return inactive


def body_calls(code: str, *, component: bool = False) -> set[str]:
    """与浏览器按同样的参数包装。允许本地函数及立即调用，拒绝仅声明而不执行的实现。"""
    body = _parse(code)
    _check_host(body)
    if _inert(body):
        raise ValueError("动作没有可执行语句。define.code 只写函数体，去掉外层函数并执行实际修改。")

    calls = set()
    for node in _nodes(body):
        if node.type not in {"member_expression", "subscript_expression"}:
            continue
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property") or node.child_by_field_name("index")
        if obj.text not in (b"scene", b"window.scene", b"globalThis.scene") or prop.text.strip(b"'\"") != b"invoke":
            continue
        if component and obj.text != b"scene":
            raise ValueError("独立绑定只用函数参数 scene.invoke，不能从全局调用其他应用。")
        parent = node.parent
        args = parent.child_by_field_name("arguments")
        if parent.type != "call_expression" or not args or not args.named_children:
            raise ValueError("请直接用 scene.invoke 和已发布的操作名，不要转交调用函数。")
        name = args.named_children[0]
        if name.type != "string":
            raise ValueError("scene.invoke 的操作名必须是固定字符串。")
        calls.add(name.text[1:-1].decode())
    return calls


def inspect_body(code: str, uses: list[str]) -> None:
    calls = body_calls(code)
    if calls != set(uses):
        raise ValueError("脚本调用与 uses 不一致。修正时不能增加数据访问，请移除未声明调用，沿用原组件。")


def panel_targets(code: str):
    """只有明确使用运行时面板协议且两个目标都是字面量才自动生成交互检查。"""
    for node in _nodes(_parse(code)):
        if node.type != "call_expression" or node.child_by_field_name("function").text != b"scene.panel":
            continue
        args = node.child_by_field_name("arguments").named_children
        if len(args) >= 2 and all(n.type == "string" and b"\\" not in n.text for n in args[:2]):
            yield tuple(n.text[1:-1].decode() for n in args[:2])
