#!/usr/bin/env bash
# 用途：deploy.sh <既有部署目录> <git-sha> <web-镜像摘要> <compose-project> [compose-service]
set -euo pipefail

die() { printf '%s\n' "$*" >&2; exit 1; }
[[ $# -eq 4 || $# -eq 5 ]] || die '需要部署目录、Git SHA、前端镜像摘要、Compose 项目名（及可选服务名）'
deploy_dir=$1
release_sha=$2
web_image=$3
project=$4
service=${5:-xyzw}
[[ "$deploy_dir" =~ ^/[a-zA-Z0-9_./-]+$ && "$deploy_dir" != / ]] || die '部署目录必须是绝对路径'
[[ "$release_sha" =~ ^[a-f0-9]{40}$ ]] || die 'Git SHA 无效'
[[ "$project" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die 'Compose 项目名无效'
[[ "$service" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || die 'Compose 服务名无效'
[[ "$web_image" =~ ^(ghcr\.io|[a-z0-9-]+\.[a-z0-9-]+\.(personal\.)?cr\.aliyuncs\.com)/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$ ]] || die '发布镜像必须使用 GHCR 或阿里云 ACR 的摘要引用'
[[ -d "$deploy_dir" ]] || die '部署目录不存在'
deploy_dir=$(cd -- "$deploy_dir" && pwd -P)
release_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[[ "$release_dir" == "$deploy_dir/.deploy/releases/"* ]] || die '请从 .deploy/releases 中执行发布包'
release_id=${release_dir##*/}
[[ "$release_id" =~ ^[a-zA-Z0-9_-]+$ ]] || die '发布目录名称无效'
for file in docker-compose.release.yml docker/nginx.conf; do
  [[ -f "$release_dir/$file" ]] || die "发布包缺少 $file"
done
chmod 644 "$release_dir/docker/nginx.conf"
command -v docker >/dev/null || die '服务器缺少 Docker'
command -v flock >/dev/null || die '服务器缺少 flock（Linux util-linux）'
docker compose version >/dev/null
docker compose up --help | grep -q -- --wait-timeout || die '需要支持 --wait-timeout 的 Docker Compose v2'

umask 077
mkdir -p "$deploy_dir/.deploy/history"
exec 9>"$deploy_dir/.deploy/deploy.lock"
flock -n 9 || die '已有发布正在进行，请稍后重试'

# 只接管指定项目现有的 web 容器，拒绝误建重复实例或切换到其他项目。
mapfile -t containers < <(docker ps -aq --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$service")
[[ ${#containers[@]} -eq 1 ]] || die "项目 $project 下应恰有一个既有 $service 容器（实际 ${#containers[@]} 个），请核对 DEPLOY_PROJECT/DEPLOY_PATH"
container=${containers[0]}
actual_project=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$container") || die "无法读取容器 $container 的项目标签"
actual_service=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$container") || die "无法读取容器 $container 的服务标签"
[[ "$actual_project" == "$project" && "$actual_service" == "$service" ]] || die "容器 $container 所属项目或服务与预期不一致，停止发布"
previous_web=$(docker inspect --format '{{.Image}}' "$container")
[[ "$previous_web" =~ ^sha256:[a-f0-9]{64}$ ]] || die '无法记录当前镜像'

export RELEASE_WEB_IMAGE="$web_image"
export RELEASE_NGINX_CONFIG="$release_dir/docker/nginx.conf"
export GIT_SHA="$release_sha"
compose=(docker compose --project-name "$project" --project-directory "$deploy_dir")
if [[ -f "$deploy_dir/.env" ]]; then
  compose+=(--env-file "$deploy_dir/.env")
elif [[ -f "$deploy_dir/.env.docker" ]]; then
  compose+=(--env-file "$deploy_dir/.env.docker")
fi
compose+=(-f "$release_dir/docker-compose.release.yml")

# config 只验证，不输出包含密钥的展开配置。镜像拉取成功后才允许更新。
"${compose[@]}" config --quiet
printf '拉取版本 %s 的前端镜像\n' "$release_sha"
"${compose[@]}" pull "$service"

# 仅保存非敏感发布信息；旧镜像 ID 防止标签被后续构建覆盖。
history="$deploy_dir/.deploy/history/$release_id.env"
{
  printf 'RELEASE_WEB_IMAGE=%s\n' "$previous_web"
} > "$history"

printf '更新 %s 容器，期间服务会短暂中断\n' "$service"
"${compose[@]}" stop "$service"
if ! "${compose[@]}" up -d --no-build --pull never --force-recreate --wait --wait-timeout 180 "$service"; then
  printf '发布失败，保留现场。旧镜像记录：%s\n' "$history" >&2
  "${compose[@]}" ps
  exit 1
fi
printf '%s\n' "$release_dir" > "$deploy_dir/.deploy/current.release.tmp"
mv -f "$deploy_dir/.deploy/current.release.tmp" "$deploy_dir/.deploy/current.release"
printf '发布成功：%s\n' "$release_sha"
