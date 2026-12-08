# agent_base.py
import asyncio

class AgentBase:
    """
    Base class for all agents in the system.
    Provides message history management and basic interface.
    """
    def __init__(self, name):
        """
        Initialize the AgentBase class with a name.
        :param name: str, name of the agent instance
        """
        self.name = name
        self.messages = []

    def add_message(self, role, content):
        """
        Add a message to the agent's message history.
        :param role: str, the role of the message sender (e.g. 'system', 'user', 'agent')
        :param content: str, the message content
        """
        self.messages.append({"role": role, "content": content})
        
        # 打印日志，便于调试
        if role in ["error", "warning", "critical"]:
            print(f"[{self.name}] [{role.upper()}] {content}")
        elif role == "info":
            print(f"[{self.name}] {content}")

    def clear(self):
        """
        Clear the agent's message history.
        """
        self.messages.clear()
        
    async def process_async(self, api_client, model, system_prompt, user_prompt):
        """
        通用的异步处理方法，可被子类重写
        
        :param api_client: APIClient实例
        :param model: 使用的模型名称，在online模式下可以为None，此时使用api_client默认模型
        :param system_prompt: 系统提示词
        :param user_prompt: 用户提示词
        :return: 模型响应
        """
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]
        
        try:
            # 如果model为None，使用api_client默认模型
            result = await api_client.send_messages(model, messages)
            self.add_message("info", f"{self.name} async processing completed")
            return result
        except Exception as e:
            self.add_message("error", f"Async processing failed: {str(e)}")
            raise

    def format_control_flow_info(self, control_flow_data):
        """格式化控制流信息为可读文本"""
        if not control_flow_data:
            return ""

        # 提取函数和调用图信息
        functions = control_flow_data.get("functions", [])
        call_graph = control_flow_data.get("call_graph", [])

        if not functions and not call_graph:
            return ""

        lines = []

        # 格式化函数信息
        if functions:
            lines.append("### Function Analysis:")
            defined_funcs = [f for f in functions if f.get("type") == "defined"]
            external_funcs = [f for f in functions if f.get("type") == "external"]

            if defined_funcs:
                lines.append("**Defined Functions:**")
                for func in defined_funcs:
                    lines.append(f"  - {func['name']}")

            if external_funcs:
                lines.append("**External Functions:**")
                for func in external_funcs:
                    lines.append(f"  - {func['name']}")

        # 格式化调用图信息
        if call_graph:
            lines.append("\n### Call Graph Relationships:")
            for call in call_graph:
                caller = call.get("caller", "")
                callee = call.get("callee", "")
                if caller and callee:
                    lines.append(f"  {caller} -> {callee}")

        return "\n".join(lines)
