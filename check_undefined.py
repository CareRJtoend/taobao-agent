"""
自检脚本：找出「调用了但没定义」的函数名。

为什么要写这个：
main.py 连续丢了 validate_snapshot 和 format_snapshot 两个函数，
都是靠运行时撞上去才发现的。这类问题静态一扫就能全找出来，
不该留给明天演示现场去触发。

原理：把「所有函数调用名」减去「所有定义过的名字（函数/类/模块级变量/
import/参数）」再减去 Python 内置名，剩下的就是未定义。
局限：只能查裸调用（foo()），main.foo() 这种带模块前缀的不查，
因为那是别的模块的责任，由各自的 import 保证。
"""
import ast
import builtins

FILES = ["main.py", "web_app.py", "storage.py", "guard.py",
         "scheduler.py", "inject_demo.py", "fetcher.py", "eval_vision.py"]


def scan(path):
    with open(path, encoding="utf-8") as fp:
        tree = ast.parse(fp.read(), filename=path)

    defined = set()
    for node in ast.walk(tree):
        # 函数和类必须分开处理：ClassDef 没有 args 属性，
        # 合在一个分支里会让扫描本身先崩掉
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defined.add(node.name)
            defined.update(a.arg for a in node.args.args)
            if node.args.kwarg:
                defined.add(node.args.kwarg.arg)
            if node.args.vararg:
                defined.add(node.args.vararg.arg)
        elif isinstance(node, ast.ClassDef):
            defined.add(node.name)
        elif isinstance(node, ast.arg):
            defined.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                defined.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defined.add(target.id)
        elif isinstance(node, ast.For):
            if isinstance(node.target, ast.Name):
                defined.add(node.target.id)
        elif isinstance(node, (ast.comprehension,)):
            if isinstance(node.target, ast.Name):
                defined.add(node.target.id)
        elif isinstance(node, ast.NamedExpr):
            if isinstance(node.target, ast.Name):
                defined.add(node.target.id)

    called = {
        node.func.id for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }

    return sorted(called - defined - set(dir(builtins)))


bad = 0
for name in FILES:
    try:
        missing = scan(name)
    except FileNotFoundError:
        print(f"[跳过] {name} 不存在")
        continue
    except SyntaxError as err:
        print(f"[语法错误] {name}: 行 {err.lineno} {err.msg}")
        bad += 1
        continue
    if missing:
        bad += 1
        print(f"[未定义] {name}: {', '.join(missing)}")
    else:
        print(f"[OK] {name}")

print("\n结论：", "全部干净" if not bad else f"{bad} 个文件有问题，必须补齐后再演示")