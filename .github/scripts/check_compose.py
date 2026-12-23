"""校验开发、部署配置的职责边界，不启动服务或输出凭据。"""
import json
import subprocess


def config(mode):
    return json.loads(subprocess.check_output([
        "docker", "compose", "--project-directory", ".", "-f", "docker/compose.yaml", "-f",
        f"docker/compose.{mode}.yaml", "config", "--format", "json"
    ]))["services"]


def main():
    dev, deploy = config("dev"), config("deploy")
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
