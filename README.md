# laiwei-sentinel

来位（laiwei.tech）平台放号哨兵。只做一件事：**每隔几分钟问一次「这家店有没有开放任何可订日期」，一旦开放就发邮件。**

监控目标：HAN 本店 `197793152453579020`

---

## 为什么只要 1 次请求

平台没有「库存变化」这种可订阅的事件，所有余位都是查询时现算的。原来的做法是逐天轮询整月库存：

```
30 天 × 每天 N 轮 = 5400 次/天
```

但真正需要的信号只有「有没有开放」，而这个接口一次就回答了：

```http
POST /grpc/public/laiwei.v1.PublicService/QueryStoreEarliestBookingDate
{"storeIdIn": ["197793152453579020"]}
```

| 返回 | 含义 |
|---|---|
| `{}` | 一天都没开放 |
| `{"dateMap":{"197793152453579020":"2026-12-08"}}` | 已开放，最早可订 12-08 |

**1 次请求/轮，请求量降 96.7%**，而且返回里自带日期，邮件可以直接写「12月8日 已开放」，不需要第二步查询。

---

## 架构：为什么需要云端来「按按钮」

GitHub 内置的 `schedule` **实测不可用**：workflow 状态正常、手动触发正常，但连续三个预定时间点全部没有产生运行。社区同类记录是延迟数小时、全表漂移 10–160 分钟、排队任务被直接丢弃。

所以真正的定时器放在自己的服务器上，GitHub 只负责执行：

```
云端 cron（北京 08–23 点，每 3 分钟）
  → trigger.sh（随机延迟 0–100 秒）
    → POST api.github.com/.../dispatches
      → GitHub runner 执行 sentinel.py（单次采样，约 12 秒）
        → 查到结果 → ping healthchecks + 必要时发邮件
```

出口 IP 仍然是 GitHub 的，云端只发一个几十字节的 API 调用。内置 `schedule` 保留为 15 分钟一次的兜底。

---

## 运行节奏

| 项 | 设置 |
|---|---|
| 时段 | 北京时间 **08:00–24:00**，夜间 0–8 点不扫号（但每小时 ping 一次心跳报活） |
| 频率 | 云端 cron 每 3 分钟触发一次，实测间隔在 **80–260 秒**之间浮动 |
| 抖动 | 每次触发前随机等待 0–100 秒，打散机械节奏 |
| 单次耗时 | 约 **12 秒**（每次只采样 1 次，不叠加） |
| 请求量 | 约 **320 次/天**（原方案 5400，降 94%） |

> 内置 `schedule` 的 `*/15` 只在云端触发器挂掉时兜底，走双采样。

---

## 状态去重

`state.json` 只记一个布尔值，四种情形：

| 上一轮 | 这一轮 | 动作 |
|---|---|---|
| closed | 仍然 `{}` | 什么都不做 |
| **closed** | **`dateMap` 有值** | **发邮件** ← 唯一会发信的分支 |
| open | 仍然有值 | 静默更新日期，不重复发 |
| open | 变回 `{}` | 静默，不发信 |

用布尔开/关而不是比较日期字符串，是因为「最早可订日」会随自然时间往后滑动（今天过去，顺延到明天），比较字符串会导致每天误报一次。

**网络失败绝不修改状态**。否则接口恢复后，已经存在的空位会被整批当成「新增」误报。

---

## 部署

### 1. Secrets

仓库 Settings → Secrets and variables → Actions，添加四个：

| Name | 值 |
|---|---|
| `SMTP_USER` | `235449574@qq.com` |
| `SMTP_PASS` | QQ 邮箱 SMTP 授权码（不是登录密码） |
| `MAIL_TO` | `235449574@qq.com,yhqqkid@qq.com` |
| `HC_PING_URL` | healthchecks.io 的 ping 地址 |

> ⚠️ `gh secret set NAME -b -` 不是「从 stdin 读」，而是把值设成字面量 `-`。正确写法：`printf '%s' "$VAL" | gh secret set NAME`。

心跳只在**真的查到结果**时才 ping。变红有两种含义：① 整条链路断了 ② 链路活着但接口查不通（IP 又被封）。查询失败时绝不能 ping —— 那正是「日志一片正常、实际早已瞎了」的成因。

### 2. 必须用公开仓库

5 分钟一次 job、每次约 2.5 分钟 → 约 **14 400 分钟/月**。私有仓库免费额度只有 2 000 分钟，撑不到一周。

**公开仓库的 standard runner 是免费不限量的。** 代码里不含任何密钥（全部走 Secrets），门店 ID 也是公开接口本来就暴露的信息。

### 3. 首次验证

Actions → HAN Sentinel → Run workflow，然后看日志：

```
INFO 未开放（返回空），一切正常
```

再手动跑一次 `--status` 可以看原始返回：

```bash
python sentinel.py --status
```

---

## 本地使用

```bash
pip install requests

# 只查询，不改状态
python sentinel.py --status

# 完整判定，但不真的发邮件
python sentinel.py --dry-run

# 发一封测试邮件，确认 SMTP 通道
SMTP_USER=... SMTP_PASS=... MAIL_TO=... python sentinel.py --test-mail
```

如果本机出口被平台拉黑，可以临时挂代理：

```bash
SENTINEL_PROXY=http://127.0.0.1:7890 python sentinel.py --status
```

---

## 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `403 permission_denied` | 客户端指纹过期 | 脚本会自动刷新 `X-Client-Version` 重试一次；仍失败说明平台又改版了 |
| `code=000` / 超时 | 出口 IP 被拉黑（TCP 层就被丢） | GitHub runner 的 IP 是池化的，单次失败不用管；连续多轮都失败才算问题 |
| 一直返回 `{}` | 店家确实没开放 | 不是故障。拿另一家店（如 NOVA `197793293273157924`）做阳性对照 |
| 没有新的 Actions 运行 | 云端触发器挂了 | `ssh` 上去看 `/opt/laiwei-sentinel/trigger.log`，`FAIL http=xxx` 说明 token 失效 |
| healthchecks 变红 | 链路断，或查询持续失败 | 先看 Actions 有没有运行，再看运行日志里的 HTTP 状态 |

**验证出口是否可用，绝不能拿 HAN 来试** —— 它本来就常年返回 `{}`，无法区分「真没位」和「数据被降级」。要用 NOVA 或 HAN 離れ 做阳性对照（手动触发时把 `positive_control` 设为 `true`）。

---

## 文件

```
sentinel.py                 # 主逻辑（单文件，只依赖 requests）
laiwei_client.py            # laiwei-v1 签名算法（纯确定性，无密钥）
state.json                  # 开/关状态，只在变化时提交
.github/workflows/sentinel.yml
```

触发器不在本仓库，跑在自有服务器上：

```
/opt/laiwei-sentinel/trigger.sh   # 700，被 crontab 调用
/opt/laiwei-sentinel/gh-token     # 600，fine-grained PAT（Actions: write）
/opt/laiwei-sentinel/hc-url       # 600，healthchecks ping 地址
/opt/laiwei-sentinel/trigger.log  # ok / FAIL http=xxx consecutive=N
```
