---
name: conversation-status
description: 指导核实当前会话的运行配置并注明来源。
allowed-tools: get_conversation_status
---
使用当前授权的会话编号调用 get_conversation_status。仅报告已核实的会话编号和模型标识，并注明来源为当前会话配置。工具失败时明确说明无法核实。
