# 从桌面输入到执行结果

[返回首页](../README.md) · [运行条件](installation.md)

```mermaid
flowchart LR
  UI[Vue 聊天界面] <-->|IPC| Main[Electron 主进程]
  Main <-->|HTTP / SSE| API[FastAPI]
  Main <-->|WebSocket| Bridge[设备桥]
  Main --> Native[Swift / C# 文件助手]
  Native --> Folder[已授权的本机目录]
  API --> DB[(PostgreSQL)]
  API --- Bridge
  Worker[Harness Worker] <-->|任务、事件、检查点| DB
  Worker <-->|本机进程间通信| Bridge
  Worker <-->|模型请求| Model[模型服务]
  Worker -.-> Optional[知识检索、扩展和工作区]
```

## 一次请求的三个身份

1. **请求**：客户端固定发送时的正文、附件、模型和请求标识。服务端按会话归属与请求指纹判定是否已经受理。网络超时后应先查原请求，不能拿修改后的草稿冒充原请求。
2. **任务**：受理后的任务由独立 Worker 领取。审批、排队、引导以及暂停与恢复是任务状态的一部分。API 收到停止请求并不表示正在执行的操作已结束。
3. **执行**：每次模型或工具调用有对应的执行身份和尝试次数。落盘回执与实际设备、目标和操作绑定；仅仅发现一个同名或同内容的文件，不能证明它由本次操作创建。

[请求指纹](../backend/app/harness/services/chat_request_fingerprint.py) · [调度与控制](../backend/app/harness/services/harness_scheduling.py) · [本地变更记录](../desktop/desktop/main/projectFiles.ts)

## 停止和核对是两件事

| 已请求停止，原文件操作仍待核对 | 服务端已经确认停止 |
| --- | --- |
| ![待核对时保留草稿与核对入口](images/receipt-check.png) | ![停止后的任务结果与原草稿](images/stopped.png) |

上图来自 Electron 开发窗口的隔离测试。界面使用实际组件，服务响应和文件选择使用合成数据，**不是**一次真实模型或桌面写入的凭证。

```mermaid
sequenceDiagram
  participant U as 用户
  participant D as 桌面端
  participant A as API 与设备桥
  participant W as Worker
  U->>D: 提交文件任务
  D->>A: 提交请求与当前设备证明
  A-->>D: 已受理，返回任务标识
  W->>W: 领取任务，登记模型或工具调用
  W->>A: 请求本机操作
  A->>D: 在原设备上核对授权和目标
  alt 具备执行条件
    D->>A: 写入前再次确认
    A-->>D: 返回当前许可决定
    opt 允许写入且设备仍在线
      D->>D: 调用原生助手并记录回执
      D-->>A: 返回文件结果
    end
  else 缺少授权或需要用户选择
    A-->>D: 提示授权、补充输入或明确结束
  end
  Note over W,D: 回执不明时只核对原操作，不根据聊天文字补写
  A-->>D: 按事件游标同步，读取正式结果
```

## 持久化边界

- PostgreSQL 保存会话、任务、执行、控制请求和可回放事件；LangGraph 使用单独的 `agent_checkpoint` Schema。模型正文预览是临时数据，不推进可靠事件的游标。
- API 与 Worker 共享同一设备通信及预览空间。当前部署方式要求同一主机或等效的私有共享目录，不能把它们随意拆成互不相通的容器。
- 本机文件、临时工作区文件与可下载产物是三类对象。访问已授权目录并不意味着内容只留在电脑上：读取的内容可能经过后端进入模型上下文。请使用不含敏感材料的测试目录。

[事件服务](../backend/app/harness/services/harness_events.py) · [预览通道](../backend/app/harness/services/harness_preview.py) · [断线恢复测试](../backend/tests/test_recovery.py)
