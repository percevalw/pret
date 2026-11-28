"""
This module provides marshaling to convert Python objects (and functions, and classes)
into a format that can be serialized and later reconstructed in a JavaScript
environment.
"""

import ast
import collections
import functools
import inspect
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
import uuid
from asyncio import Future
from io import BytesIO
from pathlib import Path
from types import FunctionType
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from weakref import WeakKeyDictionary

import astunparse
from pygetsource import getsource

try:
    import cbor2._encoder as cbor2_encoder
except ImportError:
    # Python 3.7 and earlier do not have cbor2._encoder
    import cbor2.encoder as cbor2_encoder

ModuleType = type(sys)
BuiltinFunctionType = type(time.time)
marshal_overrides = WeakKeyDictionary()
coverage_js_origins = WeakKeyDictionary()
_current_marshaller: Optional["PretMarshaler"] = None
# The test runner sets this directory to map generated browser code back to Python and JS sources
COVERAGE = bool(os.environ.get("PRET_COVERAGE_DIR"))


def marshal_as(
    base_version: Any = None,
    marshaled_version: Any = None,
    js: str = None,
    globals: Union[dict, Callable[[], Dict]] = {},
):
    if js is not None and COVERAGE:
        from .testing.sources import js_origin

        caller = inspect.currentframe().f_back
        origin = js_origin(js, caller.f_code.co_filename, caller.f_lineno)
        del caller
    else:
        origin = None

    @functools.wraps(marshal_as)
    def wrap(fn):
        assert fn is not None
        if marshaled_version is not None:
            assert not isinstance(marshaled_version, str)
            marshalable = ("py", marshaled_version)
        else:
            assert js is not None
            if callable(globals):
                scoped_vars = globals()
            else:
                scoped_vars = globals
            marshalable = ("js", js, scoped_vars)
        marshal_overrides[fn] = marshalable
        if origin is not None:
            coverage_js_origins[fn] = origin
        return fn

    if base_version is None:
        return wrap
    if marshaled_version is None and js is None:
        marshaled_version = base_version
        return wrap

    return wrap(base_version)


class GlobalRef:
    def __init__(self, module, name):
        self.module = module
        self.name = name
        self.__module__ = module.__name__

    def __reduce__(self):
        global _current_marshaller
        _current_marshaller.accessed_global_refs.add(self)
        package_name = getattr(self.module, "_js_package_name", None)
        if package_name is not None:
            return resolve_stub_component, (
                package_name,
                self.module._js_global_name,
                self.name,
            )
        # Returning a string tells pickle to reference the function by name
        return self.__module__ + "." + self.name

    def __hash__(self):
        return hash(self.__module__ + "." + self.name)

    def __repr__(self):
        return f"GlobalRef({self.__module__}.{self.name})"

    def __str__(self):
        return f"{self.__module__}.{self.name}"


js = ModuleType("js", None)
marshal_as(js, js="return window.pret_modules.js")


@marshal_as(
    js="""
return function resolve_stub_component(package_name, global_name, component_name) {
    var componentModule = window.pret_modules.components?.get(package_name);
    if (!componentModule && window[global_name]) {
        componentModule = window[global_name];
        window.pret_modules.components.set(package_name, componentModule);
    }
    if (!componentModule) {
        var registered = Array.from(
            window.pret_modules.components?.keys?.() || []
        ).join(', ');
        throw new Error(
            'PRET component package ' + package_name
            + ' is not registered, available packages: ' + registered
        );
    }
    var component = componentModule;
    for (var part of component_name.split('.')) {
        component = component?.[part];
    }
    if (component === undefined) {
        throw new Error(
            'PRET component ' + package_name + '.' + component_name
            + ' is not registered'
        );
    }
    return component;
};
"""
)
def resolve_stub_component(package_name, global_name, component_name):
    """
    Find the registered React component when the browser loads a serialized Python component
    """
    raise RuntimeError(f"Frontend component {package_name}.{component_name} is unavailable in Python")


def make_stub_js_module(
    global_name,
    py_package_name,
    js_package_name,
    package_version,
    stub_qualified_name,
):
    # Makes a dummy module with __name__ set to the module name
    # so that it can be pickled and unpickled
    full_global_name = "js." + global_name

    def make_stub_js_function(name):
        # Makes a dummy function with __module__ set to the module name
        # so that it can be pickled and unpickled
        ref = GlobalRef(module, name)
        setattr(module, name, ref)
        return ref

    module = ModuleType(full_global_name, f"Fake server side js module for {global_name}")
    module.__file__ = f"<{full_global_name}>"
    module.__getattr__ = make_stub_js_function
    module._js_package_name = js_package_name
    module._js_global_name = global_name
    module._package_name = py_package_name
    module._package_version = package_version
    module._stub_qualified_name = stub_qualified_name
    sys.modules[module.__name__] = module
    marshal_as(
        module,
        js=(
            f"var componentModule = pret_modules.components?.get('{js_package_name}');\n"
            f"if (!componentModule) throw new Error("
            f"'PRET component package {js_package_name} is not registered');\n"
            "return componentModule;"
        ),
    )
    setattr(js, global_name, module)
    return module


marshal_as(
    Future,
    js="""
import {Exception} from './org.transcrypt.__runtime__.js';

var CancelledError = _class_ ('CancelledError', [Exception], {
    __module__: __name__,
    get __init__() {return __get__(this, function(self, message) {
        Error.call(self, message || 'Future was cancelled');
        self.name = 'CancelledError';
        self.message = message || 'Future was cancelled';
    });}
});

var Future = _class_ ('Future', [object], {
    __module__: __name__,
    // States
    PENDING: 0,
    FINISHED: 1,
    CANCELLED: 2,

    get __init__() {return __get__(this, function(self) {
        self._state = self.PENDING;
        self._result = undefined;
        self._exception = undefined;
        self._promise = new Promise(function(resolve, reject) {
            self._resolve = resolve;
            self._reject = reject;
        });
    });},

    // helpers for awaiting
    get then() {return __get__(this, function(self, onFulfilled, onRejected) {
        return self._promise.then(onFulfilled, onRejected);
    });},
    get catch() {return __get__(this, function(self, onRejected) {
        return self._promise.catch(onRejected);
    });},
    get finally() {return __get__(this, function(self, onFinally) {
        return self._promise.finally(onFinally);
    });},

    // properties
    get done() {return __get__(this, function(self) {
        return self._state !== self.PENDING;
    });},
    get cancelled() {return __get__(this, function(self) {
        return self._state === self.CANCELLED;
    });},
    get result() {return __get__(this, function(self) {
        if (!self.done()) throw new Error('Future not done yet');
        if (self.cancelled()) throw new Error('Future was cancelled');
        if (self._exception !== undefined) throw self._exception;
        return self._result;
    });},
    get exception() {return __get__(this, function(self) {
        return self.done() ? self._exception : undefined;
    });},

    // mutators
    get set_result() {return __get__(this, function(self, value) {
        if (self.done()) return false;
        self._state = self.FINISHED;
        self._result = value;
        self._resolve(value);
        return true;
    });},
    get set_exception() {return __get__(this, function(self, err) {
        if (self.done()) return false;
        self._state = self.FINISHED;
        // A Python exception gives its message, String would give its repr, eg Exception(...)
        self._exception = err instanceof Error ? err : new Error(err && err.__str__ ? err.__str__() : String(err));
        self._reject(self._exception);
        return true;
    });},
    get cancel() {return __get__(this, function(self, msg) {
        if (self.done()) return false;
        self._state = self.CANCELLED;
        self._exception = CancelledError(msg || 'Future was cancelled');
        self._reject(self._exception);
        return true;
    });}
});

Future.CancelledError = CancelledError;

return Future;
""",
)


PRE_TRANSPILED_MODULES = {
    "builtins": "org.transcrypt.__runtime__",
    "cmath": "cmath",
    "copy": "copy",
    "dataclasses": "dataclasses",
    "datetime": "datetime",
    "functools": "functools",
    "itertools": "itertools",
    "json": "json",
    "logging": "logging",
    "math": "math",
    "random": "random",
    "re": "re",
    "time": "time",
    "typing": "typing",
    "unicodedata": "unicodedata",
    "warnings": "warnings",
    "weakref": "weakref",
}


def inspect_scopes(f):
    global_vars = set()
    stack = [f.__code__]
    while stack:
        code = stack.pop()
        stack.extend(k for k in code.co_consts if isinstance(k, types.CodeType))
        global_vars |= {n for n in code.co_names}

    globals_vals = {n: f.__globals__[n] for n in sorted(global_vars) if n in f.__globals__}
    closure_vals = (
        {}
        if f.__closure__ is None
        else {n: cell.cell_contents for n, cell in zip(f.__code__.co_freevars, f.__closure__)}
    )
    return {**globals_vals, **closure_vals}


class StrictCBOREncoder(cbor2_encoder.CBOREncoder):
    def __init__(
        self,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        for base, marshaled in marshal_overrides.items():
            if marshaled[0] == "py" and marshaled[1] in self._encoders:
                # If we have a py marshalable, we can use it directly
                self._encoders[base] = self._encoders[marshaled[1]]

    def _find_encoder(self, obj_type: type) -> "Callable[[cbor2_encoder.CBOREncoder, Any], None] | None":
        for type_or_tuple, enc in list(self._encoders.items()):
            if type(type_or_tuple) is tuple:
                try:
                    modname, typename = type_or_tuple
                except (TypeError, ValueError):
                    raise cbor2_encoder.CBOREncodeValueError(
                        f"invalid deferred encoder type {type_or_tuple!r} (must be a "
                        "2-tuple of module name and type name, e.g. "
                        "('collections', 'defaultdict'))"
                    )

                imported_type = getattr(sys.modules.get(modname), typename, None)
                if imported_type is not None:
                    del self._encoders[type_or_tuple]
                    self._encoders[imported_type] = enc
                    type_ = imported_type
                else:  # pragma: nocover
                    continue
            else:
                type_ = type_or_tuple

            if obj_type is type_:
                self._encoders[obj_type] = enc
                return enc
        return None

    def encode(self, obj: Any) -> None:
        obj_type = obj.__class__
        if obj_type in self._encoders:
            encoder = self._encoders[obj_type] or self._default
        else:
            encoder = self._find_encoder(obj_type) or self._default
        if not encoder:
            raise cbor2_encoder.CBOREncodeTypeError(f"cannot serialize type {obj_type.__name__}")

        encoder(self, obj)


class PretMarshaler:
    def __init__(self, allow_error: bool = False):
        self.source_codes = {}
        self.coverage_origins = {}
        self.coverage_excluded = []
        self.allow_error = allow_error
        self.accessed_global_refs = set()
        self.encoder = cbor2_encoder.shareable_encoder(self._encoder)
        self.id = uuid.uuid4().hex
        self.chunk_idx = 0
        self.serialization_lock = threading.RLock()
        self._file = BytesIO()
        self._cbor_encoder = StrictCBOREncoder(self._file, default=self.encoder, value_sharing=True)
        self._serialized_bytes_cache: Optional[Tuple[bytes, str]] = None
        # Factory ids by their code, functions created again with identical code, such as the closures of a
        # view rendered again in the same kernel, reuse the factory instead of growing the bundle
        self.source_ids_by_code: Dict[str, str] = {}
        # Transpiled bundle code and the number of source codes it was built from, reused while no source is added
        self._bundle_js: Optional[Tuple[int, str]] = None

    def transpile(self):
        py_module_string = (
            "__pragma__ ('kwargs')\n"
            + "\n".join(v[1] for k, v in self.source_codes.items() if v[0] == "py")
            + "\n__pragma__ ('nokwargs')\n"
        )
        tmpdir = Path(tempfile.mkdtemp())
        os.makedirs(tmpdir / "__target__", exist_ok=True)
        with open(tmpdir / "__main__.py", "w") as f:
            f.write(py_module_string)
        tmpfile = str(tmpdir / "__main__.py")
        command = [
            sys.executable,
            "-m",
            "transcrypt",
            "-b",
            "-n",
            "-m",
            "-p",
            "window",
            tmpfile,
        ]
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        output = result.stdout or ""
        if result.returncode != 0 or "Saving" not in output or "Error" in output:
            raise Exception(
                f"Could not export your Python app to Javascript with Transcrypt in {tmpdir}. "
                f"Here is the log: \n{output}"
            )
        res = (tmpdir / "__target__/__main__.js").read_text()
        res += "\n" + "\n".join(v[1] for k, v in self.source_codes.items() if v[0] == "js")
        for k, v in self.source_codes.items():
            assert v[1].strip() != "", f"Source code for {k} is empty: {v}"
        (tmpdir / "__target__/__main__.js").write_text(res)
        return tmpdir

    def process_js_module(self, js_module):
        if COVERAGE:
            # Keep generated line positions while removing maps that the browser cannot serve
            js_module = re.sub(r"^[ \t]*//# sourceMappingURL=[^\n]*", "", js_module, flags=re.MULTILINE)
        has_default = False
        if "export default " in js_module:
            js_module = js_module.replace("\nexport default ", "\nvar _default_ = ")
            has_default = True
        exported = [
            match.group(1) or match.group(2).strip()
            for match in re.finditer(
                r"\nexport\s+(?:(?:var|function|let|const)?\s+([\w_]+)|{([^}]*)})",
                js_module,
            )
        ]
        imports = []
        js_module = js_module.replace("\nexport ", "\n" if COVERAGE else "")

        if has_default:
            exported.append("_default_")
        js_module += "\nreturn {" + ", ".join(exported) + "};"

        def replace_js_import(match):
            imported = match.group(1).strip()
            mod_key = match.group(2).strip()
            if mod_key.endswith(".js"):
                mod_key = mod_key[:-3]
            if mod_key.startswith("./"):
                mod_key = mod_key[2:]
            mod_key = mod_key.replace("/", ".")

            imports.append(mod_key)

            non_bracket_part, named_part = (
                (None, imported)
                if imported.startswith("{")
                else (
                    imported.split(",", 1)[0].strip(),
                    imported.split(",", 1)[1].strip() if "," in imported else None,
                )
            )

            lines = []
            if non_bracket_part:
                if non_bracket_part.startswith("* as "):
                    non_bracket_part = non_bracket_part[4:].strip()
                    lines.append(f"var {non_bracket_part} = pret_modules['{mod_key}'];")
                else:
                    lines.append(f"var {non_bracket_part} = pret_modules['{mod_key}']._default_;")

            if named_part:
                inner = named_part[1:-1].strip()
                specs = []
                for s in (s.strip() for s in inner.split(",") if s.strip()):
                    specs.append(f"{s.split(' as ')[0].strip()}: {s.split(' as ')[1].strip()}" if " as " in s else s)
                lines.append(f"var {{ {', '.join(specs)} }} = pret_modules['{mod_key}'];")

            if COVERAGE:
                return " ".join(lines) + "\n" * match.group(0).count("\n")
            return "\n".join(lines)

        js_module = re.sub(
            "^import\\s+([^;]+)\\s+from\\s+['\"]([^'\"]+)['\"];",
            replace_js_import,
            js_module,
            flags=re.MULTILINE,
        )
        return js_module, imports

    def visit(self, obj):
        global _current_marshaller
        _current_marshaller = self
        self._cbor_encoder.encode(obj)
        _current_marshaller = None

    def append(self, obj) -> int:
        # Kernel execution and callback threads share the encoder and compiled source cache
        with self.serialization_lock:
            chunk_idx = self.chunk_idx
            self.visit(obj)
            self.chunk_idx += 1
            self._serialized_bytes_cache = None
            return chunk_idx

    def _build_bundle(self, blob: bytes) -> Tuple[bytes, str]:
        header = (
            "if(window.pret_modules===undefined){window.pret_modules={};}\n"
            "var pret_modules=window.pret_modules;\n"
            "pret_modules.js=window;\n"
        )
        tmpdir = self.transpile()
        mods, deps = {}, {}
        for p in pathlib.Path(tmpdir / "__target__").glob("**/*.js"):
            code, imps = self.process_js_module(p.read_text())
            module_name = p.stem
            if module_name == "__main__":
                mods[module_name] = code
            else:
                mods[module_name] = f"pret_modules['{module_name}']=(function(){{{code}}})();"
            deps[module_name] = {pathlib.Path(i).name for i in imps}

        indeg = {m: sum(d in mods for d in deps[m]) for m in mods}
        queue = collections.deque([m for m, n in indeg.items() if n == 0])
        order = []
        while queue:
            m = queue.popleft()
            order.append(m)
            for n in mods:
                if m in deps[n]:
                    indeg[n] -= 1
                    if indeg[n] == 0:
                        queue.append(n)
        order += [m for m in mods if m not in order]  # fallback for cycles
        order.remove("org.transcrypt.__runtime__")  # already bundled in js

        js = header + "\n\n".join(mods[m] for m in order)
        if COVERAGE:
            from .testing.sources import save_bundle

            js = save_bundle(tmpdir, mods, order, js, self.source_codes, self.coverage_origins, self.coverage_excluded)
        else:
            js += "\n//# sourceURL=dynamic_factory.js"
        return blob, js

    def get_serialized_bytes(self) -> Tuple[bytes, str]:
        # Keep source compilation and CBOR bytes consistent while append waits
        with self.serialization_lock:
            if self._serialized_bytes_cache is None:
                blob = self._file.getvalue()
                if self._bundle_js is None or self._bundle_js[0] != len(self.source_codes):
                    self._bundle_js = (len(self.source_codes), self._build_bundle(blob)[1])
                self._serialized_bytes_cache = (blob, self._bundle_js[1])
            return self._serialized_bytes_cache

    def dump(self, obj):
        chunk_idx = self.append(obj)
        return self.get_serialized_bytes(), chunk_idx

    def _encoder(self, encoder, value):
        if hasattr(value, "__name__"):
            name_part = "_" + value.__name__.replace("<", "_").replace(">", "_")
        else:
            name_part = ""
        source_code_id = f"pret_factory_{self.id}{name_part}_{len(self.source_codes)}"
        try:
            if value in marshal_overrides:
                marshalable = marshal_overrides[value]
                marshal_mode = marshalable[0]
                target = marshalable[1]
                if marshal_mode == "py":
                    # Python marshalable, we can just use the value
                    self.encoder(encoder, target)
                    return
                elif marshal_mode == "js":
                    # JS marshalable, we need to encode it as a tag
                    globals = marshalable[2] if len(marshalable) > 2 else {}
                    args = ", ".join(globals.keys())
                    template = f"({args})" + " {\n" + f"{target.strip()};\n" + "}\n"
                    # Identical factories are sent once, later values refer to the first factory ID
                    if COVERAGE or template not in self.source_ids_by_code:
                        self.source_ids_by_code[template] = source_code_id
                        factory_code = f"function {source_code_id}{template}export {{{source_code_id}}};\n"
                        self.source_codes[source_code_id] = ("js", factory_code)
                        if COVERAGE:
                            self.coverage_origins[source_code_id] = coverage_js_origins[value]
                    encoder.encode(
                        cbor2_encoder.CBORTag(4000, [self.source_ids_by_code[template], list(globals.values())])
                    )
                    return
            elif getattr(value, "__module__", None) in PRE_TRANSPILED_MODULES:
                # If the function is from a pre-transpiled module, we can just use its
                # name.
                # py37-38 issue with typing.List.__name__
                _name = value.__name__ if hasattr(value, "__name__") else value._name
                factory_code = (
                    f"def {source_code_id}():\n"
                    f"  from {PRE_TRANSPILED_MODULES[value.__module__]} import {_name}\n"  # noqa: E501
                    f"  return {_name}\n"
                )
                self.source_codes[source_code_id] = ("py", factory_code)
                encoder.encode(cbor2_encoder.CBORTag(4000, [source_code_id, []]))
                return
            elif isinstance(value, ModuleType) and value.__name__ in PRE_TRANSPILED_MODULES:
                factory_code = (
                    f"def {source_code_id}():\n"
                    f"  import {PRE_TRANSPILED_MODULES[value.__name__]} as module\n"
                    f"  return module\n"
                )
                self.source_codes[source_code_id] = ("py", factory_code)
                encoder.encode(cbor2_encoder.CBORTag(4000, [source_code_id, []]))
                return
            elif isinstance(value, (FunctionType, BuiltinFunctionType)):
                reconstructed = False
                try:
                    code = inspect.getsource(value)
                    function_name = value.__name__
                    if function_name == "<lambda>":
                        raise Exception()
                except Exception:
                    reconstructed = True
                    try:
                        function_name = "_fn_"
                        code = getsource(value.__code__, as_function=function_name)
                    except Exception:
                        raise ValueError(f"Could not get source code for function {value}")
                code = textwrap.dedent(code)
                scoped_vars = inspect_scopes(value)
                if "__class__" in scoped_vars:
                    # do assert here ?
                    scoped_vars.pop("__class__")
                # Factory will be used to create the fn or cls
                tree = ast.parse(code)
                # Loaded functions can outlive their source files when packages are updated
                if tree.body[0].name != function_name:
                    raise ValueError(
                        f"Cannot serialize {value.__qualname__}, its loaded code does not match "
                        f"{inspect.getsourcefile(value)}. Restart the kernel or Python process "
                        "after updating packages."
                    )
                tree.body[0].decorator_list = []
                factory = ast.FunctionDef(
                    name="__pret_factory__",
                    args=ast.arguments(
                        args=[ast.arg(arg=n, annotation=None) for n in scoped_vars],
                        kwarg=None,
                        vararg=None,
                        defaults=[],
                    ),
                    body=[
                        tree,
                        ast.Return(value=ast.Name(id=function_name, ctx=ast.Load())),
                    ],
                    decorator_list=[],
                )
                ast.fix_missing_locations(factory)
                template = astunparse.unparse(factory)
                # Identical factories are sent once, later values refer to the first factory ID
                if COVERAGE or template not in self.source_ids_by_code:
                    factory_code = template.replace("def __pret_factory__(", f"def {source_code_id}(", 1)
                    self.source_ids_by_code[template] = source_code_id
                    if COVERAGE:
                        if reconstructed or not os.path.isfile(inspect.getsourcefile(value)):
                            self.coverage_excluded.append(
                                {
                                    "name": value.__qualname__,
                                    "file": value.__code__.co_filename,
                                    "line": value.__code__.co_firstlineno,
                                    "reason": (
                                        "bytecode reconstructed source" if reconstructed else "source without a file"
                                    ),
                                }
                            )
                        else:
                            from .testing.sources import function_source

                            factory_code, self.coverage_origins[source_code_id] = function_source(
                                value, source_code_id, scoped_vars
                            )
                    self.source_codes[source_code_id] = ("py", factory_code)
                encoder.encode(
                    cbor2_encoder.CBORTag(4000, [self.source_ids_by_code[template], list(scoped_vars.values())])
                )
                return
            elif isinstance(value, type):
                # 1. Get own members of the class (members that are not inherited)
                base = value.__base__
                members_names = sorted(
                    set(dir(value))
                    - {
                        "__dict__",
                        "__weakref__",
                        "__slots__",
                        "__subclasshook__",
                        "__init_subclass__",
                        "__abstractmethods__",
                    }
                )
                base_members_names = sorted(
                    set(dir(base))
                    - {
                        "__dict__",
                        "__weakref__",
                        "__slots__",
                        "__subclasshook__",
                        "__init_subclass__",
                        "__abstractmethods__",
                    }
                )
                members = [(name, getattr(value, name)) for name in members_names]
                parent_members = [(n, getattr(base, n)) for n in base_members_names] if base else []
                own_members = [member for member in members if member not in parent_members and member[0]]
                methods = [member for member in own_members if isinstance(member[1], FunctionType)]
                encoder.encode(
                    cbor2_encoder.CBORTag(
                        4001,
                        [
                            value.__name__,
                            value.__bases__,
                            {n: m for n, m in own_members if n not in methods},
                            {n: m for n, m in methods if n not in own_members},
                        ],
                    )
                )
                return
            elif inspect.isclass(type(value)):
                state: Dict = None
                if isinstance(value, ModuleType):
                    # Do we really need to raise here ? Why not just encode the module
                    # as a dict ? Was this error raised to check that I got no module to
                    # marshal in some tests ?
                    # raise ValueError(value)
                    state = {k: v for k, v in value.__dict__.items() if not is_builtins(k, v)}
                if hasattr(value, "__reduce__") and type(value).__reduce__ is not object.__reduce__:
                    # If the object has a __reduce__ method,
                    # we can use it to get the state
                    reduced = value.__reduce__()
                    if isinstance(reduced, str):
                        factory_code = (
                            f"function {source_code_id}() {{\n"
                            f"  return pret_modules.{reduced};\n"
                            "}\n"
                            f"export {{{source_code_id}}};\n"
                        )
                        self.source_codes[source_code_id] = ("js", factory_code)
                        encoder.encode(cbor2_encoder.CBORTag(4000, [source_code_id, []]))
                        return
                    else:
                        encoder.encode(cbor2_encoder.CBORTag(4002, reduced))
                        return
                else:
                    try:
                        if state is None:
                            state = value.__dict__
                    except AttributeError:
                        state = {}
                    encoder.encode(cbor2_encoder.CBORTag(4003, [type(value), state, type(value).__name__]))
                    return
            raise ValueError()
        except (RecursionError, TypeError):
            import traceback

            if self.allow_error:
                return  # self.encoder(encoder, None)

            else:
                traceback.print_exc()
                raise ValueError(
                    f"Could not marshal {value} of type {type(value)}. Please ensure it is a marshalable type."
                )
        except BaseException:
            if self.allow_error:
                return  # self.encoder(encoder, None)
            else:
                raise


def is_builtins(key, value):
    # TODO expand ? or refacto ?
    # This is a small utility to check whether something is definitely not
    # marshalable, so we can skip it.
    if key.startswith("__") and key.endswith("__"):
        return True
    if isinstance(value, (BuiltinFunctionType, types.BuiltinFunctionType)):
        return True
    if isinstance(value, (type(Any), type(List))):
        return True
    if isinstance(value, ModuleType) and value.__name__ in sys.builtin_module_names:
        return True
    return False


shared_marshaler: Optional[PretMarshaler] = None


def get_shared_marshaler():
    global shared_marshaler
    if shared_marshaler is None:
        shared_marshaler = PretMarshaler()
    return shared_marshaler


def clear_shared_marshaler():
    global shared_marshaler
    shared_marshaler = None
