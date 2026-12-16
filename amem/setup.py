"""Interactive configuration for the existing model adapter; no network requests."""

import argparse
import getpass
import json
import os
from amem.file_io import open_regular
import stat
import sys
import tempfile
import warnings
from pathlib import Path

from amem.llm import ModelError, _model_config_path, _validate_base


def _load_owned_regular(path):
    try:
        if os.name == "nt":
            from amem.win_private import check
            check(path)
        fd = open_regular(path)
    except FileNotFoundError:
        return None, {}
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_uid != os.getuid()) or info.st_nlink != 1:
            raise ModelError("拒绝读取非本人独占的普通配置文件")
        old = json.loads(stream.read(65537))
        if not isinstance(old, dict):
            raise ModelError("现有 llm.json 不是 JSON 对象")
        return (info.st_dev, info.st_ino, info.st_mtime_ns), old


def _write_config(path, expected, config):
    config_dir = path.parent
    if os.name == "nt":
        from amem.win_private import ensure_dir
        ensure_dir(config_dir)
    else:
        config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if config_dir.resolve() != config_dir:
        raise ModelError("拒绝写入经过符号链接的配置目录")
    info = config_dir.stat()
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ModelError("配置目录必须归当前用户所有，且不能允许组或其他人写入")
    if os.name == "nt":
        from amem.win_private import create_private
        from uuid import uuid4
        temporary = config_dir / (".llm-" + uuid4().hex)
        fd = create_private(temporary)
    else:
        fd, temporary = tempfile.mkstemp(prefix=".llm-", dir=config_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if os.name == "nt":
                from amem.win_private import check
                check(Path(temporary))
            else:
                os.fchmod(stream.fileno(), 0o600)
            json.dump(config, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        current, _ = _load_owned_regular(path)
        if current != expected:
            raise ModelError("配置已被其他进程更改；未覆盖，请重试")
        if expected is None:
            os.link(temporary, path)
        else:
            os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _setup_es():
    from amem.elastic import ElasticConfigError, _validate_base_url
    from amem.local_es import _ALLOWED_URL, _credential, _validate_profile

    home = Path.home().resolve()
    path = home / ".local/share/amem-es/client.json"
    try:
        if path.parent.resolve() != path.parent:
            raise ModelError("拒绝使用经过符号链接的配置目录")
        old = _credential(home) or {}
        expected, disk = _load_owned_regular(path)
        if disk != old:
            raise ModelError("配置已变更，请重试")
        default_url = old.get("url", _ALLOWED_URL)
        target = _validate_base_url(input("ES URL（回车保留现有地址；仅本机地址）：").strip() or default_url)
        previous_user = old.get("username", "elastic")
        user = input("ES 用户名（回车保留，首次默认 elastic）：").strip() or previous_user
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("ES 密码（不回显，回车保留同一地址和用户的凭证）：")
        if password:
            config = _validate_profile({"url": target, "username": user, "password": password})
        elif old and target == default_url and user == previous_user:
            print("已保留现有 ES 配置。")
            return 0
        else:
            raise ModelError("首次配置或变更地址／用户名时，请输入密码")
        _write_config(path, expected, config)
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("\n配置已取消；未写入。", file=sys.stderr)
        return 2
    except (OSError, ValueError, UnicodeError, ElasticConfigError, ModelError):
        print("ES 配置未保存：请检查同机 URL、用户名、密码与配置文件权限。", file=sys.stderr)
        return 2
    print("已保存本机 ES 配置（未联网测试）。显式 AMEM_ES_URL 环境变量优先。")
    return 0


def main(argv):
    parser = argparse.ArgumentParser(
        prog="amem setup",
        description="交互设置 OpenAI 兼容模型或本机 Elasticsearch。只写本机配置，不联网测试。",
        epilog="非交互：用进程环境提供 AMEM_LLM_BASE_URL、AMEM_LLM_MODEL、AMEM_LLM_API_KEY；请通过密钥管理器注入密钥，不要把它放在命令行。",
    )
    parser.add_argument("target", nargs="?", choices=("llm", "es"))
    args = parser.parse_args(argv)
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        print(parser.epilog if args.target != "es" else "需要交互终端；不会从管道读取密码。", file=sys.stderr)
        return 2
    target = args.target
    if target is None:
        try:
            choice = input("配置项：1) 模型（LLM）  2) Elasticsearch（URL／用户名／密码） [1]：").strip() or "1"
        except (EOFError, KeyboardInterrupt):
            print("\n配置已取消；未写入。", file=sys.stderr)
            return 2
        target = {"1": "llm", "llm": "llm", "2": "es", "es": "es"}.get(choice.lower())
        if target is None:
            print("请选择 1 或 2；未写入。", file=sys.stderr)
            return 2
    if target == "es":
        return _setup_es()
    path = _model_config_path()
    try:
        if path.parent.resolve() != path.parent:
            raise ModelError("拒绝使用经过符号链接的配置目录")
        expected, old = _load_owned_regular(path)
        if expected is not None and input("检测到现有模型配置，确认重新配置？(y/N) ").strip().lower() != "y":
            print("已保留现有配置。")
            return 0
        print("提供方：1) Moark  2) 其他 OpenAI 兼容接口（含本机服务）")
        provider = input("选择 [2]：").strip() or "2"
        if provider not in {"1", "2"}:
            raise ModelError("请选择 1 或 2")
        if provider == "1":
            base_default = "https://api.moark.com/v1"
        else:
            base_default = str(old.get("base_url") or "")
        # Do not display any previous raw settings; they may contain a secret.
        base = (input("API Base URL（回车使用现有地址或所选提供方的默认值）：").strip() or base_default).rstrip("/")
        _validate_base(base)
        if base.endswith("/chat/completions"):
            raise ModelError("请输入 API Base URL，不要包含 /chat/completions")
        model = input("模型名（回车保留现有值）：").strip() or str(old.get("model") or "").strip()
        if not model or len(model) > 300 or any(ord(char) < 32 for char in model):
            raise ModelError("请输入有效模型名")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            supplied = getpass.getpass("API Key（不回显；留空不设置新密钥）：").strip()
        if supplied and (len(supplied) > 8192 or any(not 33 <= ord(c) < 127 for c in supplied)):
            raise ModelError("API Key 格式无效")
        if supplied:
            key = supplied
        elif base == str(old.get("base_url") or "").strip().rstrip("/"):
            key = old.get("api_key", "")
        else:
            key = ""
        config = dict(old, base_url=base, model=model)
        config.pop("api_key", None)
        if isinstance(key, str) and key:
            config["api_key"] = key
        _write_config(path, expected, config)
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("\n配置已取消；未写入。", file=sys.stderr)
        return 2
    except ModelError as exc:
        print(f"配置未保存：{exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, UnicodeError):
        print("配置未保存：配置文件无法安全读取或写入。", file=sys.stderr)
        return 2
    print("已保存本机模型配置（未联网测试）。AMEM_LLM_* 环境变量优先。")
    return 0
