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

## 运行节奏

| 项 | 设置 |
|---|---|
| 时段 | 北京时间 **08:00–24:00**（UTC `0-15`），夜间 0–8 点不跑 |
| 频率 | cron 每 5 分钟一次 job，job 内采样 2 次 → 有效间隔 **约 2.5 分钟** |
| 抖动 | 两次采样之间随机等待 90–150 秒，避免形成机械节奏 |
| 请求量 | 约 **384 次/天**（16 小时 × 12 job × 2 次） |

> **关于 GitHub 的精度限制**：schedule 的最小粒度就是 5 分钟，写 `*/3` 会被静默忽略。而且 GitHub 官方文档明确说排队会有延迟、高负载时甚至丢轮，所以真实的采样间隔会在 5–20 分钟之间浮动，不会是精确的 3 分钟。这是用 GitHub Actions 换「零成本 + 出口 IP 天然分散」必须接受的代价。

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

仓库 Settings → Secrets and variables → Actions，添加三个：

| Name | 值 |
|---|---|
| `SMTP_USER` | `235449574@qq.com` |
| `SMTP_PASS` | QQ 邮箱 SMTP 授权码（不是登录密码） |
| `MAIL_TO` | `235449574@qq.com,yhqqkid@qq.com` |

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
| `code=000` / 超时 | 出口 IP 被拉黑（TCP 层就被丢） | 换出口，或设 `SENTINEL_PROXY` |
| 一直返回 `{}` | 店家确实没开放 | 不是故障。拿另一家店（如 NOVA `197793293273157924`）做阳性对照 |
| 收到 GitHub 的 failure 邮件 | job 里两次采样都失败了 | 检查 Actions 日志；这是「监控瞎了」的信号 |

**验证出口是否可用，绝不能拿 HAN 来试** —— 它本来就常年返回 `{}`，无法区分「真没位」和「数据被降级」。要用 NOVA 或 HAN 離れ 做阳性对照。

---

## 文件

```
sentinel.py                 # 主逻辑（单文件，无第三方依赖除了 requests）
laiwei_client.py            # laiwei-v1 签名算法（纯确定性，无密钥）
state.json                  # 开/关状态，只在变化时提交
.github/workflows/sentinel.yml
```
