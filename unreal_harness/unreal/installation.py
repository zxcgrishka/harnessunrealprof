"""Install and build the project-local bridge using the selected Unreal SDK."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from zipfile import ZipFile

from ..execution.transport import FileExecutionTransport


def distribution_root():
    root = Path(__file__).resolve().parents[2]
    if (root / "scripts/install.py").is_file():
        return root
    archive_path = Path(__file__).resolve().parents[1] / "_resources.zip"
    if not archive_path.is_file():
        raise RuntimeError("В установке CLI отсутствуют файлы runtime. Переустановите актуальный пакет harness.")
    key = hashlib.sha256(archive_path.read_bytes()).hexdigest()[:16]
    base = Path(os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    root = (base / "UnrealHarness/resources" / key).resolve()
    with FileExecutionTransport(root).session():
        # Windows packaged apps can redirect a newly created AppData directory.
        root = root.resolve()
        with ZipFile(archive_path) as archive:
            for name in archive.namelist():
                target = (root / name).resolve()
                if root not in target.parents:
                    raise RuntimeError("Некорректный путь ресурса установщика")
                content = archive.read(name)
                if target.is_file() and target.read_bytes() == content:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(target.name + ".tmp")
                temporary.write_bytes(content)
                temporary.replace(target)
    return root


def engine_root(editor):
    editor = Path(editor).expanduser().resolve()
    if not editor.is_file():
        raise ValueError("Не найден UnrealEditor. Укажите путь через /setup.")
    root = editor.parents[2]
    version = json.loads((root / "Build/Build.version").read_text(encoding="utf-8-sig"))
    if (version.get("MajorVersion"), version.get("MinorVersion")) != (5, 8):
        raise ValueError("Для этого harness нужен Unreal Engine 5.8.")
    return root


def fingerprint(plugin, engine):
    digest = hashlib.sha256(str(engine.resolve()).casefold().encode("utf-8"))
    for path in [engine / "Build/Build.version", engine / "Binaries/Win64/UnrealEditor.modules"]:
        digest.update(path.read_bytes())
    sources = [plugin / "UnrealCodexGraph.uplugin"]
    for folder in ("Source", "Config"):
        sources += sorted(path for path in (plugin / folder).rglob("*") if path.is_file())
    for path in sources:
        digest.update(path.relative_to(plugin).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def native_ready(plugin, engine, expected_key=None):
    try:
        stamp = json.loads((plugin / ".harness-build.json").read_text(encoding="utf-8"))
        descriptor_path = plugin / "UnrealCodexGraph.uplugin"
        descriptor = (json.loads(descriptor_path.read_text(encoding="utf-8-sig"))
                      if descriptor_path.is_file() else {})
        modules = json.loads((plugin / "Binaries/Win64/UnrealEditor.modules").read_text(encoding="utf-8-sig"))
        engine_modules = json.loads((engine / "Binaries/Win64/UnrealEditor.modules").read_text(encoding="utf-8-sig"))
        binaries = modules["Modules"]
        declared = descriptor.get("Modules", [])
        if not declared:
            declared = stamp.get("modules", [])
        required = {item["Name"] if isinstance(item, dict) else item for item in declared
                    if isinstance(item, (dict, str))
                    and (not isinstance(item, dict) or item.get("Type") in {
                        "Runtime", "RuntimeNoCommandlet", "Editor", "EditorNoCommandlet"})
                    and isinstance(item["Name"] if isinstance(item, dict) else item, str)}
        required.add("UnrealCodexGraph")
        return (stamp.get("fingerprint") == (expected_key or fingerprint(plugin, engine)) and
                bool(engine_modules.get("BuildId")) and modules.get("BuildId") == engine_modules["BuildId"] and
                all(isinstance(binaries.get(name), str) and Path(binaries[name]).name == binaries[name]
                    and (plugin / "Binaries/Win64" / binaries[name]).is_file() for name in required))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def needs_native(settings, editor):
    if os.name != "nt":
        return False
    engine = engine_root(editor)
    project = Path(settings["project"])
    return not native_ready(project.parent / "Plugins/UnrealCodexGraph", engine)


def build_plugin(plugin, engine, output, log):
    if os.name != "nt":
        raise RuntimeError("Автоматическая сборка плагина пока поддерживается на Windows.")
    dotnets = sorted((engine / "Binaries/ThirdParty/DotNet").glob("*/win-x64/dotnet.exe"))
    tool = engine / "Binaries/DotNET/AutomationTool/AutomationTool.dll"
    if not dotnets or not tool.is_file():
        raise RuntimeError("В Unreal отсутствует AutomationTool/.NET SDK. Восстановите установку Engine через Epic Games Launcher.")
    env = dict(os.environ, DOTNET_ROOT=str(dotnets[-1].parent), DOTNET_MULTILEVEL_LOOKUP="0")
    command = [str(dotnets[-1]), str(tool), "BuildPlugin", "-Plugin=" + str(plugin / "UnrealCodexGraph.uplugin"),
               "-Package=" + str(output), "-TargetPlatforms=Win64", "-NoP4"]
    log.parent.mkdir(parents=True, exist_ok=True)
    print("Собираю C++-модуль UnrealCodexGraph. Первый запуск может занять несколько минут.\nЛог: " + str(log), flush=True)
    with log.open("wb") as stream:
        process = subprocess.Popen(command, cwd=tool.parent, env=env, stdout=stream, stderr=subprocess.STDOUT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        started = time.monotonic()
        try:
            while True:
                try:
                    code = process.wait(timeout=15)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() - started > 900:
                        raise RuntimeError("Превышено время сборки; лог: " + str(log))
                    print("  Сборка C++ продолжается…", flush=True)
        except BaseException:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            process.wait(timeout=15)
            raise
    if code:
        tail = log.read_text(encoding="utf-8", errors="replace")[-2500:]
        raise RuntimeError("Не удалось собрать C++-модуль. Проверьте MSVC Build Tools и Windows SDK; причина в логе.\n" + tail + "\nЛог: " + str(log))


def ensure_native(settings, editor, cache_root):
    engine = engine_root(editor)
    plugin = Path(settings["project"]).parent / "Plugins/UnrealCodexGraph"
    if native_ready(plugin, engine):
        return
    key = fingerprint(plugin, engine)
    cache = Path(cache_root) / key
    with FileExecutionTransport(cache).session():
        package = cache / "package"
        if not native_ready(package, engine, key):
            # UBT rejects long intermediate paths even when Windows long paths are enabled.
            temporary_root = Path(tempfile.gettempdir()).resolve()
            with tempfile.TemporaryDirectory(prefix="uh-", dir=temporary_root) as temporary:
                working = Path(temporary).resolve()
                if working.parent != temporary_root:
                    raise RuntimeError("Некорректный временный каталог сборки")
                output = working / "p"
                build_plugin(plugin, engine, output, cache / ("build-" + uuid.uuid4().hex[:8] + ".log"))
                (output / ".harness-build.json").write_text(json.dumps({"fingerprint": key}), encoding="utf-8")
                if not native_ready(output, engine, key):
                    raise RuntimeError("Собранный модуль не соответствует Engine/исходникам; установка остановлена.")
                install_binaries(output, package, key)
        install_binaries(package, plugin, key)
    if not native_ready(plugin, engine):
        raise RuntimeError("Проверка установленного C++-модуля не прошла.")
    print("C++-модуль готов.", flush=True)


def install_binaries(package, plugin, key):
    for source in (package / "Binaries").rglob("*"):
        if not source.is_file():
            continue
        destination = plugin / source.relative_to(package)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists() and destination.read_bytes() != source.read_bytes():
            backup = destination.with_name(destination.name + ".bak." + uuid.uuid4().hex)
            shutil.copy2(destination, backup)
        temporary = destination.with_name(destination.name + ".tmp")
        shutil.copy2(source, temporary)
        temporary.replace(destination)
    stamp = plugin / ".harness-build.json"
    temporary = stamp.with_suffix(".tmp")
    try:
        descriptor = json.loads((package / "UnrealCodexGraph.uplugin").read_text(encoding="utf-8-sig"))
        declared = [{"Name": item["Name"], "Type": item["Type"]} for item in descriptor.get("Modules", [])
                    if isinstance(item, dict) and isinstance(item.get("Name"), str)]
    except (OSError, ValueError, TypeError):
        declared = []
    temporary.write_text(json.dumps({"fingerprint": key, "modules": declared}), encoding="utf-8")
    temporary.replace(stamp)
