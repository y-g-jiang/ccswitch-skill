# 桌面端模型菜单、本地路由与代理

这份文档解决一类问题：**配置文件明明对，但 Codex 桌面版的模型菜单是空的 / 显示"自定义" / 切换模型不生效 / 应用报 502。**

（文中示例用 moyuu 的 Gemini 渠道与 GPT 渠道，密钥统一写 `sk-REPLACE_ME`。这些结论是 2026-11 在 Codex 26.1117.4957.0 上实测得到的。）

---

## 1. 模型菜单的三个闸门

Codex 桌面版只有在**同时**满足下面三条时，才用内置模型表渲染"模型菜单"（GPT-6.2 Sol、6.1 Sol、6 Astra … 那种可点列表）：

| 闸门 | 要求 | 不满足时 |
|---|---|---|
| provider 的 `name` | 必须是 **`"OpenAI"`** | 退化成"自定义"模式，菜单里没有内置模型 |
| `base_url` | **不能是回环地址**（`127.0.0.1` / `localhost`） | 退化成"自定义"模式 |
| `model_catalog_url`（若配置了） | 必须返回**非空**列表 | 退化成"自定义"模式 |

实测对照：

| provider 块 | 菜单表现 |
|---|---|
| `name="OpenAI"` + `base_url=https://chenxiapi.com` | ✅ 正常，11 个内置模型可点 |
| `name="晨夕API"` / `"moyuu"` + 远端 base_url | ❌ 显示"自定义 极高"，菜单空 |
| `name="OpenAI"` + `base_url=http://127.0.0.1:8790/v1` | ❌ 显示"自定义" |
| `name="OpenAI"` + 远端 base_url + `model_catalog_url` 返回空 `[]` | ❌ 显示"自定义" |

**结论**：想保留桌面端的模型菜单，就别改 `name`、别把 `base_url` 指到本机；想让应用走非内置模型，就必须接受"自定义"这个显示。

> 注意：菜单显示"自定义"**不代表请求发错**。应用实际发的是请求体里的 `model` 字段，由 provider 的 `base_url` 决定去哪。要核实真实走向，用路由日志或 rollout 文件（见 §5）。

---

## 2. 本地路由：让"选模型"等于"选供应商"

### 2.1 结构

```
Codex 桌面版 / CLI ──► http://127.0.0.1:8790/v1（本地路由）
                          ├─ gemini*            → 中转 A 的 Gemini key
                          ├─ gpt-6-luna（别名）  → 改写成 gemini-4-neon → 中转 A 的 Gemini key
                          └─ 其它（gpt-*）       → 中转 B 的 GPT key
```

好处：

- Codex 的 provider 只配一次，之后"换供应商"只是换模型名；
- 两套 key 互不干扰；
- 可以在路由里加**重试**，吸收中转的间歇性 5xx。

代价：

- 应用依赖这个本地进程（要开机自启）；
- 因为 `base_url` 是回环地址，模型菜单会显示"自定义"（§1）；
- 多一跳，日志必须能查（否则出问题无从下手）。

### 2.2 Codex 侧配置

```toml
model_provider = "custom"
model = "gpt-6.1-sol"          # 默认模型；想默认谷歌就写 gemini-4-neon

[model_providers.custom]
name = "OpenAI"                 # 必须（桌面端菜单/能力门控都按它判断）
base_url = "http://127.0.0.1:8790/v1"
model_catalog_url = "http://127.0.0.1:8790/v1/models"
wire_api = "responses"
requires_openai_auth = true
```

`auth.json` 里放任意一个有效 key（`requires_openai_auth = true` 要求非空），路由会用自己的 key 覆盖 `Authorization`。

### 2.3 路由配置（`router_config.json`）

```json
{
  "listen": "127.0.0.1:8790",
  "routes": [
    { "match": ["gemini"], "base": "https://relay.example.com/v1",
      "key": "sk-REPLACE_ME_GEMINI", "name": "relay-gemini",
      "models": ["gemini-4-neon", "gemini-4-carbon"] },
    { "match": ["gpt-6-luna"], "as": "gemini-4-neon",
      "base": "https://relay.example.com/v1", "key": "sk-REPLACE_ME_GEMINI",
      "name": "relay-gemini-alias", "models": [] },
    { "match": ["*"], "base": "https://relay.example.com/v1",
      "key": "sk-REPLACE_ME_GPT", "name": "relay-gpt",
      "models": ["gpt-6.1-sol", "gpt-6-astra"] }
  ]
}
```

- `match` 按模型名**前缀**匹配，`"*"` 必须放最后。
- `as`：命中后把请求体里的 `model` 改写掉（别名路由）。别名路由 `models: []` 时不对外暴露任何模型，避免污染目录。
- 路由顺序即优先级。

### 2.4 重试（必须做）

中转的渠道是间歇性的：同一个请求第一次 `500 分组下模型可用渠道不存在（retry）`，20 秒后重发就 `200`。

路由脚本对 **429 / 500 / 502 / 503 / 504 和连接错误**最多重试 4 次（退避 1.5s / 3s / 4.5s），全部失败才向 Codex 返回 `502`（JSON 体，而不是 HTML——HTML 会让 Codex 显示 "Unknown error"）。

### 2.5 日志核实

每次请求一行：

```
20:41:15 POST gemini-4-neon  -> relay-gemini try1 HTTP 500 9582ms {...}
20:41:43 POST gemini-4-neon  -> relay-gemini HTTP 200 37780ms chunks=1
20:53:35 POST gemini-4-carbon -> relay-gemini HTTP 200 17967ms chunks=1
```

- `tryN` 表示第几次尝试；
- `chunks=0` 说明流被客户端提前断开；
- 应用侧请求的 `User-Agent` 是 `Codex Desktop/<version>`，CLI 是 `codex_cli_rs/<version>`，可据此区分是谁发的。

---

## 3. 系统代理劫持回环地址（502 真凶）

### 3.1 症状

- 应用报 `unexpected status 502 Bad Gateway: Unknown error, url: http://127.0.0.1:8790/v1/responses`
- 本地路由的日志里**一条 HIT 都没有**（请求根本没到）
- 路由本身 `curl http://127.0.0.1:8790/v1/models` 是 200

### 3.2 原因

Codex 的 HTTP 客户端会走系统代理（Clash / v2ray 等）。如果代理规则没有把 `127.0.0.0/8` 直连，请求会被转发到**远端节点**，远端当然连不到你本机的 8790，于是返回 502。

Windows 的 `ProxyOverride` 里即使写了 `127.*;localhost;<local>`，也不保证所有应用都遵守；Rust/Node 的 HTTP 栈常常只读 `ProxyServer`。

### 3.3 判定方法

在**带代理环境变量**的情况下访问本地路由：

```powershell
$env:HTTP_PROXY='http://127.0.0.1:7890'
curl.exe -sS -o NUL -w "%{http_code}`n" http://127.0.0.1:8790/v1/models
# 502 -> 被代理劫持；200 -> 正常
```

对照组：去掉环境变量再试一次，若直连 200 而走代理 502，即可确诊。

### 3.4 修复（Clash Verge）

编辑 `%APPDATA%\io.github.clash-verge-rev.clash-verge-rev\profiles\Merge.yaml`：

```yaml
profile:
  store-selected: true

prepend-rules:
  - IP-CIDR,127.0.0.0/8,DIRECT,no-resolve
  - DOMAIN-SUFFIX,localhost,DIRECT
```

然后**重启 Clash Verge（界面 + 内核一起）**让合并生效。验证：带代理访问本地路由应为 200。

> 其他客户端同理：Clash 加 `IP-CIDR,127.0.0.0/8,DIRECT`，v2ray 加对应 routing 规则，或直接在系统代理里把本地地址排除。

---

## 4. 只重启桌面端，不要动 CLI

`restart-codex.ps1` 会杀掉所有 `codex.exe`，这**会连带杀掉用户正在用的 `codex` TUI 会话**。当有 CLI 在跑时，用 `restart-codex-app.ps1`：

- 只 `taskkill /F /T /IM ChatGPT.exe`（桌面版进程树，app-server 会随之退出）
- 不动任何独立 `codex.exe`
- 重启前记录 CLI 的 pid，重启后核对是否存活
- 通过 AUMID 重新拉起桌面版

脚本输出的 `cli pid=… alive=True` 就是"没掀掉"的证据。

补充：如果桌面版卡在"点图标没反应/白屏"，先看进程里是否有**多个 ChatGPT.exe 且都没有窗口标题**；这种情况用 `restart-codex.ps1`（全杀 + 清锁）更干净，但务必确认当前没有 CLI 在用。

---

## 5. 应用显示 vs 实际走向

- 桌面端的模型标签来自它自己的状态，**不一定等于 `config.toml` 的 `model`**；应用启动时还可能把界面里选中的模型写回 `config.toml`。
- 想确认"这一轮到底走了哪个模型/供应商"，看两处：
  1. 路由日志（`POST <model> -> <route>`）
  2. 会话首行：`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` 的 `session_meta.payload.model` / `model_provider`

```python
import json, glob, os
p = sorted(glob.glob(os.path.expanduser('~/.codex/sessions/**/*.jsonl'), recursive=True),
           key=os.path.getmtime)[-1]
print(json.loads(open(p, encoding='utf-8').readline())['payload'].get('model'))
```

---

## 6. CLI 的启动方式（Windows）

- `Start-Process cmd /k ...` 在**非交互上下文**（脚本、agent）里可能创建**不可见**的控制台窗口：进程在跑，用户看不到。
- 可靠方式是通过 Windows Terminal：

```powershell
wt.exe -d E:\work cmd /k E:\adc\neon-tui.cmd
```

- `codex exec` 在 stdin 是管道且未关闭时会等 EOF（日志显示 `Reading additional input from stdin...`），表现为"卡死几分钟"。批处理里务必重定向：`codex exec ... < NUL`。

---

## 7. 噪音清理：hooks、废弃键、模型元数据

### 7.1 `hook: X Failed`

Codex 会读 `~/.codex/hooks.json`。常见两种失败：

- hook 指向**别的机器/别的用户**的路径（例如 `C:/Users/win/.claude/notify.ps1`）；
- 命令用了 POSIX shell 语法（`if [ -f ... ]; then ...; fi`），而 Windows 下由 cmd 执行。

修法：把命令换成**本机真实存在**的 `.cmd`（例如 `C:\Users\<you>\.orca\agent-hooks\codex-hook.cmd`），并删掉不存在的路径。

改完 hook 命令后，Codex 还会因为 `[hooks.state]` 里的 `trusted_hash` 不匹配而要求**一次性信任确认**（TUI 里是 `Hooks need review → 2. Trust all and continue`）。旧的 hash 可以直接从 `config.toml` 删掉。

### 7.2 废弃配置键的警告

`config.toml` 里下面这些键会被忽略并逐条打印警告：

```
network_access                     (ignored)
windows_wsl_setup_acknowledged     (ignored)
disable_response_storage           (ignored)
```

直接删掉即可，没有副作用。

### 7.3 `Model metadata for X not found`

非内置模型（如 `gemini-4-neon`）会触发：

```
warning: Model metadata for `gemini-4-neon` not found. Defaulting to fallback metadata
```

这是**警告不是错误**，只是上下文长度/推理档位的估算用兜底值。往 `~/.codex/models_cache.json` 里手工加条目**不会**消掉它（CLI 查的是二进制内置表）。想彻底消除只能用别名路由，把模型名换成 Codex 认识的名字。

### 7.4 `wire_api = "chat"` 已被移除

Codex 0.163+ 只支持 `responses`：

```
Error loading config.toml: `wire_api = "chat"` is no longer supported.
```

遇到只提供 `/chat/completions` 的中转，只能在中间加一层协议转换（或换一家支持 `/responses` 的）。

---

## 8. 附：Antigravity 为什么接不了第三方 key

Google Antigravity 的语言服务器启动参数是硬编码的：

```js
exports.LS_API_SERVER_URL     = 'https://generativelanguage.googleapis.com';
exports.LS_CLOUD_CODE_ENDPOINT = 'https://daily-cloudcode-pa.googleapis.com';
// baseLsArgs(): '--api_server_url', LS_API_SERVER_URL, '--cloud_code_endpoint', ...
```

包内没有 `openai` / `compatible` / `customProvider` / `apiKey` 之类入口，走的是 Google 账号 OAuth + Connect/gRPC。所以 New-API 的 `sk-` key 没有地方可填——想在 Antigravity 里"用第三方 Gemini 额度"这条路不成立（除非做协议转换代理，不推荐）。
