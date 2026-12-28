import { useEffect, useState, useRef, useCallback, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import {
  Card,
  Input,
  Button,
  Space,
  Tooltip,
  Popconfirm,
  message,
  Alert,
} from "antd";
import {
  SendOutlined,
  RobotOutlined,
  ClearOutlined,
  ToolOutlined,
  ThunderboltOutlined,
  LoadingOutlined,
  FullscreenOutlined,
  FullscreenExitOutlined,
  UpOutlined,
  DownOutlined,
  SettingOutlined,
  QuestionCircleOutlined,
} from "@ant-design/icons";
import { chatStore, getConversationMessages, skillStore, type ChatMessage, type ExecutionStep } from "../../db";
import { createConversation, sendChatMessage, streamChatMessage, executeSkill as executeSkillApi } from "../../api";
import type { StreamEvent } from "../../api";
import { useConfig } from "../../config";
import { useAuth } from "../../contexts/AuthContext";
import { MagnifyingGlass, Target, GitPullRequest, ChatCircle } from "@phosphor-icons/react";
import SkillList from "../SkillList";
import LoginModal from "../LoginModal";
import type { AgentSkill } from "../../db";

// Extracted sub-components
import ChatEmptyState from "./ChatEmptyState";
import AutocompleteDropdown, { type SlashCommand, type AutocompleteType } from "./AutocompleteDropdown";
import SessionSidebar, { type ChatSession } from "./SessionSidebar";
import MessageList from "./MessageList";

const { TextArea } = Input;

interface AIChatProps {
  agentId?: string;
  onExecuteSkill?: (skill: string, params: any) => void;
}

const BASE_COMMANDS: SlashCommand[] = [
  { name: "skill", description: "执行 Agent Skill", icon: <ToolOutlined />, usage: "/skill <skill_name> [params]" },
  { name: "help", description: "显示帮助信息", icon: <QuestionCircleOutlined />, usage: "/help" },
  { name: "clear", description: "清空当前对话", icon: <ClearOutlined />, usage: "/clear" },
  { name: "settings", description: "查看当前配置", icon: <SettingOutlined />, usage: "/settings" },
];

const generateDynamicCommands = (skills: AgentSkill[]): SlashCommand[] => {
  return skills
    .filter(s => ["search_github_repos", "scan_typo", "fix_typo", "get_github_repo"].includes(s.name))
    .map(skill => ({
      name: skill.name.replace(/_/g, ""),
      description: skill.description,
      icon: <ToolOutlined />,
      usage: `/${skill.name.replace(/_/g, "")} ${skill.parameters?.filter(p => p.required).map(p => p.name).join(" ") || ""}`,
    }));
};

export default function AIChat({ agentId = "default", onExecuteSkill }: AIChatProps) {
  const { config } = useConfig();
  const llmRequestConfig = useMemo(() => ({
    enabled: config.llm.enabled,
    base_url: config.llm.baseUrl,
    model: config.llm.model,
    api_key: config.llm.apiKey,
    timeout: config.llm.timeout,
    max_output_tokens: config.llm.maxOutputTokens,
  }), [config.llm]);
  const { authenticated } = useAuth();
  const [loginModalOpen, setLoginModalOpen] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [conversationId, setConversationId] = useState<string>("");
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [showSkillPanel, setShowSkillPanel] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [historyCollapsed, setHistoryCollapsed] = useState(false);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  // Autocomplete state
  const [showAutocomplete, setShowAutocomplete] = useState(false);
  const [autocompleteType, setAutocompleteType] = useState<AutocompleteType>(null);
  const [filteredCommands, setFilteredCommands] = useState<SlashCommand[]>([]);
  const [filteredSkills, setFilteredSkills] = useState<AgentSkill[]>([]);
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [availableSkills, setAvailableSkills] = useState<AgentSkill[]>([]);
  // Set when the backend refuses for a spent free allowance (code="llm_quota"),
  // so the input area can offer the actual next step (own key on /settings)
  // instead of leaving the user with a warning message only.
  const [quotaSpent, setQuotaSpent] = useState<{ path: string; message: string } | null>(null);
  const navigate = useNavigate();

  const SLASH_COMMANDS = useMemo(() => [...BASE_COMMANDS, ...generateDynamicCommands(availableSkills)], [availableSkills]);

  const exampleCards = useMemo(() => [
    { id: "scan", title: "扫描一个仓库", description: "检查指定仓库的拼写与术语问题", icon: <MagnifyingGlass size={18} />, color: "var(--accent)", query: "扫描 ethereum/solidity 仓库的 typo" },
    { id: "discover", title: "找可贡献的项目", description: "按星标与活跃度筛选目标仓库", icon: <Target size={18} />, color: "var(--accent)", query: "找一些 stars 超过 1000、适合贡献的 Python 项目" },
    { id: "pr", title: "规划一次贡献", description: "从目标到候选 Issue / PR", icon: <GitPullRequest size={18} />, color: "var(--accent)", query: "帮我规划一次适合新手的开源贡献" },
    { id: "ask", title: "咨询贡献规则", description: "提问开源协作相关问题", icon: <ChatCircle size={18} />, color: "var(--accent)", query: "如何参与开源项目的 typo 修复？" },
  ], []);

  // --- Effects ---
  useEffect(() => {
    const loadSkills = async () => {
      const skills = await skillStore.getAll();
      setAvailableSkills(skills.filter(s => s.enabled));
    };
    loadSkills();
  }, []);

  useEffect(() => {
    const init = async () => {
      try {
        const created = await createConversation();
        setConversationId(created.conversation_id);
      } catch {
        setConversationId(`conv_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`);
      }
      await loadSessions();
    };
    init();
  }, []);

  useEffect(() => {
    if (conversationId) loadMessages();
  }, [conversationId]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // --- Session management ---
  const loadSessions = async () => {
    const allMessages = await chatStore.getAll();
    const sessionsMap = new Map<string, ChatSession>();
    allMessages.forEach((msg) => {
      const session = sessionsMap.get(msg.conversationId);
      if (!session) {
        sessionsMap.set(msg.conversationId, {
          id: msg.conversationId,
          title: `对话 ${msg.conversationId.slice(0, 8)}`,
          lastMessage: msg.content.slice(0, 50),
          timestamp: msg.timestamp,
          messageCount: 1,
        });
      } else {
        session.messageCount++;
        if (msg.timestamp > session.timestamp) {
          session.timestamp = msg.timestamp;
          session.lastMessage = msg.content.slice(0, 50);
        }
      }
    });
    setSessions(Array.from(sessionsMap.values()).sort((a, b) => b.timestamp - a.timestamp));
  };

  const loadMessages = async () => {
    if (!conversationId) return;
    const msgs = await getConversationMessages(conversationId);
    setMessages(msgs);
  };

  const switchConversation = (sessionId: string) => setConversationId(sessionId);

  const deleteSession = async (sessionId: string) => {
    const sessionMessages = await getConversationMessages(sessionId);
    for (const msg of sessionMessages) {
      if (msg.id) await chatStore.delete(msg.id);
    }
    await loadSessions();
    if (conversationId === sessionId) newConversation();
    message.success("会话已删除");
  };

  const newConversation = async () => {
    try {
      const created = await createConversation();
      setConversationId(created.conversation_id);
    } catch {
      setConversationId(`conv_${Date.now()}_${Math.random().toString(36).substr(2, 9)}`);
    }
    setMessages([]);
  };

  const clearChat = async () => {
    if (messages.length === 0) return;
    for (const msg of messages) {
      if (msg.id) await chatStore.delete(msg.id);
    }
    setMessages([]);
    await loadSessions();
    message.success("对话已清空");
  };

  // --- Autocomplete ---
  const updateAutocomplete = useCallback((value: string, cursorPos: number) => {
    const textBeforeCursor = value.slice(0, cursorPos);
    const commandMatch = textBeforeCursor.match(/^\/([a-zA-Z_]*)$/);
    if (commandMatch) {
      const query = commandMatch[1].toLowerCase();
      setFilteredCommands(SLASH_COMMANDS.filter(cmd => cmd.name.toLowerCase().startsWith(query)));
      setAutocompleteType("command");
      setShowAutocomplete(true);
      setSelectedIndex(0);
      return;
    }
    const skillMatch = textBeforeCursor.match(/^\/skill\s+([a-zA-Z0-9_:-]*)$/i);
    if (skillMatch) {
      const query = skillMatch[1].toLowerCase();
      setFilteredSkills(availableSkills.filter(skill => skill.name.toLowerCase().includes(query)));
      setAutocompleteType("skill");
      setShowAutocomplete(true);
      setSelectedIndex(0);
      return;
    }
    setShowAutocomplete(false);
    setAutocompleteType(null);
  }, [SLASH_COMMANDS, availableSkills]);

  const selectAutocompleteItem = (index: number) => {
    if (autocompleteType === "command") {
      const command = filteredCommands[index];
      setInput(`/${command.name} `);
      setShowAutocomplete(false);
      if (command.name === "skill") {
        setTimeout(() => {
          setFilteredSkills(availableSkills);
          setAutocompleteType("skill");
          setShowAutocomplete(availableSkills.length > 0);
          setSelectedIndex(0);
        }, 0);
      }
    } else if (autocompleteType === "skill") {
      const skill = filteredSkills[index];
      const params = skill.parameters?.filter(p => p.required).map(p => `"${p.name}": "..."`).join(", ");
      setInput(`/skill ${skill.name}${params ? ` {${params}}` : ""}`);
      setShowAutocomplete(false);
    }
    setTimeout(() => textareaRef.current?.focus(), 0);
  };

  const handleInputChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setInput(e.target.value);
    updateAutocomplete(e.target.value, e.target.selectionStart);
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (!showAutocomplete) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        handleSend();
      }
      return;
    }
    const items = autocompleteType === "command" ? filteredCommands : filteredSkills;
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault();
        setSelectedIndex(prev => (prev + 1) % items.length);
        break;
      case "ArrowUp":
        e.preventDefault();
        setSelectedIndex(prev => (prev - 1 + items.length) % items.length);
        break;
      case "Enter":
      case "Tab":
        e.preventDefault();
        selectAutocompleteItem(selectedIndex);
        break;
      case "Escape":
        e.preventDefault();
        setShowAutocomplete(false);
        break;
    }
  };

  // --- Messages ---
  const addSystemMessage = async (content: string) => {
    const m: ChatMessage = {
      conversationId, agentId, role: "assistant", content, timestamp: Date.now(), mode: "system",
    };
    await chatStore.add(m);
    setMessages(prev => [...prev, m]);
  };

  const showHelpMessage = async () => {
    await addSystemMessage(`📚 **可用命令列表**\n\n${SLASH_COMMANDS.map(cmd => `\n**/${cmd.name}** - ${cmd.description}\n${cmd.usage ? `\`\`\`${cmd.usage}\`\`\`` : ""}`).join("\n")}\n\n💡 **提示**\n- 输入 "/" 查看所有可用命令\n- 输入 "/skill " 查看所有可用技能\n- 使用 ↑↓ 选择，↵ 或 Tab 确认，Esc 关闭`);
  };

  const showSettingsMessage = async () => {
    await addSystemMessage(`⚙️ **当前配置**\n\n| 配置项 | 状态 |\n|--------|------|\n| AI 功能 | ${config.llm.enabled ? "✅ 已启用" : "❌ 未启用"} |\n| 模型 | ${config.llm.model || "未配置"} |\n| GitHub Token | ${config.githubToken ? "✅ 已配置" : "❌ 未配置"} |\n| 可用技能 | ${availableSkills.length} 个 |\n\n${!config.llm.enabled ? "\n⚠️ 请在设置页面配置大模型 API" : ""}`);
  };

  // --- Skill execution ---
  const generateExecutionSteps = (skillName: string): ExecutionStep[] => [
    { id: "1", name: "参数解析", description: "解析输入参数", status: "pending", icon: "tool" },
    { id: "2", name: "权限检查", description: "验证执行权限", status: "pending", icon: "shield" },
    { id: "3", name: "环境准备", description: "初始化执行环境", status: "pending", icon: "setting" },
    { id: "4", name: "执行 Skill", description: `运行 ${skillName}`, status: "pending", icon: "play" },
    { id: "5", name: "结果处理", description: "处理执行结果", status: "pending", icon: "result" },
  ];

  const updateStepStatus = (steps: ExecutionStep[], stepId: string, status: ExecutionStep["status"], progress?: number): ExecutionStep[] =>
    steps.map(step => step.id === stepId ? { ...step, status, progress, startTime: status === "running" ? Date.now() : step.startTime, endTime: status === "completed" || status === "failed" ? Date.now() : step.endTime } : step);

  const simulateDelay = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

  const updateMessageSteps = async (msg: ChatMessage, steps: ExecutionStep[]) => {
    const updated = { ...msg, steps };
    await chatStore.update(updated);
    setMessages(prev => prev.map(m => m.timestamp === msg.timestamp ? updated : m));
  };

  const executeSkill = async (skillName: string, params: any) => {
    const steps = generateExecutionSteps(skillName);
    const sysMsg: ChatMessage = {
      conversationId, agentId, role: "assistant", content: `正在执行 Skill: ${skillName}...`,
      timestamp: Date.now(), mode: "skill", skills: [skillName], steps,
    };
    await chatStore.add(sysMsg);
    setMessages(prev => [...prev, sysMsg]);

    try {
      let cs = updateStepStatus(steps, "1", "running", 50);
      updateMessageSteps(sysMsg, cs);
      await simulateDelay(300);
      cs = updateStepStatus(cs, "1", "completed", 100);
      updateMessageSteps(sysMsg, cs);

      cs = updateStepStatus(cs, "2", "running", 50);
      updateMessageSteps(sysMsg, cs);
      await simulateDelay(400);
      cs = updateStepStatus(cs, "2", "completed", 100);
      updateMessageSteps(sysMsg, cs);

      cs = updateStepStatus(cs, "3", "running", 50);
      updateMessageSteps(sysMsg, cs);
      await simulateDelay(500);
      cs = updateStepStatus(cs, "3", "completed", 100);
      updateMessageSteps(sysMsg, cs);

      cs = updateStepStatus(cs, "4", "running", 30);
      updateMessageSteps(sysMsg, cs);

      const skillDef = await skillStore.get(skillName);
      const execution = await executeSkillApi(skillName, params ?? {}, skillDef ? (skillDef as unknown as Record<string, unknown>) : undefined, conversationId);

      cs = updateStepStatus(cs, "4", "completed", 100);
      updateMessageSteps(sysMsg, cs);

      if (onExecuteSkill) onExecuteSkill(skillName, params);

      cs = updateStepStatus(cs, "5", "running", 50);
      updateMessageSteps(sysMsg, cs);
      await simulateDelay(300);

      const body = execution.result && Object.keys(execution.result).length > 0
        ? execution.result
        : { message: execution.message, mode: execution.mode, error: execution.error ?? null };

      cs = updateStepStatus(cs, "5", execution.success ? "completed" : "failed", 100);

      const resultMsg: ChatMessage = {
        conversationId, agentId, role: "assistant",
        content: `${execution.success ? "✅" : "❌"} Skill "${skillName}" ${execution.success ? "执行完成" : "执行失败"}！\n\n\`\`\`json\n${JSON.stringify(body, null, 2)}\n\`\`\``,
        timestamp: Date.now(), mode: execution.success ? "skill_result" : "skill_error",
        skills: [skillName], steps: cs,
      };
      await chatStore.add(resultMsg);
      setMessages(prev => [...prev, resultMsg]);

      if (!execution.success) message.error(execution.error || execution.message || "Skill 执行失败");
    } catch (error) {
      const failedSteps = steps.map(s => ({
        ...s,
        status: (s.id === "4" ? "failed" : s.status === "completed" ? "completed" : "pending") as ExecutionStep["status"],
      }));
      const resultMsg: ChatMessage = {
        conversationId, agentId, role: "assistant",
        content: `❌ Skill "${skillName}" 执行失败：${String(error)}`,
        timestamp: Date.now(), mode: "skill_error", skills: [skillName], steps: failedSteps,
      };
      await chatStore.add(resultMsg);
      setMessages(prev => [...prev, resultMsg]);
      message.error("Skill 执行失败: " + String(error));
    }
  };

  const handleSlashCommand = async (content: string): Promise<boolean> => {
    const parts = content.slice(1).split(/\s+/);
    const command = parts[0].toLowerCase();
    const args = parts.slice(1).join(" ");

    switch (command) {
      case "help": await showHelpMessage(); return true;
      case "clear": await clearChat(); return true;
      case "settings": await showSettingsMessage(); return true;
    }

    const matchedSkill = availableSkills.find(s => s.name.replace(/_/g, "").toLowerCase() === command);
    if (matchedSkill) {
      let params: Record<string, any> = {};
      if (args) {
        try { params = JSON.parse(args); }
        catch {
          const firstRequiredParam = matchedSkill.parameters?.find(p => p.required);
          params = firstRequiredParam ? { [firstRequiredParam.name]: args } : { query: args };
        }
      }
      await executeSkill(matchedSkill.name, params);
      return true;
    }
    return false;
  };

  const handleSend = async () => {
    if (!authenticated) {
      setLoginModalOpen(true);
      return;
    }
    if (!input.trim()) return;
    const content = input.trim();
    setInput("");
    setShowAutocomplete(false);
    setLoading(true);

    let currentConversationId = conversationId;
    if (!currentConversationId) {
      try {
        const created = await createConversation();
        currentConversationId = created.conversation_id;
        setConversationId(currentConversationId);
      } catch (error) {
        message.error("创建会话失败: " + String(error));
        setLoading(false);
        return;
      }
    }

    const userMessage: ChatMessage = {
      conversationId: currentConversationId, agentId, role: "user", content, timestamp: Date.now(),
    };
    await chatStore.add(userMessage);
    setMessages(prev => [...prev, userMessage]);

    try {
      if (content.startsWith("/")) {
        const handled = await handleSlashCommand(content);
        if (handled) {
          setLoading(false);
          await loadSessions();
          return;
        }
      }

      const skillMatch = content.match(/^\/skill\s+([a-zA-Z0-9_:-]+)(.*)?$/);
      if (skillMatch) {
        const skillName = skillMatch[1];
        const paramsStr = skillMatch[2]?.trim();
        let params = {};
        if (paramsStr) {
          try { params = JSON.parse(paramsStr); }
          catch { params = { query: paramsStr }; }
        }
        await executeSkill(skillName, params);
      } else {
        // 流式优先：先插入 assistant 占位并增量渲染文本 + tool 步骤；
        // 失败时降级到一次性 JSON 返回。
        const assistantTimestamp = Date.now();
        const aiMessage: ChatMessage = {
          conversationId: currentConversationId, agentId, role: "assistant",
          content: "", timestamp: assistantTimestamp, mode: "claude_sdk",
          steps: [],
        };
        setMessages(prev => [...prev, aiMessage]);

        const reduceStreamEvent = (ev: StreamEvent, steps: ExecutionStep[]): { text: string; steps: ExecutionStep[] } => {
          if (ev.type === "text_delta" || ev.type === "message") {
            return { text: ev.text ?? "", steps };
          }
          if (ev.type === "error") {
            // Endpoint-level refusals (e.g. the monthly free allowance is spent)
            // must be shown in the reply, not silently dropped.
            if (ev.code === "llm_quota") {
              setQuotaSpent({
                path: ev.next_step?.path || "/settings",
                message: ev.message || "本月的免费平台额度已用完",
              });
            }
            return { text: `⚠️ ${ev.message || ev.error || "请求失败"}`, steps };
          }
          if (ev.type === "tool_use") {
            const step: ExecutionStep = {
              id: ev.id ?? `s-${steps.length}`,
              name: ev.tool ?? "tool",
              description: ev.input ? `调用: ${JSON.stringify(ev.input)}` : undefined,
              status: "running",
              icon: "tool",
              startTime: Date.now(),
            };
            return { text: "", steps: [...steps, step] };
          }
          if (ev.type === "tool_result") {
            const idx = steps.findIndex(s => s.id === ev.id);
            if (idx < 0) { return { text: "", steps }; }
            const finishedSteps = [...steps];
            finishedSteps[idx] = {
              ...finishedSteps[idx],
              status: ev.is_error ? "failed" : "completed",
              endTime: Date.now(),
              description: ev.is_error
                ? `失败: ${ev.error ?? ""}`
                : `输出: ${JSON.stringify(ev.output ?? "").slice(0, 300)}`,
            };
            return { text: "", steps: finishedSteps };
          }
          return { text: "", steps };
        };

        let streamed = false;
        try {
          let text = "";
          let steps: ExecutionStep[] = [];
          for await (const ev of streamChatMessage(currentConversationId, content, llmRequestConfig)) {
            streamed = true;
            const r = reduceStreamEvent(ev, steps);
            text += r.text;
            steps = r.steps;
            const updated: ChatMessage = {
              ...aiMessage, content: text, steps,
            };
            setMessages(prev => prev.map(m => m.timestamp === assistantTimestamp ? updated : m));
          }
          if (text) {
            // A served reply means the platform allowance (or the user's own
            // key) worked this time; drop a stale "spent" notice.
            setQuotaSpent(null);
            await chatStore.add({ ...aiMessage, content: text, steps: steps.length ? steps : undefined });
          }
        } catch (error: any) {
          // 流式失败：降级到 JSON 一次性返回
          let reply;
          try {
            reply = await sendChatMessage(currentConversationId, content, llmRequestConfig);
          } catch (err: any) {
            if (err.message?.includes("conversation not found")) {
              const created = await createConversation();
              currentConversationId = created.conversation_id;
              setConversationId(currentConversationId);
              userMessage.conversationId = currentConversationId;
              reply = await sendChatMessage(currentConversationId, content, llmRequestConfig);
            } else {
              throw err;
            }
          }
          if (!streamed) {
            const fallback: ChatMessage = {
              conversationId: currentConversationId, agentId, role: "assistant",
              content: reply.reply, timestamp: assistantTimestamp, mode: reply.mode,
              metadata: { warning: reply.warning, model: reply.model },
            };
            await chatStore.add(fallback);
            setMessages(prev => prev.map(m => m.timestamp === assistantTimestamp ? fallback : m));
          }
        }
      }
    } catch (error) {
      const text = String(error);
      // The JSON fallback surfaces the refusal as `HTTP 429: {"detail": ...}`;
      // treat it the same as the stream's llm_quota event so the user still
      // gets the "add your own key" action.
      if (text.includes("HTTP 429") && text.includes("免费平台额度已用完")) {
        setQuotaSpent({ path: "/settings", message: "本月的免费平台额度已用完" });
      }
      message.error("发送失败: " + text);
    } finally {
      setLoading(false);
      await loadSessions();
    }
  };

  const handleSkillSelect = (skill: AgentSkill) => {
    const params = skill.parameters?.filter(p => p.required).map(p => `"${p.name}": "..."`).join(", ") ?? "";
    setInput(`/skill ${skill.name}${params ? ` {${params}}` : ""}`);
    setShowSkillPanel(false);
  };

  const handleExampleClick = (query: string) => {
    setInput(query);
    setTimeout(() => handleSend(), 100);
  };

  return (
    <Card className={`ai-chat-card${collapsed ? " is-collapsed" : ""}${isFullscreen ? " is-fullscreen" : ""}`} bordered={false}
      title={
        <Space size={10}>
          <div className="ai-chat-mark"><RobotOutlined /></div>
          <span className="ai-chat-title">AI 助手</span>
          {!config.llm.enabled && <span className="ai-chat-badge">AI 未启用</span>}
        </Space>
      }
      extra={
        <Space size={6}>
          <Tooltip title={collapsed ? "展开对话" : "收起对话"}>
            <Button type="text" size="small" icon={collapsed ? <UpOutlined /> : <DownOutlined />} onClick={() => setCollapsed((v) => !v)} className="ai-chat-tool" />
          </Tooltip>
          <Tooltip title={isFullscreen ? "退出全屏" : "全屏"}>
            <Button type="text" size="small" icon={isFullscreen ? <FullscreenExitOutlined /> : <FullscreenOutlined />} onClick={() => setIsFullscreen(prev => !prev)} className="ai-chat-tool" />
          </Tooltip>
          <Tooltip title="Skill 列表">
            <Button type={showSkillPanel ? "primary" : "text"} size="small" icon={<ToolOutlined />} onClick={() => setShowSkillPanel(!showSkillPanel)} className="ai-chat-tool" />
          </Tooltip>
          <Tooltip title="新对话">
            <Button size="small" icon={<ThunderboltOutlined />} onClick={newConversation} data-testid="new-conversation-button" className="ai-chat-tool" />
          </Tooltip>
          <Popconfirm title="确认清空当前会话？" description="清空后不可恢复。" okText="清空" cancelText="取消" okButtonProps={{ danger: true }} onConfirm={() => { void clearChat(); }}>
            <Button size="small" icon={<ClearOutlined />} danger className="ai-chat-tool" />
          </Popconfirm>
        </Space>
      }
    >
      <div className={`ai-chat-grid${collapsed ? " is-collapsed" : ""}`}>
        {/* Left: Session Sidebar */}
        {!collapsed && (
        <SessionSidebar
          sessions={sessions}
          activeSessionId={conversationId}
          collapsed={historyCollapsed}
          onSwitchSession={switchConversation}
          onDeleteSession={deleteSession}
          onToggleCollapse={() => setHistoryCollapsed(prev => !prev)}
        />
        )}

        {/* Middle: Chat area */}
        <div className="ai-chat-main">
          {!collapsed && (
          <div className="ai-chat-scroll">
            {messages.length === 0 ? (
              <ChatEmptyState exampleCards={exampleCards} onExampleClick={handleExampleClick} />
            ) : (
              <MessageList messages={messages} loading={loading} />
            )}
            <div ref={messagesEndRef} />
          </div>
          )}

          {/* Input area */}
          <div className="ai-chat-inputwrap">
            {quotaSpent && (
              <Alert
                type="warning"
                showIcon
                className="ai-chat-quota-alert"
                message="本月免费额度已用完"
                description="你可以继续用：在设置里填入自己的 OpenAI 兼容 API Key（地址 + 模型名 + Key），之后的请求直连你的服务商，本平台不再扣额度；也可以等下个月 1 号额度自动恢复。"
                action={
                  <Button
                    type="primary"
                    size="small"
                    icon={<SettingOutlined />}
                    onClick={() => navigate(quotaSpent.path)}
                  >
                    去设置页填自己的 Key
                  </Button>
                }
              />
            )}
            <AutocompleteDropdown
              visible={showAutocomplete}
              type={autocompleteType}
              commands={filteredCommands}
              skills={filteredSkills}
              selectedIndex={selectedIndex}
              onSelect={selectAutocompleteItem}
              onMouseEnter={setSelectedIndex}
            />
            <div className="ai-chat-inputrow">
              <TextArea
                ref={textareaRef}
                value={input}
                onChange={handleInputChange}
                onKeyDown={handleKeyDown}
                placeholder="输入消息... 使用 / 查看命令"
                rows={2}
                className="ai-chat-textarea"
              />
              <Button
                type="default"
                icon={loading ? <LoadingOutlined /> : <SendOutlined />}
                onClick={handleSend}
                loading={loading}
                disabled={!input.trim()}
                className="ai-chat-send"
              >
                发送
              </Button>
            </div>
            <div className="ai-chat-hints">
              <span className="ai-chat-hints-label">可用命令</span>
              <code>/skill</code><code>/help</code><code>/clear</code><code>/settings</code>
            </div>
          </div>
        </div>

        {/* Right: Skill panel */}
        {!collapsed && showSkillPanel && (
          <div className="ai-chat-skills">
            <div className="ai-chat-skills-head">
              <ToolOutlined /> 技能
            </div>
            <SkillList onSkillClick={handleSkillSelect} showDisabled={false} />
          </div>
        )}
      </div>
      <LoginModal
        open={loginModalOpen}
        onClose={() => setLoginModalOpen(false)}
        reason="AI 对话功能需要登录后使用"
      />
    </Card>
  );
}
