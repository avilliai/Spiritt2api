# Spiritt2api

本机 HTTP 网关。Google/Apple 登录只在首次授权或会话失效时使用你自己的普通浏览器；服务运行不启动 Playwright、不保留后台浏览器。

## 启动

```powershell
Set-Location C:\projects\Spiritt2api
python -m pip install -e ".[dev]"
python -m spiritt2api serve --host 127.0.0.1 --port 8787
```

- Base URL：`http://127.0.0.1:8787/v1`
- API key：项目 `data/api.key` 的内容；不要发到聊天或提交 Git。
- 本机启用了代理时，将 `127.0.0.1,localhost` 加入客户端的 `NO_PROXY`；下面 Python 示例用 `trust_env=False`，避免本机密钥经过代理。
- 管理密钥：`data/admin.key`，仅用于 `/admin/accounts`。
- 账号池：`data/pool.sqlite3`；会话、上传文件加密保存。备份时同时保存 `data/encryption.key`，并保护整个目录的访问权限。密钥和数据库同机保存不等于防止本机管理员读取。
- 每账号有独立、持久的设备 ID；不会通过轮换身份绕过站点验证或配额。

## 一次性导入

先用普通浏览器完成 Google/Apple 授权，再进入自己的 `https://工作区ID.spiritt.app/`。
在开发者工具 → Network 中选中该工作区的请求，复制请求头 Cookie，保存为本机单行文本 `data/workspace-cookie.txt`。
只需要 `__Host-spiritt-function=...`，PostHog/统计 Cookie 会被忽略。不需要导出 Google/Apple 的 Cookie 或密码。

```powershell
python -m spiritt2api import-cookie --provider google --origin https://example1234.spiritt.app --file data/workspace-cookie.txt
python -m spiritt2api accounts
python -m spiritt2api check-session ACCOUNT_ID
```

Apple 改用 `--provider apple`。Google 流程已实测；Apple 的导入分支有本地验证，但尚未用真实 Apple 账号测试。
只有工作区 `/api/v1/me` 返回有效身份才入池；Cookie 不会被发送到其他工作区或平台域名，也不会跟随跨域重定向。
导入后可自行删除 Cookie 文本。不要删除加密密钥。续期只调用同域官方 `/_auth/function/refresh`；续期被拒绝时必须重新授权，不能保证永久免登录。

## Dashboard：直接粘贴工作区与 Cookie

启动网关后打开 `http://127.0.0.1:8787/dashboard`。使用数据目录的 `admin.key` 登录；它与客户端的 `api.key` 是两个独立密钥。管理登录通过 HttpOnly / SameSite=Strict 会话维持 12 小时，密钥不写入 localStorage。默认只监听本机，不建议直接暴露公网。

点击「新增账号」，填写工作区根地址、完整 Cookie 头（至少包含 `__Host-spiritt-function`），以及可选的显示名称。验证真实身份后加密保存；同一邮箱重新导入会更新原账号并保留设备 ID。不需要创建或重命名 Cookie 文件。会话失效后点击「更新 Cookie」，填入同一账号的新凭据。

- **多账号轮询**：顺序轮转并持久化游标，每账号单并发；跳过暂停、失效、冷却及近期确认余额为零的账号。忙碌时最多等待 30 秒。不跨账号重放可能已计费的请求。
- **后台保活**：服务运行期间自动工作，默认 600 秒，面板可设 60–3600 秒；最多同时检查两个账号，跳过正在生成的账号。根据到期提示提前检查，失败指数退避。
- **余额查询**：总余额、付费余额、每日剩余额度及重置时间。显示上次查询快照，非逐请求实时；按钮可立即查询。
- **续期限制**：依赖上游接受当前会话，不保证永久免登录。刷新被拒绝但身份尚有效时显示警告；真正失效则退出调度，需要重新粘贴 Cookie。请勿让多个网关进程共享同一账号库。
- **验证范围**：一个真实 Google 工作区完成续期、Cookie 轮换、重新导入、余额查询和对话验证。多账号轮询、互斥和失败恢复使用模拟账号验证。Apple 真实登录仍未测试。

管理接口位于 `/admin/`，涵盖账号增删改、启停、单个或全部检查、保活设置和运行记录。客户端 API Key 不能管理账号。日志不记录 Cookie、提示词或回答正文。

本地回归检查：`python -m pytest -q`。真实上游调用可能消耗额度。

## 能力与边界

- `GET /v1/models`：读取真实上游目录，ID 如 `kay/kay-nano`。部分目录项不能在当前执行器使用；不暗中切换模型。Kay 是上游路由别名，响应的 `spiritt_upstream_model` 显示上游报告的实际模型。
- `POST /v1/chat/completions`：多轮 `messages`；每次请求独立建立上游会话并传入完整历史。不是上游原生 OpenAI 接口。
- **Function calling 是提示词协议适配，不是上游原生工具注册**：支持 `tools`、`tool_choice`、`parallel_tool_calls`、`tool_calls` 与 `tool` 结果回传。返回函数名及参数必须通过 JSON Schema 验证；不合格返回 502，不假装成功。网关不执行调用方函数。
- **图片**：支持 PNG/JPEG/WEBP/GIF 的 Base64 `image_url`，或者先上传到 `/v1/files` 后用 `file_id`。图片上传给同一工作区并原样作为附件传递。最多 8 张、每文件 10 MiB、单图 2500 万像素。
- **文件**：支持 UTF-8 文本/Markdown/CSV/JSON、可提取文字的 PDF、DOCX。先经本地解析再放入请求；PDF 不超过 100 页，总文本不超过 20 万字符。扫描 PDF 无 OCR，需提供页面图片。不支持任意远程 URL、本机路径读取、任意二进制、Excel/PPT。
- **SSE**：`stream=true` 返回兼容分块及 `[DONE]`，可带 usage；当前为收到并验证完整答案后分块，**不是实时逐 token 流**。
- **宽松参数接入**：`max_tokens`、`max_completion_tokens`、`temperature`、`top_p`、`stop`、`seed`、`response_format` 和其他附加字段不会再因白名单返回 400。当前上游没有映射的字段直接跳过，返回 `spiritt_ignored_parameters`（仅字段名）以及 `X-Spiritt-Ignored-Parameter-Count`；流式输出同样标注。跳过不代表已执行：不保证 token 上限、采样设置、JSON 模式或多个候选答案生效，每次仍返回一个结果。消息、模型名和工具定义保留必要的结构检查。
- 不注册批量账号、不绕过验证码/手机号/Google 浏览器安全校验、不购买套餐。用户自己的配额与站点限制仍生效。

## 请求示例

```python
from pathlib import Path
import httpx

root = Path.cwd()
key = (root / "data/api.key").read_text().strip()
with httpx.Client(base_url="http://127.0.0.1:8787", timeout=240, trust_env=False,
                  headers={"Authorization": "Bearer " + key}) as client:
    response = client.post("/v1/chat/completions", json={
        "model": "kay/kay-nano",
        "messages": [{"role": "user", "content": "你好"}]
    })
    response.raise_for_status()
    print(response.json()["choices"][0]["message"])
```

图片内容块：`{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}`。
文件内容块：`{"type":"file","file":{"file_id":"file-..."}}`。
文件上传采用 multipart：`file` 为文件、`purpose` 可选，接口返回 `id`。

## 测试

```powershell
python -m spiritt2api selftest
# 完整离线回归：
python -m pytest -q
```

开发环境的真实测试记录不随仓库发布；Git 仓库只包含脱敏源码、离线测试和部署模板。

## 工作区地址自动纠错

实际源码与运行数据统一位于 `C:\projects\Spiritt2api`。新增或更新账号时，工作区输入会在失焦与提交前自动规范化，后端也会再次规范化：去除外围空白和引号，缺省协议补全为 HTTPS，将 HTTP 升级为 HTTPS，移除任意数量的末尾斜杠。最终保存为 `https://example1234.spiritt.app`，请求 `/api/v1/me` 时得到 `https://example1234.spiritt.app/api/v1/me`，不会形成双斜杠。真实页面路径、查询参数、其他域名或登录信息仍然拒绝，不会静默截断。

## Linux / systemd 部署

见 [DEPLOY.md](DEPLOY.md)。运行数据、TLS 私钥和账号池不得进入 Git。

## 思考深度模型名

`GET /v1/models` 保留原始模型 ID，并根据上游 `thinkingLevels` 动态增加独立变体。
例如 `gemini-3.8-flash-minimal`、`gemini-3.8-flash-low`、`gemini-3.8-flash-medium`、
`gemini-3.8-flash-high`。完整名称如 `litellm/vertex_ai/gemini-3.8-flash-medium` 同样可用。
请求只需将 `model` 设为该名称，无需额外传 `reasoning_effort`。

后缀会映射为原始 provider/model 与真实 `reasoningEffort` 字段，并非仅改显示名称。
模型后缀优先于请求中额外的 `reasoning_effort`。不带后缀仍可使用该参数；未指定或值不支持时
采用上游声明的默认档位，默认不存在则选 low 或第一个支持的档位。响应和流式块通过
`spiritt_base_model`、`spiritt_reasoning_effort` 标明实际选用的基础模型和深度。

只为支持直接对话的模型生成变体。不猜测或硬编码各模型的档位；不同提供商有重名时不生成
有歧义的短名称，改用完整路径。原始模型名即使自带 `-high` 等结尾也不会被错误拆分。
