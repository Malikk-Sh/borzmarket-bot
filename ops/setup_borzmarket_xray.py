#!/usr/bin/env python3
"""Install a localhost Xray SOCKS5 route for BorzMarket from a private VLESS JSON."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import tempfile
import time
from urllib.request import urlopen
from zipfile import ZipFile


VERSION = "v26.11.9"
RELEASE = f"https://github.com/XTLS/Xray-core/releases/download/{VERSION}"
ASSETS = {
    "x86_64": ("Xray-linux-64.zip", "b651f7e1d9966ee2c1b1ee1bf8b52c72771824d3065dce96bbc8bcc19ed95f82"),
    "aarch64": ("Xray-linux-arm64-v8a.zip", "64ed6858982a7f5eb85d88b811089063bd4f17561f4c8f44e0f1dc8e6f6430be"),
}
BOT = "borzmarket.service"
XRAY = "borzmarket-xray.service"
BOT_DIRECTORY = Path("/root/borzmarket-proxy/shopbot")
BINARY = Path("/usr/local/bin/borzmarket-xray")
LEGACY_BINARY = Path("/usr/local/libexec/borzmarket-xray/xray")
PROFILE = Path("/etc/borzmarket-xray/config.json")
UNIT = Path("/etc/systemd/system") / XRAY
DROP_IN = Path("/etc/systemd/system") / f"{BOT}.d/90-borzmarket-xray.conf"
PORT = 10809
PROXY = f"socks5://127.0.0.1:{PORT}"
UNIT_CONTENTS = f"""[Unit]
Description=Xray SOCKS5 for the BorzMarket Telegram bot
Wants=network-online.target
After=network-online.target

[Service]
Type=exec
DynamicUser=yes
LoadCredential=profile.json:{PROFILE}
ExecStart={BINARY} run -config ${{CREDENTIALS_DIRECTORY}}/profile.json
ExecStartPost=/usr/bin/timeout 12s /bin/bash -c 'until (echo > /dev/tcp/127.0.0.1/{PORT}) 2>/dev/null; do sleep 0.2; done'
Restart=on-failure
RestartSec=3s
TimeoutStartSec=20s

[Install]
WantedBy=multi-user.target
"""
BOT_ORDERING = f"[Unit]\nWants={XRAY}\nAfter={XRAY}\n"


def xray_config(profile):
    if not isinstance(profile, dict):
        raise ValueError("Нужен JSON одного сервера в формате Xray.")
    outbound_list = profile.get("outbounds", [profile])
    if not isinstance(outbound_list, list):
        raise ValueError("Поле outbounds в конфиге Xray должно быть списком.")
    candidates = [
        item for item in outbound_list
        if isinstance(item, dict) and item.get("protocol") == "vless"
    ]
    if len(candidates) != 1:
        raise ValueError("Нужен Xray JSON с одним VLESS-сервером (protocol: vless).")
    selected = candidates[0]
    sockopt = (selected.get("streamSettings") or {}).get("sockopt") or {}
    if selected.get("proxySettings") or sockopt.get("dialerProxy"):
        raise ValueError("Этот профиль зависит от другого прокси. Экспортируйте отдельный сервер.")
    outbound = {name: selected[name] for name in ("protocol", "settings", "streamSettings", "mux")
                if name in selected}
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [{"listen": "127.0.0.1", "port": PORT, "protocol": "socks",
                      "settings": {"auth": "noauth", "udp": False}}],
        "outbounds": [outbound],
    }


def write_atomic(path, content, mode, owner=(0, 0)):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            os.fchown(file.fileno(), *owner)
            os.fchmod(file.fileno(), mode)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def systemctl(*args, check=True):
    return subprocess.run(("systemctl", *args), check=check, timeout=60)


def install_binary():
    if BINARY.is_file():
        return
    if LEGACY_BINARY.is_file():
        # The previous installer already verified the release before extracting this binary.
        write_atomic(BINARY, LEGACY_BINARY.read_bytes(), 0o755)
        return
    if platform.machine() not in ASSETS:
        raise ValueError("Доступны сборки Xray для x86_64 и aarch64.")
    asset, digest = ASSETS[platform.machine()]
    print(f"Скачиваю Xray {VERSION} из релиза XTLS.", flush=True)
    with urlopen(f"{RELEASE}/{asset}", timeout=25) as response:
        data = response.read(60 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Контрольная сумма релиза Xray не совпала.")
    with ZipFile(io.BytesIO(data)) as archive:
        write_atomic(BINARY, archive.read("xray"), 0o755)


def apply_profile(filename):
    env_path = BOT_DIRECTORY / ".env"
    bot_python = BOT_DIRECTORY / ".venv/bin/python"
    if not env_path.is_file() or not bot_python.is_file() or not (BOT_DIRECTORY / "bot.py").is_file():
        raise ValueError(f"Установка бота не найдена в {BOT_DIRECTORY}.")
    current_directory = subprocess.check_output(
        ("systemctl", "show", "-p", "WorkingDirectory", "--value", BOT),
        text=True, timeout=10,
    ).strip()
    if current_directory != str(BOT_DIRECTORY):
        raise ValueError("У службы borzmarket другой рабочий каталог.")

    try:
        config = xray_config(json.loads(filename.read_text(encoding="utf-8-sig")))
    except json.JSONDecodeError as error:
        raise ValueError(f"Не удалось прочитать JSON. Проверьте строку {error.lineno}.") from None
    config_bytes = json.dumps(config, ensure_ascii=False).encode("utf-8")
    install_binary()
    with tempfile.NamedTemporaryFile(suffix=".json") as pending:
        pending.write(config_bytes)
        pending.flush()
        result = subprocess.run((BINARY, "run", "-test", "-config", pending.name),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        if result.returncode:
            raise ValueError("Xray отклонил конфиг. Укажите формат экспорта и тип транспорта.")

    old_env = env_path.read_bytes()
    info = env_path.stat()
    mode = info.st_mode & 0o777
    owner = (info.st_uid, info.st_gid)
    previous_files = {p: p.read_bytes() if p.is_file() else None for p in (PROFILE, UNIT, DROP_IN)}
    xray_was_active = systemctl("is-active", "--quiet", XRAY, check=False).returncode == 0
    xray_was_enabled = systemctl("is-enabled", "--quiet", XRAY, check=False).returncode == 0
    bot_changed = False
    try:
        write_atomic(PROFILE, config_bytes, 0o600)
        write_atomic(UNIT, UNIT_CONTENTS.encode(), 0o644)
        systemctl("daemon-reload")
        systemctl("restart", XRAY)
        print("Проверяю Telegram через новый SOCKS5.", flush=True)
        probe_env = {**os.environ, "TELEGRAM_PROXY": PROXY, "TELEGRAM_PROXY_FALLBACKS": ""}
        probe = subprocess.run((bot_python, "-B", "bot.py", "--check-telegram"), cwd=BOT_DIRECTORY,
                               env=probe_env, timeout=25)
        if probe.returncode:
            raise ValueError("Telegram не ответил через этот VLESS-сервер. Попробуйте профиль другой локации.")

        backup_fd, backup = tempfile.mkstemp(prefix=".env.before-xray.", dir=BOT_DIRECTORY)
        with os.fdopen(backup_fd, "wb") as file:
            file.write(old_env)
        print(f"Копия настроек: {backup}", flush=True)
        proxy_line = re.compile(rb"^[ \t]*(?:export[ \t]+)?TELEGRAM_PROXY[ \t]*=[^\r\n]*(?:\r?\n|$)", re.M)
        new_env = proxy_line.sub(b"", old_env).rstrip(b"\r\n") + f"\nTELEGRAM_PROXY={PROXY}\n".encode()
        write_atomic(DROP_IN, BOT_ORDERING.encode(), 0o644)
        systemctl("daemon-reload")
        write_atomic(env_path, new_env, mode, owner)
        bot_changed = True
        systemctl("restart", BOT)
        time.sleep(3)
        systemctl("is-active", "--quiet", BOT)
        systemctl("enable", XRAY)
    except (Exception, KeyboardInterrupt):
        if not xray_was_enabled:
            systemctl("disable", XRAY, check=False)
        systemctl("stop", XRAY, check=False)
        for path, contents in previous_files.items():
            if contents is None:
                path.unlink(missing_ok=True)
            else:
                write_atomic(path, contents, 0o600 if path == PROFILE else 0o644)
        systemctl("daemon-reload", check=False)
        if xray_was_active:
            systemctl("start", XRAY, check=False)
        if bot_changed:
            write_atomic(env_path, old_env, mode, owner)
            systemctl("restart", BOT, check=False)
        raise

    print(f"BorzMarket использует {PROXY}. Отправьте боту /start.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path, help="Локальный Xray JSON с одним VLESS-сервером")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "Запустите скрипт на VPS от root.\n")
    try:
        apply_profile(args.profile)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Настройка не завершена. {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
