# Agent 服务（当前开发版）

当前受支持的对话服务是 `Agent.api_v1`（传输层）+ `Agent.bootstrap`（组合根）承载的 canonical Harness。旧 `Agent.api`、`Agent.agent`、`Agent.tools` 与旧会话/记忆运行栈已退役；不要按仓库历史文档启动或导入它们。架构、配置和启动细节见 [`docs/v1.0/`](docs/v1.0/README.md)。

## 启动

在仓库根目录、项目 Conda 环境已激活后运行：

```powershell
python -m Agent.bootstrap.dev_server
```

默认监听 `127.0.0.1:8010`。HTTP 文档为 `http://127.0.0.1:8010/api/v1/docs`，健康探针为 `http://127.0.0.1:8010/api/v1/health/live` 与 `http://127.0.0.1:8010/api/v1/health/ready`。本地身份与前端代理配置见根目录和 `backend/` 的当前开发说明。

## 模型选择

模型计算与前端展示分开配置：`LLM_ENABLE_THINKING` 留空采用通道默认，`0` 发送 `thinking.type=disabled`，`1` 发送 `enabled`；只用于支持该参数的通道。`AGENT_STREAM_THINKING` 仅控制是否投影思考通道，关闭展示不会关闭模型计算，也不删除工具续传所需的私有协议。配置修改后重启服务。当前方舟经济版ID及真实开关探针见[思考控制记录](docs/v1.0/06-实施执行/Harness模型思考控制-实施记录.md)。

canonical Harness 由 `Agent/runtime/model_provider.py` 创建模型，并读取唯一的 `LLM_*` 配置。对话服务与图谱维护命令是否使用模型，取决于各自命令的实现；不要假设所有图谱/RAG维护脚本都会调用 LLM。`LLM_BASE_URL` 对已登记厂商可留空并使用共享地址表；自定义 OpenAI-compatible 服务必须填写该地址。

示例：

```dotenv
LLM_PROVIDER=dashscope
LLM_API_KEY=在本地环境中配置
LLM_BASE_URL=
LLM_MODEL=qwen3.7-flash
LLM_TEMPERATURE=0.7
LLM_MAX_TOKENS=4096
```

切换厂商或模型时修改同一组键并重启 Agent 服务。支持的厂商默认地址见 [`core/llm_defaults.py`](core/llm_defaults.py)。测试通过注入 fake/mock transport 验证配置与请求，不会因测试而调用真实模型。不要把本地 `.env`、密钥或真实对话写入仓库。

## 当前能力边界

- API、Harness、Thread/Transcript、旅行规划与报告代码属于当前 v1 实现。
- 图谱查询、RAG 与知识图谱构建/同步资产按新版知识能力和独立维护入口使用；删除旧聊天运行栈不等于清理 Neo4j、Chroma、MySQL 或语料数据。
- 天气、地理编码、路线与联网搜索能力通过新版工具/provider 契约按实际装配情况启用；环境中有密钥不代表某项能力已装配或已验证可达。
- PDF 旧生成链已退役；当前报告交付边界以 v1 规格及“我的规划”实现为准。

## 测试

测试目录与环境要求见 [`tests/README.md`](tests/README.md)。常用默认回归门：

```powershell
python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false
```
