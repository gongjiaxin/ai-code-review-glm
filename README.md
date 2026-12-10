# ai-code-review-glm 本地测试版(Windows 单机部署)

GitLab MR Webhook → git diff → 智谱 GLM 审查 → 评论写回 MR。
这是为**本地 Windows 电脑**准备的极简测试包:**一个 py + 一个 config + 本文档**,不含 Docker/Jenkins/K8S。

> 目录位置:`D:\ai-code-review-local\`(独立目录,**不是 git 仓库**,与源码仓库互不影响)。

---

## 一、文件清单

| 文件 | 说明 |
|---|---|
| `review.py` | 全部逻辑:Webhook 服务 + GLM 调用 + MR 评论(单文件) |
| `config.yaml` | 所有配置(端点 / Key / 模型 / 端口) |
| `requirements.txt` | Python 依赖清单 |
| `README.md` | 本文档 |

## 二、环境要求

1. **Python ≥ 3.10**(`python --version` 检查)
2. **git**(`git --version` 检查,需能访问公司 GitLab)
3. 安装依赖(本机此前已装过 fastapi/uvicorn/requests,只需补 pyyaml):

```powershell
pip install -r requirements.txt
```

## 三、填写配置(config.yaml)

打开 `config.yaml`,**必填 3 项**:

| 配置项 | 在哪里拿 |
|---|---|
| `zai.api_key` | 智谱控制台 https://bigmodel.cn → API Keys |
| `gitlab.token` | GitLab → 用户头像 → Preferences → Access Tokens → 勾选 `api` + `read_repository` |
| `gitlab.webhook_secret` | 自己随便编一个随机串,后面配 Webhook 时填**同一个值** |

**端点按 Key 类型二选一**(改 `zai.base_url`):

| 你的 Key 类型 | base_url |
|---|---|
| 标准模型 API Key(按 token 计费) | `https://open.bigmodel.cn/api/paas/v4`(默认) |
| **GLM Coding Plan 套餐 Key** | `https://open.bigmodel.cn/api/coding/paas/v4` |

> Coding Plan 提示:套餐可用模型 `glm-5.3-flash` / `glm-5.3` / `glm-5.4`;官方条款约定套餐额度限"指定工具",自建服务请部署后到「财务 → 费用明细」实测额度是否抵扣,不抵扣就换标准 Key(代码不用改)。

其余可选项:`zai.model`(模型名)、`server.port`(端口,默认 8000)、`server.allowed_projects`(项目白名单)、`server.diff_max_chars`。

## 四、启动

```powershell
cd D:\ai-code-review-local
python review.py
```

看到这样的输出即启动成功:

```
✅ 配置加载成功: config.yaml
   端点:  https://open.bigmodel.cn/api/paas/v4
   模型:  glm-5.3-flash
   监听:  http://0.0.0.0:8000
INFO:     Uvicorn running on http://0.0.0.0:8000 (Press CTRL+C to quit)
```

改端口:`python review.py --port 9000`;换配置:`python review.py --config D:\xxx\my.yaml`。
停止:窗口里按 `Ctrl + C`。

## 五、验证服务

**1)健康检查**(新开一个终端):

```powershell
curl http://127.0.0.1:8000/healthz
# 期望: {"status":"ok",...}
```

**2)模拟一次 Webhook(实例)** —— 把 3 个占位换成你的真实值:

PowerShell 版(推荐,转义省心):

```powershell
$body = @{
  object_kind   = "merge_request"
  project       = @{ id = 123; path_with_namespace = "your-group/your-repo" }
  object_attributes = @{
    iid            = 1
    action         = "open"
    source_branch  = "feature-test"
    target_branch  = "main"
    last_commit    = @{ id = "替换成真实commitSHA" }
  }
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Uri "http://127.0.0.1:8000/webhook" `
  -Method Post -ContentType "application/json" `
  -Headers @{ "X-Gitlab-Token" = "改成你config里的webhook_secret" } `
  -Body $body
```

curl.exe 版(cmd 里跑):

```bat
curl -X POST http://127.0.0.1:8000/webhook ^
  -H "Content-Type: application/json" ^
  -H "X-Gitlab-Token: 改成你config里的webhook_secret" ^
  -d "{\"object_kind\":\"merge_request\",\"project\":{\"id\":123,\"path_with_namespace\":\"your-group/your-repo\"},\"object_attributes\":{\"iid\":1,\"action\":\"open\",\"source_branch\":\"feature-test\",\"target_branch\":\"main\",\"last_commit\":{\"id\":\"真实commitSHA\"}}}"
```

**3)查看任务状态:**

```powershell
curl http://127.0.0.1:8000/tasks
```

服务窗口会实时打印:克隆 → diff → GLM 调用 → 写评论 的全过程日志。

## 六、接真实 GitLab Webhook

1. 确认运行服务的电脑 IP(公司内网可达):`ipconfig` 看 IPv4 地址,如 `192.168.1.50`;
2. 首次监听可能弹 **Windows 防火墙**授权框,勾选"专用网络"点允许;若弹不出来手动放行:
   ```powershell
   netsh advfirewall firewall add rule name="ai-review-8000" dir=in action=allow protocol=TCP localport=8000
   ```
3. GitLab 项目 → **Settings → Webhooks** → Add webhook:
   - **URL**: `http://192.168.1.50:8000/webhook`(换成你的 IP)
   - **Secret token**: 与 `config.yaml` 的 `webhook_secret` 完全一致
   - **Trigger**: 只勾 `Merge request events`
4. 点 **Test → Merge request events**,期望返回 `HTTP 200`;同时去目标 MR 看 🤖 审查评论。

## 七、工作流程说明

- 收到 MR 事件 → 校验 `X-Gitlab-Token` → 立即返回 `200`(GitLab 不超时),审查在后台进行;
- 同一个 MR 同一个 commit 不会重复审查(内存去重,重启服务后清零);
- 拉取方式:带令牌临时克隆仓库 → `git merge-base` 取目标分支与 MR 的最近共同祖先 → 生成 diff(过长自动截断)→ 发给 GLM → 评论写回 MR;
- 失败也会在 MR 里留一条 `❌ 审查失败` 评论,便于排障。

## 八、常见问题

| 现象 | 排查 |
|---|---|
| 启动报缺少配置 | 检查 `gitlab.url/token/webhook_secret` 是否都填了;token 也可用环境变量 `GITLAB_TOKEN` 提供 |
| 启动时提示未配置 api_key | 只填了 GitLab 没填智谱,Webhook 能收但审查会失败;填上 `zai.api_key` 后重启 |
| Webhook 返回 401 | GitLab 里填的 Secret 与 `config.yaml` 的 `webhook_secret` 不一致 |
| 审查失败:认证失败 clone | `gitlab.token` 无效或缺 `read_repository` 权限 |
| 审查失败:GLM 401 | Key 无效;或 Key 类型与 `base_url` 不匹配(Coding Key 必须用 `.../coding/paas/v4`) |
| 端口被占用 | 换端口启动 `python review.py --port 9000`,或 `netstat -ano \| findstr 8000` 找到占用进程 |
| GitLab Test 连不上 | 本机防火墙没放行 8000,或 GitLab 服务器访问不到你的内网 IP |
| 评论里是乱码 | 终端编码问题不影响功能;MR 页面看到的评论是正常 UTF-8 |

## 九、与正式版(K8S)的关系

本地版与 `d:\git\ai-code-review-glm`(仓库正式版)的**审查逻辑、Prompt、GLM 调用格式完全一致**,只是部署形态不同:

| | 本地测试版 | 正式版 |
|---|---|---|
| 运行方式 | `python review.py` | Docker + Jenkins + K8S |
| 配置来源 | `config.yaml` | K8S Secret 环境变量 |
| 适用场景 | 个人验证、调试 Prompt | 团队长期服务 |

本地调通后,把验证过的参数(Key/端点/模型/secret)填进正式版的 `deploy/k8s-deployment.yaml` 即可上线。
