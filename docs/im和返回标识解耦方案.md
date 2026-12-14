# 把回复能力从 InboundMessage 的传递链中拆出来

本文是设计草案。下文用 `im` 简写 `inbound_message`。

**建议以 `run_turn` 为界。** `MessageProcessor` 继续用 `im` 处理输入、命令和会话选择。进入聊天轮次时，直接传入已取得的 `session`、用户文本和本次请求的 `responder`。压缩、工具执行和审批只通过 `responder` 发事件。

最直观的变化是 `process_message` 里的收尾代码。

```python
# 现状
await self.session_manager.message_dispatcher.send(
    inbound_message, OutboundEvent(type=OutboundType.DONE)
)

# 拟改为
await responder.send(OutboundEvent(type=OutboundType.DONE))
```

## 1. 为什么按请求创建 Responder

假设同一个 QQ 用户先发起聊天 A，随后回复 `yes`，产生请求 B。两个请求的渠道、用户和会话都相同，但要分别结束。

| 时刻 | 由谁发送 | QQ 端的处理 |
| --- | --- | --- |
| A 触发工具审批 | A 的 responder 发 `REQUEST_APPROVAL` | 通过 A 的回复记录发送审批提示 |
| B 提交 `yes` | B 唤醒等待审批的 A，随后发自己的 `DONE` | 清理 B 的回复记录，保留 A |
| A 继续执行 | A 的 responder 发工具结果、回答和 `DONE` | 使用 A 的回复记录，结束时清理 A |

所以 `channel_id` 只解决了“找到哪个渠道实例”。[终端渠道](src/channels/terminal.py) 还用 `reply_target` 选择 WebSocket 连接。[QQ 渠道](src/channels/qq.py) 用 `request_id` 找原消息并校验 `reply_target`。[终端客户端](src/ui/terminal.py) 也按 `request_id` 筛选事件。

这也是为什么不能把“当前 responder”挂在共享的 `MessageProcessor` 或 `Session` 上。同一会话可以同时存在聊天、审批答复和 `/stop` 请求。

## 2. 对象职责和接口

| 对象 | 生命周期 | 职责 |
| --- | --- | --- |
| `InboundMessage` | 一次输入 | 保留现有字段，供入口解析输入、判断来源、确定会话 |
| `Responder` | 一次请求 | 为事件填入请求和会话 ID，提供 `send` 和 `send_items` |
| `MessageDispatcher` | Runtime 共享 | 按渠道 ID 查找实例，调用渠道，记录发送异常并返回成功与否 |
| `Channel` | 一个渠道实例 | 按渠道协议向指定目标发送事件，接口保持不变 |

由 [AgentRuntime](src/runtime.py) 将已有的 `MessageDispatcher` 直接注入 `MessageProcessor`。在 `process_message` 入口、检查 `closing` 之前创建 `Responder`，这样服务关闭、空输入、命令、异常等路径也能使用同一套发送逻辑。

下面只展示拟议接口与核心数据流，省略原有业务分支。

```python
class Responder:
    """只负责回复创建它的那次请求。"""

    def __init__(self, dispatcher: MessageDispatcher, im: InboundMessage) -> None:
        """保留原请求引用，发送时读取已确定的会话 ID。"""
        self._dispatcher = dispatcher
        self._im = im

    async def send(self, event: OutboundEvent) -> bool:
        """补齐事件关联信息，沿原请求的渠道和目标发送。"""
        event.request_id = self._im.request_id
        event.session_id = self._im.session_id
        return await self._dispatcher.send(
            self._im.channel_id, self._im.reply_target, event
        )
```

分发器的接口收窄为 `send(channel_id, reply_target, event) -> bool`。它从 `event` 读取两个 ID 用于失败日志，继续调用 `channels[channel_id].send(reply_target, event)`。渠道查找和发送异常仍由分发器处理。

**这里有一个取舍。** `Responder` 内部仍然引用原始 `im`，因此它和输入对象的生命周期有关联。它只公开发送方法，业务组件无需读取 `im`，也无需同步另一份请求状态。当前 `Runtime.requests` 本来就持有原请求直到任务结束。

## 3. session_id 由谁维护

请求当前关联的会话仍由 `MessageProcessor` 写入 `im.session_id`。创建 `Responder` 时不复制这个值，发送时也不反查渠道当前绑定。每个事件在发送前取得当时的 ID。

| 场景 | 写入时机 | 发送时的结果 |
| --- | --- | --- |
| 首次聊天，传入空 ID | `_chat` 取得会话锁后写入 `session.id` | `SESSION_CREATED`、后续输出和 `DONE` 都带新 ID |
| `/new` | `_select_session` 分配 ID 后写入 | `SESSION` 和 `DONE` 带新 ID，仍等首次聊天才创建会话 |
| `/resume` | `_select_session` 取得所选历史后写入 | `SESSION` 和 `DONE` 带恢复后的 ID |
| 查询历史 | `_history` 在请求未指定 ID 时读取入口绑定 | 返回本次查询实际使用的 ID，允许为空 |
| 尚未确定会话就被拒绝 | 保留请求原值 | 提示和 `DONE` 可以带空 ID，无需创建会话 |

这样 `/delete` 检查 `Runtime.requests` 时，读到的仍是本次请求实际使用的会话。另一条请求切换入口绑定，也不会改变正在执行的请求的回复归属。

## 4. 改完后的调用链

```text
process_message(im)
  ├─ responder = Responder(self.message_dispatcher, im)
  ├─ _history(im, responder) / _list_sessions(im, responder)
  ├─ _try_command(im, responder)
  │    └─ _select_session / _stop / _compact 等沿用本次 responder
  ├─ _chat(im, responder)
  │    ├─ _acquire_session(session, requester_id, responder)
  │    ├─ run_turn(session, im.input, responder)
  │    │    ├─ maybe_compact(session, ..., responder=responder)
  │    │    ├─ _append_turn_input(session, user_input)
  │    │    ├─ responder.send_items(response.output)
  │    │    └─ execute_batch(calls, context, session, responder)
  │    │         ├─ execute → audit_tool_request → request_tool_approval
  │    │         │    └─ responder.send(审批事件)
  │    │         └─ responder.send_items([result], output_preview=preview)
  │    └─ responder.send(用量摘要)
  ├─ except → responder.send(错误事件)
  └─ finally → responder.send(DONE)
```

入口层需要同时读输入和发回复的函数会多一个参数。只负责发提示的函数可以直接替换原来的 `im` 参数，例如 `_acquire_session` 已经拿到了 `session` 和 `requester_id`。审批链则可以把原先的 `im` 和 `message_dispatcher` 两个参数合并成一个 `responder`。

### run_turn 为什么直接接收 session

[`_chat`](src/message_process/message_processor.py) 已经取得 `Session`、申请占用、恢复遗留工具调用并设置了 `active_turn`。[`run_turn`](src/message_process/turn_runner.py) 现在又用 `im.session_id` 查了一遍。直接传入已占用的对象，就能去掉这次查询。

用户文本仍在轮前自动压缩完成后交给 `_append_turn_input`。保留 `TurnContext.pending_initial_input` 供中断补记，回复对象不参与历史恢复。

### SessionManager 如何退出发送链

把 [`SessionManager.dispatch_items`](src/session/session_manager.py) 的展示逻辑移到 `Responder.send_items(items, *, output_preview=None)`。它构造 `ItemsEvent` 后复用 `send`。模型输出、工具结果和 Hook 追加消息都走这个方法。

- `serializable` 也被 `SessionManager.history` 使用。将其移至共用模块，历史读取和事件构造复用同一份转换逻辑。
- `output_preview` 只替换展示副本中的工具输出。原始结果仍交给 `record_items` 写入历史。
- 保留调用方现有的 `try/finally`。即使发送中途被取消，已接受的模型输出、用量和工具结果仍按原顺序记录。

这样就可以移除 `SessionManager` 构造参数和成员中的 `message_dispatcher`。会话管理器继续负责会话、绑定、占用和持久化。

## 5. 改动范围

| 文件 | 拟改内容 |
| --- | --- |
| [channels/base.py](src/channels/base.py) | 增加 `Responder`，收窄分发器接口，更新事件字段回填说明 |
| [runtime.py](src/runtime.py) | 调整分发器注入位置，保留请求登记与退出顺序 |
| [message_processor.py](src/message_process/message_processor.py) | 创建请求级 responder，统一各分支发送和 `DONE` 收尾 |
| [turn_runner.py](src/message_process/turn_runner.py) | 接收会话、文本、responder，移除重复查找 |
| [compactor.py](src/compact/compactor.py) | 仅 `maybe_compact` 接收 responder，手动压缩提示仍由入口发送 |
| [tool_manager.py](src/tools/tool_manager.py)、[tool_guard.py](src/security/tool_guard.py) | 批次、单工具、审核与审批改传 responder |
| [session_manager.py](src/session/session_manager.py)、[common.py](src/common/common.py) | 移出展示发送逻辑，复用序列化函数 |

保持渠道协议、事件字段、会话绑定规则、审批机制、锁和中断处理逻辑不变。无需修改终端或 QQ 的收发实现。

## 6. 验收重点

1. **回复归属**　同一终端渠道建立两条连接，各自只收到本连接的事件。QQ 审批答复 B 的 `DONE` 不清理原请求 A 的回复记录。
2. **会话切换**　首次聊天、`/new`、`/resume` 后核对事件 ID 和在途请求的 ID。`/new` 后不产生空 JSONL。
3. **发送失败**　保留 `send` 的布尔返回值。会话列表发送失败时不更新编号映射，审批提示发送失败时不等待答复、不执行工具。
4. **请求收尾**　正常、满载、异常和中断路径各自对原请求尝试一次 `DONE`。`/stop` 的状态和 `DONE` 属于停止命令本身。
5. **展示与持久化**　长工具输出只在展示时使用预览，历史保存完整结果。发送被取消时仍保留已接受的输出及用量。
6. **依赖边界**　轮次、自动压缩、工具管理和审批模块不再依赖 `InboundMessage` 或 `MessageDispatcher`，会话管理器不再负责发送。

### 与消息排队方案的关系

上文按当前代码设计，暂不引入排队。[消息追加方案](docs/消息追加方案设计.md) 允许排队请求先退出提交协程，稍后再由其他协程消费。如果后续采用该方案，队列继续保存原 `im` 即可。消费或取消时用该请求的 `im` 创建 responder，并由实际结束该请求的一方发送 `DONE`。不能复用正在执行的上一条消息的 responder，也不能在排队协程提前返回时就发送 `DONE`。
