# QQ 多模态输入与附件回传设计

> 设计草案，基于 miniAgent `5e7cb6d`。下文的接口和行为是拟议方案。尚未改动业务代码，也未用真实 QQ 机器人验证。

**QQ 负责收发附件，会话层负责构造模型输入，Agent 通过工具处理文件并显式交付结果。** 文本继续走现有流程。图片既能直接给模型看，也能作为本地文件交给工具。Word 等文档按需读取、编辑和另存。

**已确认的首版策略**

- **外发审批（B）**　`send_file` 复用 `allowed_dirs` 规则。本轮工作目录和配置允许目录内免审批，任一文件越界则整批审批。详见第 6.3 节。
- **附件保留（A）**　暂不自动删除已保存的附件，用户自行清理。详见第 4.2 节。

## 1. 从一次完整对话看调用链

用户在 QQ 私聊里先发 `报告.docx`，再发一张截图并说「照图修改第二章，把修订稿和预览图发给我」。

1. QQ 下载原文件并按消息顺序提交。只有文件时也能进入会话，任务不明确就询问用户想怎么处理。
2. 后端沿用已有的会话绑定。第二条消息根据当前状态进入同一轮或下一轮，模型能看到文档路径、修改要求和截图内容。
3. Agent 通过 Word Skill 读取第二章，修改副本，生成并检查 `报告-修订版.docx` 和 `第二章.png`。原稿保持不变。
4. 模型确认文件已生成后调用一次 `send_file(paths=[...])`。QQ 依次发出可下载的 Word 文件和可直接查看的图片。
5. 模型依据实际发送结果说明改了什么、哪些文件已发出。工具读过的原图、草稿和中间截图留在本地。

```text
QQChannel._receive → 下载附件 → InboundMessage(input, attachments)
    → AgentRuntime.submit → MessageProcessor → 排队 / 同轮追加
    → TurnRunner.run_turn → SessionManager.record_pending_inputs
    → build_input_message → 请求模型 → 调用现有工具或 Skill 处理文件

模型调用 send_file(paths)
    → 检查路径与外发权限 → 逐个发送 AttachmentEvent
    → SessionManager.send_turn_event → MessageDispatcher.send
    → QQChannel.send → 上传资源 → 发送图片或文件消息
    → ToolResult 汇总发送结果 → 模型回答 → DONE
```

首版面向现有 QQ 好友私聊。终端收到附件事件时展示本地路径。群聊、语音转写、视频处理、终端上传和定时任务主动发文件另行设计。

## 2. 统一附件表示

在 [channels/base.py](../src/channels/base.py) 增加一个渠道无关的数据类。收、发两端都使用已落盘的文件。

```python
@dataclass(frozen=True)
class Attachment:
    path: Path      # 实际访问的本地绝对路径
    name: str       # 供用户查看的文件名
    mime_type: str  # 根据内容和文件类型确认的媒体类型
```

给现有 `InboundMessage` 末尾增加一个字段，保留 `input: str` 和原有构造方式。

```python
attachments: list[Attachment] = field(default_factory=list)
```

在 `OutboundType` 增加 `ATTACHMENT`，对应的事件只带一个附件。

```python
@dataclass(kw_only=True)
class AttachmentEvent(OutboundEvent):
    type: OutboundType = OutboundType.ATTACHMENT
    attachment: Attachment
```

**一条输入可以带多个附件，一次工具调用也可以发送多个文件。** 出站时按文件拆成事件，因为现有分发器每次只能返回一次投递结果。这样可以准确区分「修订稿已发送，预览图未确认」，无需改造所有渠道的返回值。

QQ 的临时 URL、上传凭据、消息 ID 和回复序号都留在 [QQChannel](../src/channels/qq.py)。继续由后端选择会话，模型和工具均不需要知道 QQ 的用户标识。

## 3. QQ 如何接收附件

### 3.1 接收、下载与顺序

当前 `QQChannel._receive()` 直接忽略空文本，带说明的图片也只取文字。改为校验发送者和消息 ID 后，仅在文字和附件都为空时忽略。先按现有 `request_id` 去重、登记 `QQReply`，再准备附件。

网关读取循环还负责心跳确认。将耗时的下载移出该循环，按同一个 QQ 用户的接收顺序完成「准备附件 → submit」。**后来的纯文字也要遵守这个顺序**，否则大文件下载期间收到的「帮我改一下」会先到模型。

- 可以在 QQChannel 内为有待处理消息的用户串联短任务，前一个任务提交后即交给下一个。不同用户互不等待。
- 只等待文件准备和同步的 `submit()`，不等待整个 Agent 轮次。审批答复和追加消息仍可在执行期间到达。
- 下载失败要告知用户并释放未提交请求的回复记录。单条失败不阻塞后续消息，渠道停止时收回未完成的下载任务。已提交的请求仍由原来的 `DONE` 收尾。

### 3.2 文件放在哪里

建议在项目根目录使用独立的 `attachments/`，实现时加入 `.gitignore`。示意如下。

```text
attachments/
├── incoming/2026-12-17/<随机目录 A>/报告.docx
├── incoming/2026-12-17/<随机目录 B>/参考图.png
└── outgoing/<会话 ID>/
    ├── 报告-修订版.docx
    └── 第二章.png
```

收件时 QQ 还不知道最终会话 ID，因此下载路径不依赖会话绑定。每个附件单独放在一个随机目录中，同名文件互不覆盖。生成文件时已知会话 ID，可以使用本会话的交付目录，同名产物另存。

- 只下载 QQ 附件字段中的受信媒体地址，校验协议、来源和重定向目标。普通消息里的网址仍按文本处理。
- 限制下载时间、文件数、单文件和整条消息的实际字节数。用临时文件接收，完成校验后再交给工具，失败清理残片。
- 清理文件名中的路径、控制字符和系统保留名，确认最终路径在目标目录内。图片按内容识别格式并检查解码尺寸。未知格式按普通文件处理，不能仅凭扩展名交给视觉模型。
- 下载出错时向用户点明失败的附件。建议首版整条消息准备齐后再提交，失败则提示重发，防止模型漏掉关键依据继续编辑，或把原本随附件发送的文字单独当作命令执行。

### 3.3 进入现有消息处理流程

[MessageProcessor](../src/message_process/message_processor.py) 还有一处纯文本判断，须与 QQ 入口一起调整。

| 情况 | 处理方式 |
| --- | --- |
| 纯文字 | 继续识别斜杠命令、审批答复和普通聊天 |
| 只有附件 | 接受为聊天，跳过要求非空文字的 `_try_command()` |
| 文字和附件 | 整条作为聊天。附图的 `yes` 不批准工具，附文件的 `/delete` 不触发会话删除 |
| 首条输入、排队、同轮追加 | `queued_inputs` 和 `pending_inputs` 已保存完整的 `InboundMessage`，直接沿用 |
| 队列展示、取消或中断退回 | `queue_text` 展示文字和文件名，纯附件也有可读标识。退回的是提示，用户仍需重新发送 |
| 切换会话 | 只从目标会话历史取得附件引用。无需维护 QQ 端的「最近一个文件」 |

## 4. 模型怎样看到附件

### 4.1 一个入口构造用户消息

沿用 [build_input_message()](../src/session/session_manager.py)。纯文本保持原来的字符串，主动指令保持现有角色。用户携带附件时使用有序内容块，按原顺序将每个附件的说明和对应图片放在一起。

| 输入 | 交给主模型的内容 | 目的 |
| --- | --- | --- |
| 用户正文 | 有正文时放在首个 `input_text` | 保留原始指令 |
| 图片 | 独立的文件名和路径说明，紧跟 `input_image` | 直接识图，后续可裁剪、标注或重新读取 |
| Word、Excel、PDF 等 | 独立的文件名和路径说明 | 按任务选工具读取所需内容，避免每轮重复提取全文 |

以下为同一条消息附带图片和文档时的示意，路径和图片数据已缩写。

```json
{
  "type": "message",
  "role": "user",
  "content": [
    {"type": "input_text", "text": "照图修改第二章，把修订稿和预览图发给我。"},
    {"type": "input_text", "text": "[附件] 报告.docx | D:/…/A/报告.docx"},
    {"type": "input_text", "text": "[附件] 参考图.png | D:/…/B/参考图.png"},
    {"type": "input_image", "image_url": "data:image/png;base64,…"}
  ]
}
```

分两次发送时保留两条用户消息，保持原始顺序。文件名、附件说明和文档里的文字都按用户提供的资料处理，不赋予命令或审批权限。

复用 [read_images](../src/tools/local_tools.py) 的图片格式识别和 [to_openai_tool_output](../src/common/common.py) 中的图片块构造逻辑，抽出共用的小函数即可。用户上传图片无需伪造一次工具调用，也不产生 `call_id`。若排队期间图片已被移走，记录输入时留下文件缺失说明，提示补发，避免中断补记再次读取失败。

### 4.2 落盘、记忆与恢复

- **只构造一次图片内容。** 当前 [TurnRunner._append_turn_input()](../src/message_process/turn_runner.py) 先构造首条消息用于记忆召回，随后 `record_pending_inputs()` 又构造一次。召回只需原始正文，将图片读取和编码留在统一记录输入时。首条、追加和中断补记共用该入口。
- **会话历史**沿用 Responses 消息和现有 JSONL。图片的 Data URL 随用户消息落盘，Word 只存可重读的文件引用。模型后续读取的内容仍按普通工具结果记录。无需单独维护附件表。代价是图片同时占用本地文件和历史空间，需要限制图片大小。
- **长期记忆**目前会拼接所有文本块。为系统生成的附件说明约定独立的块格式，召回和提取时跳过这些说明，保留用户正文。队列、日志和终端预览不展示图片编码、下载地址或上传凭据。
- **压缩与恢复**沿用 [retain_user_messages()](../src/compact/compactor.py) 的文本预算。被保留的用户消息会去掉图片块，路径说明仍可用于 `read_images`。预算外的旧附件引用可能丢失，重要的在用路径应写入压缩摘要。原文件缺失时明确请求补发。
- **附件保留（已确认）**　已保存的原件和产物留在本地，由用户自行清理。`DONE`、`/new`、压缩、重启和 `/delete` 都不删除这些文件。`/delete` 仍只处理会话与绑定。下载失败的临时残片由渠道清理。手动删除原件后历史路径可能失效。

## 5. 文件处理由谁负责

QQ 下载成功只表示本地已有文件。要完成「按图片改 Word 并返回」这个任务，还需要一个可执行的文档处理流程。

| 工作 | 负责方 | 产物 |
| --- | --- | --- |
| 看图、理解标注 | 主模型直接读取图片，后续按需调用 `read_images` | 修改要求、需要核对的区域 |
| 读写 Word | Word Skill 指导 Agent 调用配套脚本 | 目标段落和表格、另存的 `.docx` |
| 生成和检查预览 | 脚本调用可用的文档渲染程序，Agent 用 `read_images` 核对 | 确认过的页面图片 |
| 将选定产物返回用户 | `send_file` | 每个文件的发送结果 |

miniAgent 已有 [SkillLoader](../src/tools/skill.py)、`load_skill` 和 `powershell`。建议首版随功能提供 `skills/word/SKILL.md` 和配套脚本，覆盖读取段落与表格、按定位修改、另存、重新打开核对。仅增加一个通用的发送工具即可，文档编辑逻辑留在技能内。

附件作为数据使用，不自动运行其中的宏、脚本或嵌入程序。首版以 `.docx` 为验收格式。旧版 `.doc` 的转换和复杂版式保真需要单独验证。若环境缺少可用的渲染程序，明确说明预览未生成，仍可交付已检查的修订稿。

## 6. 如何把结果发回用户

### 6.1 区分工具结果与用户附件

[ToolResult](../src/tools/tool.py) 已支持图文混合。现有 [ToolManager.execute_batch()](../src/tools/tool_manager.py) 将完整结果交给模型和会话历史，将 `log_output()` 的短预览交给渠道。这套行为继续保留。

- `read_images` 返回十张图片，模型可以检查十张，QQ 只收到现有工具摘要。
- `send_file` 选中其中一张，QQ 收到一张真实图片，模型得到一条文本形式的发送结果。
- 回答正文里出现路径、Markdown 图片或示例代码都不触发上传。历史回放也不触发发送。

### 6.2 工具如何取得回复能力

在 [local_tools.py](../src/tools/local_tools.py) 注册异步本地工具，使用已有的 `uses_context=True`、`supports_parallel=False`。模型只提供非空的路径列表，不能指定目标账号、渠道、消息 ID 或上传地址。

```python
async def run_send_file(paths: list[str], *, context: ToolContext) -> ToolResult:
    ...
```

在现有 `ToolContext` 增加一个按轮次绑定的发送能力。下面是类型和绑定方式示意。

```python
# ToolContext 中的字段，未开放附件发送的轮次使用 None
send_attachment: Callable[[AttachmentEvent], Awaitable[ReplyTarget | None]] | None

# TurnRunner.run_turn 创建 ToolContext 时绑定本轮首条请求
send_attachment = (
    partial(self.session_manager.send_turn_event, session, inbound_message)
    if inbound_message.source == InputSource.USER else None
)
```

这样可以复用 [send_turn_event()](../src/session/session_manager.py) 和现有 `MessageDispatcher`。工具不持有 QQ 客户端，也无需把整个 `SessionManager` 传进工具。共享工具注册表不保存当前请求。

假设 A 发起任务，B 追加参考图，C 回复工具审批。B 和 C 各自结束，原轮次仍用 A 的 `request_id` 和 `QQReply` 发附件。若 B 排队成为独立轮次，则用 B 自己的回复记录。主动任务没有固定的用户请求，首版不向当前接管者或额外通知目标转发文件。

### 6.3 发送范围与执行顺序

**外发审批（已确认）**　`send_file` 与 `read_images` 共用 [tool_guard.py](../src/security/tool_guard.py) 中的多路径检查规则。交付目录仅用于整理产物，不授予额外权限。

1. 文件生成完成并确认结果后，再在下一批工具调用中发送。同批工具会创建并发任务，按顺序记录结果不能保证生成先于上传。
2. 工具执行前，`is_outside_allowed_dirs()` 按本轮 `context.cwd` 解析路径。全部文件都在 `context.cwd` 或 `config.allowed_dirs` 任一目录及其子目录内时免审批。任一文件越界，整批一次审批。拒绝或无法审批时整批不上传。
3. 审计通过后，工具用 `resolve_path` 解析全部路径，只接受存在、可读的本地普通文件。发送前检查所有文件的类型和大小，任一项无效时整批返回错误。
4. `run_send_file` 按参数顺序逐个等待 `context.send_attachment(AttachmentEvent(...))`。首个未获确认的文件处停止，区分已确认、未确认和未尝试的文件。部分失败通过一个带 `is_error=True` 的文本结果完整说明。

假设一次发送三个文件，第二个文件发送超时。工具向模型返回以下结果。

```text
已发送：报告-修订版.docx
发送结果未确认：第二章.png
尚未尝试：附表.xlsx
```

分发器目前只返回成功或失败，无法据此判断 QQ 是否已经接收超时的请求。不要自动整批重发。中断或重启时沿用已有的待完成工具恢复流程，补记结果未知，不重放有外部效果的操作。

这条规则只检查实际路径。允许目录内的文件即使含有敏感信息，也不会因内容触发额外审批。

### 6.4 渠道如何处理事件

**QQ** 在 `QQChannel.send()` 中处理 `AttachmentEvent`。沿用当前请求的目标校验和 `QQReply`，上传资源后再发送媒体消息。图片按图片消息展示，普通文件保留可识别的文件名。审批、附件和最终文字共用原消息的回复序号，各条回复依次递增。

只有 QQ 确认消息发送成功后，渠道方法才正常返回。上传成功但发消息失败、没有返回值、渠道不支持此事件，都要向分发器报告失败。附件在工具执行时发送，文字回答仍由 `DONE` 合并发送并释放回复记录。日志只保留诊断所需的请求标识、类型、大小和状态。

**终端** 在 [TerminalChannel.send()](../src/channels/terminal.py) 的序列化边界把 `Path` 转成字符串，避免直接将 `Path` 交给 JSON 编码器。[TerminalClient](../src/ui/terminal.py) 展示文件名与本地路径，无需复制文件。结果描述为已向终端展示路径。

## 7. 预计改动范围

下表按职责列出落点，供实施时逐项核对。本次只提交设计草案。

| 位置 | 改动 |
| --- | --- |
| `src/channels/base.py` | `Attachment`、输入附件列表、队列展示、`AttachmentEvent` |
| `src/channels/qq.py` | 解析、保序下载、上传、发送、错误反馈与回复记录清理 |
| `src/message_process/message_processor.py` | 接受纯附件，仅对纯文字识别命令和审批 |
| `src/session/session_manager.py`、`src/common/common.py` | 构造用户消息，复用图片内容块转换，提供交付目录 |
| `src/message_process/turn_runner.py`、`src/memory/memory.py` | 首条消息召回只用正文，绑定本轮发送能力，过滤附件说明 |
| `src/tools/tool.py`、`src/tools/local_tools.py`、`src/security/tool_guard.py` | 扩充 `ToolContext`，注册 `send_file`，校验发送路径与审批 |
| `src/prompt/developer.py`、`src/prompt/compact.py` | 说明产物目录、按需使用附件和压缩时保留关键引用 |
| `src/channels/terminal.py`、`src/ui/terminal.py` | 序列化并展示附件路径 |
| `skills/word/`、`.gitignore` | Word 操作说明和脚本，忽略本地附件目录 |

保持 `AgentRuntime.submit`、会话选择、`Channel.send` 接口、`ToolResult` 和会话存储格式不变。先用现有数据类、普通函数和工具注册机制完成一个完整场景。后续接入新渠道只实现收发适配，增加文档类型优先扩展 Skill。

## 8. 实施顺序与验收

**QQ 好友私聊已有文件收发接口。** 以下流程已对照腾讯 SDK 源码，当前机器人账号尚未实测。

1. **接收**　从 [C2C 消息的 attachments](https://github.com/tencent-connect/qqbot-nodejs/blob/5763781b09a1b85fd688d6e7cb9ec5d6fcaadae5/src/protocol/types.ts#L286-L327) 取得 `url`、`content_type` 和可选的 `filename`，再下载文件字节。网关消息只提供附件信息。
2. **上传**　小文件走 [单次上传](https://github.com/tencent-connect/qqbot-nodejs/blob/5763781b09a1b85fd688d6e7cb9ec5d6fcaadae5/src/protocol/api/media.ts#L96-L141)。向 `POST /v2/users/{openid}/files` 提交纯 Base64 的 `file_data` 和 `srv_send_msg=false`。图片用 `file_type=1`，Word 等普通文件用 `file_type=4` 并传 `file_name`。无需自建公网文件服务。大文件另有[分块上传流程](https://github.com/tencent-connect/qqbot-nodejs/blob/5763781b09a1b85fd688d6e7cb9ec5d6fcaadae5/USAGE.md#102-大文件分块上传自动)。
3. **发送**　取得上传返回的 `file_info` 后，向 `POST /v2/users/{openid}/messages` [发送媒体消息](https://github.com/tencent-connect/qqbot-nodejs/blob/5763781b09a1b85fd688d6e7cb9ec5d6fcaadae5/src/protocol/api/media.ts#L176-L189)，使用 `msg_type=7` 和 `media.file_info`，被动回复沿用原消息 ID 和递增序号。

本地 `qq-botpy 1.2.1` 的 `post_c2c_file()` 只提供 URL 参数。建议仅在 QQ 适配层通过已有鉴权 HTTP 客户端补齐本地上传请求，发消息继续用 `post_c2c_message()`。

第一步用无敏感信息的小图片和小文档验证上述流程。核对普通文件往返的文件名、内容一致性和能否打开，同时确认多次被动回复的次数与时限、文件尺寸限制及长任务结束后的行为。

再按「图片问答 → 原文件回传 → Word 编辑并回传 → 追加与恢复」逐步验收。

| 场景 | 可观察的通过条件 |
| --- | --- |
| 只发截图、图文混发、多图 | 输入不丢失，模型能指出图中具体内容，图片与文件名顺序一致 |
| 先发 Word，紧接着发要求 | 即使下载较慢，后续要求也能引用正确文件，其他用户和网关心跳不被阻塞 |
| 按图改 Word，返回文档和预览图 | 原件未变，修订稿可下载并打开，修改位置正确，QQ 能直接查看预览 |
| 只读图片、生成多个草稿 | 未调用 `send_file` 时不会把工具结果、草稿或路径示例自动发出 |
| 发送工作目录、允许目录和目录外文件 | 前两类免审批。混入任一目录外文件时整批仅询问一次，拒绝后连目录内文件也不发送 |
| 删除会话后检查本地目录 | 会话和绑定已清除，已保存的附件仍可由用户打开和手动清理 |
| 排队、追加、审批和中断 | 附件跟随正确请求，带附件的 `yes` 不生效，停止后不再发送剩余文件 |
| 多附件下载不完整、文件缺失、拒绝审批、上传失败 | 用户知道失败的是哪个文件，材料不全时不误执行，未获授权的文件未上传，已成功文件不重复发送 |
| 重启恢复、压缩后追问、新建会话 | 可用引用能重读，缺失原件会提示补发，新会话不会自动带入上个会话的文件 |
| 纯文本和终端 | 原有普通对话、命令和工具预览正常，终端能展示路径，历史不打印 Base64 |

## 9. 设计参考

- 腾讯 QQ 插件的 [附件处理](https://github.com/tencent-connect/openclaw-qqbot/blob/c6bb04a47219aabcd24aa50f6b9d87186a315542/src/middleware/attachment.ts#L131-L210) 和 [上下文构造](https://github.com/tencent-connect/openclaw-qqbot/blob/c6bb04a47219aabcd24aa50f6b9d87186a315542/src/dispatch/ctx-builder.ts#L116-L125) 将平台资源转换为本地路径和媒体类型。
- 腾讯 QQ 插件的 [媒体发送](https://github.com/tencent-connect/openclaw-qqbot/blob/c6bb04a47219aabcd24aa50f6b9d87186a315542/src/outbound/media-send.ts#L158-L201) 在统一入口检查路径、识别媒体类型，再交给相应发送方法。
- OpenClaw 的 [ReplyPayload](https://github.com/openclaw/openclaw/blob/f697cf1026a5cc3eeb457104f1d4172040c927fc/src/shared/reply-payload.types.ts#L9-L38) 分开表示文本和附件。miniAgent 只采用本地文件引用，继续使用已有事件分发机制。
