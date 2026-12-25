#!/usr/bin/env bash
# 在运行 AstrBot、MySQL 的 Docker 宿主机上执行。仅导出插件数据库，不更改表或重启容器。
set -euo pipefail
umask 077
astrbot=${ASTRBOT_CONTAINER:-astrbot}
mysql_container=${MYSQL_CONTAINER:-mysql}
dest=${BACKUP_DIR:-"$HOME/battle-report-backups"}
for tool in docker gzip sha256sum mktemp awk; do
  command -v "$tool" >/dev/null || { echo "缺少命令 $tool" >&2; exit 1; }
done
mkdir -p -- "$dest"
cd -- "$dest"
dest=$PWD
tmp=$(mktemp -d .partial.XXXXXXXX)
cleanup() {
  if [[ -n "$tmp" ]]; then
    rm -f -- "$tmp/database.sql.gz" "$tmp/SHA256SUMS"
    rmdir -- "$tmp" 2>/dev/null || :
    echo '未完成备份，请暂缓升级。' >&2
  fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

# 使用 AstrBot 的实际配置验证服务器。只返回库名、实例 UUID 和结构版本。
info=$(docker exec -i "$astrbot" python - "${ASTRBOT_CONFIG:-}" <<'PY'
import json, os, re, sys
from pathlib import Path
import pymysql

def stop(reason):
    raise SystemExit(reason)

if sys.argv[1]:
    path = Path(sys.argv[1])
else:
    root = Path(os.environ.get("ASTRBOT_ROOT") or "/AstrBot")
    paths = {p.resolve() for folder in (root / "data/config", Path("/AstrBot/data/config"))
             for p in folder.glob("*battle_report*_config.json") if p.is_file()}
    if len(paths) != 1:
        stop("未找到唯一战报配置，请用 ASTRBOT_CONFIG 指定 astrbot 容器内的配置文件路径。")
    path = paths.pop()
try:
    cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    db = cfg.get("mysql_db") or "astrbot_battle_report"
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,64}", db):
        stop("配置中的库名无效。")
    conn = pymysql.connect(host=cfg.get("mysql_host") or "127.0.0.1",
        port=int(cfg.get("mysql_port",3306)), user=cfg.get("mysql_user","root"),
        password=cfg.get("mysql_password",""), database=db,
        connect_timeout=8,read_timeout=15,autocommit=True)
    with conn, conn.cursor() as cursor:
        cursor.execute("SELECT @@server_uuid,MAX(version) FROM schema_version")
        uuid, version = cursor.fetchone()
        cursor.execute("SHOW FULL TABLES")
        tables = {row[0] for row in cursor if row[1]=="BASE TABLE"}
        required = {"matches","duels","users","player_ids","schema_version","mc_bindings"}
        if not required <= tables or not version:
            stop("数据库缺少战报表或版本信息，已停止。")
        if int(version) >= 29 and "accounts" not in tables:
            stop("数据库升级状态异常，缺少 accounts。")
        print(db,uuid,int(version))
except Exception as exc:
    stop("读取插件配置或验证数据库失败，错误类型为 " + type(exc).__name__)
PY
)
read -r db uuid version <<< "$info"
[[ $db =~ ^[a-zA-Z0-9_]+$ && $uuid =~ ^[a-fA-F0-9-]+$ && $version =~ ^[0-9]+$ ]]
echo "正在备份战报库 $db，数据库结构版本 v$version。"

# 密码只在原 MySQL 容器内读取，不写入文件或命令行参数。
docker exec -i "$mysql_container" bash -s -- "$db" "$uuid" <<'MYSQL' | gzip -c > "$tmp/database.sql.gz"
set -euo pipefail
db=$1
if [[ -n ${MYSQL_ROOT_PASSWORD_FILE:-} ]]; then
    export MYSQL_PWD="$(cat -- "$MYSQL_ROOT_PASSWORD_FILE")"
else
    export MYSQL_PWD="${MYSQL_ROOT_PASSWORD:-}"
fi
uuid=$(mysql --no-defaults -uroot --protocol=socket -Nse 'SELECT @@server_uuid')
[[ "$uuid" = "$2" ]] || { echo "容器与插件连接的 MySQL 实例不同，已停止。" >&2; exit 1; }
exec mysqldump --no-defaults -uroot --protocol=socket --default-character-set=utf8mb4 \
  --single-transaction --quick --skip-lock-tables --no-tablespaces --hex-blob \
  --set-gtid-purged=OFF --skip-column-statistics --routines --events --triggers "$db"
MYSQL
(
  cd "$tmp"
  gzip -t database.sql.gz
  gzip -dc database.sql.gz | awk -v ver="$version" '
    /^CREATE TABLE / {seen[$3]=1}
    END {
      if (!seen["`matches`"] || !seen["`duels`"] || !seen["`users`"] ||
          !seen["`player_ids`"] || !seen["`schema_version`"] || !seen["`mc_bindings`"] ||
          (ver >= 29 && !seen["`accounts`"])) exit 1
    }'
  sha256sum database.sql.gz > SHA256SUMS
  sha256sum --check SHA256SUMS
)
folder="${db}_v${version}_$(date +%Y%m%d_%H%M%S)_${tmp##*.}"
mv -T -- "$tmp" "$folder"
tmp=''
echo "备份成功，已校验压缩文件、核心表和 SHA-256。"
echo "备份目录 $dest/$folder"
echo "备份文件 $dest/$folder/database.sql.gz"
