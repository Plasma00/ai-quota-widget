# AI 额度小组件

一个放在桌面上的小窗口，开机就能看到 **Claude Code**、**Antigravity**、**Codex** 的剩余额度，**不用打开任何 AI 工具**：

- **5 小时额度**：剩余百分比 + 多久后重置
- **每周额度**：剩余百分比 + 多久后重置
- 进度条颜色：绿色 ≥ 50%，黄色 20–50%，红色 < 20%
- 鼠标悬停在某一行上，显示具体的重置时间（如「今天 17:30」）
- **极简模式**（右键 → 极简模式）：只显示三个图标，每个图标外面一圈或两圈：
  **外圈 = 5 小时额度，内圈 = 每周额度**，圈越满剩得越多（绿 / 黄 / 红）。
  图标右上角出现黄点表示需要处理（比如需要登录），鼠标悬停看详情，点图标直接处理。
  图标用的是真实商标：Claude 的商标内置在程序里；Antigravity 和 Codex 的图标从你电脑上安装的软件里读取
  （Antigravity 安装目录或 Antigravity.exe 本身；Codex 桌面版，或 VS Code / Cursor 等编辑器里的 OpenAI 扩展）。黑白图标会去掉底色，按主题显示成黑色或白色。
  找不到时会显示简易图形；想换成任意图片，把它命名为 `icon_codex.png` / `icon_antigravity.png` / `icon_claude.png`
  放到小组件文件夹里即可。商标归各自公司所有，这里仅用于标识。
  圆环和图标用 Pillow 绘制才平滑：`start_windows.bat` 第一次运行会自动安装它（也可以手动 `python -m pip install pillow`）。

只用 Python 自带的库，**不用 pip 装任何东西**。Windows / macOS / Linux 都能用。

---

## 一、安装 Python（已装可跳过）

- **Windows**：到 <https://www.python.org/downloads/> 下载安装，安装第一页勾选 **Add python.exe to PATH**。
- **macOS**：建议用 python.org 的安装包（自带 tkinter）。装完后双击
  `/Applications/Python 3.x/Install Certificates.command`，否则可能出现「证书校验失败」。
  如果你用 Homebrew 的 Python，需要再装：`brew install python-tk`
- **Linux**：`sudo apt install python3-tk`

## 二、启动 & 开机自启

| 系统 | 方法 |
|---|---|
| Windows | 双击 `start_windows.bat`（不会留下黑色命令行窗口） |
| macOS | 终端里运行 `python3 quota_widget.py`；或先 `chmod +x start_macos.command` 再双击它 |
| Linux | `python3 quota_widget.py &` |

**开机就显示**：在小组件上 **右键 → 开机自动启动**。

## 三、第一次用要做的事（各做一次）

| 工具 | 只需要 | 之后 |
|---|---|---|
| Claude | 在这台电脑上用 Pro/Max 订阅账号登录过 **Claude Code**（`claude` → `/login`） | 不用开 Claude Code。登录令牌过期时，小组件会自动让 Claude Code 在后台续期（见常见问题） |
| Codex | 用 **ChatGPT 账号** 登录过 Codex（`codex login`） | 不用开 Codex |
| Antigravity | 点小组件里的 **「登录 Google 后不用开 Antigravity 也能看」**（或右键 → Antigravity：登录 Google），在浏览器里登录你 Antigravity 用的那个 Google 账号 | 不用开 Antigravity |

## 四、数据从哪来

| 工具 | 读取 | 查询 |
|---|---|---|
| Claude | `~/.claude/.credentials.json`（macOS 为钥匙串 `Claude Code-credentials`） | Anthropic 额度接口（api.anthropic.com） |
| Codex | `~/.codex/auth.json`；查不到时退回读 `~/.codex/sessions` 里最近的会话记录（显示「本地记录 HH:MM」） | ChatGPT 额度接口（chatgpt.com） |
| Antigravity | 登录 Google 后保存的 `~/.ai_quota_widget_google.json`（登录客户端配置从本机安装的 Antigravity 里读取） | Google 的 Cloud Code 额度接口（googleapis.com）。没登录 Google 时，退而询问正在运行的 Antigravity（只有旧版 Antigravity 支持） |

> 所有令牌只保存在你的电脑上，只发往它原本所属的官方服务器。
> 本程序**不会直接改写** Claude / Codex / Antigravity 自己的登录文件。

## 五、右键菜单

立即刷新 · 窗口置顶 · 精简模式（只看 5 小时等主要额度）· 极简模式（只看图标和圆环）· 浅色主题 · 不透明度 · 自动刷新间隔（默认 2 分钟）· 显示哪些工具 · Antigravity 登录/退出 Google · Claude 令牌过期时自动续期 · 开机自动启动 · 重置位置 · 退出

其他操作：按住拖动可移动；双击可立即刷新；右上角 ↻ 刷新、× 退出。

## 六、配置文件

位置：`~/.ai_quota_widget.json`（Windows 为 `C:\Users\你的用户名\.ai_quota_widget.json`），右键菜单里的设置都存在这里。
需要单独给小组件设置代理时，可以手动加一行：

```json
{
  "proxy": "http://127.0.0.1:7890",
  "refresh_seconds": 120
}
```

不填 `proxy` 时，自动使用系统代理和 `HTTPS_PROXY` 环境变量。

## 七、常见问题

**Claude「登录令牌已过期」/「正在续期」**：Claude Code 的登录令牌几个小时就过期，而它只在被使用时才续期。小组件默认会在过期时让 Claude Code 在后台发一条最短的请求（Haiku 模型、不加载 MCP 和 hooks、不保存会话），Claude Code 借此按它自己的方式续期，约 10–30 秒后就显示额度。每次会用掉**极少量** Claude 额度。不想要的话：右键取消勾选「Claude 令牌过期时自动续期」，之后可以手动点「点此自动续期」。
如果提示「续期失败」，在终端运行 `claude`，输入 `/login` 重新登录一次即可。

**Antigravity 登录 Google 失败**：先确认本机装的是最新版 Antigravity（小组件从它的安装文件里读取登录配置）；在国内需要代理才能打开 Google 登录页和接口。

**macOS 弹出「python 想要访问钥匙串」**：这是在读取 Claude Code 的登录信息，点 **始终允许**。

**Claude 显示「已退出登录」或「没找到登录文件」**：小组件读的是 Claude Code 的登录信息（`~/.claude/.credentials.json`）。Claude Code 退出登录，或者令牌续期失败被清掉后，就读不到了。点击 Claude 图标（普通模式下点「点此打开 Claude Code 登录」），会打开一个终端窗口运行 `claude`，按提示登录即可。如果没有自动进入登录，就输入 `/login`。登录完成后小组件会在十几秒内自动更新。查询失败时，显示的是上一次的数据，圆环和进度条会变成灰色，右上角有黄点。

**Claude 显示「查询太频繁」**：Anthropic 的额度接口有频率限制，小组件会自动等待后重试。把刷新间隔调成 5 分钟可以避免。

**Codex 只显示「本周」，没有「5小时」**：说明你的套餐当前只有每周额度窗口，接口里没有返回 5 小时窗口。

**双击打不开**：小组件同时只能运行一个。再次双击启动时，如果已经有一个在运行（可能跑到了屏幕外或被挡住），会把它移回屏幕右上角显示出来。如果启动报错，会弹窗显示错误内容，同时保存在 `~/.ai_quota_widget.log`（Windows 为 `C:\Users\你的用户名\.ai_quota_widget.log`），把它发给我即可。

**刚开机显示网络错误**：开机后网络可能还没连上，前 5 分钟小组件会每 30 秒自动重试。

**排查问题**：在小组件文件夹里打开终端，运行下面的命令，会打印三家的查询结果和报错原因（`--debug` 会额外打印诊断信息，令牌会被打码）：

```
python quota_widget.py --once
python quota_widget.py --debug
```

预览界面（用示例数据，不联网）：`python quota_widget.py --demo`

## 说明

这些额度接口都不是官方公开 API（是各工具自己查额度时用的接口），以后可能变动。哪一家突然显示不出来了，多半是接口改了。
