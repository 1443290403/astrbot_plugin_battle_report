"""将当前 Git 提交打包为 PRIDE AND SOUL 离线工具，参数为输出目录。"""

import argparse
import base64
import io
from pathlib import Path
import re
import subprocess
import zipfile


def build(output_dir: Path) -> Path:
    repo = Path(__file__).resolve().parents[1]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    # 模板和版本信息来自同一提交。内置底纹由用户原画替换，不保留同名条目。
    package = subprocess.check_output(
        ["git", "archive", "--format=zip", revision, "--", ".", ":!assets/duelist_crest.png"],
        cwd=repo,
    )
    with zipfile.ZipFile(io.BytesIO(package)) as source:
        template = source.read("scripts/pride_and_soul.html").decode()
        metadata = source.read("metadata.yaml").decode()
    version = re.search(r"^version: *([0-9]+\.[0-9]+\.[0-9]+) *$", metadata, re.MULTILINE)
    if not version:
        raise ValueError("metadata.yaml 中未找到插件版本号")
    number = version.group(1)
    page = (template.replace("{{VERSION}}", number)
            .replace("{{BINARY_PRESENT}}", "ready")
            .replace("{{BINARY}}", base64.b64encode(package).decode("ascii")))
    output_dir.mkdir(parents=True, exist_ok=True)
    dest = output_dir / f"Pride-and-Soul-{number}.zip"
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as output:
        output.writestr("Pride-and-Soul.html", page)
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path)
    print(build(parser.parse_args().output_dir))
