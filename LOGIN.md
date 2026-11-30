# Google / Apple：普通浏览器授权

Google 可能拒绝自动化浏览器登录。当前 `login` 命令不再启动 Playwright、嵌入式浏览器或调试端口，也不注入指纹、改写安全设置。

在项目目录运行：

```powershell
python -m spiritt2api login --provider google
# 或：python -m spiritt2api login --provider apple
```

这只用系统默认浏览器打开 Spiritt 登录页。自行点击对应的 Google/Apple 按钮并完成授权。不向程序提供 Google/Apple 密码。若服务仍要求验证手机号，应遵循其要求，不绕过。

## 一次性保存 Spiritt 会话

**如果已经进入 `*.spiritt.app` 工作区，优先使用 Cookie 导入，不需要 HAR：**
将该工作区请求头内的单行 Cookie 保存到本机 `data/workspace-cookie.txt`，执行：

```powershell
python -m spiritt2api import-cookie --provider google --origin https://example1234.spiritt.app --file data/workspace-cookie.txt
```

只提取 `__Host-spiritt-function`；在同一工作区域名查询 `/api/v1/me` 后才加密保存。不要把 Google/Apple 密码或 Cookie 交给本程序。
下面的 HAR 方式仅用于平台主站会话，并非工作区 Cookie 的必需步骤。

1. **完成授权、回到 `workspaces.spiritt.ai` 后**，再打开开发者工具的 Network（网络）面板。不要从 Google/Apple 登录开始记录。
2. 清空网络记录并刷新 Spiritt 页面，确认出现状态 200 的 `/api/v1/me` 请求。
3. 按浏览器提供的功能，把此时的 Spiritt 网络记录导出为带 Cookie 的 HAR，保存到本机 `data/spiritt-session.har`。默认脱敏 HAR 不包含登录 Cookie，无法用于会话导入。
4. 在项目目录运行：

```powershell
python -m spiritt2api import-har --provider google --file data/spiritt-session.har
```

Apple 登录改用 `--provider apple`。

导入器只采用成功的、精确域名为 `workspaces.spiritt.ai` 的 `/api/v1/me` 请求内 Cookie 和 User-Agent；不重放 HAR 中的其他请求，不保存 Google/Apple Cookie，不上传 HAR。它会重新通过 HTTP 查询 Spiritt 身份，验证成功后才加密入池。`provider` 是操作员提供的来源标签，不代表单独验证了第三方身份提供商。

**HAR 含会话凭据，相当于登录钥匙。不要发到聊天、提交 Git 或分享给他人。** 导入完成后可自行删除本机临时 HAR。`data/` 已被 Git 忽略。未完成授权/导入不算入池成功；网站 onboarding、手机号验证及额度限制仍由网站决定。

参考官方说明：
- Google：`https://support.google.com/accounts/answer/7675428`
- Edge HAR 导出：`https://learn.microsoft.com/en-us/microsoft-edge/devtools/network/reference`
