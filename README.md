<div align="center">

# 🍎 Actions Mac Queue

**GitHub Actions macOS 提前抢机工具：提前触发 + 排队监控 + 有上限重试**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B-blue.svg)](macqueue.py)

</div>

## 先说实话

GitHub 的 macOS runner 队列**没有插队口**：

- 并行刷多个 run 不会更快，只会把队列堵死，还可能触发滥用风控；
- 取消再重排 = 掉到队尾，通常比继续等更慢；
- `sleep` 占机空转不是抢机，是滥用。

真正管用的只有三件，这个工具就做这三件：

1. **提前触发** — 按历史排队 p90 算提前量，定时/预约在需要之前把真实构建发出去；
2. **选对池子** — 不同 label 是不同 runner 池（2026-12：`macos-latest`=`macos-26` arm64、`macos-15` arm64 在役、`macos-14` 已退役、Intel 池子最小），一个池子排长队时换另一个，**一次只发一个**；
3. **盯队列** — 实时看排队/接单状态，接单响铃通知；疑似卡死（排 30 分钟+）才有上限地取消重排一次。

## 快速开始

零依赖，Python 3.9+。鉴权用已登录的 `gh` CLI，或 `GH_TOKEN` 环境变量。
Termux / Linux / macOS / Windows 都能跑，不用编译。

```bash
# 下载 Release 里的 macqueue.py（或克隆本仓），然后：
python3 macqueue.py status  owner/repo                 # 谁在排队、哪个是 mac job
python3 macqueue.py stats   owner/repo                 # 历史排队中位/p90，算提前量
python3 macqueue.py plan    .github/workflows/mac.yml  # 分析 label/超时/concurrency
python3 macqueue.py dispatch owner/repo --workflow mac.yml --watch --notify
python3 macqueue.py at owner/repo --workflow mac.yml --time 07:37 --watch
python3 macqueue.py watch   owner/repo <run_id> --notify
python3 macqueue.py retry   owner/repo <run_id> --max-wait 30m --dry-run
python3 macqueue.py cron    --time 07:37               # 生成 schedule cron（UTC 换算）
```

## 命令一览

| 命令 | 干什么 |
|---|---|
| `status` | 列排队/运行中的 run，标出 mac job 和已等时长 |
| `stats` | 最近 N 个 run 的 mac 排队等待中位/p90/最长，给提前量建议 |
| `plan` | 静态分析 workflow：退役 label、Intel 慢池、没超时、没 concurrency、没缓存、sleep 占机 |
| `dispatch` | 触发一次。**护栏**：同 workflow 同分支已有排队/运行中的 run 就拒绝再发 |
| `at` | 本地等到指定时刻（或 `--in 30m`）再触发一次，提前的是触发时间不是占机 |
| `watch` | 盯一个 run 到接单/完成，接单和完成可响铃+系统通知（Termux 通知支持） |
| `retry` | 排队超 `--max-wait` 还没接单才取消+rerun；默认只重试 1 次、冷却 5 分钟、要确认 |
| `cron` | 本地时间 → GitHub schedule 的 UTC cron，提醒避开整点 |

## 合规护栏（写死在代码里）

- 轮询间隔下限 15 秒；API 限流立刻停手不刷；
- `dispatch` 防重复：已有同 workflow 同分支的活跃 run 就不发第二个；
- `retry` 上限 3 次、冷却下限 60 秒、只对仍在排队的 run 生效、默认要人工确认；
- 不并行刷 run、不多账号、不占机空转、不做桌面/服务器用途。

## 模板

[`examples/mac-build.yml`](examples/mac-build.yml)：定时提前触发（避开整点）+
手动选池子（`macos-26` / `macos-15` / `macos-15-intel`）+ concurrency 防自堵 +
`timeout-minutes`。改 cron 和构建命令就能用。

## 已知限制

- 排队等待用「run 创建 → 第一个 step 开始」估算；排队中被取消的 run 没有 step 时间，不计入统计（不编数）。
- 换池子不保证更快：两个池子都堵时只能提前触发或等。`stats` 的历史数据帮你判断。
- `schedule` 触发在高峰期会被 GitHub 延迟甚至丢弃，且只在默认分支生效；要准时用 `at` 在本地/服务器上等。
- 没在真机 Termux 上测过（逻辑与桌面一致，通知走 `termux-notification`，没有也不报错）。

## License

MIT © 2026 鈴木
