"""将 uv 解析的目标平台 wheel 哈希导出成 pip 可离线复核的安装清单。"""

import subprocess
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main():
    with tempfile.TemporaryDirectory() as directory:
        result = Path(directory) / "pylock.toml"
        subprocess.run(
            [
                "uv",
                "--no-config",
                "pip",
                "compile",
                "--quiet",
                "--no-build",
                "--default-index",
                "https://pypi.org/simple",
                "--python-version",
                "3.13.18",
                "--python-platform",
                "x86_64-manylinux_2_36",
                "--overrides",
                "overrides.txt",
                "requirements.in",
                "-o",
                str(result),
            ],
            cwd=HERE,
            check=True,
        )
        packages = tomllib.loads(result.read_text())["packages"]
    lines = [
        "# 由 python deploy/lock.py 生成，仅用于 CPython 3.13 / Debian 12 / amd64。"
    ]
    for package in packages:
        hashes = sorted({w["hashes"]["sha256"] for w in package["wheels"]})
        if not hashes:
            raise ValueError(f"{package['name']} 未得到唯一平台的二进制安装清单")
        pins = " ".join(f"--hash=sha256:{digest}" for digest in hashes)
        marker = f" ; {package['marker']}" if "marker" in package else ""
        lines.append(f"{package['name']}=={package['version']}{marker} {pins}")
    (HERE / "linux-amd64.lock").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
