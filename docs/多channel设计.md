# 多通道设计

这部分todo别动我的
todo: 
- AI开发完后的验收，要关注的1大体架构，数据流向；2会话锁的实现方式；
- 3channel基类，qq和terminal的实现；4一些线程池，协程，队列，并发并行的实现；
- 5/new,/resume这些统一放，还是channel各自定制，没想好；
- 6组织结构，agent和runtime感觉怪怪的，感觉统一为runtime吧；锁应该放session更合理我觉得；
- 先抛开具体实现，我先把整个程序入口，整个流程串一遍，组织结构调整下
- 监听配置文件热更新，还没实现；然后会话存放路径，配置文件等信息通过最外层传进去.emm确实有道理，这种小细节别管了，完全不伤大雅；
- 服了，怎么又每个channel实例1个队列了，更jb奇怪了
>我要开喷了，垃圾AI写的代码，莫名其妙的、不可达的异常处理和兜底处理非常多，然后写的很绕

> 状态：常驻端、独立终端、submit 并发提交与 Agent 事件流已实现；QQ 已实现好友私聊适配，并通过真实鉴权、网关 READY 与心跳验证。QQ 真实消息收发尚未联调；配置热更新和执行池仍为后续扩展。

> 2026-11-17：新增四种输入类型与 SessionManager，移除全局默认会话。各入口的选择保存到 `sessions/bindings`，QQChannel 持有本实例的 session_id。下方保留的个人 todo 和讨论笔记不改，当前实现约定以第 3、5 节为准。本轮未运行测试。

## 1. 基本说明

暂时默认就一个用户，都用同一套 Agent(长期记忆，会话历史等都是共用)，支持通过终端、QQ、后续网页等不同(通道)入口进行对话。

- 常驻程序独立运行；终端作为客户端另外启动，通过 WebSocket 连接。
- Runtime 将 submit 回调交给 ChannelManager，再传入各通道；通道解析输入后直接调用 submit()，输出通过 MessageDispatcher 和通道注册表发送，不随请求传递回复函数。
- Runtime 管理异步请求任务，max_concurrent_requests 限制最多同时处理 10 个请求；不同会话可并行，同一会话由来源独占，不同来源占用冲突直接拒绝，同来源并发暂不处理。
- 终端通道与 QQ 好友私聊持有 submit 回调，直接提交输入和断线通知，不持有 Runtime 对象；暂不处理 QQ 群聊、频道、图片或语音。

## 2. 整体结构

```text
终端客户端：TerminalUI                 QQ / 后续其他平台
        ↕ WebSocket                         ↕ 平台协议
TerminalChannel                         QQChannel
        └────── 调用注入的 submit 回调 ──────┘
                runtime.submit(message)
                       ↓ 创建异步请求任务
              Semaphore 限制并发（默认 10）
                       ↓
                  AgentRuntime 协调层
         输入类型分发、命令解析、Agent 执行调度
                       ↕ SessionManager
                 会话状态、历史、来源占用与入口绑定
                       ↕
           agent_loop(messages, ...)
              模型请求、工具执行、上下文压缩
                       ↓ yield 事件
              AgentRuntime.process_event()
           持久化 → 运行日志 → MessageDispatcher
                                  ↓
               通道注册表[channel_id].send(reply_target, event)
                                  ↓
                             对应客户端
```

todo: ChannelManager结构要写出来；负责启动各个channel监听

## 代码结构
外层统一大类AgentRuntime,包含ChannelManager、SessionManager等；
ChannelManager读取配置文件建立通道实例，监听用户输入，监控配置文件热更新通道实例，直接将AgentRuntime.submit()传给每个channel遇到消息直接submit即可，到底是提交到队列，还是直接进行协程，都可以submit()修改可替换，而不用改channel代码。目前选择submit直接调用大函数处理+变量统计限制并发会话数，后期若要多线程再考虑队列。


我主要希望的是，监听所有channel是t1-io操作，loop是t3-io操作，中间加会话锁，消息封装校验、会话持久化操作是t2,(这部分是cpu操作)，入可以t1->t3, 回t3->t2->t1，主要不想cpu耗时操作混在t1,t3让t1,t3的io整体变慢。我担心的是尽管协程io很快，但是不想1个大cpu操作的等待让所有io都必须等那么久。那其实可以多线程，相同cpu核心没关系，t1,t2,t3可以共享1个cpu核心，线程的切换也能切断大cpu操作。

todo: 这一节别改
## 每个channel实例的会话怎么搞？
终端，qq第一次连接，都默认新窗口吧；
之后的重启，默认是各自最后聊天的会话，比如终端上一次结束是session_a，qq是s_b，而不笼统统一全局的最后次对话。
终端客户端启动
要么1.持久化通道-会话id这个内容；2.持久化jsonl里做记录，遍历jsonl找到第一个为止。
那么显然持久化这个map映射更好，jsonl也的确需要记录下用户消息来源作为补充信息，但不用来暴力遍历。
放到/.channels里吧，一个文件，记录channel-会话id的匹配，没有说明第一次进入，就是默认新窗口；
而运行时，则runtime一个内存map(懒加载读取文件的每项记录)记录该映射，每次有改变时，也同步修改持久化文件。v-[session_id，messages]

我的想法：
终端客户端的会话选择逻辑由终端客户端负责，更新映射也由客户端进行；传入的IM自带会话id；但2个终端能打开同一份文件了，且是否加文件锁呢，加性能肯定会降低，关键看我是否有多进程的可能性，我感觉暂时不用加，然后可以同时读，但一旦发请求后端就能知道是否被占有，安全性能保证，优不优雅嘛不知道；
qq的话，要么channel读取映射文件，之后置入qqchannel的session_id属性，为空则=/new，并且第一次返回时就把qqchannel的session_id给改了；要么qqchannel就不传也不存，就runtime想办法保存


## 

## 3. 输入与输出约定

### 3.1 统一输入 InboundMessage

```python
class InboundType(str, Enum):
    """区分普通对话、文本命令和客户端查询。"""

    CHAT = "chat"  # 普通问题，执行 Agent。
    COMMAND = "command"  # 斜杠命令，Runtime 统一解析。
    GET_HISTORY = "get_history"  # 查询指定会话的历史。
    LIST_SESSIONS = "list_sessions"  # 查询可选择的会话列表。


@dataclass
class InboundMessage:
    """所有通道统一提交的请求。"""

    request_id: str  # 请求关联标识。
    channel_id: str  # 稳定的通道实例 ID。
    reply_target: str  # 通道内的回复目标，终端为连接 ID，QQ 为 openid。
    session_id: str  # 普通对话为空时新建；历史查询为空时查询该入口保存的选择。
    input: str  # 普通文本或斜杠命令，查询请求不使用。
    type: InboundType  # 明确的请求目的。
```

文本入口共用 input_type() 区分普通对话和命令；客户端主动查询直接指定类型。WebSocket 输入必须携带 type，通道将字符串转换成枚举并绑定真实来源。Runtime 按 type 分发，仅 CHAT 写入用户消息并调用 Agent。斜杠命令不展平为独立类型；列表与历史查询不再使用伪命令 /attach。

通道接收输入时绑定并校验来源信息，不能直接信任客户端声明的 channel_id 或 reply_target。submit 接受请求时固定 session_id，后续切换会话不改变已接受请求的归属。

channel_id 与 reply_target 共同确定返回地址：一个终端通道可以监听多个客户端连接，因此只使用 channel_id 不足以定位回复目标。

todo: 
### 事件约定

> 2026-11-29 方案已确认，2026-11-30 已实现：`MessageDispatcher` / `Channel.send` 的 `dict` 魔法值事件重构为 `OutboundType` 枚举 + 数据类；会话列表项为 `src/session/session.py` 的 `SessionEntry(id, updated_at, preview)`。

#### 现有事件清单

| type | 负载字段 | 生产者 | 终端客户端处理 | QQ 处理 |
| --- | --- | --- | --- | --- |
| session | title, items, model, workdir | MessageProcessor._select_session（/new、/resume N、/delete 当前会话） | 更新 session_id，按需创建 UI，重绘历史 | 更新 session_id，发送“title：id” |
| session_history | title, items, model, workdir | MessageProcessor._history（GET_HISTORY） | 同 session | 不会收到 |
| sessions | sessions: list[{id, updated_at, preview}] | MessageProcessor._list_sessions | run() 从返回事件取列表做菜单 | 渲染编号列表 |
| session_created | 无，依赖信封 session_id | MessageProcessor._chat | 仅保存 session_id | 仅保存 session_id |
| items | items: list[dict] | SessionManager.persist_and_dispatch_items（TurnRunner、ToolManager 调用） | show_items | 缓存回答，按批发送工具摘要 |
| status | text | MessageDispatcher.send_status（MessageProcessor._compact/_command，TurnRunner 的 on_status → 压缩器） | print | 发送文本 |
| error | text | MessageProcessor._acquire_session、process_message 异常；TerminalChannel._receive 输入无效 | print | 发送文本 |
| request_approval | text | tool_guard.request_tool_approval | 打印并读取 yes/no 回发 | 发送文本 |
| usage_summary | text | MessageProcessor._chat | print | 有回答时拼到回答末尾 |
| done | 无 | MessageDispatcher.send_done（process_message 的 finally）；TerminalChannel._receive 输入无效 | 结束本次 request 循环 | 合并发送回答并清理 reply |

信封字段：MessageDispatcher.send 当前合并 request_id、session_id、channel_id、reply_target；两端实际只读取 request_id、session_id。

#### 抽象设计

按负载形状分组，而不是一个类型一个类；无负载的事件直接使用基类。放在 `src/channels/base.py`，与 InboundType / InboundMessage 对称。

```python
class OutboundType(str, Enum):
    """通道输出事件类型，与 InboundType 对应。"""

    SESSION = "session"  # 会话切换，入口更新 session_id 并重绘。
    SESSION_HISTORY = "session_history"  # 只读历史快照。
    SESSIONS = "sessions"  # 会话列表。
    SESSION_CREATED = "session_created"  # 首次聊天创建会话，只回传 ID。
    ITEMS = "items"  # 已落盘的模型输出、工具结果等消息项。
    STATUS = "status"  # 状态提示。
    ERROR = "error"  # 错误提示。
    REQUEST_APPROVAL = "request_approval"  # 工具审批请求。
    USAGE_SUMMARY = "usage_summary"  # 本轮用量摘要。
    DONE = "done"  # 本次请求结束。


@dataclass(kw_only=True)
class OutboundEvent:
    """所有输出事件的基类；SESSION_CREATED、DONE 无负载，直接使用。"""

    type: OutboundType  # 事件类型。
    request_id: str = ""  # 关联请求，由 MessageDispatcher 发送前回填。
    session_id: str = ""  # 所属会话，由 MessageDispatcher 发送前回填。


@dataclass(kw_only=True)
class TextEvent(OutboundEvent):
    """STATUS / ERROR / REQUEST_APPROVAL / USAGE_SUMMARY：只携带展示文本。"""

    text: str  # 展示给用户的文本。


@dataclass(kw_only=True)
class ItemsEvent(OutboundEvent):
    """ITEMS：已持久化的消息项，供入口按需展示。"""

    type: OutboundType = OutboundType.ITEMS
    items: list[dict[str, Any]]  # 已序列化的原始消息项。


@dataclass(kw_only=True)
class SessionEvent(OutboundEvent):
    """SESSION / SESSION_HISTORY：会话切换或只读历史快照。"""

    title: str  # 展示标题。
    items: list[dict[str, Any]]  # 历史消息项。
    model: str  # 当前模型名，终端首次创建 UI 使用。
    workdir: str  # 常驻端工作目录，终端首次创建 UI 使用。


@dataclass(kw_only=True)
class SessionListEvent(OutboundEvent):
    """SESSIONS：可选择的会话列表。"""

    type: OutboundType = OutboundType.SESSIONS
    sessions: list[dict[str, Any]]  # {id, updated_at, preview} 列表。
```

约定：

- `Channel.send(reply_target, event: OutboundEvent)`、`MessageDispatcher.send(message, event: OutboundEvent)`；dispatcher 回填 request_id、session_id 后交给通道，不再合并 channel_id、reply_target（两端均未使用）。
- 进程内只传数据类；TerminalChannel 发送时 `json.dumps(asdict(event))` 序列化，str 枚举直接输出字符串值，WebSocket 协议内容不变（除去两个未使用的信封字段）。
- 终端客户端仍接收 JSON dict，不反序列化成数据类，只把字符串字面量换成 OutboundType 常量比较。
- 分组类允许 `TextEvent(type=OutboundType.ITEMS)` 这类误用，换取类数量少；需要严格约束时再改为一类型一类、type 用 ClassVar 固定。

#### 改动范围

| 文件 | 函数 | 改动 |
| --- | --- | --- |
| src/channels/base.py | 新增 OutboundType 及 4 个数据类；Channel.send；MessageDispatcher.send / send_status / send_done | 签名改为 OutboundEvent，send 回填信封字段，删除 todo 注释 |
| src/channels/terminal.py | TerminalChannel._receive、send | 输入无效时构造 TextEvent(ERROR) 和 OutboundEvent(DONE)；send 使用 asdict 序列化 |
| src/channels/qq.py | QQChannel.send | 按 event.type 分支，改为属性访问 |
| src/message_process/message_processor.py | _select_session、_history、_list_sessions、_acquire_session、_chat、process_message | 构造对应数据类替代 dict |
| src/session/session_manager.py | persist_and_dispatch_items | 构造 ItemsEvent |
| src/security/tool_guard.py | request_tool_approval | 构造 TextEvent(REQUEST_APPROVAL) |
| src/ui/terminal.py | TerminalClient.request、run | 字符串字面量换成 OutboundType 常量 |

不改动：turn_runner.py（通过 send_status 间接使用）、compactor.py、tool_manager.py（只透传 dispatcher）；按当前要求不改测试和其他文档。



### 3.2 Agent 事件与分发

Agent 产出业务事件，AgentRuntime 为输出补充 request_id、session_id、channel_id、reply_target 等关联信息。Agent 不负责选择通道或维护连接。当前 items 事件保存原始消息项和可选 model_name；permission 事件由外层回填 allowed，再恢复生成器。

`session_history` 只返回只读历史快照，不更新入口绑定、不补写中断工具结果；终端收到后自行采用查询的会话并渲染。`session` 明确通知切换会话，终端或 QQChannel 收到后更新自己的 session_id；session_created 只在空 ID 普通输入创建会话后发送，利用事件信封回传新 ID；入口只保存 ID，不显示提示或清屏。普通 items 事件用于 Agent 输出，用户输入不再由 Runtime 回显。

| 事件内容 | 处理方式 |
| --- | --- |
| 原始模型输出、工具结果、系统续跑消息 | 先写入会话 JSONL，再发送展示事件。 |
| 等待、执行完成、错误等状态 | 记录相应日志并分发，不作为模型消息写入 JSONL。 |
| 权限审批请求 | 分发给本次请求的入口，等待明确答复。 |

持久化保留原始消息项与工具 call_id，不用终端展示文本替代原始记录。通道可以按需选择展示内容，例如终端展示工具过程，QQ 仅发送最终回答和必要提示。

MessageDispatcher 通过实例注册表查找通道；传输失败记录 request_id、session_id、channel_id 和目标信息，不能冒充发送成功。

## 4. 请求执行与事件时序

### 4.1 直接提交与并发控制

1. 通道完成协议解析，构造 InboundMessage，直接调用注入的 submit 回调，继续接收协议消息。
2. submit 是同步函数，只创建、登记 _process_message(message) 任务，不返回任务对象。_process_message 先处理断线和审批答复，再按类型分发；空 ID 的普通输入在对话分支创建会话、保存用户消息，然后执行 _run_turn，不调用 _select_session。历史和列表查询不占执行名额，对话和命令通过 Semaphore 后处理；_run_turn(message) 只负责一轮普通对话，不再传递 new_session 参数。
3. _process_message 在等待并发名额前，通过 SessionManager 同步检查并登记普通对话的来源占用，owner_id 由 session.py 的模块级函数 get_owner_id(channel_id, reply_target) 统一生成。其他来源占用未过期时，直接返回错误，提示占用者的 owner_id 并记录日志。接受后取得并发名额，由 SessionManager 处理上次中断遗留的工具调用，开启 turn、持久化用户输入并保存该入口绑定，然后调用 _run_turn(message)；原有 asyncio.Lock 已移除。
4. AgentRuntime 使用 async for 消费 agent_loop 产出的事件，统一执行持久化、日志和分发。
5. 本轮正常结束后，由外层安排长期记忆提取，保留后台任务并在常驻程序退出时统一收尾。
6. _run_turn(message) 正常返回后，调用 release_session_lock(session) 设置本来源的占用过期时刻；SessionManager 初始化时从传入的 Config 保存 session_owner_ttl（当前 60 秒）成员变量，调用处不再传入秒数。后续输入懒判断是否允许接管；不使用 owned_session，异常和取消时暂不更新占用过期时刻。正常结束、异常和取消均释放并发名额并发送 done，任务结束后从 Runtime 请求表移除。

不设置通道输入队列、合并输入流或公共 Agent 执行队列。通道通过 submit 直接提交，执行调度由 Runtime.submit 和 Semaphore 负责。max_concurrent_requests 在 config.yaml 配置，当前为 10；达到上限后已接受的任务异步等待名额，不阻塞通道接收。该上限限制同时处理的请求数，不限制每秒请求数或等待任务数量；GET_HISTORY 和 LIST_SESSIONS 不占 Agent 并发名额。不同来源占用冲突在等待 Semaphore 前拒绝；同来源直接放行，不记录等待请求数，也不再通过会话锁串行执行。审批答复和断线通知由 _process_message 在等待 Semaphore 前处理，不占名额，也不发送普通请求的 done 事件。

等待和执行中的任务仅保存在内存；尚未开启 turn 的请求不等于已经写入会话，暂不承诺重启后恢复等待请求。

### 4.2 yield 与持久化

agent_loop 改为异步生成器，移除对 TerminalUI 和 storage 模块 的直接调用。yield 表示产出一个事件并暂停，不表示本轮结束，也不等于模型逐 Token 流式响应。

```text
模型返回原始响应
  → yield 整批模型输出
  → AgentRuntime 按顺序逐项持久化，再分发
  → 继续迭代生成器，Agent 更新上下文并执行工具
  → yield 工具结果
  → AgentRuntime 持久化结果，再分发
  → 继续下一次模型请求
```

一次响应包含多个工具调用时，先记录整批响应，再执行其中任何工具。工具调用和结果沿用原始 call_id，保留现有中断恢复语义。

持久化失败必须停止本轮并关闭生成器，不能继续执行尚未记录的工具调用。展示或网络发送失败与持久化失败分别处理：回复失败不应使已接受的 Agent 任务中断。

上下文压缩仍由 Agent 负责。本次只迁移现有记录职责，不把压缩后完整恢复列为已完成能力；相关限制继续遵循 [会话内存结构与持久化文件结构设计](会话内存结构与持久化文件结构设计.md) 和 [记忆压缩设计](记忆压缩设计.md)。

## 5. 会话、命令与断线

### 5.1 会话与历史

SessionManager 统一持有 Session 缓存，管理新建、加载、列表、历史快照、删除和绑定持久化；Session 定义在 session.py，集中保存 path、messages、ordinal、turn_id、persisted、pending_calls、owner_id、expires_at 和计划。storage.py 提供 JSONL 读写函数，不再定义存储类，函数显式接收 Session；load 直接返回完整 Session。Runtime 负责协调和事件发送，不直接维护会话缓存，也不再保存 default_session_id。

TerminalClient 与 QQChannel 各自维护当前 session_id；多个入口仍可选择相同会话，长期记忆共用。首次连接没有绑定时显示或准备空白，首次实际输入才创建 JSONL。`sessions/bindings` 是 JSON 文件，保存 channel_id 到会话 ID 的映射，只由常驻端 SessionManager 写入；绑定一次读取，修改时通过临时文件替换。引用已删除的会话时清除绑定并记录日志。

终端启动发送 GET_HISTORY，未指定 ID 时返回该终端入口保存的会话或空历史。查询和本地菜单选择不修改服务端绑定，普通输入落盘时记住实际聊天的会话。显式 /new 清除该入口旧绑定并准备新标识；未发消息退出后仍恢复为空白，不留下空 JSONL。QQ 创建实例时由 ChannelManager 注入其保存的 ID，收到明确的 session 事件时更新属性。首次接入没有会话 ID 时，普通输入与终端统一处理：创建会话 ID、持久化用户消息，再调用 _run_turn；首次创建时在设置 message.session_id 后发送 session_created 回传 ID，入口只保存标识，不发送用户回显、会话切换事件或新建提示；显式会话命令仍使用 session 事件。

- 同一会话由 owner_id 和 expires_at 管理来源占用，不同来源占用未过期时不能提交普通对话。
- JSONL 写入与删除由常驻端处理；终端本地选择 ID，通过只读查询取得历史。
- 客户端连接或切换会话时，常驻端发送历史快照；实时输出默认回复本次请求来源。
- 第一版通过重新打开或刷新获取其他入口产生的历史，暂不实现跨入口实时广播。
- 不再使用原有 asyncio.Lock；同来源并发、追加抢占和取消暂不处理。历史查询不获取或延长来源占用，直接复制快照。

### 5.2 终端命令

| 输入 | 目标行为 |
| --- | --- |
| 普通文字 | 提交执行一轮对话。 |
| /new | 常驻端准备新会话并返回标识，终端切换到该会话；首次对话输入时才创建 JSONL。 |
| /resume | 发送 LIST_SESSIONS，本地菜单选择 ID，再发送 GET_HISTORY；不再发送 /resume <id> 切换命令。 |
| /delete | 从常驻端获取列表，本地二次确认后请求删除；常驻端检查执行状态再操作。 |
| /q | 退出终端客户端，保持常驻程序运行。 |

恢复选择通过历史查询发送具体会话 ID，删除选择仍发送 /delete <id> confirm。命令和查询不写入模型上下文，不增加 turn_id；失败保留当前会话。Runtime 通过请求表检查正在执行或仍有排队请求的会话，拒绝直接删除，不再检查旧锁。来源占用规则参见 [会话内存结构与持久化文件结构设计](会话内存结构与持久化文件结构设计.md)。

### 5.3 断线与权限审批

终端随时可连接和断开。断线后，常驻端清理连接资源；已接受的对话请求继续执行和落盘，旧 reply_target 的输出不自动转发给另一个连接。重新连接后通过历史快照恢复展示。

权限审批不能继续使用常驻端的 input()。Agent 产生审批请求后，外层通过通道发送，按审批标识等待答复；无可用连接、连接断开或审批超时，明确拒绝并记录原因。

审批答复仍可使用 input 中的专门命令表达，但由 _process_message 在获取并发名额之前识别，直接交给等待中的审批项，避免全部名额等待审批时答复无法执行。

## 6. 通道生命周期与配置

### 6.1 基类和注册表

通道基类约定 start()、send(reply_target, event)、stop()。start() 成功返回 True，可跳过的连接失败返回 False；实例接收 channel_id、submit 回调与自身协议配置，直接提交 InboundMessage 和 ChannelDisconnected，不持有 Runtime 或审批对象。Submit 类型约定回调为同步函数，返回 None；任务统一由 Runtime 登记和收尾。基类不限定主动连接还是被动监听。

- TerminalChannel：在常驻端监听本地 WebSocket，管理连接与消息收发；TerminalUI 留在客户端。
- QQChannel：主动连接 QQ 官方网关；获取访问令牌和机器人资料，再查询网关，收到 READY 才视为启动成功。READY 后按 Hello 指定间隔发送心跳并检查 ACK。
- 后续网页优先复用已有 WebSocket 消息协议，有独立行为时再增加通道子类。

使用两个注册表区分类型和运行实例：

| 注册表 | 映射关系 |
| --- | --- |
| 类型注册表 | 通道类型 → 通道类或创建方法。 |
| 实例注册表 | channel_id → 通道对象，启动前注册以支持即时回复，启动失败时移除，供 MessageDispatcher 查找。 |

### 6.2 启动与配置变化

启动顺序：读取并校验配置 → AgentRuntime 创建共享资源及 SessionManager（读取绑定，会话按需加载）→ 等待 MCPManager 启动完成 → 启动 ChannelManager。通道收到输入即可直接提交，此时 MCP 工具已就绪，无需输入缓冲或额外就绪事件。ChannelManager 在调用通道 start 前先注册实例，避免启动期间收到输入后无法回复；start 返回 False、抛出异常或被取消时移除注册。终端监听默认绑定本机地址；监听端口被占用等 OSError 在 TerminalChannel 中记录日志并继续抛出，由入口结束程序并清理资源。

配置使用稳定的实例 ID，包含 type、enabled 和通道连接参数。一个 QQ 实例增加到三个 QQ 实例，只增加实例配置，不修改 AgentRuntime。

当前由 Config.load() 一次读取 config.yaml，AgentRuntime 内部创建 ChannelManager(config, message_dispatcher, self.submit, self.session_manager)，两者共享同一个 Config 和 MessageDispatcher 实例；管理器从 config.channels 取得实例配置，提供 add、remove、start、stop，并将 submit 原样传给各通道，MessageDispatcher 持有通道实例；尚未监听配置变化。后续配置热更新通过比较新旧配置实现：新增实例启动、删除实例停止接收并完成已有请求后关闭、参数变化更新或重启对应实例；非法配置保留旧实例并记录原因。现有 remove 是关闭资源的基础接口，后续热更新还需补上待处理请求的排空策略。

新通道类型需要先提供对应实现并注册；仅新增类型名称不会自动实现协议。运行中动态加载新类和已加载代码的热替换，不属于第一版范围。

### 6.3 QQ 好友私聊适配

- 使用 qq-botpy 1.x 的 Token、BotHttp 和 BotAPI 完成鉴权及 REST 调用；不直接运行 SDK 的 Client.run。SDK 的 Client.close 不负责完整取消网关和心跳任务，因此使用项目已有的 websockets 16.x 管理连接及任务生命周期。
- `config.yaml` 的 QQ options 配置 app_id_env、secret_env、is_sandbox；环境变量名默认 QQ_APP_ID、QQ_APP_SECRET，凭据放在已被 Git 忽略的本地 `.env`，由 Config 解析后传给 QQChannel，通道不再自行读取环境变量。好友私聊默认使用正式 API。
- 订阅 public_messages 对应的事件位，但只处理 C2C_MESSAGE_CREATE。reply_target 使用用户 openid；request_id 关联原始 QQ msg_id，发送时附带 msg_id 和递增 msg_seq，使用被动回复接口。
- 私聊 input 通过注入的 submit 回调直接提交，并携带 QQChannel.session_id。该 ID 启动时恢复本入口绑定，首次为空时新建；`/new` 或 `/resume <会话ID>` 通过 session 事件更新本实例属性，不影响其他通道的选择。更新属性先于 QQ 网络发送，提示发送失败不会回退会话。
- 助手文本缓存到 done 后合并回复，不回显用户输入、不逐条发送工具调用与结果。会话提示、错误和审批及时发送；`/resume` 返回会话列表，通过完整 ID 恢复，不使用终端菜单。
- `/approve <审批ID> allow|deny` 由 _process_message 在等待并发名额前交给 ApprovalBroker；并发名额用尽时仍能处理审批答复。通道停止时通过 submit 提交 ChannelDisconnected，由 Runtime 调用 ApprovalBroker.disconnect 拒绝该来源尚在等待的审批。
- 初次连接失败或超时在 QQChannel 中记录日志、关闭连接并返回 False，ChannelManager 移除该实例的注册，不中断常驻程序；首次 READY 后断线每隔 3 秒重新获取网关并鉴权。stop 取消并等待网关、心跳，清理本轮回复关联并关闭 HTTP 客户端。

本版只支持单分片机器人和纯文本。超长文本切分、富媒体、断线消息补偿与完整去重暂不处理。真实收发仍需用户在 QQ 客户端配合验证；连接成功不代表实际收发权限和内容审核已验证。

## 7. 执行池扩展与本轮实施边界

### 7.1 保留执行调度边界

submit 创建的请求任务进入处理函数后，AgentRuntime 直接调用 agent_loop 并消费事件流，不再设置 Runner/AgentRunner 抽象层。执行池暂不实现，未来有具体需求再引入执行边界。通道、输入结构和 MessageDispatcher 不依赖调度实现，也不直接依赖线程池或进程池。

后续可以在 submit 及 Runtime 内部替换调度实现，接入线程池或进程池，选择依据是阻塞 I/O、CPU 工作和隔离需求。无论使用哪种方式，都需满足：

- 同一会话顺序执行；不同会话的计划和可变执行状态独立，长期记忆仍按本项目约定共享。
- 会话调度、JSONL 写入和输出分发保留明确的唯一管理方，工作单元只提交执行事件。
- 进程间传递可序列化的请求与事件，不直接传递 WebSocket 连接、异步锁、模型客户端或 MCP 会话。
- 工作者跨线程或进程运行时，其异步客户端和连接由对应运行环境创建、关闭；普通进程内异步队列不能直接当作跨进程通道使用。
- 跨执行边界仍需保证工具调用先落盘再执行，必要时由协调端确认持久化成功后才让工作者继续。

当前同步阻塞的工具操作需要避免长期占用常驻事件循环；可以在执行边界逐步迁出，不能仅增加协程并发数就认为监听和收发已经不会阻塞。

### 7.2 已落地的文件边界

| 文件 | 实现内容 |
| --- | --- |
| src/__main__.py | 读取 Config，仅创建 AgentRuntime(config)，调用 start/stop 完成启动和收尾。 |
| src/config.py、config.yaml | 集中配置解析、项目根目录、环境凭据解析及运行参数。 |
| src/terminal.py、src/ui/terminal_ui.py | 独立客户端、键盘输入、菜单、事件和历史展示。 |
| src/channels/base.py、manager.py | InboundType、InboundMessage、ChannelDisconnected、Submit 回调、MessageDispatcher、实例管理与 QQ 初始会话注入。 |
| src/channels/terminal.py、qq.py | 终端 WebSocket 收发、QQ 官方鉴权与好友私聊适配。 |
| src/runtime/runtime.py、permissions.py | AgentRuntime 管理模型/MCP 与通道，按输入类型分发、协调命令和 Agent 执行、事件持久化及审批。 |
| src/session/session.py、session_manager.py、storage.py | Session 保存单个会话状态；SessionManager 管理会话和入口绑定；storage 模块函数执行 JSONL 读写。 |
| src/agent/core.py | 异步事件生成器，不依赖终端或 storage 模块。 |

## 8. 运行与验证

启动常驻端：python -m src；另开终端：python -m src.terminal。WebSocket 使用 websockets 16.x，默认地址为 ws://127.0.0.1:8765。QQ 启用后由同一常驻进程连接，网关断线可重新连接；终端客户端自动重连、配置热更新、线程池和进程池均未实现。

此前多通道改造的测试覆盖如下；本轮输入协议与 SessionManager 改造仅适配现有调用入口，未运行测试：

- tests/unit/test_channels.py：真实 WebSocket 与本地 SDK 模拟响应，覆盖新建、工具批次先落盘、审批允许和拒绝、历史共享、删除、断线继续执行、服务重建恢复、持久化失败阻止工具执行。
- tests/unit/test_sessions.py：原有 JSONL、call_id、工具和恢复校验，已适配异步事件消费。
- tests/unit/test_qq.py：本地真实 WebSocket 模拟 QQ 网关，覆盖 Hello/Identify/READY/ACK、首个心跳携带 READY 序号、忽略群消息、私聊提交与原始 msg_id 回复、审批绕过普通请求、`/new` 到 JSONL 的往返、初次失败和超时清理。
- tests/integration/live_qq.py：读取本地 QQ 配置，经正式 ChannelManager 完成真实令牌获取、机器人资料查询、网关 READY 和心跳 ACK，停止后检查没有新增后台任务。2026-11-15 已通过；没有调用模型或发送真实 QQ 消息。调试发现 READY 前发送心跳无法收到 ACK，已改为 READY 后启动心跳。该阶段本地回归共 18 项通过；本轮统一配置和移除 Runner 后仅做静态检查，测试入口已适配，尚未重新执行。
- tests/integration/live_channels.py：独立常驻进程与终端客户端，使用实际 prompt-toolkit 输入框及菜单投喂按键，完成 /new、分两轮真实调用 read_file 与 PowerShell、断开重连、/resume 和历史续聊；5 次主模型请求。测试不替代人工确认终端排版与按键手感。
- 原有 live_sessions.py、live_mcp.py、live_mcp_http.py 已适配新的 Agent 事件入口，分别验证真实跨进程历史恢复、stdio MCP 和 HTTP MCP 调用。

测试仅使用 tests 下独立临时目录；关闭本次创建的连接、后台任务和子进程后，无论成败均清理配置、日志、会话和工具文件，不删除正式会话或记忆。依赖变更仍只修改 pyproject.toml，由用户执行 uv lock、uv sync。

## 9. 集中配置与启动依赖

```python
config = Config.load()                 # config.yaml 与 .env，只在配置层读取。
runtime = AgentRuntime(config)        # 构造 client、MCPManager 和 ChannelManager；此时不连接网络。
await runtime.start()                 # 内部启动 MCP、恢复会话并启动 ChannelManager。
# 退出时 await runtime.stop()，统一关闭通道、请求任务和共享资源。
```

模型名称、base_url、最大并发请求数 max_concurrent_requests、PowerShell 超时、工作区、额外允许目录，以及通道和 MCP 服务器由 YAML 配置。会话、技能、记忆、日志、工具结果和历史归档的目录名常量分别放在各自负责的模块，仅保存相对名称，使用时与 src/config.py 的 PROJECT_ROOT 拼接，不从 YAML 读取。密钥继续使用环境变量，不写入 YAML。工作区和额外允许目录的相对路径以所选配置文件所在目录为基准，默认工作区为项目根目录。

AgentRuntime 直接消费 agent_loop 的事件，并安排辅助记忆提取。__init__ 统一构造 AsyncOpenAI、MCPManager、SessionManager 和 ChannelManager，并向管理器传入 self.submit；start 不恢复全局会话，依次等待 self.mcp.start() 与 self.channels.start()，不额外捕获或包装启动异常。通道直接提交输入，无需输入读取任务或额外就绪事件；agent_loop 直接使用 MCPManager 的工具列表，不接收 tools_ready 或其他初始化任务。Runtime 不设置 accepting 开关；退出时关闭通道并等待已有请求和记忆任务，最后关闭 MCP 和模型客户端。

原 src/server.py 已合并到 src/__main__.py；src/runtime/runner.py、.channels.yaml 和 .mcp.json 已移除，没有保留兼容入口。文件工具、权限检查、系统提示词、记忆及上下文压缩显式使用当前 Config，不再依赖各模块的全局工作区、模型名或目录实例。算法阈值和协议常量仍留在对应实现模块。

本轮 submit 并发与 Runtime 生命周期重构仅做静态检查，相关测试代码已同步，未运行测试或真实连接验证。

当前输入依赖方向：AgentRuntime → ChannelManager(config, message_dispatcher, self.submit, self.session_manager) → Channel。通道持有提交回调，解析完成后直接调用 self.submit(message)，断线时调用 self.submit(ChannelDisconnected(...))；不再设置各通道输入队列、receive 异步生成器、多通道输入合并或统一输入读取任务。退出时停止通道后等待已提交请求及记忆任务，再关闭共享资源。本轮直接提交改造仅做静态检查，现有 QQ 测试入口已同步，未运行测试或真实连接验证。
