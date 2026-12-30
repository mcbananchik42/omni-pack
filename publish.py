#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Публикатор сборки Omni.

Кладёшь/удаляешь файлы в mods/ (и другие папки), запускаешь:

    python publish.py

Скрипт сам:
  1. считает хэши всех файлов;
  2. понимает, что изменилось с прошлого раза;
  3. проверяет моды на дубликаты и битые jar;
  4. создаёт релиз на GitHub и заливает ТОЛЬКО новые файлы;
  5. публикует manifest.json, по которому лаунчер синхронизирует игроков;
  6. кладёт server-pack.zip для обновления сервера.

Флаги:
  --dry-run     ничего не заливать, только показать, что изменится
  --tag TAG     задать тег релиза вручную
  --notes TEXT  текст описания релиза
  --force       публиковать, даже если ничего не изменилось
  --beta        пометить релиз как prerelease (не попадёт в latest)
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = SCRIPT_DIR / "pack.json"
STATE_PATH = SCRIPT_DIR / ".publish-state.json"
LAST_MANIFEST_PATH = SCRIPT_DIR / ".last-manifest.json"
STAGING_DIR = SCRIPT_DIR / ".publish-staging"

CLIENT_DIRS = ["mods", "config", "resourcepacks", "shaderpacks", "defaultconfigs"]
SERVER_DIR = "server"

# Файлы, которые не считаем частью сборки
IGNORED_NAMES = {".gitkeep", ".DS_Store", "Thumbs.db"}


def log(msg: str) -> None:
    print(msg, flush=True)


def fail(msg: str) -> None:
    print(f"ОШИБКА: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        fail(f"не могу прочитать {path.name}: {e}")


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def find_gh() -> str:
    found = shutil.which("gh")
    if found:
        return found
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "GitHub CLI" / "gh.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "GitHub CLI" / "gh.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    fail("GitHub CLI (gh) не найден. Установи: winget install --id GitHub.cli -e")


def run(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and result.returncode != 0:
        fail(
            "команда завершилась с ошибкой:\n"
            + " ".join(cmd)
            + "\n"
            + (result.stdout or "")
            + (result.stderr or "")
        )
    return result


def gh(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return run([find_gh(), *args], check=check)


def gh_ready() -> None:
    result = gh(["auth", "status"], check=False)
    if result.returncode != 0:
        fail("gh не авторизован. Запусти в терминале: gh auth login")


def iter_files(base: Path):
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        if path.name in IGNORED_NAMES:
            continue
        rel = path.relative_to(base)
        if any(part.startswith(".") for part in rel.parts):
            continue
        yield path, rel


def collect_entries() -> list[dict]:
    """Собирает все файлы сборки. side: both | server."""
    entries: list[dict] = []

    for dirname in CLIENT_DIRS:
        base = SCRIPT_DIR / dirname
        if not base.is_dir():
            continue
        for path, rel in iter_files(base):
            entries.append(
                {
                    "path": f"{dirname}/{rel.as_posix()}",
                    "local": path,
                    "sha256": sha256_file(path),
                    "size": path.stat().st_size,
                    "side": "both",
                }
            )

    base = SCRIPT_DIR / SERVER_DIR
    if base.is_dir():
        for path, rel in iter_files(base):
            entries.append(
                {
                    "path": rel.as_posix(),
                    "local": path,
                    "sha256": sha256_file(path),
                    "size": path.stat().st_size,
                    "side": "server",
                }
            )

    return entries


def _find_mod_toml(z: zipfile.ZipFile, depth: int = 0) -> str | None:
    """Ищет содержимое mods.toml в jar, в т.ч. во вложенных jarjar-библиотеках.

    Библиотеки вроде kotlinforforge/mezz_config — это «обёртки»: своего mods.toml
    в корне нет, он лежит во вложенном jar внутри META-INF/jarjar/.
    """
    names = z.namelist()
    toml_name = next((n for n in names if n.endswith("META-INF/neoforge.mods.toml")), None)
    if not toml_name:
        toml_name = next((n for n in names if n.endswith("META-INF/mods.toml")), None)
    if toml_name:
        return z.read(toml_name).decode("utf-8", errors="replace")
    if depth < 3:
        for n in names:
            if n.startswith("META-INF/jarjar/") and n.lower().endswith(".jar"):
                try:
                    inner = zipfile.ZipFile(io.BytesIO(z.read(n)))
                except Exception:
                    continue
                text = _find_mod_toml(inner, depth + 1)
                if text:
                    return text
    return None


def is_library_jar(jar: Path) -> bool:
    """Библиотеки NeoForge помечают себя в MANIFEST: FMLModType: LIBRARY/GAMELIBRARY."""
    try:
        with zipfile.ZipFile(jar) as z:
            manifest = z.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
        return "FMLModType" in manifest
    except Exception:
        return False


def read_mod_id(jar: Path) -> tuple[str | None, str | None]:
    """Возвращает (modId, версия) из mods.toml (в т.ч. во вложенных jarjar)."""
    with zipfile.ZipFile(jar) as z:
        text = _find_mod_toml(z)
        if not text:
            return None, None
        mod_id = re.search(r'^\s*modId\s*=\s*["\']?([A-Za-z0-9_.\-]+)', text, re.MULTILINE)
        version = re.search(r'^\s*version\s*=\s*["\']?([^"\'#\s]+)', text, re.MULTILINE)
        return (mod_id.group(1) if mod_id else None, version.group(1) if version else None)


def validate_entries(entries: list[dict]) -> None:
    """Проверки до публикации: дубликаты путей, битые jar, дубликаты modId."""
    problems: list[str] = []
    seen_paths: set[str] = set()
    mod_ids: dict[str, str] = {}

    for e in entries:
        if e["path"] in seen_paths:
            problems.append(f"дубликат пути: {e['path']}")
        seen_paths.add(e["path"])

        if e["path"].startswith("mods/") and e["path"].lower().endswith(".jar"):
            try:
                with zipfile.ZipFile(e["local"]) as z:
                    bad = z.testzip()
                    if bad is not None:
                        problems.append(f"битый jar {e['path']}: повреждён {bad}")

                mod_id, version = read_mod_id(e["local"])
                if not mod_id:
                    if is_library_jar(e["local"]):
                        log(f"  {e['path']}  ->  [библиотека]")
                        continue
                    problems.append(f"в {e['path']} нет mods.toml — это не мод?")
                elif mod_id in mod_ids:
                    problems.append(
                        f"два мода с одним modId '{mod_id}': {mod_ids[mod_id]} и {e['path']}"
                        f" (в игре будет конфликт — удали старую версию)"
                    )
                else:
                    mod_ids[mod_id] = e["path"]
                    log(f"  {e['path']}  ->  {mod_id} {version or ''}".rstrip())
            except zipfile.BadZipFile:
                problems.append(f"{e['path']} — не jar-архив или повреждён")
            except Exception as ex:  # noqa: BLE001
                problems.append(f"{e['path']} — не удалось проверить: {ex}")

    if problems:
        fail("проверка не пройдена:\n  - " + "\n  - ".join(problems))


def signature(manifest: dict) -> list:
    return sorted((f["path"], f["sha256"]) for f in manifest["files"])


def make_notes(old: dict | None, new_files: list[dict], removed: list[str], extra: str | None) -> str:
    lines: list[str] = []
    if extra:
        lines.append(extra)
        lines.append("")
    if old is None:
        lines.append(f"Первый релиз: {len(new_files)} файлов.")
    else:
        old_map = {f["path"]: f["sha256"] for f in old.get("files", [])}
        added = [f["path"] for f in new_files if f["path"] not in old_map]
        changed = [f["path"] for f in new_files if f["path"] in old_map and old_map[f["path"]] != f["sha256"]]
        if added:
            lines.append("Добавлено:")
            lines.extend(f"- {p}" for p in sorted(added))
        if changed:
            lines.append("Обновлено:")
            lines.extend(f"- {p}" for p in sorted(changed))
        if removed:
            lines.append("Удалено:")
            lines.extend(f"- {p}" for p in sorted(removed))
        if not (added or changed or removed):
            lines.append("Служебное обновление манифеста.")
    return "\n".join(lines).strip()


def build_manifest(entries: list[dict], state_assets: dict, tag: str, repo: str, cfg: dict, side: str) -> dict:
    """side=client — только both; side=server — both + server."""
    files = []
    for e in entries:
        if side == "client" and e["side"] != "both":
            continue
        cached = state_assets.get(e["sha256"])
        if cached:
            url = cached["url"]
        else:
            asset_name = asset_name_for(e)
            url = f"https://github.com/{repo}/releases/download/{tag}/{asset_name}"
        files.append(
            {
                "path": e["path"],
                "sha256": e["sha256"],
                "size": e["size"],
                "url": url,
                "policy": "always" if e["path"].startswith("mods/") else "always",
                "side": e["side"],
            }
        )
    return {
        "schema": 1,
        "pack": cfg.get("pack", "omni"),
        "packVersion": tag,
        "minecraft": cfg["minecraft"],
        "neoForge": cfg["neoForge"],
        "java": cfg.get("java", 21),
        "publishedAt": datetime.now(timezone.utc).isoformat(),
        "files": files,
    }


def asset_name_for(entry: dict) -> str:
    name = Path(entry["path"]).name
    safe = "".join(ch if ch.isalnum() or ch in "._-+" else "_" for ch in name)
    return f"{entry['sha256'][:16]}-{safe}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Публикация сборки Omni")
    parser.add_argument("--dry-run", action="store_true", help="только показать изменения")
    parser.add_argument("--tag", help="тег релиза")
    parser.add_argument("--notes", help="описание релиза")
    parser.add_argument("--force", action="store_true", help="публиковать даже без изменений")
    parser.add_argument("--beta", action="store_true", help="prerelease (не latest)")
    args = parser.parse_args()

    cfg = load_json(CONFIG_PATH)
    if not cfg:
        fail("нет pack.json рядом со скриптом")
    repo = cfg["repo"]

    log("Сканирую файлы сборки...")
    entries = collect_entries()
    if not entries:
        fail("в mods/ и других папках нет файлов — нечего публиковать")

    log(f"Файлов: {len(entries)}")
    validate_entries(entries)

    state = load_json(STATE_PATH, {"assets": {}, "lastTag": None}) or {"assets": {}, "lastTag": None}
    state_assets = state.get("assets", {})
    old_manifest = load_json(LAST_MANIFEST_PATH)

    now = datetime.now()
    tag = args.tag or now.strftime("%d.%m.%Y_%H-%M")
    release_title = args.tag.replace("_", " ") if args.tag else now.strftime("%d.%m.%Y %H:%M")
    new_manifest = build_manifest(entries, state_assets, tag, repo, cfg, side="client")
    server_manifest = build_manifest(entries, state_assets, tag, repo, cfg, side="server")

    old_sig = signature(old_manifest) if old_manifest else None
    new_sig = signature(new_manifest)

    removed: list[str] = []
    if old_manifest:
        new_paths = {f["path"] for f in new_manifest["files"]}
        removed = [f["path"] for f in old_manifest.get("files", []) if f["path"] not in new_paths]

    changed = old_sig != new_sig or bool(removed)
    if not changed and not args.force:
        log("Изменений нет — публиковать нечего.")
        return

    # что нужно залить на GitHub
    to_upload = [e for e in entries if e["sha256"] not in state_assets]

    log("")
    if old_manifest is None:
        log(f"Новый релиз: {len(entries)} файлов")
    else:
        log(f"Новых файлов: {len(to_upload)}, удалено: {len(removed)}")

    if args.dry_run:
        preview = SCRIPT_DIR / "manifest.preview.json"
        save_json(preview, new_manifest)
        log(f"[dry-run] манифест записан в {preview.name}, ничего не залито.")
        log(f"[dry-run] тег был бы: {tag}, залить файлов: {len(to_upload)}")
        return

    gh_ready()

    notes = make_notes(old_manifest, new_manifest["files"], removed, args.notes)

    # готовим staging: сначала новые файлы, потом манифесты
    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)
    STAGING_DIR.mkdir(parents=True)

    staged: list[Path] = []
    for e in to_upload:
        dest = STAGING_DIR / asset_name_for(e)
        shutil.copyfile(e["local"], dest)
        staged.append(dest)

    log(f"Создаю релиз {tag}...")
    create_cmd = [
        "release", "create", tag,
        "--repo", repo,
        "--title", release_title,
        "--notes", notes or "Обновление сборки",
    ]
    if args.beta:
        create_cmd.append("--prerelease")
    gh(create_cmd)

    if staged:
        log(f"Заливаю {len(staged)} новых файлов...")
        # батчами, чтобы не упереться в длину командной строки
        for i in range(0, len(staged), 40):
            batch = [str(p) for p in staged[i : i + 40]]
            gh(["release", "upload", tag, *batch, "--repo", repo])

    # манифесты (уже с финальными URL)
    manifest_path = STAGING_DIR / "manifest.json"
    server_manifest_path = STAGING_DIR / "server-manifest.json"
    save_json(manifest_path, new_manifest)
    save_json(server_manifest_path, server_manifest)

    server_zip = build_server_zip(entries, STAGING_DIR / "server-pack.zip")
    uploads = [str(manifest_path), str(server_manifest_path)]
    if server_zip:
        uploads.append(str(server_zip))

    log("Заливаю манифесты...")
    gh(["release", "upload", tag, *uploads, "--repo", repo])

    # обновляем локальное состояние
    for e in to_upload:
        state_assets[e["sha256"]] = {
            "name": asset_name_for(e),
            "tag": tag,
            "url": f"https://github.com/{repo}/releases/download/{tag}/{asset_name_for(e)}",
        }
    state["assets"] = state_assets
    state["lastTag"] = tag
    save_json(STATE_PATH, state)
    save_json(LAST_MANIFEST_PATH, new_manifest)

    log("")
    log("Готово!")
    log(f"  релиз:       https://github.com/{repo}/releases/tag/{tag}")
    log(f"  манифест:    https://github.com/{repo}/releases/latest/download/manifest.json")
    log(f"  файлов:      {len(new_manifest['files'])} (залито новых: {len(to_upload)})")


def build_server_zip(entries: list[dict], dest: Path) -> Path | None:
    """Собирает zip для обновления сервера: все files с их путями."""
    if not entries:
        return None
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for e in entries:
            z.write(e["local"], arcname=e["path"])
    return dest


if __name__ == "__main__":
    main()
