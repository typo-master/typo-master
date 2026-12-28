import { useState, useEffect } from "react";
import { useLocation } from "react-router-dom";
import { useAuth } from "../contexts/AuthContext";
import {
  Card,
  Form,
  Input,
  InputNumber,
  Switch,
  Button,
  Typography,
  Space,
  Divider,
  Alert,
  message,
  Tabs,
  Tag,
  List,
  Progress,
} from "antd";
import {
  ApiOutlined,
  GithubOutlined,
  SaveOutlined,
  EyeOutlined,
  EyeInvisibleOutlined,
  InfoCircleOutlined,
  CheckCircleOutlined,
  RobotOutlined,
  KeyOutlined,
  LinkOutlined,
  ClockCircleOutlined,
  FileTextOutlined,
} from "@ant-design/icons";
import { useConfig, defaultConfig } from "../config";
import {
  fetchPermissions,
  updatePermissions,
  fetchGithubAccounts,
  activateGithubAccount,
  unbindGithubAccount,
  fetchCredentialKinds,
  bindGithubToken,
  type GithubAccount,
} from "../api";
import MCPManager from "../components/MCPManager";
import { PageHeader } from "../components/PageParts";
import { Cpu, GithubLogo, ShieldCheck, Plugs, Key, Robot } from "@phosphor-icons/react";
import "./settings.css";
import { fetchLlmUsage, type LlmUsagePayload } from "../api";
import {
  isLockedByMasterSwitch,
  MASTER_SWITCH_CLOSED_WARNING,
} from "./permissionLock";

const { Title, Text, Paragraph } = Typography;

export default function SettingsPage() {
  const { authenticated, user, githubWriteReady, reauthorize, loginWithToken } = useAuth();
  const [accounts, setAccounts] = useState<GithubAccount[]>([]);
  const [activeAccountId, setActiveAccountId] = useState<string | null>(null);
  const [accountBusy, setAccountBusy] = useState<string | null>(null);
  const [githubTokenLoading, setGithubTokenLoading] = useState(false);
  const [credentialKinds, setCredentialKinds] = useState<any[]>([]);
  const [authWarnings, setAuthWarnings] = useState<string[]>([]);
  const [llmUsage, setLlmUsage] = useState<LlmUsagePayload | null>(null);

  const loadAccounts = () => {
    if (!authenticated) {
      setAccounts([]);
      setActiveAccountId(null);
      return;
    }
    fetchGithubAccounts()
      .then((data) => {
        setAccounts(data.accounts || []);
        setActiveAccountId(data.active_account_id ?? null);
      })
      .catch(() => { /* 未登录或后端不可用时不阻塞页面 */ });
  };

  useEffect(() => {
    loadAccounts();
  }, [authenticated]);

  useEffect(() => {
    fetchCredentialKinds()
      .then((d) => setCredentialKinds(d.kinds || []))
      .catch(() => { /* 展示层失败不阻塞 */ });
  }, []);

  useEffect(() => {
    if (!authenticated) { setAuthWarnings([]); return; }
    import("../api").then(({ fetchAuthMe }) => fetchAuthMe())
      .then((d: any) => setAuthWarnings(Array.isArray(d?.warnings) ? d.warnings : []))
      .catch(() => { /* ignore */ });
  }, [authenticated]);

  useEffect(() => {
    // Platform usage is only meaningful for a logged-in user; BYOK costs never
    // appear here because they are paid at the user's own provider.
    fetchLlmUsage()
      .then((d) => setLlmUsage(d))
      .catch(() => setLlmUsage(null));
  }, [authenticated]);

  const switchAccount = (id: string) => {
    setAccountBusy(id);
    activateGithubAccount(id)
      .then(() => loadAccounts())
      .then(() => message.success("已切换当前 GitHub 账号"))
      .catch((err) => message.error(`切换失败: ${err.message}`))
      .finally(() => setAccountBusy(null));
  };

  const removeAccount = (id: string) => {
    setAccountBusy(id);
    unbindGithubAccount(id)
      .then(() => loadAccounts())
      .then(() => message.success("已解绑该 GitHub 账号"))
      .catch((err) => message.error(`解绑失败: ${err.message}`))
      .finally(() => setAccountBusy(null));
  };
  const { config, updateConfig, updateLLMConfig } = useConfig();
  const [llmForm] = Form.useForm();
  const [githubForm] = Form.useForm();
  const [showApiKey, setShowApiKey] = useState(false);
  const [showGithubToken, setShowGithubToken] = useState(false);
  const [activeTab, setActiveTab] = useState("llm");
  // /settings#llm is how the chat panel's "add your own key" button lands on
  // the model tab instead of whatever tab was left open.
  const location = useLocation();
  useEffect(() => {
    if (location.hash === "#llm") setActiveTab("llm");
  }, [location.hash]);
  const [permissions, setPermissions] = useState<Record<string, boolean>>({});
  const [permissionGroups, setPermissionGroups] = useState<Record<string, string[]>>({});

  // 初始化表单
  useEffect(() => {
    llmForm.setFieldsValue({
      enabled: config.llm.enabled,
      baseUrl: config.llm.baseUrl,
      model: config.llm.model,
      apiKey: config.llm.apiKey,
      timeout: config.llm.timeout,
      maxOutputTokens: config.llm.maxOutputTokens,
    });
    githubForm.setFieldsValue({
      token: config.githubToken,
    });
  }, [config, llmForm, githubForm]);

  useEffect(() => {
    const loadPermissions = async () => {
      try {
        const payload = await fetchPermissions();
        if (payload.success) {
          setPermissions(payload.permissions ?? {});
          setPermissionGroups(payload.groups ?? {});
          updateConfig({ ...config, permissions: payload.permissions ?? {} });
        }
      } catch (err: any) {
        message.error(`权限配置加载失败: ${err?.message ?? err}`);
      }
    };
    loadPermissions();
  }, []);

  const handleSaveLLM = (values: any) => {
    updateLLMConfig({
      ...config.llm,
      ...values,
    });
    message.success({
      content: "LLM 配置已保存",
      icon: <CheckCircleOutlined />,
    });
  };

  const handleSaveGithub = async (values: any) => {
    const token = (values?.token || "").trim();
    if (!token) {
      message.warning("请输入 GitHub Token");
      return;
    }
    if (authenticated) {
      // 已登录：把 Token 绑定到当前产品账号（服务端会校验并加密存储）。
      setGithubTokenLoading(true);
      try {
        const res: any = await bindGithubToken(token, values?.displayName);
        message.success({
          content: `已绑定账号 ${res.account?.username || ""}（${res.account?.label || "已授权"}）`,
          icon: <CheckCircleOutlined />,
        });
        loadAccounts();
        githubForm.resetFields();
      } catch (err: any) {
        message.error(`绑定失败：${err.message}`);
      } finally {
        setGithubTokenLoading(false);
      }
      return;
    }
    // 未登录：用 Token 直接登录（服务端校验后签发会话并绑定账号），不再只存浏览器。
    setGithubTokenLoading(true);
    try {
      await loginWithToken(token);
      message.success({ content: "已使用 GitHub Token 登录", icon: <CheckCircleOutlined /> });
      githubForm.resetFields();
      loadAccounts();
    } catch (err: any) {
      message.error(`登录失败：${err.message}`);
    } finally {
      setGithubTokenLoading(false);
    }
  };

  const handleSavePermissions = async (key: string, value: boolean) => {
    const next = { ...permissions, [key]: value };
    const previous = permissions;
    setPermissions(next);
    try {
      const payload = await updatePermissions(next);
      if (payload.success) {
        setPermissions(payload.permissions ?? next);
        updateConfig({ ...config, permissions: payload.permissions ?? next });
        message.success({ content: "权限配置已保存", icon: <CheckCircleOutlined /> });
      }
    } catch (err: any) {
      message.error(`权限配置保存失败: ${err?.message ?? err}`);
      setPermissions(previous);
    }
  };

  const permissionGroupMeta: Record<string, { title: string; description: string }> = {
    global: { title: "全局设置", description: "控制所有远程/高风险操作的总开关" },
    git: { title: "Git", description: "本地与远程 Git 操作权限" },
    github: { title: "GitHub/PR", description: "远程仓库与 PR/Issue 操作权限" },
    filesystem: { title: "文件系统", description: "本地文件读写与删除" },
    commands: { title: "命令执行", description: "Shell 命令与依赖安装" },
    external: { title: "外部访问", description: "网络访问与 LLM 请求" },
  };

  // 权限描述与风险提示
  const permissionDescriptions: Record<string, { label: string; description: string; risk?: string }> = {
    global_remote_enabled: {
      label: "远程/高风险操作总开关",
      description: MASTER_SWITCH_CLOSED_WARNING,
      risk: MASTER_SWITCH_CLOSED_WARNING,
    },
    git_clone: { label: "Git Clone", description: "克隆远程仓库", risk: "允许从远程仓库下载代码" },
    git_fetch: { label: "Git Fetch", description: "获取远程更新", risk: "允许与远程仓库通信" },
    git_pull: { label: "Git Pull", description: "拉取远程变更", risk: "允许从远程仓库获取并合并代码" },
    git_push: { label: "Git Push", description: "推送到远程", risk: "允许将本地变更推送到远程仓库，会修改远程代码" },
    git_checkout: { label: "Git Checkout", description: "切换分支" },
    git_create_branch: { label: "Git 创建分支", description: "创建新分支" },
    git_add: { label: "Git Add", description: "添加文件到暂存区" },
    git_commit: { label: "Git Commit", description: "提交变更" },
    github_read: { label: "GitHub 读取", description: "读取仓库、PR、Issue 信息", risk: "允许访问 GitHub API 获取仓库数据" },
    pr_create: { label: "创建 PR", description: "创建 Pull Request", risk: "允许在远程仓库创建 PR，会对外部仓库产生影响" },
    pr_update: { label: "更新 PR", description: "更新 PR 标题/描述" },
    pr_comment: { label: "PR 评论", description: "添加 PR 评论", risk: "允许在远程 PR 上发表评论" },
    pr_merge: { label: "合并 PR", description: "合并 Pull Request", risk: "允许合并远程 PR，会修改远程代码" },
    pr_close: { label: "关闭 PR", description: "关闭 Pull Request" },
    issue_create: { label: "创建 Issue", description: "创建 GitHub Issue", risk: "允许在远程仓库创建 Issue" },
    issue_comment: { label: "Issue 评论", description: "添加 Issue 评论", risk: "允许在远程 Issue 上发表评论" },
    issue_close: { label: "关闭 Issue", description: "关闭 GitHub Issue" },
    fs_read: { label: "文件读取", description: "读取本地文件内容" },
    fs_write: { label: "文件写入", description: "写入本地文件", risk: "允许修改本地文件内容" },
    fs_delete: { label: "文件删除", description: "删除本地文件", risk: "允许删除本地文件，操作不可逆" },
    shell_run: { label: "Shell 命令", description: "执行 Shell 命令", risk: "允许执行任意系统命令，存在安全风险" },
    run_tests: { label: "运行测试", description: "运行项目测试命令", risk: "允许执行测试脚本" },
    install_deps: { label: "安装依赖", description: "安装项目依赖", risk: "允许执行包管理器安装命令" },
    web_fetch: { label: "网络获取", description: "获取远程网页内容", risk: "允许访问外部网络资源" },
    api_call: { label: "API 调用", description: "调用外部 API", risk: "允许向外部服务发送请求" },
    llm_request: { label: "LLM 请求", description: "调用大语言模型", risk: "允许发送请求到 LLM 服务，可能产生费用" },
  };

  const handleReset = () => {
    updateConfig(defaultConfig);
    llmForm.setFieldsValue(defaultConfig.llm);
    githubForm.setFieldsValue({ token: "" });
    setPermissions({});
    setPermissionGroups({});
    message.success("已重置为默认配置");
  };

  const items = [
    {
      key: "llm",
      label: <Space><Cpu size={16} />模型</Space>,
      children: (
        <Card className="flat-card">
          <Alert
            type="info"
            showIcon
            icon={<InfoCircleOutlined />}
            message="两种模型来源，费用归属不同"
            description={
              <span>
                填入你自己的 API Key 时，请求直连你的模型服务商，<b>本平台不计费、不保存密钥之外的用量</b>；
                留空则使用平台提供的额度，按实际 Token 计入你的账号用量（见下方月度统计）。
                支持任何 OpenAI 格式的模型服务。
              </span>
            }
            style={{ marginBottom: 16 }}
          />

          {llmUsage && (
            <Card size="small" className="flat-card" style={{ marginBottom: 24 }}>
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", width: "100%" }}>
                  <Text strong>平台额度用量（本月）</Text>
                  <Tag color={llmUsage.platform_llm_enabled ? "green" : "default"}>
                    {llmUsage.platform_llm_enabled ? "平台 AI 已配置" : "平台 AI 未配置"}
                  </Tag>
                </div>
                {llmUsage.quota ? (
                  <Space direction="vertical" size={8} style={{ width: "100%" }}>
                    <Progress
                      percent={llmUsage.quota.percent_used}
                      status={llmUsage.quota.exhausted ? "exception" : "active"}
                      strokeColor={llmUsage.quota.exhausted ? "var(--danger)" : "var(--accent)"}
                      showInfo={false}
                    />
                    <Space size={24} wrap>
                      <Text>
                        免费额度剩余{" "}
                        <Text strong>{llmUsage.quota.remaining.toLocaleString()}</Text> /{" "}
                        {llmUsage.quota.granted.toLocaleString()} tokens
                      </Text>
                      <Text type="secondary">本月已用 {llmUsage.quota.used.toLocaleString()}</Text>
                    </Space>
                    <Text type={llmUsage.quota.exhausted ? "warning" : "secondary"}>
                      {llmUsage.quota.exhausted
                        ? "本月免费额度已用完，下个月 1 号恢复；现在可填入你自己的 API Key 继续使用。"
                        : "免费额度每月 1 号重置；填入你自己的 API Key 则不计平台额度。"}
                    </Text>
                    {llmUsage.quota.exhausted && (
                      <Button
                        type="primary"
                        size="small"
                        icon={<KeyOutlined />}
                        onClick={() => llmForm.scrollToField("apiKey", { block: "center" })}
                      >
                        填入自己的 API Key
                      </Button>
                    )}
                  </Space>
                ) : (
                  <Text type="secondary">
                    {llmUsage.authenticated
                      ? "登录后可查看每月免费额度。"
                      : "登录后可领取每月免费额度；使用自带 Key 时无需登录也能计费到你的服务商。"}
                  </Text>
                )}
                {llmUsage.authenticated && llmUsage.usage && (
                  <Space size={24} wrap>
                    <Text type="secondary">本月调用 {llmUsage.usage.calls} 次</Text>
                    <Text type="secondary">Token {llmUsage.usage.total_tokens.toLocaleString()}</Text>
                    <Text type="secondary">约 ${llmUsage.usage.amount_usd.toFixed(4)}</Text>
                  </Space>
                )}
              </Space>
            </Card>
          )}

          <Form
            form={llmForm}
            layout="vertical"
            onFinish={handleSaveLLM}
            initialValues={config.llm}
          >
            <Form.Item
              label={
                <Space>
                  <ApiOutlined />
                  <span>启用 AI 功能</span>
                </Space>
              }
              name="enabled"
              valuePropName="checked"
              extra="开启后系统将使用大模型进行智能分析"
            >
              <Switch
                checkedChildren="已启用"
                unCheckedChildren="已禁用"
              />
            </Form.Item>

            <Divider />

            <Form.Item
              label={
                <Space>
                  <LinkOutlined />
                  <span>API 地址</span>
                </Space>
              }
              name="baseUrl"
              rules={[{ required: config.llm.enabled, message: "请输入 API 地址" }]}
              extra="支持 OpenAI 格式的 API，如 https://api.openai.com/v1"
            >
              <Input
                placeholder="https://api.openai.com/v1"
                prefix={<LinkOutlined />}
              />
            </Form.Item>

            <Form.Item
              label={
                <Space>
                  <RobotOutlined />
                  <span>模型名称</span>
                </Space>
              }
              name="model"
              rules={[{ required: config.llm.enabled, message: "请输入模型名称" }]}
              extra="例如：gpt-3.5-turbo, gpt-4, claude-3-sonnet 等"
            >
              <Input
                placeholder="gpt-3.5-turbo"
                prefix={<RobotOutlined />}
              />
            </Form.Item>

            <Form.Item
              label={
                <Space>
                  <KeyOutlined />
                  <span>API Key（可选）</span>
                </Space>
              }
              name="apiKey"
              extra="留空即使用平台额度（deepseek-v4.1-flash）；填入你自己的 Key 则请求直连你的服务商，本平台不计费"
            >
              <Input
                type={showApiKey ? "text" : "password"}
                placeholder="sk-xxxxxxxxxxxxxxxxxxxxxxxx"
                prefix={<KeyOutlined />}
                suffix={
                  <Button
                    type="text"
                    size="small"
                    icon={showApiKey ? <EyeInvisibleOutlined /> : <EyeOutlined />}
                    onClick={() => setShowApiKey(!showApiKey)}
                  />
                }
              />
            </Form.Item>

            <Divider />

            <Form.Item
              label={
                <Space>
                  <ClockCircleOutlined />
                  <span>请求超时 (秒)</span>
                </Space>
              }
              name="timeout"
              rules={[{ required: true, message: "请输入超时时间" }]}
            >
              <InputNumber min={5} max={300} style={{ width: "100%" }} />
            </Form.Item>

            <Form.Item
              label={
                <Space>
                  <FileTextOutlined />
                  <span>最大输出 Token 数</span>
                </Space>
              }
              name="maxOutputTokens"
              rules={[{ required: true, message: "请输入最大 Token 数" }]}
              extra="限制 AI 回复的长度，建议 300-1000"
            >
              <InputNumber min={100} max={4000} style={{ width: "100%" }} />
            </Form.Item>

            <Form.Item>
              <Space>
                <Button
                  type="primary"
                  htmlType="submit"
                  icon={<SaveOutlined />}
                  size="large"
                >
                  保存 LLM 配置
                </Button>
                <Button onClick={handleReset} danger>
                  重置所有配置
                </Button>
              </Space>
            </Form.Item>
          </Form>
        </Card>
      ),
    },
    {
      key: "github",
      label: <Space><GithubLogo size={16} />GitHub</Space>,
      children: (
        <Card className="flat-card">
          {authWarnings.length > 0 && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 16 }}
              message="服务端配置不完整"
              description={
                <ul style={{ margin: "4px 0 0 16px", padding: 0, fontSize: 13 }}>
                  {authWarnings.map((w) => <li key={w}>{w}</li>)}
                </ul>
              }
            />
          )}
          {authenticated && (
            <div style={{ marginBottom: 16 }}>
              <Space style={{ width: "100%", justifyContent: "space-between" }}>
                <Typography.Text strong>已绑定的 GitHub 账号</Typography.Text>
                <Button size="small" onClick={reauthorize}>+ 添加账号</Button>
              </Space>
              <List
                size="small"
                style={{ marginTop: 8 }}
                dataSource={accounts}
                locale={{ emptyText: "尚未绑定 GitHub 账号" }}
                renderItem={(acc) => (
                  <List.Item
                    actions={[
                      acc.active ? (
                        <Tag color="success" key="active">当前使用</Tag>
                      ) : (
                        <Button
                          key="switch"
                          size="small"
                          type="link"
                          loading={accountBusy === acc.account_id}
                          onClick={() => switchAccount(acc.account_id)}
                        >
                          切换
                        </Button>
                      ),
                      <Button
                        key="remove"
                        size="small"
                        type="link"
                        danger
                        loading={accountBusy === acc.account_id}
                        onClick={() => removeAccount(acc.account_id)}
                      >
                        解绑
                      </Button>,
                    ]}
                  >
                    <Space wrap>
                      <GithubOutlined />
                      <Typography.Text strong>{acc.username}</Typography.Text>
                      <Tag color={acc.can_write ? "blue" : "default"}>
                        {acc.can_write ? "可写" : "只读"}
                      </Tag>
                      {acc.token_expires_at && (
                        <Tag color={new Date(acc.token_expires_at) < new Date() ? "red" : "gold"}>
                          {new Date(acc.token_expires_at) < new Date()
                            ? "已过期"
                            : `到期 ${acc.token_expires_at.slice(0, 10)}`}
                        </Tag>
                      )}
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {acc.label || acc.credential_type || ""}
                      </Typography.Text>
                    </Space>
                  </List.Item>
                )}
              />
              <Divider style={{ margin: "12px 0" }} />
            </div>
          )}

          {credentialKinds.length > 0 && (
            <Alert
              type="info"
              showIcon
              icon={<InfoCircleOutlined />}
              style={{ marginBottom: 16 }}
              message="登录与授权是两件事"
              description={
                <ul style={{ margin: "4px 0 0 16px", padding: 0, fontSize: 13 }}>
                  <li>「用 GitHub 登录」只确认你是谁。</li>
                  <li>「授权」才决定我们能不能替你操作仓库 / 开 PR，可按需选择不同方式：</li>
                  {credentialKinds.map((k) => (
                    <li key={k.type}>
                      <strong>{k.label}</strong>
                      {k.repo_scoped ? "（可限定到部分仓库）" : "（作用于你全部仓库）"}
                      {k.short_lived ? " · 短期令牌自动续期" : ""}
                      <span style={{ color: "#888" }}> — {k.how_to_get}</span>
                    </li>
                  ))}
                </ul>
              }
            />
          )}

          <Alert
            type={githubWriteReady ? "success" : "warning"}
            showIcon
            icon={<CheckCircleOutlined />}
            message="使用 GitHub 账号授权（推荐）"
            description={githubWriteReady
              ? `已通过 GitHub OAuth 授权 ${user?.username || ""}，系统将代表该账号创建/管理 Pull Request。`
              : authenticated
                ? "已登录，但尚未获得 repo 写权限。点下方按钮重新授权，之后即可代表你的账号创建 PR。"
                : "登录 GitHub 并授权 repo 权限，系统即可代表你的账号创建/管理 Pull Request。"}
            style={{ marginBottom: 12 }}
            action={
              <Button size="small" type="primary" onClick={reauthorize}>
                {githubWriteReady ? "重新授权" : "授权 GitHub"}
              </Button>
            }
          />

          <Divider orientation="left" plain>
            或使用 Personal Access Token
          </Divider>

          <Alert
            type="info"
            showIcon
            icon={<InfoCircleOutlined />}
            message="关于 GitHub Token"
            description="也可以直接配置 GitHub Token。Token 仅保存在本地浏览器中。"
            style={{ marginBottom: 24 }}
          />

          <Form
            form={githubForm}
            layout="vertical"
            onFinish={handleSaveGithub}
          >
            <Form.Item
              label={
                <Space>
                  <KeyOutlined />
                  <span>GitHub Token</span>
                  {config.githubToken && (
                    <Tag color="success" icon={<CheckCircleOutlined />}>
                      已配置
                    </Tag>
                  )}
                </Space>
              }
              name="token"
              rules={[{ required: true, message: "请输入 GitHub Token" }]}
              extra={
                <>
                  前往{" "}
                  <a
                    href="https://github.com/settings/tokens"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    GitHub Settings → Developer settings → Personal access tokens
                  </a>
                  {" "}生成 Token，需要勾选 repo 权限
                </>
              }
            >
              <Input
                type={showGithubToken ? "text" : "password"}
                placeholder="ghp_xxxxxxxxxxxxxxxxxxxxxxxx"
                prefix={<GithubOutlined />}
                suffix={
                  <Button
                    type="text"
                    size="small"
                    icon={showGithubToken ? <EyeInvisibleOutlined /> : <EyeOutlined />}
                    onClick={() => setShowGithubToken(!showGithubToken)}
                  />
                }
              />
            </Form.Item>

            <Form.Item>
              <Button
                type="primary"
                htmlType="submit"
                icon={<SaveOutlined />}
                size="large"
                loading={githubTokenLoading}
              >
                {authenticated ? "绑定到我的账号" : "使用 Token 登录"}
              </Button>
            </Form.Item>
          </Form>

          <Divider />

          <Title level={5}>Token 权限说明</Title>
          <Paragraph>
            <ul>
              <li>
                <strong>repo</strong> - 访问私有仓库（如需扫描私有仓库）
              </li>
              <li>
                <strong>public_repo</strong> - 访问公开仓库
              </li>
              <li>
                <strong>workflow</strong> - 访问 GitHub Actions（可选）
              </li>
            </ul>
          </Paragraph>
        </Card>
      ),
    },
    {
      key: "permissions",
      label: <Space><ShieldCheck size={16} />权限</Space>,
      children: (
        <Card className="flat-card">
          <Alert
            type="warning"
            showIcon
            message="权限控制"
            description="管理系统功能权限，关闭时对应功能将被拒绝执行。"
            style={{ marginBottom: 24 }}
          />

          {/* 全局总开关 */}
          <Card className="flat-card" style={{ marginBottom: 16, backgroundColor: "transparent" }}>
            <Space direction="vertical" style={{ width: "100%" }}>
              <Space style={{ width: "100%", justifyContent: "space-between" }}>
                <Space direction="vertical" size={0}>
                  <Title level={5} style={{ margin: 0, color: "var(--warning)" }}>
                    🔒 远程/高风险操作总开关
                  </Title>
                  <Text type="secondary">
                    {permissionDescriptions["global_remote_enabled"]?.description}
                  </Text>
                </Space>
                <Switch
                  checked={Boolean(permissions["global_remote_enabled"])}
                  onChange={(checked) => handleSavePermissions("global_remote_enabled", checked)}
                  checkedChildren="已启用"
                  unCheckedChildren="已禁用"
                />
              </Space>
              {!permissions["global_remote_enabled"] && (
                <Alert
                  type="error"
                  showIcon
                  message="总开关已关闭"
                  description={permissionDescriptions["global_remote_enabled"]?.risk}
                  style={{ marginTop: 12 }}
                />
              )}
            </Space>
          </Card>

          {Object.keys(permissionGroups).length === 0 && (
            <Alert
              type="info"
              showIcon
              message="暂无权限配置"
              description="请先在后端配置权限项。"
              style={{ marginBottom: 24 }}
            />
          )}

          {Object.entries(permissionGroups).map(([groupKey, items]) => {
            const meta = permissionGroupMeta[groupKey] ?? {
              title: groupKey,
              description: ""
            };
            return (
              <Card key={groupKey} className="flat-card" style={{ marginBottom: 16 }}>
                <Title level={5} style={{ marginBottom: 4 }}>
                  {meta.title}
                </Title>
                {meta.description && (
                  <Text type="secondary">{meta.description}</Text>
                )}
                <Divider style={{ margin: "12px 0" }} />
                <Space direction="vertical" style={{ width: "100%" }} size="middle">
                  {items.map((permissionKey) => {
                    const desc = permissionDescriptions[permissionKey];
                    const isDisabled = isLockedByMasterSwitch(
                      permissionKey,
                      Boolean(permissions["global_remote_enabled"]),
                    );
                    return (
                      <Space
                        key={permissionKey}
                        style={{ width: "100%", justifyContent: "space-between" }}
                        align="start"
                      >
                        <Space direction="vertical" size={0} style={{ maxWidth: "70%" }}>
                          <Text strong={desc?.risk !== undefined} style={{ color: desc?.risk ? "#d46b08" : undefined }}>
                            {desc?.label || permissionKey}
                            {desc?.risk && " ⚠️"}
                          </Text>
                          {desc?.description && (
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              {desc.description}
                            </Text>
                          )}
                          {desc?.risk && (
                            <Text type="danger" style={{ fontSize: 12 }}>
                              风险提示：{desc.risk}
                            </Text>
                          )}
                        </Space>
                        <Switch
                          checked={Boolean(permissions[permissionKey])}
                          onChange={(checked) => handleSavePermissions(permissionKey, checked)}
                          checkedChildren="已启用"
                          unCheckedChildren="已禁用"
                          disabled={isDisabled}
                        />
                      </Space>
                    );
                  })}
                </Space>
              </Card>
            );
          })}
        </Card>
      )
    },
    {
      key: "mcp",
      label: <Space><Plugs size={16} />MCP</Space>,
      children: <MCPManager />
    },
  ];

  return (
    <div className="settings-page">
      <PageHeader
        eyebrow="设置"
        title="控制台设置"
        lead="配置模型端点、绑定 GitHub 账号，并逐项决定哪些操作允许执行。"
      />
      <Tabs
        activeKey={activeTab}
        onChange={setActiveTab}
        items={items}
        className="settings-tabs"
      />
    </div>
  );
}
