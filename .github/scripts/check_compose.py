"""校验开发、部署配置的职责边界，不启动服务或输出凭据。"""
import json
import subprocess
from pathlib import Path


def config(mode):
    return json.loads(subprocess.check_output([
        "docker", "compose", "--project-directory", ".", "-f", "docker/compose.yaml", "-f",
        f"docker/compose.{mode}.yaml", "config", "--format", "json"
    ]))


def check_catalog(services):
    # 只共享快照目录。原始包和备份仅供一次性维护命令使用。
    data = (Path.cwd() / "data").resolve()
    required = {
        ("backend", "/catalog"): (data / "snapshot", False),
        ("agent", "/catalog"): (data / "snapshot", True),
        ("init-permissions", "/writable/catalog"): (data / "snapshot", False),
        ("init-permissions", "/writable/backups"): (data / "backups", False),
    }
    for name, service in services.items():
        if name in {"agent", "backend"}:
            if service["environment"].get("AGENT_CATALOG_SNAPSHOT") != "/catalog/published.json":
                raise SystemExit(f"{name} 快照路径不符")
        for volume in service.get("volumes", []):
            if volume["type"] != "bind":
                continue
            source = Path(volume["source"]).resolve()
            key = (name, volume["target"])
            if key in required:
                if (source, bool(volume.get("read_only"))) != required.pop(key):
                    raise SystemExit(f"{name} 业务资料挂载路径或权限不符")
            elif source == data or data in source.parents or source in data.parents:
                raise SystemExit(f"{name} 不应挂载本地业务资产目录或其父级")
    if required:
        raise SystemExit(f"缺少业务资料挂载 {list(required)}")


def main():
    development, deployment = config("dev"), config("deploy")
    dev, deploy = development["services"], deployment["services"]
    for key in ("mysql-data", "neo4j-data", "minio-data"):
        if development["volumes"][key]["name"] == deployment["volumes"][key]["name"]:
            raise SystemExit(f"{key} 开发与部署需使用独立数据卷")
    for services in (dev, deploy):
        check_catalog(services)
    for name in ("agent", "backend"):
        if "build" not in dev[name] or not dev[name].get("ports"):
            raise SystemExit(f"开发配置缺少 {name} 的首次构建或调试入口")
    for name, service in deploy.items():
        if "build" in service:
            raise SystemExit("部署配置只能使用已构建镜像")
        if name != "nginx" and service.get("ports"):
            raise SystemExit(f"部署配置不能发布 {name} 的调试端口")
        forbidden = ("/app/Agent/api_v1", "/app/backend/heritage_api", "/srv/frontend")
        if any(v.get("type") == "bind" and v["target"].startswith(forbidden)
               for v in service.get("volumes", [])):
            raise SystemExit(f"部署配置不能挂载 {name} 的应用源码")
    if deploy["backend"].get("environment", {}).get("DJANGO_SETTINGS_MODULE") != "heritage_project.settings":
        raise SystemExit("部署配置必须显式固定 DJANGO_SETTINGS_MODULE=heritage_project.settings")
    if deploy["backend"].get("environment", {}).get("DISABLE_LOGIN_RATE_LIMIT") != "False":
        raise SystemExit("部署配置必须强制 DISABLE_LOGIN_RATE_LIMIT=False")
    frontend = {v["target"] for v in dev["nginx"].get("volumes", [])
                if v["target"].startswith("/srv/frontend")}
    if "/srv/frontend" in frontend:
        raise SystemExit("开发站点不得挂载包含样稿和本机文件的整个前端目录")
    print("开发构建、调试端口与部署输入边界检查通过")


if __name__ == "__main__":
    main()
