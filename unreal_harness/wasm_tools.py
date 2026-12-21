"""Operator-selected pure WebAssembly transforms over JSON observations.

ABI exports memory, alloc(i32 byte_count)->i32 and process(i32 ptr,i32 len)->i64.
The result packs an unsigned pointer in the high 32 bits and length in the low
32 bits. No imports are permitted, including WASI. Returned JSON is data only.
"""
import json
import stat
from pathlib import Path

MAX_MODULE = 1024 * 1024
MAX_JSON = 256 * 1024
MAX_MEMORY = 16 * 1024 * 1024
FUEL = 2_000_000


class ToolError(ValueError):
    pass


def _json_bytes(data):
    try:
        value = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (ValueError, TypeError, RecursionError) as exc:
        raise ToolError('Tool input must be finite JSON data') from exc
    if len(value) > MAX_JSON:
        raise ToolError('JSON input exceeds tool limit')
    return value


def _load(path):
    path = Path(path).absolute()
    if path.suffix.casefold() not in {'.wat', '.wasm'}:
        raise ToolError('Choose an explicit .wat or .wasm file')
    def linked(candidate):
        try:
            flags = getattr(candidate.lstat(), 'st_file_attributes', 0)
            return candidate.is_symlink() or bool(flags & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
        except FileNotFoundError:
            return False
    if any(linked(p) for p in (path, *path.parents)):
        raise ToolError('Tool paths cannot traverse links')
    if not path.is_file() or path.stat().st_size > MAX_MODULE:
        raise ToolError('Tool file missing or exceeds module limit')
    payload = path.read_bytes()
    if len(payload) > MAX_MODULE:
        raise ToolError('Tool exceeds module limit')
    return payload


def run(path, data):
    """Run a trusted operator-selected module, with no host capabilities.

    Callers must never accept this path from model output or project content.
    The sandbox does not make the returned observations authoritative.
    """
    return _execute(_load(path), data)


def _execute(source, data):
    payload = _json_bytes(data)
    try:
        import wasmtime
    except ImportError as exc:
        raise ToolError('Install the optional wasm dependency to run tools') from exc
    try:
        config = wasmtime.Config()
        config.consume_fuel = True
        config.wasm_threads = False
        engine = wasmtime.Engine(config)
        module = wasmtime.Module(engine, source)
        if module.imports:
            raise ToolError('WebAssembly tools cannot import host functions or WASI')
        store = wasmtime.Store(engine)
        store.set_limits(memory_size=MAX_MEMORY, table_elements=1024, instances=1, tables=1, memories=1)
        store.set_fuel(FUEL)
        exports = wasmtime.Instance(store, module, []).exports(store)
        memory, alloc, process = exports.get('memory'), exports.get('alloc'), exports.get('process')
        if not isinstance(memory, wasmtime.Memory) or not isinstance(alloc, wasmtime.Func) or not isinstance(process, wasmtime.Func):
            raise ToolError('Tool must export memory, alloc and process')
        def signature(function):
            kind = function.type(store)
            return ([str(t) for t in kind.params], [str(t) for t in kind.results])
        if signature(alloc) != (['i32'], ['i32']) or signature(process) != (['i32', 'i32'], ['i64']):
            raise ToolError('Invalid JSON tool ABI signatures')
        pointer = alloc(store, len(payload))
        if pointer < 0 or pointer + len(payload) > memory.data_len(store):
            raise ToolError('Input allocation is out of bounds')
        memory.write(store, payload, pointer)
        packed = process(store, pointer, len(payload)) & ((1 << 64) - 1)
        offset, size = packed >> 32, packed & 0xffffffff
        if size > MAX_JSON or offset + size > memory.data_len(store):
            raise ToolError('Tool output is out of bounds or exceeds JSON limit')
        raw = bytes(memory.read(store, offset, offset + size)).decode('utf-8')
        def invalid(value):
            raise ToolError('Tool output contains a nonfinite value')
        result = json.loads(raw, parse_constant=invalid)
        _json_bytes(result)
        return result
    except ToolError:
        raise
    except (wasmtime.WasmtimeError, wasmtime.Trap, UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise ToolError('WebAssembly tool failed: ' + str(exc)[:500]) from exc


def register(subparsers):
    parser = subparsers.add_parser('tool', help='Run an operator-selected isolated JSON WebAssembly transform')
    parser.add_argument('--module', required=True, help='Explicit operator-selected .wat or .wasm path')
    parser.add_argument('--input-json', required=True, help='JSON observations, never executed as commands')


def dispatch(args):
    try:
        print(json.dumps({'kind': 'tool_observation', 'trusted': False,
                          'data': run(args.module, json.loads(args.input_json))}, ensure_ascii=False, allow_nan=False))
        return 0
    except (ToolError, OSError, ValueError) as exc:
        print(json.dumps({'success': False, 'error': str(exc)}, ensure_ascii=False))
        return 1
