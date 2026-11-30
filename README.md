# Codex Turn Guard 插件

按会话统计完成轮次，由用户配置阈值和动作。包含标准 Codex 插件 manifest、生命周期 hooks 和 `$turn-guard` 配置技能。需要 Python 3.10+；Windows 的 `python`、macOS/Linux 的 `python3` 需在 PATH。只使用 Python 标准库。

## 用户怎么配置

安装后在新聊天中说：

> 使用 $turn-guard：80 轮提醒一次，95 轮新开聊天继续；把原来的 95 轮规则改为 100 轮。

技能会读取现有规则，用 CLI 合并修改、校验并保存。也可以直接编辑 `$CODEX_HOME/turn-guard/config.json`，默认 Windows 路径是 `%USERPROFILE%\.codex\turn-guard\config.json`。环境变量 `TURN_GUARD_CONFIG` 可指定其他文件。

支持多规则，例如：

```json
{
  "version": 2,
  "enabled": true,
  "rules": [
    {
      "id": "remind-80",
      "enabled": true,
      "threshold": 80,
      "repeat": false,
      "action": "notify",
      "message": "已完成 {turns} 轮，准备整理进度。"
    },
    {
      "id": "default",
      "enabled": true,
      "threshold": 95,
      "repeat": true,
      "action": "handoff"
    }
  ],
  "codexCommand": ["codex"]
}
```

默认只有 `default` 规则：每 95 轮摘要续接。配置是用户文件，插件更新不会覆盖它；包内 `config.json` 仅是示例。

| 动作 | 行为 | 可配置内容 |
| --- | --- | --- |
| `notify` | 在 Codex UI / 事件流显示提醒，不续写 | `message`，支持 `{turns}` |
| `checkpoint` | 生成摘要并保存 Markdown | 可选 `prompt` 补充摘要要求 |
| `handoff` | 生成摘要，让当前 Codex 使用新建聊天工具续接 | 可选 `prompt` 补充交接要求 |
| `compact` | 经已有 App Server 压缩当前会话 | 全局 `codexCommand`、可选 `socketPath` |
| `prompt` | 让模型按配置的提示继续同一轮一次 | 必填 `prompt` |

自定义提示受当前会话指令和权限约束，不提供任意 shell 命令执行接口。

## 安装插件

本目录的父目录含 `.agents/plugins/marketplace.json`，形成可手动安装的本地 marketplace。在本机示例：

```powershell
codex plugin marketplace add F:\Harness\codex --json
codex plugin add codex-turn-guard@turn-guard-local --json
```

其他用户替换为其 checkout 路径。也可把 marketplace 与插件目录一起放入 Git 仓库，通过 `codex plugin marketplace add <仓库地址>` 分发；这不是公开 Plugins Directory 发布。

Codex 会复制插件到 cache。安装后在 Settings → Hooks 或 `/hooks` 审阅并信任插件的四条钩子。插件自身不自动写信任记录。新技能一般在新聊天中发现；安装接口成功不代表已运行的桌面聊天热重载完成。

禁用、卸载可通过 Codex 插件管理；CLI 卸载为：

```powershell
codex plugin remove codex-turn-guard@turn-guard-local
```

配置、统计、摘要保留在用户数据目录。升级时安装新版本、重新审阅变更；修改源目录不会实时改变已经安装的 cache。

## CLI 配置和查询

以下命令在插件源目录执行；在已安装技能中会自动定位对应 cache。macOS/Linux 将 `python` 换为 `python3`。

```powershell
python .\hooks\run.py init
python .\hooks\run.py config show
python .\hooks\run.py rule set default --threshold 100
python .\hooks\run.py rule set remind-80 --threshold 80 --repeat false --action notify --message "已完成 {turns} 轮"
python .\hooks\run.py rule set review-20 --threshold 20 --action prompt --prompt "检查任务遗漏并简要报告，不修改文件。"
python .\hooks\run.py rule disable default
python .\hooks\run.py rule enable default
python .\hooks\run.py rule remove remind-80
python .\hooks\run.py config disable
python .\hooks\run.py config enable
python .\hooks\run.py config validate
python .\hooks\run.py config import .\my-rules.json
python .\hooks\run.py status
```

所有修改先校验，备份原文件，再原子替换。`rule set` 保留同 ID 的未修改字段。配置全局共享，暂不包含项目覆盖层或图形设置面板。

## 触发语义

- 一个用户请求完成回复算一轮；工具调用、子代理和维护续写不另算。同一 `turn_id` 多次 Stop 去重，不补扫历史。
- `repeat: true` 在 N、2N、3N……触发；`false` 在 N 轮触发一次。同会话、同规则 ID、同边界不会重复执行。
- 修改规则保留 ID；新建 ID 表示新规则。修改阈值、启用规则只作用于未来边界，不补发历史动作；单次规则已经触发后，改阈值也不重放。
- 全局或单规则关闭后继续计数，取消未开始的排队动作；已经开始的动作仍收尾。计数不随压缩、更新或恢复聊天重置。
- 多条通知当轮合并显示；其他动作排队，每个普通 Stop 仅启动一条，按到期及规则顺序执行。剩余任务在后续普通 Stop 顺延；排队状态不拦输入。已经开始的维护期间拒绝新输入，需稍后重新发送。
- 每个任务保存触发时的规则快照，修改配置不会悄悄改变已触发任务内容。
- 失败和未知结果占用当前边界，不自动重试，以免重复新建聊天或执行任务。维护超过 10 分钟会在下一次 hook / status 时释放门禁。

`status` 包含会话累计轮次、`rule_id`、触发轮次、动作状态、错误和 `queuedCount`。关键状态：`queued` 等待，`awaiting_summary` / `awaiting_prompt` 模型续写，`succeeded` 已确认本地动作 / 压缩完成，`handoff_reported` 模型报告创建回执，`prompt_reported` 模型报告提示执行完毕，`checkpoint_only` 只保存了摘要，`failed` / `unknown` 失败 / 结果未确认。

## 新聊天与压缩的实际边界

`handoff` 依赖当前 Codex 提供 `create_thread`。模型生成摘要并在相同项目创建新的本地聊天；工具不可用时只保存摘要。不会 fork 全历史、启动另一实例接管原聊天或自动切换桌面选中的聊天。`handoff_reported` 是模型回执而非脚本独立核验；`receipt.status` 区分 `created` 和 `queued`。

`compact` 需先运行：

```powershell
python .\hooks\run.py doctor
```

接口只操作已有服务器中加载的会话，核对 transcript 路径并等待 idle。当前这台 Windows 桌面的聊天在默认 daemon 为 `notLoaded`，因此不支持从该接口直接压缩当前桌面聊天。用户可手动 `/compact`，或使用 `checkpoint` / `handoff`。

压缩 API 没有原子的 `ifIdle` 条件，执行时会替换当时活跃任务。等待空闲和输入门禁只能缩小竞态；其他 Stop 续写或 hook 错误可能使门禁失效。只有压缩完成通知 / `PostCompact` 才标记成功；请求 ACK 只算 `submitted`，断连结果未知不重试。

## 从旧单独 Hook 迁移

```powershell
python .\hooks\run.py init --legacy .\config.json
python .\hooks\run.py uninstall
```

第一步仅在用户配置不存在时迁移旧格式，映射稳定规则 ID `default`，保留统计，并在事务中升级旧 SQLite jobs 表，旧表保留为 `jobs_legacy_v1`。第二步仅移除全局 `hooks.json` 内旧 Turn Guard handlers，保留其他钩子及其 matcher，修改前备份。它不卸载插件。随后按插件安装步骤注册，确保仅有一个 Turn Guard 事件来源。

用户数据默认在 `$CODEX_HOME/turn-guard/`：`config.json`、`turns.sqlite3`、`handoffs/*.md`、`worker.log`。插件执行入口禁止向 cache 写 bytecode；数据保存在 cache 外。摘要可能包含项目内容。

## 验证与依据

```powershell
python -m unittest discover -s tests -v
```

测试使用临时目录、模拟事件和服务器，覆盖多规则、迁移、队列、幂等、中文编码、失败状态以及 WebSocket 传输，不执行真实压缩或新建聊天。

- [构建 Codex 插件](https://developers.openai.com/codex/plugins/build)
- [Hooks 与信任](https://learn.chatgpt.com/docs/hooks)
- [App Server 压缩接口](https://learn.chatgpt.com/docs/app-server#trigger-thread-compaction)

本机核验版本为 CLI `0.169.0-alpha.11.1`、App Server `0.172.0`。实验性接口可能随 Codex 更新变化。
