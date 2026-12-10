# 飞书群「今日结论」自动推送机器人

每天定时抓取游戏情报日报的 **今日结论**，排成结构化消息卡片发到飞书群（截图只是可选补充）：

- **默认：表格版卡片**（卡片 JSON 2.0）= 今日信号按分组排成表 + 明天继续跟踪 + Puzzle / 男向 品类头部表；
- **每一行都有玩法**：玩法列取自页面内嵌 `rank-source-snapshot` 的 `family` 字段（如「Word / Sudoku / Brain」），不用只看产品名猜；
- **每个产品都有图标**：配置了自建应用（`im:resource` 权限）后自动上传图标并放进表格第一列；iOS 榜产品用 App Store id 补图标，取不到用「首字母色块」兜底；不想加图标用 `--no-icons`；
- **产品名可点**：名字做成商店链接（默认 Google Play 详情页；只上 App Store 的 iOS 榜产品链 App Store），并带上中文名（有的话）；
- **Puzzle / 男向分开**：品类头部拆成「🧩 Puzzle / 休闲」和「⚔️ 男向 / 策略」两张表，全游戏免费总榜单独一行；
- **可选：图文版卡片**（`--template digest`）= 之前那版纯文字排版，产品名同样可点；
- **可选：精简版**（`--template brief`）= 只列今日信号三个分组；
- **可选：@所有人 提醒**（`--mention-all`）= 卡片前单独一条纯文本 @ 全员，适合需要强提醒的群；
- **可选：附一张今日信号长图**（`--mode both`，需要自建应用凭证）；
- 卡片底部带「打开完整日报」按钮，点进去就是 `#summary` 今日结论锚点。

⚠️ **图标限制**：飞书卡片里的图片必须是先上传到飞书拿到的 `image_key`，而**群自定义机器人没有上传图片的能力**（这是飞书的产品限制）。所以图标需要一个**企业自建应用**（只要 `im:resource` 上传权限即可，消息仍可走群 Webhook 发送）。没配应用时表格会自动不带图标，不影响发送。

通知格式预览（2026-12-10 实际数据）：

![通知格式预览](preview/card-format.png)

> 预览图是旧版图文卡片的近似渲染；当前默认的表格版请以群里实际收到的为准（飞书表格组件无法离线渲染）。

---

## 先做个选择：要不要截图？

| | 只发卡片（推荐先跑通） | 卡片 + 截图 |
|---|---|---|
| 需要什么 | 群里加一个**自定义机器人**（群设置里 1 分钟搞定，不需要管理员审批） | 需要一个**企业自建应用**并发布（通常要管理员审核权限） |
| 群里看到的效果 | 表格卡片，手机上最好读，能点链接 | 卡片 + 一张「今日信号」长图（卡片里也能带图标） |
| 技术原因 | 飞书群自定义机器人的 Webhook **只能发文字/卡片，不能上传图片**（图片消息要先通过应用上传拿到 `image_key`） | 用应用凭证调 `im/v1/images` 上传截图/图标，再发到群 |
| 建议 | 先跑通这个，10 分钟上线 | 有人能开应用权限时再升级 |

脚本支持：`--mode card / image / both` + `--template table / digest / brief` + `--mention-all`。

---

## 一、准备

需要 Python 3.9+（本机没装就走「方式 1：GitHub Actions」，那边自带 Python，本机什么都不用装）。

```powershell
# 1. 装依赖（Python 3.9+）
pip install -r requirements.txt

# 2. 本地预览，不会发任何消息
#    会生成 out/card-table-*.json（表格版）、out/card-digest-*.json、out/card-brief-*.json、out/mention-*.txt
python daily_signal_bot.py --mode both --dry-run

# 3. 自测（用假飞书服务验证发送链路，不联网）
python tests/test_mock_feishu.py
```

截图模式不需要装 Playwright / 下载 Chromium：脚本会直接调用你电脑上已有的
Chrome / Edge（Windows 自带 Edge，GitHub Actions 的 ubuntu 自带 Chrome）。
找不到时报错可以 `--browser "C:\Program Files\Google\Chrome\Application\chrome.exe"` 指定。

---

## 二、方案 A：群自定义机器人（只发卡片，零审批）

1. 打开目标飞书群 → 右上角 `···`（群设置）→ **群机器人** → **添加机器人** → **自定义机器人**。
2. 起名（例如「游戏情报日报」）→ 下一步。安全设置里勾选 **签名校验**，把密钥复制出来；再复制 **Webhook 地址**。
3. 本机跑：

```powershell
python daily_signal_bot.py --mode card `
  --webhook "https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx" `
  --webhook-secret "你的签名密钥"
```

群里立刻会收到卡片。密钥也可以写进 `.env`（见下），然后：

```powershell
python daily_signal_bot.py --mode card
```

> 如果安全设置用了「自定义关键词」而不是签名校验，只要关键词出现在卡片里即可：建议填「今日信号」（卡片正文里有）或「游戏情报日报」（标题里有）。

---

## 三、方案 B：企业自建应用机器人（卡片 + 截图）

1. **创建应用**：打开 [飞书开放平台](https://open.feishu.cn/app) → 创建企业自建应用。
2. **加能力**：应用详情 → 添加应用能力 → **机器人**。
3. **开权限**（权限管理里搜下面三项，按提示开通）：

   | 权限 | 用途 |
   |---|---|
   | `im:message:send_as_bot` | 以应用身份往群里发消息 |
   | `im:resource` | 上传截图（拿 `image_key`） |
   | `im:chat:readonly` | 列出机器人所在的群，方便拿 `chat_id` |

4. **发布**：版本管理与发布 → 创建版本 → 申请发布（多数企业要管理员审核；如果后台提示还缺权限，按报错补开）。
5. **拉进群**：目标群 → 群机器人 → 添加机器人 → 选你的应用。
6. **拿 chat_id**（`.env` 里填好 APP_ID / APP_SECRET 后）：

```powershell
python daily_signal_bot.py --list-chats
# oc_xxxxxxxxxxxxxxxx  游戏情报日报
```

7. 在 `feishu-daily-bot/` 下建 `.env`（照抄 `.env.example`），然后：

```powershell
python daily_signal_bot.py --mode both
```

`.env` 示例：

```dotenv
FEISHU_WEBHOOK=https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx
FEISHU_WEBHOOK_SECRET=xxxxxxxx
FEISHU_APP_ID=cli_xxxxxxxx
FEISHU_APP_SECRET=xxxxxxxx
FEISHU_CHAT_ID=oc_xxxxxxxx
# 卡片底部自定义提醒语（可选）
FOOTER_NOTE=👉 请产品同学今天优先过一遍以上产品的素材和首局体验，截图已在群里，完整榜单见日报。
```

---

## 四、让它每天自动发（三选一）

日报每天 **01:20 左右**更新抓取，建议 **早上 09:30** 推送到群里，上班第一眼就能看到。

### 方式 1：GitHub Actions（推荐，免费、不用开电脑）

把 `daily_signal_bot.py`、`requirements.txt`、`.env.example` 放到仓库里（可以就用
`game-intelligence-report` 仓库，也可以新建一个私有仓库只放机器人），然后把
`deploy/github-actions-daily-signal.yml` 复制到仓库根目录的 `.github/workflows/daily-signal.yml`，
到仓库 Settings → Secrets and variables → Actions 里添加：

```
FEISHU_WEBHOOK / FEISHU_WEBHOOK_SECRET / FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_CHAT_ID
```

两个坑已经处理在 workflow 里了：

- **中文字体**：Actions 的 ubuntu 默认没有中文字体，截图的汉字会变方块 → workflow 里先 `apt-get install fonts-noto-cjk`；
- Actions 里的 Chrome 需要 `--no-sandbox`，脚本已经带上。

另外注意：GitHub 定时任务在仓库 60 天无提交时会自动停用；cron 也可能延迟几分钟，9:30 的任务 9:30~9:40 到都算正常。

### 方式 2：Windows 本机计划任务

```powershell
# 手动跑一次，确认没问题
powershell -ExecutionPolicy Bypass -File .\deploy\run-windows.ps1

# 注册每天 09:30 的任务（在“任务计划程序”里也可视化操作）
schtasks /Create /SC DAILY /ST 09:30 /TN "飞书-今日信号" ^
  /TR "powershell -ExecutionPolicy Bypass -File \"<项目绝对路径>\deploy\run-windows.ps1\""
```

缺点是电脑要开机（笔记本合盖会错过）。第一次先在当前窗口手动跑一遍 `run-windows.ps1`，确认能发出去再注册任务。

### 方式 3：任意一台服务器 / 容器

```bash
# crontab -e  （服务器时区为北京时间时）
30 9 * * * cd /srv/feishu-daily-bot && /usr/bin/python3 daily_signal_bot.py --mode both >> logs/cron.log 2>&1
```

---

## 五、常用命令

```powershell
# 只预览，不发（同时产出卡片 JSON + 截图，最适合调样式）
python daily_signal_bot.py --mode both --dry-run --out-dir out

# 只发卡片（自定义机器人，默认就是表格版）
python daily_signal_bot.py --mode card

# 换回图文版卡片（带「今日必看」），或只发今日信号的极简版
python daily_signal_bot.py --mode card --template digest
python daily_signal_bot.py --mode card --template brief

# 卡片前加一条 @所有人 提醒（默认关闭，避免每天打扰）
python daily_signal_bot.py --mode card --mention-all

# 不加图标（默认配了自建应用就会带图标）
python daily_signal_bot.py --mode card --no-icons

# 卡片 + 截图（自建应用）
python daily_signal_bot.py --mode both

# 卡片里每组多列几款（默认 3 款，超出部分提示“见完整日报”）
python daily_signal_bot.py --mode both --max-per-group 5

# 调整截图宽度/清晰度（宽度建议 1200~1500，scale 1.5~2）
python daily_signal_bot.py --mode image --dry-run --width 1400 --scale 1.5

# 换个日报地址（比如内网镜像或历史归档）
python daily_signal_bot.py --mode card --url "https://yj17671311024-ux.github.io/game-intelligence-report/archive/2026-12-09.html"
```

参数齐全，`python daily_signal_bot.py -h` 可看。

---

## 六、排错

| 现象 | 原因 / 处理 |
|---|---|
| 报「没找到今日信号区块」 | 日报页面结构改版了，脚本里的 `section.daily-signals` 选择器要跟着改 |
| 自定义机器人返回 `code 19021/19001` 之类 | 签名校验的密钥不对，或时间戳超时（本机时间不准也会），检查 `timestamp`/`sign` |
| 卡片发成功但没截图 | 只配了 Webhook：自定义机器人不能发图片，要么升级方案 B，要么就用卡片 + 链接 |
| `--mention-all` 没 @ 到人 | 群里机器人没有 @ 权限，或 @ 文本发送失败（日志会有 warn，卡片仍会发） |
| 截图里中文是方块 | 机器上缺中文字体：Windows 一般没事；Linux 装 `fonts-noto-cjk` |
| 截图失败「没找到 Chrome / Edge」 | 指定 `--browser`，或 `CHROME_PATH` 环境变量；服务器上装 chromium 即可 |
| 群里收不到、提示机器人不在群 | 把应用机器人拉回群；自定义机器人被移除过就重新生成 Webhook |
| 卡片只显示标题、内容提示升级 | 表格版用的是卡片 JSON 2.0，需要飞书客户端 ≥ 7.20（2024 年后版本都满足）；个别老客户端会这样 |
| 表格行数/列被截断 | 单张卡片最多 5 个表格组件、每个表每页最多 10 行；产品名过长时客户端会省略，悬浮可看全文 |
| 卡片太长被截断 | 换 `--template brief`，或把 `--template table` 的分组表改成只看前几条 |

---

## 七、附：0 代码的临时办法（不推荐长期用）

飞书输入框支持 **定时发送**：手动打开日报 → 截图 #summary → 在群里定时 09:30 发。
优点是不用配任何东西，缺点是要每天手工做一次，且没法定点自动。

---

## 文件说明

| 文件 | 作用 |
|---|---|
| `daily_signal_bot.py` | 主脚本：抓取 → 解析今日结论 → 卡片/截图 → 发送 |
| `requirements.txt` | 依赖：`lxml`（解析 HTML）、`Pillow`（裁图/缩图标） |
| `.env.example` | 配置样例 |
| `deploy/github-actions-daily-signal.yml` | GitHub Actions 定时任务示例 |
| `deploy/run-windows.ps1` | Windows 计划任务包装脚本（带日志） |
| `preview/card-format.png` | 通知格式预览（完整版 / 精简版 / @提醒） |
| `preview/card-example.json` | 完整版卡片 JSON 示例（可直接 POST 到自定义机器人） |
| `preview/today-signals.png` | 「今日信号」长图效果预览 |
| `tests/test_mock_feishu.py` | 自测：本地假飞书服务，验证 webhook/应用两条链路 |
