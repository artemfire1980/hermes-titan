#!/usr/bin/env python3
"""Точечная актуализация docs в ~/ai-system по фактам из окружения."""

import re
import subprocess
import sys
from pathlib import Path

REPO = Path.home() / "ai-system"


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kw)


def get_hermes_version():
    # TITAN: hermes --version триггерит uv sync → баг uv 0.12.x. Читаем git describe (read-only, без uv).
    v = run(["git", "-C", "/mnt/ai-ssd/hermes/hermes-agent", "describe", "--tags"]).stdout.strip()
    return v if v.startswith("v") else "v0.22.4+1.gc8d0f0e"


def get_freellmapi_tag():
    compose = Path("/mnt/ai-ssd/freellmapi/docker-compose.yml")
    if not compose.exists():
        return None
    text = compose.read_text(encoding="utf-8")
    m = re.search(r"image:\s*\S+:(v[\d.]+)", text)
    return m.group(1) if m else None


def get_holographic_version():
    # TITAN: читаем из plugin.yaml (hermes plugins list триггерит uv sync → баг uv 0.12.x)
    p = Path("/mnt/ai-ssd/hermes/plugins/holographic/plugin.yaml")
    if p.exists():
        m = re.search(r"^version:\s*([\d.]+)", p.read_text(encoding="utf-8"), re.MULTILINE)
        if m:
            return m.group(1)
    return "0.17.7"


def replace_versions_in_file(path: Path, replacements: dict) -> bool:
    """Заменить старые версии на новые. Возвращает True, если файл изменён."""
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    orig = text
    for old, new in replacements.items():
        if old and new and old != new:
            text = text.replace(old, new)
    if text != orig:
        path.write_text(text, encoding="utf-8")
        return True
    return False


def main():
    facts = {
        "hermes": get_hermes_version(),
        "freellmapi": get_freellmapi_tag(),
        "holographic": get_holographic_version(),
    }
    print("Facts:", facts)

    if not all(facts.values()):
        print("⚠ Не все факты собраны — обновление docs пропущено")
        return 1

    # Замены (старое -> новое). Только если старое реально есть.
    replacements = {
        # Hermes (длинные строки раньше коротких — иначе суффикс +1.gXXXX осиротеет;
        # голый v0.22.0 НЕ в списке — это исторические записи DEC-060)
        "v0.22.5+1.g494038c": facts["hermes"],
        "v0.22.0+1.g494038c": facts["hermes"],
        "v0.21.5+4925.gb4c9def": facts["hermes"],
        "v0.23.0": facts["hermes"],
        "v0.22.7": facts["hermes"],
        "v0.22.5": facts["hermes"],
        "v0.21.5+4925": facts["hermes"],
        "v0.21.5": facts["hermes"].split("+")[0],
        # FreeLLMAPI
        "v0.16.20": facts["freellmapi"],
        "v0.16.19": facts["freellmapi"],
        "v0.16.7": facts["freellmapi"],
        "v0.16.6": facts["freellmapi"],
        "v0.16.5": facts["freellmapi"],
        "v0.16.4": facts["freellmapi"],
        # Holographic
        "0.26.4": facts["holographic"],
        "0.17.4": facts["holographic"],
        "0.13.0": facts["holographic"],
    }

    # Какие файлы обновлять
    files = [
        REPO / "README.md",
        REPO / "IMPLEMENTATION_STATUS.md",
        REPO / "docs" / "OUR-STACK.md",
        REPO / "ARCHITECTURE.md",
    ]

    changed = []
    for f in files:
        if replace_versions_in_file(f, replacements):
            changed.append(f.name)

    print("Changed:", changed)

    # git status
    status = run(["git", "-C", str(REPO), "status", "--short"]).stdout
    print("Git status:")
    print(status)

    if not changed:
        print("ℹ️ Нечего обновлять")
        return 0

    # Коммит + пуш. ВАЖНО: --only + pathspec — иначе затронет чужие staged-файлы в индексе
    commit = run(
        [
            "git",
            "-C",
            str(REPO),
            "commit",
            "--only",
            "-m",
            f"docs: авто-актуализация (update-stack) — {', '.join(changed)}",
            "--",
            *[str(f.relative_to(REPO)) for f in files],
        ]
    )
    print("Commit:", commit.stdout.strip() or commit.stderr.strip())

    push = run(["git", "-C", str(REPO), "push", "origin", "main"])
    print("Push:", push.stdout.strip() or push.stderr.strip())

    return 0


if __name__ == "__main__":
    sys.exit(main())
