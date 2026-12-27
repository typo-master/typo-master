import { createContext, useContext, useEffect, useState } from "react";

// 配置类型
export interface LLMConfig {
  enabled: boolean;
  baseUrl: string;
  model: string;
  apiKey: string;
  timeout: number;
  maxOutputTokens: number;
}

export interface AppConfig {
  llm: LLMConfig;
  githubToken: string;
  permissions: Record<string, boolean>;
}

// 平台默认网关：不填自己的 Key 时，登录用户直接用平台额度，
// 后端（src/agent_framework/llm_credentials.py）持同一组默认值，
// Key 只存在于服务端环境变量，绝不下发到浏览器。
export const PLATFORM_LLM_BASE_URL = "https://claude-api.myaigchub.cn/v1";
export const PLATFORM_LLM_MODEL = "deepseek-v4.1-flash";

// 默认配置
export const defaultConfig: AppConfig = {
  llm: {
    enabled: true,
    baseUrl: PLATFORM_LLM_BASE_URL,
    model: PLATFORM_LLM_MODEL,
    apiKey: "",
    timeout: 30,
    maxOutputTokens: 300,
  },
  githubToken: "",
  permissions: {},
};

// 旧版本默认值（客户端曾自带一个第三方端点，和产品无关）。
// 没有填 Key 的本地配置若仍指向它，按平台默认值迁移，
// 避免界面上显示一个永远不会被使用的端点。
const STALE_DEFAULT_ENDPOINTS = ["https://ai.last.ee/v1"];

function migrateSavedConfig(saved: Partial<AppConfig>): AppConfig {
  const llm = { ...defaultConfig.llm, ...(saved.llm || {}) };
  if (!llm.apiKey && STALE_DEFAULT_ENDPOINTS.includes(llm.baseUrl)) {
    llm.baseUrl = defaultConfig.llm.baseUrl;
    llm.model = defaultConfig.llm.model;
  }
  return { ...defaultConfig, ...saved, llm };
}

// 配置上下文
interface ConfigContextType {
  config: AppConfig;
  updateConfig: (config: AppConfig) => void;
  updateLLMConfig: (llmConfig: LLMConfig) => void;
}

const ConfigContext = createContext<ConfigContextType | undefined>(undefined);

export function ConfigProvider({ children }: { children: React.ReactNode }) {
  const [config, setConfig] = useState<AppConfig>(defaultConfig);

  useEffect(() => {
    // 从 localStorage 加载配置
    const saved = localStorage.getItem("typo-hunter-config");
    if (saved) {
      try {
        const parsed = JSON.parse(saved);
        setConfig(migrateSavedConfig(parsed));
      } catch {
        console.error("Failed to parse config");
      }
    }
  }, []);

  const updateConfig = (newConfig: AppConfig) => {
    setConfig(newConfig);
    localStorage.setItem("typo-hunter-config", JSON.stringify(newConfig));
  };

  const updateLLMConfig = (llmConfig: LLMConfig) => {
    const newConfig = { ...config, llm: llmConfig };
    updateConfig(newConfig);
  };

  return (
    <ConfigContext.Provider value={{ config, updateConfig, updateLLMConfig }}>
      {children}
    </ConfigContext.Provider>
  );
}

export function useConfig() {
  const context = useContext(ConfigContext);
  if (!context) {
    throw new Error("useConfig must be used within ConfigProvider");
  }
  return context;
}
