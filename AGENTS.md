## 项目说明
agent

## 要求
- 依赖相关的操作，你帮我改toml即可，uv lock，uv sync等命令我自己执行；
- 每个配置/全局变量都要写适当的中文注释说明；
- **我没明确要求开始写代码就先不要写代码，只和我探讨技术方案，我觉得可以了才会明确和你说开始开发**；
- 不用写非必要的兜底逻辑比如读取配置文件以外的默认值，不要写莫名其妙的不可达的异常处理(除非特别容易出现的异常，否则别写)，除非我特别要求；并且写完代码不用帮我跑测试；
- 代码实现要优雅，结构清晰，不要为了完全不改旧代码只追加，而去写很绕的逻辑；
- 字段要有明确类型标明，复杂情况下使用数据类+枚举类型，不要用dict魔法值；
- 禁止使用方法内方法；
- 改代码不要删我的注释，可以补充；
- 修改了代码后，如果是替代了旧逻辑，旧代码用不到了记得清理掉；
- 关键分支，异常报错和兜底处理记得记录日志，方便排查；
- 无特备要求，只用改业务代码，不用改测试文件和对应文档内容；
- 多写注释，每个函数/方法最好都要写成如下详细的说明
    ```
    async def create_guild_role_member(
            self,
            guild_id: str,
            role_id: str,
            user_id: str,
            channel_id: str = None,
        ) -> str:
            """
            增加频道身份组成员。

            Args:
            guild_id (str): 频道 ID。
            role_id (str): 身份组 ID。
            user_id (str): 要添加到角色的用户的用户 ID。
            channel_id (str): 您要在其中创建角色的频道的 ID。如果要删除的身份组ID是5-子频道管理员，需要增加channel对象来指定具体是哪个子频道

            Returns:
            成功执行返回`None`。
            """
    ```
- 代码要具有可读性，1个方法内部也可以写注释，并且关联性差的换行隔开，便于审阅，比如
    ```
    async def _chat(self, inbound_message: InboundMessage) -> bool:
        """处理审批、同轮追加和排队。返回 True 表示原请求的 DONE 已交由队列负责。"""
        
        requester_id = get_owner_id(inbound_message.channel_id, inbound_message.reply_target)
        session = self.session_manager.sessions.get(inbound_message.session_id)
        
        # 目前设计是等待审批期间仍然允许追加消息，只有 yes 和 no 被视为审批答复。
        # 回复审批 和 追加消息，不占用并发名额，所以先单独判断
        if session is not None and session.active_turn is not None:
            # 检验会话是否已被占用
            if session.owner_id != requester_id:
                logger.warning("拒绝跨来源追加：session=%s requester=%s", session.id, requester_id)
                await self.session_manager.message_dispatcher.send(
                    inbound_message, TextEvent(type=OutboundType.ERROR, text=f"该会话已被 {session.owner_id} 占用，请稍后再试。")
                )
                return False
            
            # 用户审批处理
            approval = session.pending_approval
            if approval is not None and inbound_message.input in {"yes", "no"}:
                if session.active_turn.stop_finished is None and not approval.done():
                    approval.set_result(inbound_message.input == "yes")
                    logger.info("工具审批答复：session=%s answer=%s", session.id, inbound_message.input)
                return False  # 已进入中断处理时，忽略迟到的审批答复。
            
            if self.config.message_append_mode == "steer":
                await self._steer(inbound_message, session)
                return False
    ```