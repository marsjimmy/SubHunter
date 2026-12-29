"""只读检查两个 fnOS 安装包的架构、清单、前后端源码和安装脚本。"""
import argparse
import hashlib
import io
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
PY = "runtime/bin/python3.12"
ZZ = "subhunter/subhunter/tools/7zz"


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def manifest(data):
    return {key.strip(): value.strip() for line in data.decode().splitlines()
            if "=" in line and not line.startswith("#") for key, value in [line.split("=", 1)]}


def entries(archive):
    seen = set()
    for item in archive:
        if item.isdir():
            continue
        check(item.isfile() and item.name not in seen, f"无效或重复的文件 {item.name}")
        seen.add(item.name)
        yield item.name, archive.extractfile(item).read(), item.mode


def read_package(path, platform, machine):
    with tarfile.open(path, "r:gz") as outer:
        files = {name: (data, mode) for name, data, mode in entries(outer)}
    meta = manifest(files.pop("manifest")[0])
    payload = files.pop("app.tgz")[0]
    check(meta.pop("platform") == platform, f"{path} 平台声明错误")
    check(meta.pop("checksum") == hashlib.md5(payload, usedforsecurity=False).hexdigest(),
          f"{path} 内部校验失败")
    version = manifest((ROOT / "fnos/package/manifest").read_bytes())["version"]
    check(meta["appname"] == "SubHunter" and meta["version"] == version, f"{path} 应用或版本错误")
    common = {"outer/" + k: (sha(b), mode) for k, (b, mode) in files.items()}
    binaries, code = set(), {}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as inner:
        for name, data, mode in entries(inner):
            if data.startswith(b"\x7fELF"):
                check(data[4:6] == b"\x02\x01" and int.from_bytes(data[18:20], "little") == machine,
                      f"{path} 文件架构错误 {name}")
                binaries.add(name)
            if name in (PY, ZZ):
                check(mode & 0o111, f"{path} 缺少执行权限 {name}")
            if name == ZZ or name.startswith("runtime/"):
                continue
            digest = sha(data)
            common["app/" + name] = (digest, mode)
            if name.startswith("subhunter/"):
                code[name.removeprefix("subhunter/")] = digest
    check({PY, ZZ}.issubset(binaries), f"{path} 缺少 Python 或 7zz")
    return meta, common, code


def compare(label, a, b):
    diff = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
    if diff:
        print(label, "有差异")
        for name in diff:
            print("  ", name)
    return not diff


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("x64", type=Path)
    args.add_argument("arm64", type=Path)
    files = args.parse_args()
    x, xc, xs = read_package(files.x64, "x86", 62)
    a, ac, ars = read_package(files.arm64, "arm", 183)
    local = {p.relative_to(ROOT / "app").as_posix(): sha(p.read_bytes())
             for p in (ROOT / "app").rglob("*")
             if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".pyo")
             and not (p.parent == ROOT / "app/subhunter/tools" and
                      (p.name in ("7z", "7zz", "unrar") or p.name.startswith("7zz-")))}
    checks = [compare("清单", x, a), compare("两包共用文件", xc, ac),
              compare("x64 与源码", xs, local), compare("ARM64 与源码", ars, local)]
    if not all(checks):
        raise SystemExit(1)
    for name, prefix, suffix in [("后端", "subhunter/", ".py"), ("前端", "web/", "")]:
        selected = sorted(k for k in local if k.startswith(prefix) and k.endswith(suffix))
        check(selected, f"{name}文件缺失")
        content = "".join(local[k] + "  " + k + "\n" for k in selected)
        print(f"{name} {len(selected)} 个文件一致，清单 SHA-256 {sha(content.encode())}")
    print("通过。已比对清单共用字段、前后端、安装脚本、向导和配置。运行时与 7zz 按架构检查。")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, OSError, tarfile.TarError) as exc:
        raise SystemExit(f"校验失败，{exc}") from exc
