"""Find every POST route the server dispatches, from the source (B1379).

test_answer_gate uses it: each route must be in answer_gate.POST_ROUTES, so a new route cannot skip the
Mak-only or agent-allowed decision. It reads Handler.do_POST and the post functions of the modules it calls.
"""
import ast
import importlib
import inspect
import textwrap

_NAMES = ('name', 'action', 'sub', 'route')
_FUNCTIONS = ('handles', 'post', 'serve', 'serve_post', 'dispatch')


def _source_tree(function):
    return ast.parse(textwrap.dedent(inspect.getsource(function)))


def _value(node, namespace):
    try:
        return eval(compile(ast.Expression(node), '<route>', 'eval'), namespace)
    except Exception:  # noqa: BLE001 - a comparator that is not a constant route
        return None


def _strings(value):
    if isinstance(value, str):
        return {value}
    if isinstance(value, (tuple, list, set, frozenset)):
        return {item for item in value if isinstance(item, str)}
    return set()


def _is_path(node):
    """self.path, handler.path, path, path_ or path.split('?', 1)[0] / path.partition('?')[0]."""
    if isinstance(node, ast.Subscript):
        node = node.value
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            node = node.func.value
    if isinstance(node, ast.Attribute):
        return node.attr == 'path'
    return isinstance(node, ast.Name) and node.id in ('path', 'path_')


def _compared(tree, namespace):
    """(paths, names): the strings that tree compares with a request path, and with a route name variable."""
    paths, names = set(), set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        for operator, comparator in zip(node.ops, node.comparators):
            if not isinstance(operator, (ast.Eq, ast.In, ast.NotEq, ast.NotIn)):
                continue
            found = _strings(_value(comparator, namespace))
            if _is_path(node.left) or _names_route(node.left):  # PREFIX + name in WRITES compares whole paths
                paths |= {value for value in found if value.startswith('/')}
            if isinstance(node.left, ast.Name) and node.left.id in _NAMES:
                names |= found
    return paths, names


def _names_route(node):
    return any(isinstance(child, ast.Name) and child.id in _NAMES for child in ast.walk(node))


def _prefixed(tree, namespace):
    """The strings a route name variable is matched against with name.startswith(): a route with an id after it."""
    found = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'startswith'
                and isinstance(node.func.value, ast.Name) and node.func.value.id in _NAMES and node.args):
            found |= {value for value in _strings(_value(node.args[0], namespace)) if value.endswith('/')}
    return found


def _module_calls(tree):
    """Modules that the tree asks handles(self.path) or whose PREFIX it matches with self.path.startswith()."""
    handled = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr == 'handles' and isinstance(node.func.value, ast.Name) and node.args \
                and _is_path(node.args[0]):
            handled.add(node.func.value.id)
        elif (node.func.attr == 'startswith' and _is_path(node.func.value) and node.args
              and isinstance(node.args[0], ast.Attribute) and isinstance(node.args[0].value, ast.Name)):
            handled.add(node.args[0].value.id)
    return handled


def _handles(module):
    handles = getattr(module, 'handles', None)
    if handles is not None:
        return handles
    return lambda path: path.startswith(module.PREFIX)


def _posts(module):
    return any(callable(getattr(module, name, None)) for name in _FUNCTIONS[1:])


def module_routes(module, *, prefixed=False):
    """The POST paths that module.handles() accepts and its post functions name. prefixed=True: instead the path
    prefixes it matches with name.startswith(), such as share/uploads/ for share/uploads/ID."""
    namespace = vars(module)
    paths, names = set(), set()
    for function_name in _FUNCTIONS:
        function = getattr(module, function_name, None)
        if callable(function):
            tree = _source_tree(function)
            found_paths, found_names = _compared(tree, namespace)
            paths |= found_paths
            names |= _prefixed(tree, namespace) if prefixed else found_names
    prefixes = {getattr(module, attribute) for attribute in ('PREFIX', 'PATH')
                if isinstance(getattr(module, attribute, None), str)}
    for prefix in prefixes:
        base = prefix if prefix.endswith('/') else prefix + '/'
        paths |= {base + name for name in names if name and not name.startswith('/')}
    handles = _handles(module)
    return {path for path in paths if handles(path)}


def _modules(server):
    namespace = vars(server)
    tree = _source_tree(server.Handler._post_without_share)
    found = [namespace[name] for name in sorted(_module_calls(tree)) if name in namespace and _posts(namespace[name])]
    # The outer do_POST passes share links to share_api before the routes above.
    return tree, found + [importlib.import_module('share_api')]


def server_routes(server=None):
    """Every POST path of server.Handler: its own comparisons plus the routes of each module it dispatches to."""
    server = server or importlib.import_module('server')
    tree, modules = _modules(server)
    paths, _ = _compared(tree, vars(server))
    for module in modules:
        paths |= module_routes(module)
    return paths


def server_prefixes(server=None):
    """The POST path prefixes that a dispatched module completes with an id, such as /mobile/api/share/uploads/.
    A prefix that only groups exact routes (browser/signed/ for browser/signed/allow) is not one."""
    server = server or importlib.import_module('server')
    exact = server_routes(server)
    return {prefix for module in _modules(server)[1] for prefix in module_routes(module, prefixed=True)
            if not any(path.startswith(prefix) for path in exact)}
